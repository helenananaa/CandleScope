import { hasVerifiedRangeCoverage, recoveryRetryDecision } from "../quality/klineQualityPolicy.js";
import type { SeriesDataFeed } from "./seriesDataFeed.js";
import type { FeedResult } from "../klineContracts.js";
import type { KlineBar, MarketSeries } from "../marketDataTypes.js";
import { nextIntervalTime, previousIntervalTime } from "../../../utils/intervalTimeline.js";
import { parseMarketVersion, sameStream, type MarketStreamVersion } from "../manager/marketHealth.js";

/** One strict readback pages back at most this far from its end. */
const RECOVERY_MAX_PAGES = 20;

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
  proof?: ClosedRangeProof;
  forming?: FormingObservation;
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
 * page's query start, even when that page held no rows yet.
 */
function reachedStart(result: FeedResult, start: number, end: number): number | null {
  const queryStartMs = Number(result.pages?.at(-1)?.query_start_ms);
  const reach = Number.isSafeInteger(queryStartMs) ? queryStartMs / 1_000 : Number(result.data[0]?.time);
  return Number.isFinite(reach) && reach > start && reach <= end ? reach : null;
}

const timesOf = (result: FeedResult) => new Set(result.data.map((row) => Number(row.time)));

/** A disconnected consumer cannot prove continuity from a recent-tail reload. */
export class KlineConsumerRecovery {
  private readonly pending = new Map<string, Checkpoint>();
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
    const epoch = feed.fenceDisconnectedRequests(series);
    // A forming row may finalize while disconnected and fall outside latest2.
    // Keep its timestamp even when no temporal hole remains in the window.
    const times = rows.map((row) => Number(row.time)).filter(Number.isFinite);
    if (times.length === 0 && !discoverTail && !previous) return;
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
        if (!isSubscribed(checkpoint.series.interval) || Date.now() < (checkpoint.retryAt ?? 0)) continue;
        try {
          const latest = await this.recoverCheckpoint(feed, key, checkpoint);
          if (latest && checkpoint.discoverTail && !this.pending.has(key)
            && feed.isCurrent(checkpoint.series, checkpoint.epoch)) resumed.push({ series: checkpoint.series, latest });
        } catch {
          // Keep the explicit recovery state. The owner retries with backoff.
        }
      }
    } finally {
      this.running = false;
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
    let obligations = checkpoint.times;
    let older: FeedResult[] = [];
    let rangeStart = readStart(series.interval, start, end, formingEnd);
    let result = await read(rangeStart, end, "consumer-resync");
    if (!current() || result.stale) return undefined;
    if (result.pagination_stop_reason === "cap") {
      // The break lies further back than one strict read reaches; reading it
      // again cannot reach further. Prove the live side from the oldest row
      // the window retains within reach, read back the held rows behind the
      // break separately, and leave the break itself as a gap.
      const reach = reachedStart(result, rangeStart, end);
      if (reach === null) return undefined;
      const held = [...new Set([...checkpoint.times, checkpoint.start, checkpoint.end])].filter(Number.isFinite);
      const liveStart = this.splitPoint(series, reach, end, tailStart === null ? held : [...held, tailStart]);
      // Rows before the window's first bar were evicted by its budget.
      const retainedFrom = this.windowFirst(series);
      const heldParts = await this.readHeld(series, read, current, retryLater, held
        .filter((time) => time < liveStart && (retainedFrom === null || time >= retainedFrom))
        .sort((left, right) => left - right));
      if (!heldParts) return undefined;
      older = heldParts;
      obligations = checkpoint.times.filter((time) => time >= liveStart);
      start = liveStart;
      rangeStart = readStart(series.interval, start, end, formingEnd);
      result = await read(rangeStart, end, "consumer-resync");
      if (!current() || result.stale) return undefined;
    }
    const times = timesOf(result);
    const parts = [...older, result];
    let proofResult = result;
    let latest = result.data.at(-1);
    let publishForming: (() => void) | undefined;
    const tipStart = Number(latest?.time);
    if (current() && hasVerifiedRangeCoverage(result) && !times.has(end) && formingEnd === end
      && times.has(rangeStart) && (result.pageCount ?? 1) > 1 && Number.isFinite(tipStart)) {
      // A paged read ends on its oldest page, and a fast series closes more
      // bars while it pages. Prove the tail from one fresh page instead.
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
      && nextIntervalTime(series.interval, proofResult.effective_end_ms / 1000) === end) {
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
      this.pending.delete(key);
      // A suspended consumer owns one full snapshot obligation. Publishing
      // partial pages would create deferred indicator owners with no
      // independent repair callback, especially across repeated gaps.
      this.commit(feed, checkpoint, parts);
      publishForming?.();
      return latest;
    }
    retryLater(result);
    return undefined;
  }

  /**
   * Reads back held rows behind a break, newest first. A read that stops at
   * the page cap is split again at what it reached, so every held row that
   * the window retains is verified however many breaks lie between them.
   */
  private async readHeld(
    series: MarketSeries,
    read: (startSec: number, endSec: number, source: string) => Promise<FeedResult>,
    current: () => boolean,
    retryLater: (result: FeedResult) => void,
    held: readonly number[],
  ): Promise<FeedResult[] | null> {
    const parts: FeedResult[] = [];
    let remaining = held;
    while (remaining.length) {
      const first = remaining[0]!;
      const last = remaining.at(-1)!;
      let partStart = first;
      let part = await read(first, last, "consumer-resync-held");
      if (!current() || part.stale) return null;
      if (part.pagination_stop_reason === "cap") {
        const reach = reachedStart(part, first, last);
        if (reach === null) return null;
        partStart = this.splitPoint(series, reach, last, remaining);
        part = await read(partStart, last, "consumer-resync-held");
        if (!current() || part.stale) return null;
      }
      const times = timesOf(part);
      if (!hasVerifiedRangeCoverage(part) || !times.has(partStart)
        || remaining.some((time) => time >= partStart && !times.has(time))) {
        retryLater(part);
        return null;
      }
      parts.unshift(part);
      remaining = remaining.filter((time) => time < partStart);
    }
    return parts;
  }

  /** The oldest retained row or obligation within reach: where a break's newer side starts. */
  private splitPoint(series: MarketSeries, reach: number, end: number, obligations: readonly number[]): number {
    let point = end;
    for (const row of this.windowRows(series)) {
      const time = Number(row.time);
      if (time >= reach) {
        if (time < point) point = time;
        break;
      }
    }
    for (const time of obligations) {
      if (time >= reach && time < point) point = time;
    }
    return point;
  }

  private windowFirst(series: MarketSeries): number | null {
    const first = Number(this.windowRows(series)[0]?.time);
    return Number.isFinite(first) ? first : null;
  }

  /**
   * Commits verified reads oldest first. Recovery reads back and extends what
   * the window retains; rows before its first bar were evicted by its budget,
   * and merging them back would make the store keep the oldest bars instead.
   */
  private commit(feed: SeriesDataFeed, checkpoint: Checkpoint, parts: readonly FeedResult[]): void {
    for (const part of parts) {
      const first = this.windowFirst(checkpoint.series);
      const rows = first === null ? part.data : part.data.filter((row) => Number(row.time) >= first);
      if (rows.length === 0 && part.data.length > 0) continue;
      feed.applyResult(checkpoint.series, rows === part.data ? part : { ...part, data: rows, rows }, {
        epoch: checkpoint.epoch, source: "consumer-resync", mode: "range", commit: "active",
      });
    }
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
    this.commit(feed, checkpoint, proof.parts);
    return true;
  }

  observeAvailability(): void {
    // A backfill notification is permission to re-read, never recovery proof.
    for (const checkpoint of this.pending.values()) {
      if (checkpoint.retryAt !== undefined) checkpoint.retryAt = 0;
    }
  }

  close(): void {
    this.abort.abort();
    this.pending.clear();
  }
}
