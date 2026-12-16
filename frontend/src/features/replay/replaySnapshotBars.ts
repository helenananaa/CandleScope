import type { ReplayDisplayBarCache } from "./replayParser.js";

/** Reconstruct full replay.v1 frames before applying the normal strict parser.
 * This dictionary belongs to one socket and retains no account or active bar.
 */
type RecordValue = Record<string, unknown>;
function obj(value: unknown): RecordValue | undefined {
  return value !== null && typeof value === "object" && !Array.isArray(value) ? value as RecordValue : undefined;
}

interface Base {
  session: unknown;
  epoch: unknown;
  sequence: number;
  hash: unknown;
  offset: number;
  closed: unknown[];
}

function tapeParts(event: RecordValue | undefined) {
  if (event?.type !== "replay.snapshot" || event.protocol !== "replay.v1") return;
  const data = obj(event.data);
  const snapshot = obj(data?.snapshot);
  if (data?.reset !== true || snapshot?.status_reason !== "tape_cohort_batch_complete") return;
  const builder = obj(obj(snapshot.components)?.bar_builder);
  if (builder?.schema_version !== "replay-trade-bar-builder-state.v1") return;
  const nested = obj(builder.bar_builder);
  const projection = obj(builder.public_projection);
  if (!nested || !projection || !Array.isArray(nested.closed_bars) || !Array.isArray(projection.bars)) return;
  const offset = nested.closed_prefix_count;
  if (typeof offset !== "number" || !Number.isSafeInteger(offset) || offset < 0
    || typeof event.sequence !== "number" || !Number.isSafeInteger(event.sequence)) return;
  return { nested, projection, offset, sequence: event.sequence,
    closed: nested.closed_bars as unknown[], bars: projection.bars as unknown[] };
}

export class TapeSnapshotDecoder {
  private previous: Base | undefined;
  private readonly checked: ReplayDisplayBarCache = new WeakMap();

  /** Closed bars this connection already validated. Only a tape snapshot
   * reuses bar objects between frames, so other frames get no cache. */
  get displayBarCache(): ReplayDisplayBarCache | undefined {
    return this.previous === undefined ? undefined : this.checked;
  }

  decode(message: unknown): unknown {
    const previous = this.previous;
    this.previous = undefined;
    const envelope = obj(message);
    const compact = envelope?.encoding === "replay.tape-bars.v1";
    const frame = compact ? obj(envelope.event) : envelope;
    const parts = tapeParts(frame);
    if (!frame || !parts) {
      if (compact) throw new Error("invalid compressed snapshot");
      return message;
    }
    let closed = parts.closed;
    if (compact) {
      if (!previous || Object.keys(envelope).length !== 4
        || envelope.base_sequence !== previous.sequence || envelope.base_state_hash !== previous.hash
        || frame.session_id !== previous.session || frame.data_epoch !== previous.epoch
        || parts.sequence !== previous.sequence + 1 || parts.bars.length > 1) {
        throw new Error("tape snapshot baseline mismatch");
      }
      const drop = parts.offset - previous.offset;
      if (drop < 0 || drop >= previous.closed.length) throw new Error("invalid tape bar offset");
      closed = previous.closed.slice(drop).concat(parts.closed);
      if (parts.nested.closed_count !== parts.offset + closed.length
        || typeof parts.nested.max_closed_bars !== "number" || closed.length > parts.nested.max_closed_bars) {
        throw new Error("invalid closed bar count");
      }
      parts.nested.closed_bars = closed;
      parts.projection.bars = closed.concat(parts.bars);
    }
    this.previous = { session: frame.session_id, epoch: frame.data_epoch, sequence: parts.sequence,
      hash: frame.state_hash, offset: parts.offset, closed };
    return frame;
  }
}
