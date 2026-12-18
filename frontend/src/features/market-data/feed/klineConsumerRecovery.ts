import { hasVerifiedRangeCoverage, recoveryRetryDecision } from "../quality/klineQualityPolicy.js";
import type { SeriesDataFeed } from "./seriesDataFeed.js";
import type { BackfillCompletedMessage, FeedResult } from "../klineContracts.js";
import type { KlineBar, MarketSeries } from "../marketDataTypes.js";
import { nextIntervalTime, previousIntervalTime } from "../../../utils/intervalTimeline.js";
import { intervalsSemanticallyEquivalent } from "../../../utils/intervals.js";
import { parseMarketVersion, sameStream, type MarketStreamVersion } from "../manager/marketHealth.js";
import { MAX_SERIES_BARS } from "../phase1WindowPolicy.js";

/** One strict readback pages back at most this far from its end. */
const RECOVERY_MAX_PAGES = 20;
/** A live read that stops at the cap again (its end kept closing) is split again at most this often. */
const MAX_LIVE_SPLITS = 3;
/** Accepted breaks remembered per series; older ones have left any 10,000-bar window. */
const MAX_ACCEPTED_BREAKS = 16;

interface FormingObservation { row: KlineBar; version: MarketStreamVersion }

/**
 * A verified strict range of closed rows that still lacks its forming bucket.
 * `parts` are every verified read of the attempt, oldest first, committed together.
 */
interface ClosedRangeProof { parts: readonly FeedResult[]; version: MarketStreamVersion; end: number }

interface Checkpoint {
  series: MarketSeries;
  times: number[];
  start: number;
  end: number;
  formingEnd: number | null;
  discoverTail: boolean;
  epoch: number;
  retryAt?: number;
  /** A held read through this row failed with a retry verdict; its eviction lifts that verdict. */
  heldBlockedThrough?: number;
  proof?: ClosedRangeProof;
  forming?: FormingObservation;
}

/** A gap a settled recovery could not reach: rows `from` and `to` were its two verified sides. */
interface AcceptedBreak { from: number; to: number }

/** Stored history rewritten while a recovery attempt was reading it (`storage_history_changed`). */
export interface StoredHistoryChange { interval?: string; startMs?: number; endMs?: number }

/** The rewrite a `storage_history_changed` notification announces; other completions add missing rows. */
export function storedHistoryChangeOf(message: BackfillCompletedMessage): StoredHistoryChange | undefined {
  const detail = message.detail;
  if (detail?.reason !== "storage_history_changed") return undefined;
  const bound = (value: unknown) => (typeof value === "number" && Number.isFinite(value) ? value : undefined);
  const startMs = bound(detail.range_start_ms);
  const endMs = bound(detail.range_end_ms);
  return {
    ...(message.interval ? { interval: message.interval } : {}),
    ...(startMs === undefined ? {} : { startMs }),
    ...(endMs === undefined ? {} : { endMs }),
  };
}

export interface KlineConsumerRecoveryOptions {
  /** The rows the consumer's window holds now (oldest first). */
  windowRows?: (series: MarketSeries) => readonly KlineBar[];
}

/**
 * The forming row must be newer than the closed-range snapshot in the same
 * stream incarnation, with no critical fact (create, close, amend, backfill,
 * source gap) between them: the barrier counts exactly those events.
 */
function formsProof(proof: ClosedRangeProof, forming: FormingObservation): boolean {
  return forming.row.is_closed === false && Number(forming.row.time) === proof.end
    && sameStream(proof.version, forming.version) && forming.version.barrier === proof.version.barrier
    && forming.version.sequence >= proof.version.sequence
    && forming.version.observed_at_ms >= proof.version.observed_at_ms;
}

/**
 * Range endpoints contain closed rows only. A forming-only window needs its
 * preceding closed bucket as an independent proof anchor.
 */
function readStart(interval: string, start: number, end: number, formingEnd: number | null): number {
  return start === end && formingEnd === end ? previousIntervalTime(interval, end) ?? start : start;
}

/**
 * The oldest bucket a read stopped at the page cap still covered: its last
 * page's query start, even when that page held no rows yet. The pages count
 * back from the newest closed bucket, so a still-forming `end` that closes
 * before the next read moves its reach one bucket forward.
 */
function reachedStart(result: FeedResult, interval: string, start: number, end: number): number | null {
  const queryStartMs = Number(result.pages?.at(-1)?.query_start_ms);
  let reach: number | null = Number.isSafeInteger(queryStartMs) ? queryStartMs / 1_000 : Number(result.data[0]?.time);
  const newestEndMs = Number(result.pages?.[0]?.effective_end_ms);
  if (Number.isSafeInteger(newestEndMs) && newestEndMs / 1_000 < end) reach = nextIntervalTime(interval, reach);
  return reach !== null && Number.isFinite(reach) && reach > start && reach <= end ? reach : null;
}

const timesOf = (result: FeedResult) => new Set(result.data.map((row) => Number(row.time)));

/** A disconnected consumer cannot prove continuity from a recent-tail reload. */
export class KlineConsumerRecovery {
  private readonly pending = new Map<string, Checkpoint>();
  private readonly accepted = new Map<string, { epoch: number; breaks: AcceptedBreak[] }>();
  /** Rewrites observed during the running attempt; each attempt only checks its own. */
  private changes: StoredHistoryChange[] = [];
  private running = false;
  private readonly abort = new AbortController();
  private readonly windowRows: (series: MarketSeries) => readonly KlineBar[];

  constructor({ windowRows = () => [] }: KlineConsumerRecoveryOptions = {}) {
    this.windowRows = windowRows;
  }

  get required(): boolean { return this.pending.size > 0; }

  requiredFor(interval: string): boolean {
    return [...this.pending.values()].some((item) => item.series.interval === interval);
  }

  capture(
    feed: SeriesDataFeed,
    series: MarketSeries,
    rows: readonly KlineBar[],
    { discoverTail = false, rightTruncated = false }: { discoverTail?: boolean; rightTruncated?: boolean } = {},
  ): void {
    if (this.abort.signal.aborted) return;
    const key = feed.seriesKey(series);
    // A historical window's last candle is not a live continuity checkpoint.
    if (rightTruncated) {
      this.pending.delete(key);
      return;
    }
    const pending = this.pending.get(key);
    const previous = pending && feed.isCurrent(series, pending.epoch) ? pending : undefined;
    // A forming row may finalize while disconnected and fall outside latest2.
    // Keep its timestamp even when no temporal hole remains in the window.
    const times = rows.map((row) => Number(row.time)).filter(Number.isFinite);
    if (times.length === 0 && !discoverTail && !previous) return;
    // A cold window has no stream rows to protect. Fencing its only history
    // request would strand bootstrap (including a materialized-only probe).
    // Tail discovery still runs and is scoped to the same selection epoch.
    const epoch = times.length || previous?.times.length
      ? feed.fenceDisconnectedRequests(series) : feed.currentEpoch(series);
    const end = Math.max(previous?.end ?? -Infinity, ...times);
    const endRows = rows.filter((row) => Number(row.time) === end);
    const formingEnd = endRows.length && endRows.every((row) => row.is_closed === false)
      && !(previous?.end === end && previous.formingEnd !== end) ? end
      : !endRows.length && previous?.formingEnd === end ? end : null;
    this.pending.set(key, {
      series,
      // Retain the original obligation across repeated gaps, without growing
      // a timestamp set indefinitely as navigation/streaming changes the view.
      times: previous?.times.length ? previous.times : times,
      start: Math.min(previous?.start ?? Infinity, ...times),
      end,
      formingEnd,
      discoverTail: discoverTail || previous?.discoverTail === true,
      epoch,
    });
  }

  async recover(
    feed: SeriesDataFeed,
    isSubscribed: (interval: string) => boolean,
  ): Promise<Array<{ series: MarketSeries; latest: KlineBar }>> {
    const resumed: Array<{ series: MarketSeries; latest: KlineBar }> = [];
    if (this.running || this.abort.signal.aborted) return resumed;
    this.running = true;
    try {
      for (const [key, checkpoint] of this.pending) {
        // Explicit navigation/reset supersedes the old recovery demand too.
        if (!feed.isCurrent(checkpoint.series, checkpoint.epoch)) {
          this.pending.delete(key);
          continue;
        }
        // Held rows the window has since evicted are no longer an obligation.
        if (checkpoint.heldBlockedThrough !== undefined
          && (this.windowFirst(checkpoint.series) ?? -Infinity) > checkpoint.heldBlockedThrough) {
          checkpoint.retryAt = 0;
          delete checkpoint.heldBlockedThrough;
        }
        if (!isSubscribed(checkpoint.series.interval) || Date.now() < (checkpoint.retryAt ?? 0)) continue;
        this.changes = [];
        try {
          const latest = await this.recoverCheckpoint(feed, key, checkpoint);
          if (latest && checkpoint.discoverTail && !this.pending.has(key)
            && feed.isCurrent(checkpoint.series, checkpoint.epoch)) {
            // Streamed ticks may have moved past, or closed, a tail that
            // changed while it was read: report the window's own newest row.
            const newest = this.windowRows(checkpoint.series).at(-1);
            const newestTime = Number(newest?.time);
            if (newest && newestTime === Number(latest.time)) resumed.push({ series: checkpoint.series, latest: newest });
            else if (!(Number(latest.time) < newestTime)) resumed.push({ series: checkpoint.series, latest });
          }
        } catch {
          // Keep the explicit recovery state. The owner retries with backoff.
        }
      }
    } finally {
      this.running = false;
      this.changes = [];
    }
    return resumed;
  }

  /** Returns the newest recovered row once the checkpoint has been committed. */
  private async recoverCheckpoint(feed: SeriesDataFeed, key: string, checkpoint: Checkpoint): Promise<KlineBar | undefined> {
    const { series } = checkpoint;
    const current = () => this.pending.get(key) === checkpoint;
    const read = (startSec: number, endSec: number, source: string) => feed.getRange(series, {
      startSec, endSec, source, strict: true, maxPages: RECOVERY_MAX_PAGES, commit: "none", signal: this.abort.signal,
    });
    const retryLater = (result: FeedResult) => {
      if (!current() || result.stale) return;
      const decision = recoveryRetryDecision(result, Date.now());
      if (decision) checkpoint.retryAt = decision.retryAt;
    };
    let start = checkpoint.start;
    let end = checkpoint.end;
    let formingEnd = checkpoint.formingEnd;
    let tailStart: number | null = null;
    if (checkpoint.discoverTail) {
      // Discovery is not recovery proof and must not publish a partial
      // tail before the suspended range has been verified.
      const latest = await feed.getLatest(series, {
        limit: 2, source: "consumer-resume-tail", commit: "none", signal: this.abort.signal,
      });
      if (!current() || latest.stale || !latest.data.length) return undefined;
      const latestTime = Number(latest.data.at(-1)?.time);
      if (!Number.isFinite(latestTime) || latestTime < end) return undefined;
      tailStart = Number(latest.data[0]?.time);
      start = Math.min(start, tailStart);
      end = latestTime;
      if (end > checkpoint.end) formingEnd = latest.data.at(-1)?.is_closed === false ? end : null;
    }
    const held = [...new Set([...checkpoint.times, checkpoint.start, checkpoint.end])].filter(Number.isFinite);
    const candidates = tailStart === null ? held : [...held, tailStart];
    // A break an earlier recovery accepted stays a gap: prove each side alone.
    let liveStart = this.acceptedSplit(feed, key, checkpoint, this.points(series, candidates, start, end)) ?? start;
    let rangeStart = readStart(series.interval, liveStart, end, formingEnd);
    let result = await read(rangeStart, end, "consumer-resync");
    for (let splits = 0; result.pagination_stop_reason === "cap"; splits += 1) {
      // The break lies further back than one strict read reaches; reading it
      // again cannot reach further. Prove the live side from the oldest row
      // the window retains within reach, read back the held rows behind the
      // break separately, and leave the break itself as a gap.
      if (!current() || result.stale || splits >= MAX_LIVE_SPLITS) return undefined;
      const reach = reachedStart(result, series.interval, rangeStart, end);
      if (reach === null) return undefined;
      liveStart = this.splitPoint(series, reach, end, candidates);
      rangeStart = readStart(series.interval, liveStart, end, formingEnd);
      result = await read(rangeStart, end, "consumer-resync");
    }
    if (!current() || result.stale) return undefined;
    let obligations = checkpoint.times;
    let older: FeedResult[] = [];
    if (liveStart > start) {
      // Every row the window retains behind the split is read back, not only
      // the first capture's timestamps; rows before the window's first bar
      // were evicted by its budget.
      const retainedFrom = this.windowFirst(series);
      const heldPoints = this.points(series, held, start, liveStart)
        .filter((time) => time < liveStart && (retainedFrom === null || time >= retainedFrom));
      const heldParts = await this.readHeld(feed, key, checkpoint, read, current, retryLater, heldPoints, new Set(held));
      if (!heldParts) return undefined;
      older = heldParts;
      obligations = checkpoint.times.filter((time) => time >= liveStart);
    }
    const times = timesOf(result);
    const parts = [...older, result];
    let proofResult = result;
    let latest = result.data.at(-1);
    let publishForming: (() => void) | undefined;
    const tipStart = Number(latest?.time);
    if (current() && hasVerifiedRangeCoverage(result) && !times.has(end) && formingEnd === end
      && times.has(rangeStart) && ((result.pageCount ?? 1) > 1 || older.length > 0) && Number.isFinite(tipStart)) {
      // A paged read ends on its oldest page, and a fast series closes more
      // bars while it pages or while held rows are read after it. Prove the
      // tail from one fresh page instead.
      const tip = await read(tipStart, end, "consumer-resync-tip");
      if (!current() || tip.stale) return undefined;
      if (hasVerifiedRangeCoverage(tip) && timesOf(tip).has(tipStart)) {
        for (const row of tip.data) times.add(Number(row.time));
        parts.push(tip);
        proofResult = tip;
        latest = tip.data.at(-1) ?? latest;
      }
    }
    if (current() && hasVerifiedRangeCoverage(result) && hasVerifiedRangeCoverage(proofResult)
      && !times.has(end) && formingEnd === end && times.has(rangeStart)
      && obligations.every((time) => time === end || times.has(time))
      && proofResult.reached_latest_closed_bar === true && proofResult.all_rows_final === true
      && typeof proofResult.effective_end_ms === "number" && Number.isSafeInteger(proofResult.effective_end_ms)
      && proofResult.query_end_ms === proofResult.effective_end_ms
      && times.has(proofResult.effective_end_ms / 1000)
      && nextIntervalTime(series.interval, proofResult.effective_end_ms / 1000) === end
      && !this.rewritten(series, parts)) {
      const closedVersion = parseMarketVersion(proofResult.stream_version, series);
      if (closedVersion?.stable === true && closedVersion.observed_at_ms > 0) {
        // The backend omits its forming row while its exchange stream
        // reconnects, so the HTTP tail can stay closed-only for minutes.
        // Keep the closed proof for a fresh streamed forming row instead.
        const proof: ClosedRangeProof = { parts, version: closedVersion, end };
        checkpoint.proof = proof;
        const tail = await feed.getLatest(series, {
          limit: 2, source: "consumer-resync-forming", commit: "none", signal: this.abort.signal,
        });
        const tailVersion = parseMarketVersion(tail.stream_version, series);
        const row = tail.data.at(-1);
        // A correction or a new closed bucket invalidates the combined
        // proof; retry the strict range instead of reopening a final row.
        if (current() && feed.isCurrent(series, checkpoint.epoch)
          && !tail.stale && row && tailVersion?.stable === true && formsProof(proof, { row, version: tailVersion })) {
          publishForming = () => {
            feed.applyResult(series, { ...tail, data: [row] }, {
              epoch: checkpoint.epoch, source: "consumer-resync-forming", mode: "tick", commit: "patch-active",
            });
          };
          times.add(end);
          latest = row;
        } else if (current() && checkpoint.forming && formsProof(proof, checkpoint.forming)) {
          // Already committed by the stream owner; nothing to publish.
          times.add(end);
          latest = checkpoint.forming.row;
        }
      }
    }
    if (current() && parts.every((part) => !part.stale && hasVerifiedRangeCoverage(part))
      && times.has(rangeStart) && times.has(end) && obligations.every((time) => times.has(time))) {
      // Stored history rewritten while this attempt read it would be
      // overwritten by the older snapshot; read it again instead.
      if (this.rewritten(series, parts)) return undefined;
      this.pending.delete(key);
      // A suspended consumer owns one full snapshot obligation. Publishing
      // partial pages would create deferred indicator owners with no
      // independent repair callback, especially across repeated gaps.
      this.commit(feed, key, checkpoint, parts);
      publishForming?.();
      return latest;
    }
    retryLater(result);
    return undefined;
  }

  /**
   * Reads back held rows behind a break, newest first. A read that crosses an
   * accepted break, or stops at the page cap, is split again there, so every
   * held row the window retains is verified however many breaks lie between.
   * `points` (sorted) bound the reads; `required` rows must be present.
   */
  private async readHeld(
    feed: SeriesDataFeed,
    key: string,
    checkpoint: Checkpoint,
    read: (startSec: number, endSec: number, source: string) => Promise<FeedResult>,
    current: () => boolean,
    retryLater: (result: FeedResult) => void,
    points: readonly number[],
    required: ReadonlySet<number>,
  ): Promise<FeedResult[] | null> {
    const { series } = checkpoint;
    const parts: FeedResult[] = [];
    let remaining = points;
    while (remaining.length) {
      const first = remaining[0]!;
      const last = remaining.at(-1)!;
      let partStart = this.acceptedSplit(feed, key, checkpoint, remaining) ?? first;
      let part = await read(partStart, last, "consumer-resync-held");
      if (!current() || part.stale) return null;
      if (part.pagination_stop_reason === "cap") {
        const reach = reachedStart(part, series.interval, partStart, last);
        if (reach === null) return null;
        partStart = this.splitPoint(series, reach, last, remaining);
        part = await read(partStart, last, "consumer-resync-held");
        if (!current() || part.stale) return null;
      }
      const times = timesOf(part);
      const covered = hasVerifiedRangeCoverage(part);
      if (!covered || !times.has(partStart)
        || remaining.some((time) => time >= partStart && required.has(time) && !times.has(time))) {
        retryLater(part);
        if (checkpoint.retryAt !== undefined && checkpoint.retryAt > Date.now()) {
          // A verified read blocks only through the held rows it could not
          // serve (such as a prefix behind a retention boundary); once the
          // window evicts those, the rest is read again.
          const unserved = covered ? remaining.filter((time) => time >= partStart && !times.has(time)).at(-1) : undefined;
          checkpoint.heldBlockedThrough = unserved ?? last;
        }
        return null;
      }
      parts.unshift(part);
      remaining = remaining.filter((time) => time < partStart);
    }
    return parts;
  }

  /** Retained window rows and the given obligations within [low, high], sorted. */
  private points(series: MarketSeries, obligations: readonly number[], low: number, high: number): number[] {
    const found = new Set<number>();
    for (const row of this.windowRows(series)) {
      const time = Number(row.time);
      if (time > high) break;
      if (time >= low) found.add(time);
    }
    for (const time of obligations) if (time >= low && time <= high) found.add(time);
    return [...found].sort((left, right) => left - right);
  }

  /** The oldest retained row or obligation at or after `from`: where a break's newer side starts. */
  private splitPoint(series: MarketSeries, from: number, end: number, obligations: readonly number[]): number {
    let point = end;
    for (const row of this.windowRows(series)) {
      const time = Number(row.time);
      if (time >= from) {
        if (time < point) point = time;
        break;
      }
    }
    for (const time of obligations) {
      if (time >= from && time < point) point = time;
    }
    return point;
  }

  private windowFirst(series: MarketSeries): number | null {
    const first = Number(this.windowRows(series)[0]?.time);
    return Number.isFinite(first) ? first : null;
  }

  /**
   * Where the newest hole left inside an accepted break lies between `points`:
   * the point after it. Backfill may since have filled parts of a break, so
   * every remaining hole inside one splits; a filled break splits nowhere.
   */
  private acceptedSplit(feed: SeriesDataFeed, key: string, checkpoint: Checkpoint, points: readonly number[]): number | null {
    const entry = this.accepted.get(key);
    if (!entry?.breaks.length || !feed.isCurrent(checkpoint.series, entry.epoch)) return null;
    for (let index = points.length - 1; index > 0; index -= 1) {
      const before = points[index - 1]!;
      const after = points[index]!;
      if (nextIntervalTime(checkpoint.series.interval, before) !== after
        && entry.breaks.some((item) => item.from <= before && after <= item.to)) return after;
    }
    return null;
  }

  /** Remembers the gaps between committed reads, so later recoveries do not re-prove them. */
  private acceptBreaks(key: string, checkpoint: Checkpoint, parts: readonly FeedResult[]): void {
    const spans = parts.filter((part) => part.data.length > 0)
      .map((part) => [Number(part.data[0]!.time), Number(part.data.at(-1)!.time)] as const)
      .sort((left, right) => left[0] - right[0]);
    const found: AcceptedBreak[] = [];
    let reached = -Infinity;
    for (const [first, last] of spans) {
      if (Number.isFinite(reached) && first > reached && nextIntervalTime(checkpoint.series.interval, reached) !== first) {
        found.push({ from: reached, to: first });
      }
      reached = Math.max(reached, last);
    }
    const entry = this.accepted.get(key);
    const retainedFrom = this.windowFirst(checkpoint.series);
    const kept = entry?.epoch === checkpoint.epoch ? entry.breaks : [];
    const merged = [...kept, ...found];
    const breaks = merged
      // A hole left inside a remembered break is already covered by it
      // (`acceptedSplit` splits at every hole inside one), so remembering
      // each hole would only crowd out the breaks themselves.
      .filter((item, index) => !merged.some((other, otherIndex) => other.from <= item.from && item.to <= other.to
        && (other.from !== item.from || other.to !== item.to || otherIndex < index)))
      // Backfilled rows inside a break can still bracket a hole after its
      // older edge left the window; only a break with no retained row
      // before its newer side has nothing left to split.
      .filter((item) => retainedFrom === null || item.to > retainedFrom)
      .sort((left, right) => left.from - right.from)
      .slice(-MAX_ACCEPTED_BREAKS);
    if (breaks.length) this.accepted.set(key, { epoch: checkpoint.epoch, breaks });
    else this.accepted.delete(key);
  }

  /**
   * Whether stored history under any of these reads was rewritten while the
   * attempt read it. Each read is checked on its own, so writes into a gap
   * between them (backfill of a skipped break) do not count.
   */
  private rewritten(series: MarketSeries, parts: readonly FeedResult[], changes = this.changes): boolean {
    const relevant = changes.filter((change) => !change.interval
      || intervalsSemanticallyEquivalent(change.interval, series.interval));
    return relevant.length > 0 && parts.some((part) => {
      const firstMs = Number(part.data[0]?.time) * 1_000;
      const lastMs = Number(part.data.at(-1)?.time) * 1_000;
      return Number.isFinite(firstMs) && Number.isFinite(lastMs) && relevant.some((change) => (
        !(typeof change.endMs === "number" && change.endMs < firstMs)
        && !(typeof change.startMs === "number" && change.startMs > lastMs)));
    });
  }

  /**
   * Rows of a read the window can take without moving into history. Recovery
   * reads back and extends what the window retains. A merge that adds only
   * rows before its first bar and must then trim keeps the oldest bars and
   * drops the live edge, so older rows are kept only while nothing is trimmed.
   */
  private retainable(series: MarketSeries, rows: KlineBar[]): KlineBar[] {
    const window = this.windowRows(series);
    const first = Number(window[0]?.time);
    if (!Number.isFinite(first)) return rows;
    const held = new Set(window.map((row) => Number(row.time)));
    let added = 0;
    let older = 0;
    for (const row of rows) {
      const time = Number(row.time);
      if (!held.has(time)) added += 1;
      if (time < first) older += 1;
    }
    const room = MAX_SERIES_BARS - window.length - (added - older);
    const dropped = older - Math.max(0, room);
    return dropped > 0 ? rows.slice(dropped) : rows;
  }

  /** Commits verified reads oldest first. */
  private commit(feed: SeriesDataFeed, key: string, checkpoint: Checkpoint, parts: readonly FeedResult[]): void {
    for (const part of parts) {
      const rows = this.retainable(checkpoint.series, part.data);
      if (rows.length === 0 && part.data.length > 0) continue;
      feed.applyResult(checkpoint.series, rows === part.data ? part : { ...part, data: rows, rows }, {
        epoch: checkpoint.epoch, source: "consumer-resync", mode: "range", commit: "active",
      });
    }
    this.acceptBreaks(key, checkpoint, parts);
  }

  /**
   * Record a fresh streamed row. A forming row that extends a retained closed
   * range proof completes recovery at once; returns true when it did. The
   * caller has already committed the row itself.
   */
  observeRealtime(feed: SeriesDataFeed, series: MarketSeries, row: KlineBar, streamVersion: unknown): boolean {
    if (this.abort.signal.aborted || row.is_closed !== false) return false;
    const key = feed.seriesKey(series);
    const checkpoint = this.pending.get(key);
    if (!checkpoint || !feed.isCurrent(checkpoint.series, checkpoint.epoch)) return false;
    const version = parseMarketVersion(streamVersion, checkpoint.series);
    if (!version) return false;
    checkpoint.forming = { row, version };
    const proof = checkpoint.proof;
    if (!proof || !formsProof(proof, checkpoint.forming)) return false;
    this.pending.delete(key);
    this.commit(feed, key, checkpoint, proof.parts);
    return true;
  }

  /**
   * A backfill notification is permission to re-read, never recovery proof.
   * A rewrite of stored history also retires closed proofs read before it.
   */
  observeAvailability(change?: StoredHistoryChange): void {
    for (const checkpoint of this.pending.values()) {
      if (checkpoint.retryAt !== undefined) checkpoint.retryAt = 0;
      if (change && checkpoint.proof && this.rewritten(checkpoint.series, checkpoint.proof.parts, [change])) {
        delete checkpoint.proof;
      }
    }
    if (change && this.running) this.changes.push(change);
  }

  /**
   * A streamed amendment the owner has already committed. Reads of the
   * running attempt and closed proofs that cover its bucket are older than
   * it, so they are read again instead of overwriting it. (An amendment to a
   * row the window held is also captured by the owner as a new obligation.)
   */
  observeAmendment(series: MarketSeries, row: KlineBar): void {
    const time = Number(row.time);
    if (this.abort.signal.aborted || !Number.isFinite(time)) return;
    const change: StoredHistoryChange = { interval: series.interval, startMs: time * 1_000, endMs: time * 1_000 };
    for (const checkpoint of this.pending.values()) {
      if (checkpoint.proof && this.rewritten(checkpoint.series, checkpoint.proof.parts, [change])) delete checkpoint.proof;
    }
    if (this.running) this.changes.push(change);
  }

  close(): void {
    this.abort.abort();
    this.pending.clear();
    this.accepted.clear();
  }
}
