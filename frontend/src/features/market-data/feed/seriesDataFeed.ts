import { meetsStorageRevisionFloor, parseMarketVersion } from "../manager/marketHealth.js";
import { BackfillRecoveryQueue } from "./backfillRecoveryQueue.js";
import { assessKlineQuality, chooseHttpRow, hasFinalityEvidence, hasRetainedFinalRangeProof, hasVerifiedRangeCoverage, preserveFinalRow, recoveryRetryDecision, isKlineResultRepairPending } from "../quality/klineQualityPolicy.js";
export { isKlineResultRepairPending } from "../quality/klineQualityPolicy.js";
import type {
  AppliedKlineResult,
  BackfillCompletedMessage,
  BackfillCompletedOptions,
  BeforePageAvailability,
  CommitChartData,
  FeedApplyMode,
  FeedCommitMode,
  FeedRequestPriority,
  FeedResult,
  HistoryExcludedRange,
  HistoryMissingRange,
  KlineApi,
  KlineFetchResult,
  KlineHistoryIntent,
  KlineRequestContext,
  KlineRangeRequestOptions,
  KlineStreamController,
  KlineStreamFactory,
  KlineStreamOptions,
  KlineStreamSeries,
  MergeCacheData,
  PatchCacheTick,
  PendingBeforePage,
  PendingInitialSeries,
  SeriesDataFeedConfig,
  StorageRevisionFloor,
  TerminalHistoryGap,
} from "../klineContracts.js";
import type { ForegroundPreloadGate } from "../foregroundPreloadGate.js";
import type { ChartWorkLane, ChartWorkScheduler } from "../chartWorkScheduler.js";
import type {
  EpochSeconds,
  KlineBar,
  MarketSeries,
  SeriesKey,
  TimeRangeMs,
  TimeRangeSec,
} from "../marketDataTypes.js";
import {
  millisecondsToSeconds,
  secondsToMilliseconds,
  toEpochMilliseconds,
} from "../marketDataTypes.js";
import {
  eventRangeFromDetail,
  isSameSeries,
  rangeCovers,
  rowRangeMs,
} from "../rangeRuntime.js";
import {
  activeCoverageMsFromRows,
  intersectRanges,
  isUserVisibleBackfillReason,
} from "../phase1WindowPolicy.js";
import {
  intervalsSemanticallyEquivalent,
  parseIntervalSeconds,
} from "../../../utils/intervals.js";
import { createIntervalTimeline } from "../../../utils/intervalTimeline.js";
import { sharedKlineRequests } from "./sharedKlineRequestCoordinator.js";
import {
  normalizeRangeSec,
  planBarsFetch,
  rowsFromResult,
  seriesKeyFor,
} from "./fetchPlanner.js";
import {
  planGapRepairs,
  type GapRepairPlan,
  type GapRepairPlanningOptions,
  type VisibleTimeRangeLike,
} from "./gapRepairPlanner.js";

interface RequestBeforePageOptions {
  before?: EpochSeconds;
  bars?: number;
  source?: string;
  signal?: AbortSignal;
  commit?: FeedCommitMode;
  cooldownMs?: number;
  pendingCooldownMs?: number;
  errorCooldownMs?: number;
  indicatorWindowOwner?: string;
}

interface GetBarsOptions {
  compositionContract?: string;
  cacheMode?: KlineRequestContext["cacheMode"];
  from?: unknown;
  to?: unknown;
  countBack?: unknown;
  days?: unknown;
  fallbackDays?: number | null;
  source?: string;
  signal?: AbortSignal;
  commit?: FeedCommitMode;
  repair?: string;
  waitMs?: number;
  maxWaitMs?: number;
  strict?: boolean;
  requestScope?: string;
  intent?: KlineHistoryIntent;
  indicatorWindowOwner?: string;
  priority?: FeedRequestPriority;
}

interface GetHistoryOptions {
  compositionContract?: string;
  cacheMode?: KlineRequestContext["cacheMode"];
  days?: number | null;
  countBack?: number | null;
  materializedOnly?: boolean;
  source?: string;
  signal?: AbortSignal;
  commit?: FeedCommitMode;
  requestScope?: string;
  maxWaitMs?: number;
  intent?: KlineHistoryIntent;
  indicatorWindowOwner?: string;
  priority?: FeedRequestPriority;
}

interface GetBeforeOptions {
  compositionContract?: string;
  cacheMode?: KlineRequestContext["cacheMode"];
  before?: EpochSeconds;
  bars?: number;
  source?: string;
  signal?: AbortSignal;
  commit?: FeedCommitMode;
  requestScope?: string;
  maxWaitMs?: number;
  indicatorWindowOwner?: string;
  priority?: FeedRequestPriority;
}

interface GetRangeOptions extends Pick<KlineRangeRequestOptions, "storageRevisionFloor"> {
  compositionContract?: string;
  cacheMode?: KlineRequestContext["cacheMode"];
  start?: unknown;
  end?: unknown;
  startSec?: unknown;
  endSec?: unknown;
  repair?: string;
  waitMs?: number;
  strict?: boolean;
  source?: string;
  signal?: AbortSignal;
  commit?: FeedCommitMode;
  maxPages?: number;
  requestScope?: string;
  indicatorWindowOwner?: string;
  priority?: FeedRequestPriority;
}

interface GetLatestOptions {
  limit?: number;
  source?: string;
  apiSource?: string;
  signal?: AbortSignal;
  commit?: FeedCommitMode;
  priority?: FeedRequestPriority;
  repair?: "none" | "wait";
  waitMs?: number;
}

export interface KlineRequestDemand {
  scope: string;
  generation: number;
}

interface KlineTransportDemandOptions {
  demandScope?: string;
  demandGeneration?: number;
}

interface ApplyResultOptions {
  epoch: number;
  transportGeneration?: number;
  source: string;
  commit: FeedCommitMode;
  mode: FeedApplyMode;
  expectedRealtimeVersion?: number;
  indicatorWindowOwner?: string;
}

interface RealtimeRowMutation {
  version: number;
  row: KlineBar;
  authoritative: boolean;
}

interface RealtimeFenceState {
  version: number;
  activeRequests: Map<symbol, number>;
  rows: Map<EpochSeconds, RealtimeRowMutation>;
}

interface RealtimeRequestFence {
  key: SeriesKey;
  token: symbol;
  version: number;
  state: RealtimeFenceState;
}

interface PendingGapRepair {
  series: MarketSeries;
  range: TimeRangeSec;
  attempts: number;
  nextPollAt: number;
  dormant: boolean;
  /** Consecutive transport failures; pending/usable responses reset this. */
  failureAttempts?: number;
  terminalReason?: string;
  onResolved?: (result: KlineFetchResult) => void;
  onTerminal?: (reason: string) => void;
  indicatorWindowOwner?: string;
  indicatorWindowEpoch?: number;
}

interface EpochLease {
  epoch: number;
  repairGeneration: number;
  token: symbol;
}

interface RepairAbortState {
  generation: number;
  controller: AbortController;
}

interface LinkedAbortSignal {
  signal?: AbortSignal;
  dispose(): void;
}

interface ExcludedRangeState {
  revision: string | null;
  ranges: HistoryExcludedRange[];
  updatedAt: number;
}

interface BackfillReloadJob {
  series: MarketSeries;
  epoch: number;
  range: TimeRangeMs | null;
  storageRevisionFloor: StorageRevisionFloor | null;
  detail: NonNullable<BackfillCompletedMessage["detail"]>;
  eventKeys: Set<string>;
  userVisibleReason: boolean;
  options: Required<Pick<
    BackfillCompletedOptions,
    "getPendingInitial"
    | "getCacheRows"
    | "getFallbackDays"
    | "onRecoveryProgress"
  >> & {
    activeSeries: MarketSeries | null;
    loading: boolean;
    pendingInitial: BackfillCompletedOptions["pendingInitial"];
    cooldownMs: number;
    completionMaxAttempts: number;
  };
}

export interface GapRepairResult {
  planned: number;
  requested: number;
  pending: number;
}

export interface RepairVisibleGapOptions extends GapRepairPlanningOptions {
  source?: string;
  throttleMs?: number;
}

export interface PollPendingRepairOptions {
  force?: boolean;
  maxRequests?: number;
}

const PENDING_REPAIR_POLL_BASE_MS = 2_000;
const PENDING_REPAIR_MAX_ATTEMPTS = 5;
const PENDING_REPAIR_DORMANT_POLL_MS = 10 * 60_000;
export const ACTIVE_EXACT_REPAIR_POLL_MS = 1_500;
export const LARGE_EXACT_REPAIR_POLL_MS = 3_000;
const ACTIVE_EXACT_REPAIR_ERROR_MAX_MS = 30_000;
const GAP_PLANNER_THROTTLE_MS = 1_000;
const FRONTEND_CONTINUOUS_EXCHANGES: ReadonlySet<string> = new Set(["binance", "okx"]);
const EXCLUDED_RANGE_SERIES_LIMIT = 64;

function abortReason(signal: AbortSignal): unknown {
  if (signal.reason !== undefined) return signal.reason;
  if (typeof DOMException !== "undefined") return new DOMException("The operation was aborted", "AbortError");
  const error = new Error("The operation was aborted");
  error.name = "AbortError";
  return error;
}

function throwIfAborted(signal: AbortSignal | undefined): void {
  if (signal?.aborted) throw abortReason(signal);
}

function isAbortFailure(error: unknown, signal?: AbortSignal): boolean {
  if (signal?.aborted) return true;
  return Boolean(
    error
    && typeof error === "object"
    && "name" in error
    && (error as { name?: unknown }).name === "AbortError",
  );
}

function isStaleRequestGenerationFailure(error: unknown): boolean {
  return Boolean(
    error
    && typeof error === "object"
    && "status" in error
    && (error as { status?: unknown }).status === 409
    && "code" in error
    && (error as { code?: unknown }).code === "stale_request_generation",
  );
}

function linkAbortSignals(...candidates: Array<AbortSignal | undefined>): LinkedAbortSignal {
  const signals = [...new Set(candidates.filter((signal): signal is AbortSignal => Boolean(signal)))];
  if (signals.length === 0) return { dispose: () => {} };
  const only = signals[0];
  if (signals.length === 1 && only) return { signal: only, dispose: () => {} };

  const controller = new AbortController();
  const listeners = new Map<AbortSignal, () => void>();
  const dispose = () => {
    for (const [signal, listener] of listeners) {
      signal.removeEventListener("abort", listener);
    }
    listeners.clear();
  };
  for (const signal of signals) {
    if (signal.aborted) {
      controller.abort(abortReason(signal));
      break;
    }
    const listener = () => controller.abort(abortReason(signal));
    listeners.set(signal, listener);
    signal.addEventListener("abort", listener, { once: true });
  }
  return { signal: controller.signal, dispose };
}

function missingRanges(result: KlineFetchResult | null | undefined): HistoryMissingRange[] {
  return Array.isArray(result?.missing_ranges) ? result.missing_ranges : [];
}

function retryAtMilliseconds(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) && value >= 0 ? value : null;
}

function retryAtFromResult(result: KlineFetchResult): number | null {
  const direct = retryAtMilliseconds(result.retry_at_ms);
  if (direct != null) return direct;
  const deadlines = (result.excluded_ranges || [])
    .map((range) => retryAtMilliseconds(range.retry_at_ms))
    .filter((value): value is number => value != null);
  return deadlines.length > 0 ? Math.min(...deadlines) : null;
}

function sameInstrument(
  left: Partial<MarketSeries> | null | undefined,
  right: Partial<MarketSeries> | null | undefined,
): boolean {
  if (!left || !right) return false;
  return (
    String(left.exchange || "").toLowerCase() === String(right.exchange || "").toLowerCase()
    && String(left.marketType || "").toLowerCase() === String(right.marketType || "").toLowerCase()
    && String(left.symbol || "").toUpperCase() === String(right.symbol || "").toUpperCase()
  );
}

function derivedIntervalsFromDetail(
  detail: NonNullable<BackfillCompletedMessage["detail"]>,
): string[] {
  const values: readonly unknown[] = Array.isArray(detail.derived_for_intervals)
    ? detail.derived_for_intervals
    : [];
  const targets: readonly unknown[] = Array.isArray(detail.derived_repair_targets)
    ? detail.derived_repair_targets
    : [];
  return [...values, ...targets.map((target) => (
    target && typeof target === "object" ? (target as Record<string, unknown>).interval : null
  ))]
    .map((value) => String(value || "").trim())
    .filter(Boolean);
}

function derivedTargetRangeFromDetail(
  detail: NonNullable<BackfillCompletedMessage["detail"]>,
  interval: string,
): TimeRangeMs | null {
  if (!Array.isArray(detail.derived_repair_targets)) return null;
  let combinedRange: TimeRangeMs | null = null;
  for (const rawTarget of detail.derived_repair_targets) {
    if (!rawTarget || typeof rawTarget !== "object") continue;
    const target = rawTarget as Record<string, unknown>;
    if (!intervalsSemanticallyEquivalent(target.interval, interval)) continue;
    const range = eventRangeFromDetail({
      request_start_ms: target.request_start_ms ?? target.start_ms ?? target.range_start_ms,
      request_end_ms: target.request_end_ms ?? target.end_ms ?? target.range_end_ms,
    });
    combinedRange = unionRange(combinedRange, range);
  }
  return combinedRange;
}

export function projectContinuousRangeToInterval(
  range: TimeRangeMs | null,
  interval: string,
): TimeRangeMs | null {
  if (!range) return null;
  const timeline = createIntervalTimeline(interval);
  if (!timeline) return null;
  const start = timeline.floor(range.start / 1_000);
  const end = timeline.floor(range.end / 1_000);
  if (start === null || end === null) return null;
  return {
    start: (start * 1_000) as TimeRangeMs["start"],
    end: (end * 1_000) as TimeRangeMs["end"],
  };
}

export function countIntervalBarsInRange(range: TimeRangeSec, interval: string): number | null {
  const timeline = createIntervalTimeline(interval);
  if (!timeline) return null;
  const startFloor = timeline.floor(range.start);
  const end = timeline.floor(range.end);
  if (startFloor === null || end === null) return null;
  const start = startFloor === range.start ? startFloor : timeline.next(startFloor);
  if (start === null || end < start) return null;
  if (timeline.spec.alignment === "calendar-month") {
    const startDate = new Date(start * 1_000);
    const endDate = new Date(end * 1_000);
    const startMonth = startDate.getUTCFullYear() * 12 + startDate.getUTCMonth();
    const endMonth = endDate.getUTCFullYear() * 12 + endDate.getUTCMonth();
    return Math.floor((endMonth - startMonth) / timeline.spec.monthCount!) + 1;
  }
  const width = timeline.spec.alignment === "weekly-monday"
    ? timeline.spec.weekCount! * 604_800
    : timeline.spec.widthSeconds!;
  return Math.floor((end - start) / width) + 1;
}

function unionRange(
  left: TimeRangeMs | null | undefined,
  right: TimeRangeMs | null | undefined,
): TimeRangeMs | null {
  if (!left) return right || null;
  if (!right) return left;
  return {
    start: Math.min(left.start, right.start) as TimeRangeMs["start"],
    end: Math.max(left.end, right.end) as TimeRangeMs["end"],
  };
}

/**
 * A pending before-page demands its own page, not every row a backfill wrote.
 * One storage change can cover a whole hole, for example between two far
 * date-seek windows. Read page after page into the window, it grew to the bar
 * budget, and the prepend trim then dropped the newest rows: the ones in view.
 * Bound the read to the window's coverage plus the page. When the page extent
 * cannot be derived for the interval, the event range is kept as before.
 */
function pendingLoadMoreFetchRange(
  series: MarketSeries,
  eventRange: TimeRangeMs | null,
  pending: PendingBeforePage,
  activeCoverage: TimeRangeMs | null,
): TimeRangeMs | null {
  if (!eventRange) return eventRange;
  const before = Number(pending.before);
  const bars = Math.max(1, Math.floor(Number(pending.bars ?? 500)) || 500);
  if (!Number.isFinite(before)) return eventRange;
  const timeline = createIntervalTimeline(series.interval);
  let start: number | null = null;
  if (timeline) {
    start = before;
    for (let index = 0; index < bars && start !== null; index += 1) {
      const previous: number | null = timeline.previous(start);
      start = previous !== null && previous < start ? previous : null;
    }
  }
  const seconds = parseIntervalSeconds(series.interval);
  if (start === null && seconds) start = before - bars * seconds;
  if (start === null || !Number.isFinite(start)) return eventRange;
  return intersectRanges(eventRange, {
    start: Math.max(0, start) * 1_000,
    end: Math.max(activeCoverage?.end ?? 0, before * 1_000),
  });
}

/**
 * A pending initial window demands its own range, not every row a storage
 * change wrote. The backend's daily-open lookup stores the 00:00 UTC 1m bar of
 * each priced symbol. Read back into a 1m chart whose initial window started
 * at 05:29, that bar became a lone first row with a five-hour hole after it,
 * and when it was the first row the chart received, the first view was fitted
 * to it. Bound the read to the pending range and the rows that touch it. A
 * count-back window with no range yet is bounded by its rows; the initial
 * verification reads the window itself.
 */
function pendingInitialFetchRange(
  eventRange: TimeRangeMs | null,
  pending: PendingInitialSeries,
  activeCoverage: TimeRangeMs | null,
): TimeRangeMs | null {
  if (!eventRange) return eventRange;
  const owned = pending.range
    ? rangesTouch(pending.range, activeCoverage) ? unionRange(pending.range, activeCoverage) : pending.range
    : activeCoverage;
  return intersectRanges(eventRange, owned);
}

function rangesTouch(left: TimeRangeMs | null, right: TimeRangeMs | null): boolean {
  if (!left || !right) return !left && !right;
  return left.start <= right.end + 1 && right.start <= left.end + 1;
}

function rangeFromMissing(result: KlineFetchResult | null | undefined): TimeRangeMs | null {
  let range: TimeRangeMs | null = null;
  for (const missing of missingRanges(result)) {
    const candidate = eventRangeFromDetail({
      range_start_ms: missing.start_ms,
      range_end_ms: missing.end_ms,
    });
    range = unionRange(range, candidate);
  }
  return range || numericResultRange(result);
}

function numericResultRange(result: KlineFetchResult | null | undefined): TimeRangeMs | null {
  const start = toEpochMilliseconds(result?.start_ms);
  const end = toEpochMilliseconds(result?.end_ms);
  return start == null || end == null || end < start ? null : { start, end };
}

function mergeStructuredRanges<T extends HistoryExcludedRange | HistoryMissingRange>(
  ranges: readonly T[],
): T[] {
  const byKey = new Map<string, T>();
  for (const range of ranges) {
    const start = toEpochMilliseconds(range.start_ms);
    const end = toEpochMilliseconds(range.end_ms);
    if (start == null || end == null || end < start) continue;
    byKey.set(`${start}:${end}:${String(range.reason || "")}`, range);
  }
  return [...byKey.values()].sort((left, right) => Number(left.start_ms) - Number(right.start_ms));
}

function combineResolvedCallbacks(
  current: ((result: KlineFetchResult) => void) | undefined,
  next: ((result: KlineFetchResult) => void) | undefined,
): ((result: KlineFetchResult) => void) | undefined {
  if (!current) return next;
  if (!next || next === current) return current;
  let called = false;
  return (result) => {
    if (called) return;
    called = true;
    current(result);
    next(result);
  };
}

function combineTerminalCallbacks(
  current: ((reason: string) => void) | undefined,
  next: ((reason: string) => void) | undefined,
): ((reason: string) => void) | undefined {
  if (!current) return next;
  if (!next || next === current) return current;
  let called = false;
  return (reason) => {
    if (called) return;
    called = true;
    current(reason);
    next(reason);
  };
}

export function capContinuationRanges(
  range: TimeRangeSec,
  result: KlineFetchResult,
  continuation: EpochSeconds,
  interval: string,
): TimeRangeSec[] {
  const timeline = createIntervalTimeline(interval);
  const candidates: TimeRangeSec[] = [{ start: range.start, end: continuation }];
  for (const missing of missingRanges(result)) {
    const startMs = toEpochMilliseconds(missing.start_ms);
    const endMs = toEpochMilliseconds(missing.end_ms);
    if (startMs == null || endMs == null || endMs < startMs) continue;
    const start = millisecondsToSeconds(startMs);
    const end = millisecondsToSeconds(endMs);
    const clamped = {
      start: Math.max(Number(range.start), Number(start)),
      end: Math.min(Number(range.end), Number(end)),
    };
    if (clamped.end < clamped.start) continue;
    candidates.push({
      start: clamped.start as EpochSeconds,
      end: clamped.end as EpochSeconds,
    });
  }
  candidates.sort((left, right) => left.start - right.start || left.end - right.end);
  const merged: TimeRangeSec[] = [];
  for (const candidate of candidates) {
    const previous = merged.at(-1);
    const successor = previous ? timeline?.next(previous.end) : null;
    if (previous && successor != null && candidate.start <= successor) {
      previous.end = Math.max(previous.end, candidate.end) as EpochSeconds;
    } else {
      merged.push({ ...candidate });
    }
  }
  return merged;
}

function hasExplicitResolvedRangeProof(result: KlineFetchResult | null | undefined): boolean {
  return assessKlineQuality(result, "range").complete;
}

export function aggregateResolvedGapRepairResult(
  parentResult: KlineFetchResult,
  parentRange: TimeRangeSec,
  childResults: readonly KlineFetchResult[],
): KlineFetchResult {
  // The capped parent already owns the rows returned before pagination
  // stopped. Child completion proves only the continuation/hole ranges. A
  // full-window proof is valid only when the parent's retained rows were final
  // and every child carries an explicit, terminal range proof.
  const complete = hasRetainedFinalRangeProof(parentResult)
    && childResults.length > 0
    && childResults.every(hasExplicitResolvedRangeProof);
  return {
    data: [],
    source: "gap-repair-aggregate",
    start_ms: secondsToMilliseconds(parentRange.start),
    end_ms: secondsToMilliseconds(parentRange.end),
    history_state: complete ? "ready" : "pending",
    complete,
    retryable: !complete,
    verified_contiguous: complete,
    all_rows_final: complete,
    has_tail_gap: !complete,
    truncated: !complete,
    missing_ranges: complete
      ? []
      : [{
          start_ms: secondsToMilliseconds(parentRange.start),
          end_ms: secondsToMilliseconds(parentRange.end),
          reason: "aggregate_quality_unproven",
        }],
  };
}

function childResolutionCallbacks(
  parentResult: KlineFetchResult,
  parentRange: TimeRangeSec,
  count: number,
  onAggregated: ((result: KlineFetchResult) => void) | undefined,
): Array<((result: KlineFetchResult) => void) | undefined> {
  if (!onAggregated) return Array.from({ length: count }, () => undefined);
  let remaining = count;
  const results = new Array<KlineFetchResult | undefined>(count);
  return Array.from({ length: count }, (_, index) => {
    let childResolved = false;
    return (result: KlineFetchResult) => {
      if (childResolved) return;
      childResolved = true;
      results[index] = result;
      remaining -= 1;
      if (remaining === 0) {
        onAggregated(aggregateResolvedGapRepairResult(
          parentResult,
          parentRange,
          results.filter((item): item is KlineFetchResult => item != null),
        ));
      }
    };
  });
}

function defaultIsActiveSeries(
  series: MarketSeries,
  activeSeries: MarketSeries | null,
): boolean {
  return isSameSeries(series, activeSeries);
}

const noopMergeCacheData: MergeCacheData = () => undefined;
const noopCommitChartData: CommitChartData = () => undefined;
const noopPatchCacheTick: PatchCacheTick = () => undefined;
const disabledStreamController: KlineStreamController = {
  readyState: () => undefined,
  isOpen: () => false,
  send: () => false,
  sendPing: () => false,
  updateIntervals: () => undefined,
  close: () => undefined,
};

function dataPlaneDisabledResult(): AppliedKlineResult {
  return {
    data: [],
    rows: [],
    committed: false,
    stale: true,
    active: false,
    skipped: true,
    reason: "data-plane-disabled",
    retryable: false,
    terminal_reason: "data_plane_disabled",
  };
}

export class SeriesDataFeed {
  epochBySeries: Map<SeriesKey, number>;
  private readonly transportGenerationBySeries = new Map<SeriesKey, number>();
  beforePageCooldownUntil: Map<SeriesKey, number>;
  pendingBeforePages: Map<SeriesKey, PendingBeforePage>;
  beforePageFetchInFlight: Map<SeriesKey, EpochLease>;
  beforePageAvailability: Map<SeriesKey, BeforePageAvailability>;
  private readonly backfillRecovery: BackfillRecoveryQueue<BackfillReloadJob>;
  get backfillReloadInFlight(): ReadonlySet<string> { return this.backfillRecovery.activeKeys; }
  pendingGapRepairs: Map<string, PendingGapRepair>;
  private terminalHistoryGaps: readonly TerminalHistoryGap[] = [];
  private readonly terminalHistoryGapListeners = new Set<() => void>();
  private readonly pendingBeforePageListeners = new Set<() => void>();
  gapRepairInFlight: Map<string, EpochLease>;
  gapRepairGenerationBySeries: Map<SeriesKey, number>;
  repairAbortStateBySeries: Map<SeriesKey, RepairAbortState>;
  gapPlannerNextAllowedAt: Map<SeriesKey, number>;
  excludedRangesBySeries: Map<SeriesKey, ExcludedRangeState>;
  api: KlineApi | null;
  canRequestSeries: (series: Partial<MarketSeries>) => boolean;
  private historyCompositionContractFor: (series: MarketSeries) => string | null | undefined = () => undefined;
  getActiveSeries: () => MarketSeries | null;
  isActiveSeries: (series: MarketSeries, activeSeries: MarketSeries | null) => boolean;
  mergeCacheData: MergeCacheData;
  commitMergedChartData: CommitChartData;
  commitPatchedChartData: CommitChartData;
  patchCacheTick: PatchCacheTick;
  private realtimeFenceBySeries: Map<SeriesKey, RealtimeFenceState>;
  private requestDemandBySeries: Map<SeriesKey, KlineRequestDemand>;
  private foregroundPreloadGate: ForegroundPreloadGate | null;
  private streamFactory: KlineStreamFactory | null;
  private chartWorkScheduler: ChartWorkScheduler | null;
  private chartWorkSchedulerCellId: string | null;

  constructor(config: SeriesDataFeedConfig = {}) {
    this.epochBySeries = new Map();
    this.beforePageCooldownUntil = new Map();
    this.pendingBeforePages = new Map();
    this.beforePageFetchInFlight = new Map();
    this.beforePageAvailability = new Map();
    this.backfillRecovery = new BackfillRecoveryQueue({
      merge: (queued, job) => {
        if (queued.epoch !== job.epoch || !rangesTouch(queued.range, job.range)
          || queued.storageRevisionFloor?.epoch !== job.storageRevisionFloor?.epoch) return false;
        if (job.storageRevisionFloor && job.storageRevisionFloor.revision > (queued.storageRevisionFloor?.revision ?? -1)) {
          queued.storageRevisionFloor = job.storageRevisionFloor;
        }
        queued.range = unionRange(queued.range, job.range);
        queued.userVisibleReason ||= job.userVisibleReason;
        queued.detail = { ...queued.detail, ...job.detail };
        for (const event of job.eventKeys) queued.eventKeys.add(event);
        if (!queued.options.pendingInitial) queued.options.pendingInitial = job.options.pendingInitial;
        queued.options.loading ||= job.options.loading;
        return true;
      },
      read: (job) => this.readBackfilledData(job),
      verify: (job) => this.verifyPendingInitialRange(job),
      needsVerification: (job) => Boolean(job.options.pendingInitial
        && (!job.options.pendingInitial.range || !rangeCovers(job.range, job.options.pendingInitial.range))),
      isCurrent: (job) => this.isCurrent(job.series, job.epoch) && this.shouldCommitActive(job.series),
      cooldown: (job) => job.options.cooldownMs,
      onError: (error) => console.warn("Failed to reload after backfill:", error),
    });
    this.pendingGapRepairs = new Map();
    this.gapRepairInFlight = new Map();
    this.gapRepairGenerationBySeries = new Map();
    this.repairAbortStateBySeries = new Map();
    this.gapPlannerNextAllowedAt = new Map();
    this.excludedRangesBySeries = new Map();
    this.api = null;
    this.canRequestSeries = () => true;
    this.getActiveSeries = () => null;
    this.isActiveSeries = defaultIsActiveSeries;
    this.mergeCacheData = noopMergeCacheData;
    this.commitMergedChartData = noopCommitChartData;
    this.commitPatchedChartData = noopCommitChartData;
    this.patchCacheTick = noopPatchCacheTick;
    this.realtimeFenceBySeries = new Map();
    this.requestDemandBySeries = new Map();
    this.foregroundPreloadGate = null;
    this.streamFactory = null;
    this.chartWorkScheduler = null;
    this.chartWorkSchedulerCellId = null;
    this.configure(config);
  }

  configure(config: SeriesDataFeedConfig = {}): void {
    if (config.api) this.api = sharedKlineRequests(config.api);
    if (config.foregroundPreloadGate !== undefined) {
      this.foregroundPreloadGate = config.foregroundPreloadGate;
    }
    if (config.streamFactory !== undefined) {
      this.streamFactory = config.streamFactory;
    }
    if (config.chartWorkScheduler !== undefined) {
      this.chartWorkScheduler = config.chartWorkScheduler;
    }
    if (config.chartWorkSchedulerCellId !== undefined) {
      this.chartWorkSchedulerCellId = config.chartWorkSchedulerCellId;
    }
    this.canRequestSeries = config.canRequestSeries || this.canRequestSeries || (() => true);
    if (config.historyCompositionContractFor) this.historyCompositionContractFor = config.historyCompositionContractFor;
    this.getActiveSeries = config.getActiveSeries || this.getActiveSeries || (() => null);
    this.isActiveSeries = config.isActiveSeries || this.isActiveSeries || defaultIsActiveSeries;
    this.mergeCacheData = config.mergeCacheData || this.mergeCacheData || noopMergeCacheData;
    this.commitMergedChartData = config.commitMergedChartData
      || this.commitMergedChartData
      || noopCommitChartData;
    this.commitPatchedChartData = config.commitPatchedChartData
      || this.commitPatchedChartData
      || noopCommitChartData;
    this.patchCacheTick = config.patchCacheTick || this.patchCacheTick || noopPatchCacheTick;
  }

  async resolveApi(): Promise<KlineApi> {
    if (this.api) return this.api;
    throw new Error("SeriesDataFeed requires an API adapter before fetching");
  }

  resolveSyncApi(): KlineApi {
    if (this.api) return this.api;
    throw new Error("SeriesDataFeed requires an API adapter before subscribing");
  }

  seriesKey(series: Partial<MarketSeries>): SeriesKey {
    return seriesKeyFor(series);
  }

  beforePageKey(series: Partial<MarketSeries>): SeriesKey {
    return this.seriesKey(series);
  }

  private async runLogicalRequest<TResult>(
    priority: FeedRequestPriority,
    owner: string,
    request: () => Promise<TResult>,
    signal?: AbortSignal,
  ): Promise<TResult> {
    throwIfAborted(signal);
    const gate = this.foregroundPreloadGate;
    if (!gate || priority !== "foreground") return request();
    const lease = gate.enterForeground(owner);
    try {
      return await request();
    } finally {
      lease.release();
    }
  }

  private transportContext(
    series: MarketSeries,
    epoch: number,
    scope: string | undefined,
    priority: FeedRequestPriority,
    owner: string,
  ): KlineRequestContext {
    const scheduler = this.chartWorkScheduler;
    const cellId = this.chartWorkSchedulerCellId;
    return {
      epoch,
      transportGeneration: this.currentTransportGeneration(series),
      // Existing Feed reads include post-backfill verification even when the
      // server repair mode is "none". Their proof must come from a fresh read.
      cacheMode: "network-only",
      realtimeVersion: this.realtimeFenceBySeries.get(this.seriesKey(series))?.version ?? 0,
      priority: priority === "foreground" ? 0 : priority === "hydrate" ? 1 : 2,
      ...(scope === undefined ? {} : { scope }),
      ...(scheduler && cellId ? {
        schedule: <T>(work: () => Promise<T>, signal: AbortSignal) => scheduler.run(
          cellId, this.schedulerLane(priority, owner), () => {
            throwIfAborted(signal);
            if (!this.isSeriesRequestAllowed(series)) throw new DOMException("Series is no longer available", "AbortError");
            return work();
          }, { signal },
        ),
      } : {}),
    };
  }

  private schedulerLane(
    priority: FeedRequestPriority,
    owner: string,
  ): Extract<ChartWorkLane, "active-hydration" | "indicator-range" | "initial-history" | "load-more" | "prefetch"> {
    if (priority === "preload") return "prefetch";
    if (owner.includes("indicator")) return "indicator-range";
    if (priority === "hydrate") return "active-hydration";
    if (owner.includes("initial") || owner.includes("reconnect")) {
      return "initial-history";
    }
    return "load-more";
  }

  private indicatorWindowOwner(
    kind: "history" | "before" | "range",
    series: MarketSeries,
    epoch: number,
    identity: readonly unknown[],
  ): string {
    return [
      this.seriesKey(series),
      "indicator-window",
      kind,
      epoch,
      ...identity.map((value) => String(value ?? "")),
    ].join("|");
  }

  setRequestDemand(series: MarketSeries, demand: KlineRequestDemand): void {
    const scope = demand.scope.trim();
    const generation = Math.floor(demand.generation);
    if (!scope) throw new TypeError("K-line request demand scope must not be empty");
    if (!Number.isSafeInteger(generation) || generation < 0) {
      throw new TypeError("K-line request demand generation must be a non-negative safe integer");
    }
    this.requestDemandBySeries.set(this.seriesKey(series), { scope, generation });
  }

  private transportDemandOptions(series: MarketSeries): KlineTransportDemandOptions {
    const demand = this.requestDemandBySeries.get(this.seriesKey(series));
    if (!demand) return {};
    return {
      demandScope: demand.scope,
      demandGeneration: demand.generation,
    };
  }

  beginEpoch(series: MarketSeries): number {
    const key = this.seriesKey(series);
    const next = (this.epochBySeries.get(key) || 0) + 1;
    this.epochBySeries.set(key, next);
    this.fenceDisconnectedRequests(series);
    this.clearPendingBeforePage(series);
    for (const [repairKey, pending] of this.pendingGapRepairs) {
      if (this.seriesKey(pending.series) === key) this.deletePendingGapRepair(repairKey);
    }
    return next;
  }

  /** A transport gap invalidates old reads, but the chart's coverage owners survive. */
  fenceDisconnectedRequests(series: MarketSeries): number {
    const key = this.seriesKey(series);
    this.transportGenerationBySeries.set(key, this.currentTransportGeneration(series) + 1);
    this.backfillRecovery.cancel(key);
    this.clearBeforePageAvailability(series);
    this.bumpGapRepairGeneration(series);
    this.excludedRangesBySeries.delete(key);
    this.gapPlannerNextAllowedAt.delete(key);
    this.realtimeFenceBySeries.delete(key);
    return this.currentEpoch(series);
  }

  private currentTransportGeneration(series: MarketSeries): number {
    return this.transportGenerationBySeries.get(this.seriesKey(series)) ?? 0;
  }

  cancelSeriesRequests(series: MarketSeries): void {
    const key = this.seriesKey(series);
    this.beginEpoch(series);
    this.requestDemandBySeries.delete(key);
  }

  private bumpGapRepairGeneration(series: MarketSeries): number {
    const key = this.seriesKey(series);
    const currentAbortState = this.repairAbortStateBySeries.get(key);
    if (currentAbortState) {
      currentAbortState.controller.abort();
      this.repairAbortStateBySeries.delete(key);
    }
    const next = (this.gapRepairGenerationBySeries.get(key) || 0) + 1;
    this.gapRepairGenerationBySeries.set(key, next);
    return next;
  }

  private currentGapRepairGeneration(series: MarketSeries): number {
    return this.gapRepairGenerationBySeries.get(this.seriesKey(series)) || 0;
  }

  private repairGenerationContext(series: MarketSeries): {
    generation: number;
    signal: AbortSignal;
    requestScope: string;
  } {
    const key = this.seriesKey(series);
    const generation = this.currentGapRepairGeneration(series);
    let state = this.repairAbortStateBySeries.get(key);
    if (!state || state.generation !== generation || state.controller.signal.aborted) {
      state?.controller.abort();
      state = { generation, controller: new AbortController() };
      this.repairAbortStateBySeries.set(key, state);
    }
    return {
      generation,
      signal: state.controller.signal,
      requestScope: `repair-generation:${generation}`,
    };
  }

  currentEpoch(series: MarketSeries): number {
    return this.epochBySeries.get(this.seriesKey(series)) || 0;
  }

  isCurrent(series: MarketSeries, epoch: number): boolean {
    return this.currentEpoch(series) === epoch;
  }

  recordRealtimeRows(series: MarketSeries, rows: readonly KlineBar[]): void {
    if (!rows.length) return;
    const key = this.seriesKey(series);
    let state = this.realtimeFenceBySeries.get(key);
    if (!state) {
      state = { version: 0, activeRequests: new Map(), rows: new Map() };
      this.realtimeFenceBySeries.set(key, state);
    }

    for (const row of rows) {
      if (row?.time == null) continue;
      state.version += 1;
      if (state.activeRequests.size === 0) continue;
      const previous = state.rows.get(row.time);
      if (preserveFinalRow(row, previous?.row) !== row) continue;
      state.rows.set(row.time, {
        version: state.version,
        row: { ...row },
        // Once a realtime close/amendment has been observed for this request
        // window, never let an older HTTP snapshot regain authority.
        authoritative: previous?.authoritative === true || row.is_closed === true,
      });
    }
  }

  private beginRealtimeRequest(series: MarketSeries): RealtimeRequestFence {
    const key = this.seriesKey(series);
    let state = this.realtimeFenceBySeries.get(key);
    if (!state) {
      state = { version: 0, activeRequests: new Map(), rows: new Map() };
      this.realtimeFenceBySeries.set(key, state);
    }
    const token = Symbol(key);
    state.activeRequests.set(token, state.version);
    return { key, token, version: state.version, state };
  }

  private endRealtimeRequest(fence: RealtimeRequestFence): void {
    const state = this.realtimeFenceBySeries.get(fence.key);
    if (!state || state !== fence.state) return;
    state.activeRequests.delete(fence.token);
    if (state.activeRequests.size === 0) {
      state.rows.clear();
      return;
    }
    let oldestVersion = Number.POSITIVE_INFINITY;
    for (const version of state.activeRequests.values()) {
      oldestVersion = Math.min(oldestVersion, version);
    }
    for (const [time, mutation] of state.rows) {
      if (mutation.version <= oldestVersion) state.rows.delete(time);
    }
  }

  private reconcileRealtimeRows(
    series: MarketSeries,
    result: KlineFetchResult,
    rows: KlineBar[],
    expectedRealtimeVersion: number | undefined,
  ): KlineBar[] {
    if (expectedRealtimeVersion == null || rows.length === 0) return rows;
    const state = this.realtimeFenceBySeries.get(this.seriesKey(series));
    if (!state || state.rows.size === 0) return rows;
    const trustedFinalResponse = hasFinalityEvidence(result);
    let changed = false;
    const reconciled = rows.map((row) => {
      const mutation = state.rows.get(row.time);
      const decision = chooseHttpRow(row, mutation, expectedRealtimeVersion, trustedFinalResponse);
      if (!mutation || decision === "http") return row;
      if (decision === "realtime") {
        changed = true;
        return mutation.row;
      }
      if (decision === "promote-http") {
        // Match the watchlist preload contract: a provenance-verified final
        // HTTP row may close a concurrently forming realtime row. Promote the
        // fence too, so another older same-epoch request cannot subsequently
        // restore that forming snapshot.
        state.version += 1;
        state.rows.set(row.time, {
          version: state.version,
          row: { ...row },
          authoritative: true,
        });
        return row;
      }
      return row;
    });
    return changed ? reconciled : rows;
  }

  private acquireEpochLease(
    leases: Map<string, EpochLease>,
    key: string,
    epoch: number,
    repairGeneration = 0,
  ): EpochLease | null {
    const existing = leases.get(key);
    if (existing?.epoch === epoch && existing.repairGeneration === repairGeneration) return null;
    const lease = { epoch, repairGeneration, token: Symbol(key) };
    leases.set(key, lease);
    return lease;
  }

  private releaseEpochLease(
    leases: Map<string, EpochLease>,
    key: string,
    lease: EpochLease,
  ): void {
    if (leases.get(key)?.token === lease.token) leases.delete(key);
  }

  private isBeforePageFetchInFlight(series: MarketSeries): boolean {
    const lease = this.beforePageFetchInFlight.get(this.beforePageKey(series));
    return lease?.epoch === this.currentEpoch(series)
      && lease.repairGeneration === this.currentGapRepairGeneration(series);
  }

  shouldCommitActive(series: MarketSeries): boolean {
    return this.isActiveSeries(series, this.getActiveSeries());
  }

  subscribeBars(
    series: KlineStreamSeries,
    options: KlineStreamOptions = {},
  ): KlineStreamController {
    if (!this.isSeriesRequestAllowed(series)) return disabledStreamController;
    if (!this.streamFactory) {
      throw new Error("SeriesDataFeed needs the workspace stream factory for subscribeBars");
    }
    return this.streamFactory(series, options);
  }

  private isSeriesRequestAllowed(series: Partial<MarketSeries>): boolean {
    try {
      return this.canRequestSeries(series);
    } catch (error) {
      console.warn("Series data-plane predicate failed closed:", error);
      return false;
    }
  }

  isBeforePageCoolingDown(series: MarketSeries, now = Date.now()): boolean {
    const cooldownUntil = this.beforePageCooldownUntil.get(this.beforePageKey(series)) || 0;
    return now < cooldownUntil;
  }

  setBeforePageCooldown(
    series: MarketSeries,
    durationMs: number | null | undefined,
    now = Date.now(),
  ): void {
    this.beforePageCooldownUntil.set(
      this.beforePageKey(series),
      now + Math.max(0, durationMs || 0),
    );
  }

  resetBeforePageCooldown(series: MarketSeries): void {
    this.beforePageCooldownUntil.delete(this.beforePageKey(series));
  }

  getPendingBeforePage(series: MarketSeries): PendingBeforePage | null {
    return this.pendingBeforePages.get(this.beforePageKey(series)) || null;
  }

  setPendingBeforePage(series: MarketSeries, pending: PendingBeforePage): void {
    const key = this.beforePageKey(series);
    const previous = this.pendingBeforePages.get(key);
    this.pendingBeforePages.set(key, pending);
    if (previous?.before !== pending.before) this.publishPendingBeforePages();
  }

  clearPendingBeforePage(series: MarketSeries): void {
    if (this.pendingBeforePages.delete(this.beforePageKey(series))) this.publishPendingBeforePages();
  }

  /**
   * Notifies when a series gains, loses or moves its unresolved left page.
   * The page owner keeps reporting older history as loading until this
   * settles, because the rows it already holds can still have a hole.
   */
  subscribePendingBeforePages = (listener: () => void): (() => void) => {
    this.pendingBeforePageListeners.add(listener);
    return () => { this.pendingBeforePageListeners.delete(listener); };
  };

  private publishPendingBeforePages(): void {
    for (const listener of [...this.pendingBeforePageListeners]) listener();
  }

  getBeforePageAvailability(series: MarketSeries): BeforePageAvailability | null {
    const key = this.beforePageKey(series);
    const availability = this.beforePageAvailability.get(key) || null;
    if (
      availability?.retryAtMs != null
      && Date.now() >= Number(availability.retryAtMs)
    ) {
      this.beforePageAvailability.delete(key);
      this.beforePageCooldownUntil.delete(key);
      return null;
    }
    return availability;
  }

  clearBeforePageAvailability(series?: MarketSeries): void {
    if (series) {
      this.beforePageAvailability.delete(this.beforePageKey(series));
      return;
    }
    this.beforePageAvailability.clear();
  }

  invalidateBeforePageAvailability(series?: MarketSeries): void {
    this.clearBeforePageAvailability(series);
  }

  private invalidateBeforePageAvailabilityFromObservation(
    series: MarketSeries,
    {
      rows = [],
      range = null,
      revision,
      revisionPresent = false,
    }: {
      rows?: readonly KlineBar[];
      range?: TimeRangeMs | null;
      revision?: unknown;
      revisionPresent?: boolean;
    },
  ): boolean {
    const key = this.beforePageKey(series);
    const current = this.getBeforePageAvailability(series);
    if (!current) return false;

    const normalizedRevision = typeof revision === "string"
      ? revision
      : (revision === null ? null : undefined);
    const revisionChanged = Boolean(
      revisionPresent
      && normalizedRevision !== undefined
      && normalizedRevision !== current.availabilityRevision,
    );
    const observedEarlierRow = rows.some((row) => row.time < current.boundaryBefore);
    const boundaryMs = secondsToMilliseconds(current.boundaryBefore);
    const completedAcrossBoundary = Boolean(range && range.start <= boundaryMs);
    if (!revisionChanged && !observedEarlierRow && !completedAcrossBoundary) return false;

    this.beforePageAvailability.delete(key);
    this.resetBeforePageCooldown(series);
    return true;
  }

  isBeforePageExhausted(series: MarketSeries, before?: EpochSeconds): boolean {
    const availability = this.getBeforePageAvailability(series);
    return Boolean(
      availability
      && before !== undefined
      && before <= availability.boundaryBefore,
    );
  }

  updateBeforePageAvailability(
    series: MarketSeries,
    before: EpochSeconds | undefined,
    result: KlineFetchResult,
  ): void {
    const key = this.beforePageKey(series);
    const current = this.getBeforePageAvailability(series);
    const revision = result.availability_revision ?? null;
    if (
      current?.availabilityRevision
      && revision
      && current.availabilityRevision !== revision
    ) {
      this.beforePageAvailability.delete(key);
    }

    const explicitTerminal = result.history_state === "exhausted"
      && result.retryable === false;
    if (!explicitTerminal) return;

    const retryAtMs = retryAtFromResult(result);
    if (retryAtMs != null && retryAtMs <= Date.now()) return;

    const earliestAvailableMs = toEpochMilliseconds(result.earliest_available_ms);
    const earliestAvailable = earliestAvailableMs == null
      ? null
      : millisecondsToSeconds(earliestAvailableMs);
    const rowTimes = rowsFromResult(result).map((row) => row.time);
    const earliestRow = rowTimes.length > 0 ? Math.min(...rowTimes) as EpochSeconds : null;
    const boundaryBefore = rowTimes.length === 0
      ? (before ?? earliestAvailable)
      : (earliestAvailable ?? earliestRow);
    if (boundaryBefore === undefined || boundaryBefore === null) return;
    this.beforePageAvailability.set(key, {
      boundaryBefore,
      historyState: "exhausted",
      terminalReason: result.terminal_reason ?? null,
      availabilityRevision: revision,
      retryAtMs,
    });
  }

  markBeforePageSafetyRetry(
    series: MarketSeries,
    before: EpochSeconds,
    maxAttempts = 1,
  ): boolean {
    const pending = this.getPendingBeforePage(series);
    if (!pending || pending.before !== before) return false;
    const attempts = pending.safetyAttempts ?? 0;
    if (attempts >= maxAttempts) return false;
    pending.safetyAttempts = attempts + 1;
    this.resetBeforePageCooldown(series);
    return true;
  }

  beginBeforePageCompletionAttempt(
    series: MarketSeries,
    maxAttempts = 3,
  ): PendingBeforePage | null {
    if (this.isBeforePageFetchInFlight(series)) return null;
    const pending = this.getPendingBeforePage(series);
    if (!pending) return null;
    const attempts = pending.completionAttempts ?? 0;
    if (attempts >= maxAttempts) return null;
    pending.completionAttempts = attempts + 1;
    return pending;
  }

  private async refreshPendingBeforePage(
    series: MarketSeries,
    pending: PendingBeforePage,
    source: string,
  ): Promise<boolean> {
    const leaseKey = this.beforePageKey(series);
    const epoch = this.currentEpoch(series);
    const repairContext = this.repairGenerationContext(series);
    const lease = this.acquireEpochLease(
      this.beforePageFetchInFlight,
      leaseKey,
      epoch,
      repairContext.generation,
    );
    if (!lease) return false;
    try {
      const result = await this.getBars(series, {
        to: pending.before,
        countBack: pending.bars ?? 500,
        maxWaitMs: 0,
        source,
        signal: repairContext.signal,
        requestScope: repairContext.requestScope,
        ...(pending.indicatorWindowOwner
          ? { indicatorWindowOwner: pending.indicatorWindowOwner }
          : {}),
      });
      if (
        result.stale
        || !this.isCurrent(series, epoch)
        || this.currentGapRepairGeneration(series) !== repairContext.generation
      ) return false;
      // A poll can prove the page before its pending cooldown expires. Release
      // that throttle before notifying the chart, or the very next drag at
      // the new left edge can be consumed without requesting the next page.
      if (this.getPendingBeforePage(series) === pending && result.active !== false
          && result.history_state === "ready" && result.quality?.complete
          && result.has_more === true && result.retry_at_ms == null
          && result.data.some(row => row.time < pending.before)) {
        this.resetBeforePageCooldown(series);
      }
      this.updatePendingBeforePageFromResult(
        series,
        pending.before,
        pending.bars ?? 500,
        result,
      );
      return true;
    } catch (error) {
      if (
        isAbortFailure(error, repairContext.signal)
        || this.currentGapRepairGeneration(series) !== repairContext.generation
      ) return false;
      throw error;
    } finally {
      this.releaseEpochLease(this.beforePageFetchInFlight, leaseKey, lease);
    }
  }

  private updatePendingBeforePageFromResult(
    series: MarketSeries,
    before: EpochSeconds,
    bars: number,
    result: KlineFetchResult,
    { resetAttempts = false }: { resetAttempts?: boolean } = {},
  ): boolean {
    if (!isKlineResultRepairPending(result)) {
      this.clearPendingBeforePage(series);
      return false;
    }
    const existing = this.getPendingBeforePage(series);
    const pollAttempts = resetAttempts ? 0 : (existing?.pollAttempts ?? 0);
    this.setPendingBeforePage(series, {
      before,
      bars,
      range: rangeFromMissing(result),
      safetyAttempts: resetAttempts ? 0 : (existing?.safetyAttempts ?? 0),
      completionAttempts: resetAttempts ? 0 : (existing?.completionAttempts ?? 0),
      pollAttempts,
      nextPollAt: Date.now() + (pollAttempts >= PENDING_REPAIR_MAX_ATTEMPTS
        ? PENDING_REPAIR_DORMANT_POLL_MS
        : PENDING_REPAIR_POLL_BASE_MS * (2 ** Math.min(4, pollAttempts))),
      ...(result.indicatorWindowOwner
        ? { indicatorWindowOwner: result.indicatorWindowOwner }
        : (existing?.indicatorWindowOwner
          ? { indicatorWindowOwner: existing.indicatorWindowOwner }
          : {})),
    });
    return true;
  }

  private backfillEventKey(
    series: MarketSeries,
    detail: NonNullable<BackfillCompletedMessage["detail"]>,
    range: TimeRangeMs | null,
    floor: StorageRevisionFloor | null,
  ): string {
    const requestId = detail.request_id ?? detail.repair_id ?? detail.job_id ?? "";
    return [
      this.seriesKey(series),
      String(requestId),
      String(range?.start ?? ""),
      String(range?.end ?? ""),
      String(detail.reason || ""),
      floor?.epoch ?? "",
      floor?.revision ?? "",
    ].join("|");
  }

  private async readBackfilledData(job: BackfillReloadJob): Promise<boolean> {
    if (!this.isCurrent(job.series, job.epoch)) return false;
    if (!this.shouldCommitActive(job.series) && !this.getPendingBeforePage(job.series)) return false;
    const {
      activeSeries,
      loading,
      pendingInitial,
      getCacheRows,
      onRecoveryProgress,
    } = job.options;
    const pendingBeforePage = this.getPendingBeforePage(job.series);
    const isPendingInitial = Boolean(
      pendingInitial && isSameSeries(job.series, pendingInitial),
    );
    const activeRows = getCacheRows(job.series) || [];
    const activeCoverage = activeCoverageMsFromRows(activeRows);
    const activeOverlap = intersectRanges(job.range, activeCoverage);
    const fetchRange = isPendingInitial && pendingInitial
      ? pendingInitialFetchRange(job.range, pendingInitial, activeCoverage)
      : pendingBeforePage
        ? pendingLoadMoreFetchRange(job.series, job.range, pendingBeforePage, activeCoverage)
        : activeOverlap;
    // Nothing of the page was written: its own poll settles it.
    if (!fetchRange && pendingBeforePage && job.storageRevisionFloor) pendingBeforePage.nextPollAt = Date.now();
    let loadedAny = false;
    let initialResolved = false;
    let rangeVerified = false;
    let lastError: unknown = null;

    const canReleaseInitialLoading = (result: FeedResult, rows: KlineBar[]): boolean => {
      if (!isSameSeries(job.series, activeSeries)) return false;
      if (!assessKlineQuality(result, result.endpoint ?? "range").complete) return false;
      if (pendingInitial && job.options.getPendingInitial() !== pendingInitial) return false;
      const rowsRange = rowRangeMs(rows);
      if (pendingInitial && isSameSeries(job.series, pendingInitial)) {
        // A completed child range cannot establish an unknown count-back
        // window. Its original owner is settled by the full verification.
        if (!pendingInitial.range) return false;
        const resultRange = numericResultRange(result) || rowsRange;
        return rangeCovers(resultRange, pendingInitial.range);
      }
      return loading && job.userVisibleReason;
    };

    const afterBackfillRows = (result: FeedResult): boolean => {
      const rows = result.data || [];
      if (!rows.length) return false;
      if (
        !result.stale
        && this.isCurrent(job.series, job.epoch)
        && this.shouldCommitActive(job.series)
        && isSameSeries(job.series, activeSeries)
      ) {
        onRecoveryProgress({ type: "rows-read", latest: rows.at(-1)! });
        if (canReleaseInitialLoading(result, rows)) {
          onRecoveryProgress({ type: "initial-resolved", owner: pendingInitial ?? null });
          initialResolved = true;
        }
      }
      return true;
    };

    if (fetchRange) {
      try {
        const read = () => this.getRange(job.series, {
          start: millisecondsToSeconds(fetchRange.start),
          end: millisecondsToSeconds(fetchRange.end),
          repair: "none",
          strict: false,
          source: "backfill-completed",
          // A full initial-window read is also that window's completion.
          // Settling a fresh range owner would leave the original initial
          // owner permanently blocking hosted indicators.
          ...(pendingInitial?.range && rangeCovers(fetchRange, pendingInitial.range)
            && job.options.getPendingInitial() === pendingInitial
            && pendingInitial.indicatorWindowOwner
            ? { indicatorWindowOwner: pendingInitial.indicatorWindowOwner }
            : {}),
          ...(job.storageRevisionFloor ? { storageRevisionFloor: job.storageRevisionFloor } : {}),
        });
        let result = await read();
        for (let attempt = 1; result.reason === "storage-revision-pending"
          && attempt < job.options.completionMaxAttempts; attempt += 1) {
          await new Promise<void>((resolve) => setTimeout(resolve, 100 * attempt));
          if (!this.isCurrent(job.series, job.epoch) || !this.shouldCommitActive(job.series)) return false;
          result = await read();
        }
        if (result.reason === "storage-revision-pending") return false;
        if (job.storageRevisionFloor && pendingBeforePage) pendingBeforePage.nextPollAt = Date.now();
        if (result.stale || !this.isCurrent(job.series, job.epoch)) return false;
        if (result.active === false || !this.shouldCommitActive(job.series)) {
          this.clearInactivePendingState(job.series);
          return false;
        }
        rangeVerified = hasVerifiedRangeCoverage(result);
        loadedAny = afterBackfillRows(result) || loadedAny;
        const ownsInitialRange = isPendingInitial && pendingInitial?.range
          && rangeCovers(fetchRange, pendingInitial.range);
        if (isKlineResultRepairPending(result) || (ownsInitialRange && !initialResolved)) {
          const range = {
            start: millisecondsToSeconds(fetchRange.start),
            end: millisecondsToSeconds(fetchRange.end),
          };
          this.updatePendingGapRepairFromResult(job.series, range, result, 0, false,
            ownsInitialRange ? () => {
              if (this.isCurrent(job.series, job.epoch)
                && this.shouldCommitActive(job.series)
                && job.options.getPendingInitial() === pendingInitial) {
                onRecoveryProgress({ type: "initial-resolved", owner: pendingInitial });
              }
            } : undefined);
        } else {
          this.resolveVerifiedPendingGapRepairs(job.series, {
            start: millisecondsToSeconds(fetchRange.start),
            end: millisecondsToSeconds(fetchRange.end),
          }, result);
        }
      } catch (error) {
        if (!isStaleRequestGenerationFailure(error)) {
          lastError = error;
          console.warn(`[Backfill] Exact range reload failed for ${this.seriesKey(job.series)}:`, error);
        }
      }
    }

    if (!loadedAny && lastError) {
      throw lastError instanceof Error ? lastError : new Error(String(lastError));
    }
    return initialResolved || (!isPendingInitial && rangeVerified);
  }

  private async verifyPendingInitialRange(job: BackfillReloadJob): Promise<void> {
    const pendingInitial = job.options.pendingInitial;
    if (!pendingInitial || !isSameSeries(job.series, pendingInitial)) return;
    const isStillAuthoritative = () => (
      this.isCurrent(job.series, job.epoch)
      && this.shouldCommitActive(job.series)
      && job.options.getPendingInitial() === pendingInitial
    );
    if (!isStillAuthoritative()) return;
    const finalize = () => {
      if (!isStillAuthoritative()) return;
      job.options.onRecoveryProgress({ type: "initial-resolved", owner: pendingInitial });
    };
    try {
      const result = pendingInitial.range
        ? await this.getRange(job.series, {
          start: millisecondsToSeconds(pendingInitial.range.start),
          end: millisecondsToSeconds(pendingInitial.range.end),
          repair: "none",
          strict: false,
          source: "backfill-initial-range-verification",
          ...(job.storageRevisionFloor ? { storageRevisionFloor: job.storageRevisionFloor } : {}),
          ...(pendingInitial.indicatorWindowOwner
            ? { indicatorWindowOwner: pendingInitial.indicatorWindowOwner }
            : {}),
        })
        : await this.getBars(job.series, {
          fallbackDays: job.options.getFallbackDays(job.series),
          countBack: pendingInitial.countBack ?? 1_500,
          source: "backfill-initial-range-verification",
          ...(pendingInitial.indicatorWindowOwner
            ? { indicatorWindowOwner: pendingInitial.indicatorWindowOwner }
            : {}),
        });
      const rows = result.data || [];
      if (result.stale || result.active === false || !isStillAuthoritative()) return;
      if (rows.length > 0) {
        job.options.onRecoveryProgress({ type: "rows-read", latest: rows.at(-1)! });
      }
      if (!pendingInitial.range) {
        if (assessKlineQuality(result, "history").complete && rows.length > 0) finalize();
        return;
      }
      const range = {
        start: millisecondsToSeconds(pendingInitial.range.start),
        end: millisecondsToSeconds(pendingInitial.range.end),
      };
      this.updatePendingGapRepairFromResult(
        job.series,
        range,
        result,
        0,
        false,
        finalize,
      );
    } catch (error) {
      console.warn(`[Backfill] Initial range verification failed for ${this.seriesKey(job.series)}:`, error);
    }
  }

  private gapRepairKey(series: MarketSeries, range: TimeRangeSec): string {
    return `${this.seriesKey(series)}|${range.start}|${range.end}`;
  }

  private trackPendingGapRepair(
    series: MarketSeries,
    range: TimeRangeSec,
    attempts?: number,
    _dormant?: boolean,
    onResolved?: (result: KlineFetchResult) => void,
    terminalReason?: string | null,
    onTerminal?: (reason: string) => void,
  ): PendingGapRepair {
    const key = this.gapRepairKey(series, range);
    const current = this.pendingGapRepairs.get(key);
    const nextAttempts = attempts ?? current?.attempts ?? 0;
    const nextTerminalReason = terminalReason === null
      ? undefined
      : (terminalReason || current?.terminalReason);
    // Exact ranges in this map belong to the active visible series. Keep them
    // promptly observable even when query-triggered backend work emits no
    // browser completion event. Dormant backoff remains on pendingBeforePages.
    const nextDormant = Boolean(nextTerminalReason);
    const nextResolved = combineResolvedCallbacks(current?.onResolved, onResolved);
    const nextTerminal = combineTerminalCallbacks(current?.onTerminal, onTerminal);
    const pending = {
      series,
      range,
      attempts: nextAttempts,
      failureAttempts: current?.failureAttempts ?? 0,
      nextPollAt: nextTerminalReason
        ? Number.POSITIVE_INFINITY
        : Date.now() + ((parseIntervalSeconds(series.interval) ?? 0) > 10_000*60
          ? LARGE_EXACT_REPAIR_POLL_MS : ACTIVE_EXACT_REPAIR_POLL_MS),
      dormant: nextDormant,
      ...(nextTerminalReason ? { terminalReason: nextTerminalReason } : {}),
      ...(nextResolved ? { onResolved: nextResolved } : {}),
      ...(nextTerminal ? { onTerminal: nextTerminal } : {}),
      ...(current?.indicatorWindowOwner && current.indicatorWindowEpoch !== undefined
        ? { indicatorWindowOwner: current.indicatorWindowOwner, indicatorWindowEpoch: current.indicatorWindowEpoch }
        : {}),
    };
    this.pendingGapRepairs.set(key, pending);
    if (current?.terminalReason !== nextTerminalReason) this.publishTerminalHistoryGaps();
    return pending;
  }

  getTerminalHistoryGaps = (): readonly TerminalHistoryGap[] => this.terminalHistoryGaps;

  subscribeTerminalHistoryGaps = (listener: () => void): (() => void) => {
    this.terminalHistoryGapListeners.add(listener);
    return () => { this.terminalHistoryGapListeners.delete(listener); };
  };

  private publishTerminalHistoryGaps(): void {
    this.terminalHistoryGaps = [...this.pendingGapRepairs.values()].flatMap((pending) => (
      pending.terminalReason ? [{
        seriesKey: this.seriesKey(pending.series),
        range: pending.range,
        reason: pending.terminalReason,
      }] : []
    ));
    for (const listener of this.terminalHistoryGapListeners) listener();
  }

  private deletePendingGapRepair(key: string): void {
    const terminal = this.pendingGapRepairs.get(key)?.terminalReason;
    this.pendingGapRepairs.delete(key);
    if (terminal) this.publishTerminalHistoryGaps();
  }

  private clearPendingGapRepair(series: MarketSeries, range: TimeRangeSec): void {
    this.deletePendingGapRepair(this.gapRepairKey(series, range));
  }

  private wakePendingGapRepairs(
    series: MarketSeries,
    range: TimeRangeSec | null = null,
  ): number {
    const seriesKey = this.seriesKey(series);
    const now = Date.now();
    let woken = 0;
    for (const pending of this.pendingGapRepairs.values()) {
      if (
        pending.terminalReason
        || this.seriesKey(pending.series) !== seriesKey
        || (range && (
          pending.range.end < range.start
          || pending.range.start > range.end
        ))
      ) continue;
      pending.nextPollAt = Math.min(pending.nextPollAt, now);
      woken += 1;
    }
    return woken;
  }

  private resolveVerifiedPendingGapRepairs(
    series: MarketSeries,
    fetchedRange: TimeRangeSec,
    result: KlineFetchResult,
    terminalOnly = false,
  ): void {
    if (
      !createIntervalTimeline(series.interval)
      || result.verified_contiguous !== true
      || isKlineResultRepairPending(result)
    ) {
      return;
    }
    const seriesKey = this.seriesKey(series);
    const epoch = this.currentEpoch(series);
    const generation = this.currentGapRepairGeneration(series);
    for (const [repairKey, pending] of this.pendingGapRepairs) {
      if (!this.isCurrent(series, epoch) || this.currentGapRepairGeneration(series) !== generation) break;
      if (this.seriesKey(pending.series) !== seriesKey) continue;
      if (terminalOnly && !pending.terminalReason) continue;
      if (
        pending.range.start < fetchedRange.start
        || pending.range.end > fetchedRange.end
      ) {
        continue;
      }
      if (!this.isGapRangeSatisfied(result, pending.range, series.interval)) continue;
      this.deletePendingGapRepair(repairKey);
      this.settlePendingRepairWindow(pending, result);
      pending.onResolved?.(result);
    }
  }

  private settlePendingRepairWindow(pending: PendingGapRepair | undefined, result: KlineFetchResult): void {
    const epoch = pending?.indicatorWindowEpoch;
    if (!pending?.indicatorWindowOwner || epoch === undefined
      || !this.isCurrent(pending.series, epoch) || !this.shouldCommitActive(pending.series)
      || !this.isGapRangeSatisfied(result, pending.range, pending.series.interval)) return;
    this.commitMergedChartData(pending.series.symbol, pending.series.interval, [], {
      source: "exact-repair-settled", deferIndicatorWindow: false,
      indicatorWindowOwner: pending.indicatorWindowOwner, indicatorWindowEpoch: epoch,
    });
  }

  pendingRepairCount(series?: MarketSeries): number {
    if (!series) {
      const actionableGaps = [...this.pendingGapRepairs.values()]
        .filter((pending) => !pending.terminalReason)
        .length;
      return actionableGaps + this.pendingBeforePages.size;
    }
    const seriesKey = this.seriesKey(series);
    const gapCount = [...this.pendingGapRepairs.values()]
      .filter((pending) => (
        !pending.terminalReason
        && this.seriesKey(pending.series) === seriesKey
      ))
      .length;
    return gapCount + Number(this.pendingBeforePages.has(seriesKey));
  }

  terminalRepairCount(series?: MarketSeries): number {
    const terminalGapRepairs = [...this.pendingGapRepairs.values()]
      .filter((pending) => (
        Boolean(pending.terminalReason)
        && (!series || this.seriesKey(pending.series) === this.seriesKey(series))
      )).length;
    return terminalGapRepairs;
  }

  private clearInactivePendingState(series: MarketSeries): void {
    const seriesKey = this.seriesKey(series);
    this.bumpGapRepairGeneration(series);
    this.clearPendingBeforePage(series);
    for (const [repairKey, pending] of this.pendingGapRepairs) {
      if (this.seriesKey(pending.series) === seriesKey) {
        this.deletePendingGapRepair(repairKey);
      }
    }
  }

  private canPlanFrontendGaps(series: MarketSeries): boolean {
    // The currently supported exchanges are crypto 24x7. Unknown future
    // calendars fail closed until the frontend receives an explicit calendar
    // capability instead of guessing closed sessions from missing timestamps.
    return FRONTEND_CONTINUOUS_EXCHANGES.has(String(series.exchange).toLowerCase());
  }

  private recordExcludedRanges(series: MarketSeries, result: KlineFetchResult): void {
    const key = this.seriesKey(series);
    const revision = result.availability_revision ?? null;
    const current = this.excludedRangesBySeries.get(key);
    const revisionChanged = revision != null && current?.revision !== revision;
    if (!Array.isArray(result.excluded_ranges) && !revisionChanged) return;
    const now = Date.now();
    if (revisionChanged) {
      let reopened = false;
      for (const pending of this.pendingGapRepairs.values()) {
        if (this.seriesKey(pending.series) !== key || !pending.terminalReason
          || pending.terminalReason.startsWith("pagination_")) continue;
        delete pending.terminalReason;
        pending.dormant = false;
        pending.nextPollAt = now;
        reopened = true;
      }
      if (reopened) this.publishTerminalHistoryGaps();
    }
    const resultRetryAtMs = retryAtMilliseconds(result.retry_at_ms);
    const incomingRanges = Array.isArray(result.excluded_ranges)
      ? result.excluded_ranges.map((range) => (
        !Object.prototype.hasOwnProperty.call(range, "retry_at_ms") && resultRetryAtMs != null
          ? { ...range, retry_at_ms: resultRetryAtMs }
          : range
      ))
      : [];
    const activeCurrentRanges = (current?.ranges || []).filter((range) => {
      const retryAtMs = retryAtMilliseconds(range.retry_at_ms);
      return retryAtMs == null || retryAtMs > now;
    });
    const ranges = revisionChanged
      ? mergeStructuredRanges(incomingRanges).slice(-256)
      : mergeStructuredRanges([
        ...activeCurrentRanges,
        ...incomingRanges,
      ]).slice(-256);
    this.excludedRangesBySeries.delete(key);
    this.excludedRangesBySeries.set(key, {
      revision,
      ranges,
      updatedAt: Date.now(),
    });
    while (this.excludedRangesBySeries.size > EXCLUDED_RANGE_SERIES_LIMIT) {
      const oldestKey = this.excludedRangesBySeries.keys().next().value as SeriesKey | undefined;
      if (!oldestKey) break;
      this.excludedRangesBySeries.delete(oldestKey);
    }
  }

  private isGapRangeSatisfied(
    result: KlineFetchResult,
    range: TimeRangeSec,
    interval: string,
  ): boolean {
    if (!createIntervalTimeline(interval) || !hasVerifiedRangeCoverage(result)) return false;
    const proofRange = numericResultRange(result) || rowRangeMs(rowsFromResult(result));
    return rangeCovers(proofRange, {
      start: secondsToMilliseconds(range.start), end: secondsToMilliseconds(range.end),
    });
  }

  private updatePendingGapRepairFromResult(
    series: MarketSeries,
    range: TimeRangeSec,
    result: KlineFetchResult,
    attempts: number,
    dormant: boolean,
    onResolved?: (result: KlineFetchResult) => void,
    onTerminal?: (reason: string) => void,
  ): void {
    const current = this.pendingGapRepairs.get(this.gapRepairKey(series, range));
    const resolvedCallback = onResolved || current?.onResolved;
    const terminalCallback = onTerminal || current?.onTerminal;
    const intervalTimeline = createIntervalTimeline(series.interval);
    if (intervalTimeline && this.isGapRangeSatisfied(result, range, series.interval)) {
      this.clearPendingGapRepair(series, range);
      this.settlePendingRepairWindow(current, result);
      resolvedCallback?.(result);
      return;
    }
    const retryDecision = recoveryRetryDecision(result, Date.now());
    if (retryDecision && Number.isFinite(retryDecision.retryAt)) {
      const pending = this.trackPendingGapRepair(series, range, attempts, true, resolvedCallback, null, terminalCallback);
      pending.nextPollAt = retryDecision.retryAt;
      return;
    }
    const terminalReason = retryDecision?.reason;
    if (terminalReason) {
      const newlyTerminal = current?.terminalReason !== terminalReason;
      if (newlyTerminal) {
        console.warn(
          `[GapRepair] ${this.gapRepairKey(series, range)} stopped: ${terminalReason}`,
        );
      }
      this.trackPendingGapRepair(
        series,
        range,
        attempts,
        true,
        resolvedCallback,
        terminalReason,
        terminalCallback,
      );
      if (newlyTerminal) terminalCallback?.(terminalReason);
      return;
    }
    const continuationMs = result.pagination_stop_reason === "cap"
      ? toEpochMilliseconds(result.next_end_ms)
      : null;
    const continuation = continuationMs == null
      ? null
      : millisecondsToSeconds(continuationMs);
    if (
      intervalTimeline
      && continuation != null
      && continuation >= range.start
      && continuation < range.end
    ) {
      const children = capContinuationRanges(range, result, continuation, series.interval);
      const madeProgress = children.length > 1
        || children[0]?.start !== range.start
        || children[0]?.end !== range.end;
      if (children.length > 0 && madeProgress) {
        const callbacks = childResolutionCallbacks(
          result,
          range,
          children.length,
          resolvedCallback || current?.indicatorWindowOwner
            ? (aggregateResult) => {
                if (hasExplicitResolvedRangeProof(aggregateResult)) {
                  this.settlePendingRepairWindow(current, aggregateResult);
                  resolvedCallback?.(aggregateResult);
                  return;
                }
                // Child ranges can be individually usable while their combined
                // quality metadata still fails to prove the original request.
                // Restore the full parent as exact pending work instead of
                // publishing a false settlement or silently abandoning retries.
                this.updatePendingGapRepairFromResult(
                  series,
                  range,
                  aggregateResult,
                  attempts,
                  dormant,
                  resolvedCallback,
                  terminalCallback,
                );
                const restored = this.pendingGapRepairs.get(this.gapRepairKey(series, range));
                if (restored && current?.indicatorWindowOwner && current.indicatorWindowEpoch !== undefined) {
                  restored.indicatorWindowOwner = current.indicatorWindowOwner;
                  restored.indicatorWindowEpoch = current.indicatorWindowEpoch;
                }
              }
            : undefined,
        );
        this.clearPendingGapRepair(series, range);
        children.forEach((child, index) => {
          this.trackPendingGapRepair(
            series,
            child,
            attempts,
            dormant,
            callbacks[index],
            null,
            terminalCallback,
          );
        });
        return;
      }
    }
    this.trackPendingGapRepair(
      series,
      range,
      attempts,
      dormant,
      resolvedCallback,
      null,
      terminalCallback,
    );
  }

  /**
   * Keeps a pending history/range request discoverable by the exact-range poller.
   * This is the no-completion-event fallback for empty and edge/tail gaps, which
   * cannot be rediscovered by scanning interior timestamps already held in memory.
   */
  trackPendingResultRepair(
    series: MarketSeries,
    result: KlineFetchResult,
    onResolved?: (result: KlineFetchResult) => void,
    onTerminal?: (reason: string) => void,
  ): TimeRangeSec | null {
    const rangeMs = numericResultRange(result) || rangeFromMissing(result);
    if (!rangeMs) return null;
    const range = {
      start: millisecondsToSeconds(rangeMs.start),
      end: millisecondsToSeconds(rangeMs.end),
    };
    const current = this.pendingGapRepairs.get(this.gapRepairKey(series, range));
    this.updatePendingGapRepairFromResult(
      series,
      range,
      result,
      current?.attempts ?? 0,
      current?.dormant ?? false,
      onResolved,
      onTerminal,
    );
    return range;
  }

  trackTerminalHistoryGaps(series: MarketSeries, result: KlineFetchResult): void {
    const decision = recoveryRetryDecision(result, Date.now());
    if (!this.shouldCommitActive(series) || result.complete === true
        || !decision || Number.isFinite(decision.retryAt)) return;
    const missing = missingRanges(result);
    const request = numericResultRange(result);
    const bounds = missing.length > 0
      ? missing.map((gap) => numericResultRange(gap))
      : [request];
    for (const bound of bounds) {
      if (!bound) continue;
      this.trackPendingGapRepair(series, {
        start: millisecondsToSeconds(bound.start),
        end: millisecondsToSeconds(bound.end),
      }, undefined, true, undefined, decision.reason);
    }
  }

  clearPendingResultRepair(series: MarketSeries, range: TimeRangeSec | null | undefined): void {
    if (!range) return;
    const seriesKey = this.seriesKey(series);
    this.bumpGapRepairGeneration(series);
    for (const [repairKey, pending] of this.pendingGapRepairs) {
      if (
        this.seriesKey(pending.series) === seriesKey
        && pending.range.start >= range.start
        && pending.range.end <= range.end
      ) {
        this.deletePendingGapRepair(repairKey);
      }
    }
  }

  cancelSeriesRepairs(series: MarketSeries): void {
    const seriesKey = this.seriesKey(series);
    this.bumpGapRepairGeneration(series);
    this.clearPendingBeforePage(series);
    this.gapPlannerNextAllowedAt.delete(seriesKey);
    for (const [repairKey, pending] of this.pendingGapRepairs) {
      if (this.seriesKey(pending.series) === seriesKey) {
        this.deletePendingGapRepair(repairKey);
      }
    }
  }

  private async requestGapRepair(
    series: MarketSeries,
    plan: GapRepairPlan | TimeRangeSec,
    source: string,
    repair: "wait" | "async" = "wait",
    force = false,
  ): Promise<boolean> {
    const range = { start: plan.start, end: plan.end };
    const key = this.gapRepairKey(series, range);
    const epoch = this.currentEpoch(series);
    const repairContext = this.repairGenerationContext(series);
    const repairGeneration = repairContext.generation;
    const lease = this.acquireEpochLease(
      this.gapRepairInFlight,
      key,
      repairGeneration,
    );
    if (!lease) return false;
    const current = this.pendingGapRepairs.get(key);
    if (current && !force && Date.now() < current.nextPollAt) {
      this.releaseEpochLease(this.gapRepairInFlight, key, lease);
      return false;
    }
    const attempts = (current?.attempts ?? 0) + 1;
    const dormant = false;
    const pendingWindow = this.trackPendingGapRepair(series, range, attempts, dormant);
    // The repair owns one deferred window across transport attempts. Any
    // authoritative completion of this range must retire that same owner.
    const indicatorWindowOwner = pendingWindow.indicatorWindowOwner
      ?? this.indicatorWindowOwner("range", series, epoch, [range.start, range.end, "exact-repair"]);
    pendingWindow.indicatorWindowOwner = indicatorWindowOwner;
    pendingWindow.indicatorWindowEpoch = epoch;
    try {
      const result = await this.getRange(series, {
        start: range.start,
        end: range.end,
        repair,
        waitMs: repair === "wait" ? 1_500 : 0,
        strict: false,
        source,
        maxPages: 4,
        signal: repairContext.signal,
        requestScope: repairContext.requestScope,
        indicatorWindowOwner,
      });
      if (this.currentGapRepairGeneration(series) !== repairGeneration) return true;
      const tracked = this.pendingGapRepairs.get(key);
      if (tracked) tracked.failureAttempts = 0;
      if (result.active === false || !this.isCurrent(series, epoch) || !this.shouldCommitActive(series)) {
        this.deletePendingGapRepair(key);
        return true;
      }
      if (result.stale) {
        // New stream/storage versions can reject a same-epoch readback. That
        // is not coverage: preserve its original callback and indicator owner
        // until a fresh proof settles them, or an epoch change cancels them.
        if (tracked) tracked.nextPollAt = Math.max(tracked.nextPollAt, Date.now()
          + ((parseIntervalSeconds(series.interval) ?? 0) > 10_000*60
            ? LARGE_EXACT_REPAIR_POLL_MS : ACTIVE_EXACT_REPAIR_POLL_MS));
        return true;
      }
      this.updatePendingGapRepairFromResult(series, range, result, attempts, dormant);
      if (this.currentGapRepairGeneration(series) !== repairGeneration) return true;
      // One verified superset retires every covered obligation, with each
      // original callback/window owner intact. Partial rows are never proof.
      this.resolveVerifiedPendingGapRepairs(series, range, result);
      if (!this.isCurrent(series, epoch) || this.currentGapRepairGeneration(series) !== repairGeneration) return true;
      const remaining = this.pendingGapRepairs.get(key);
      if (remaining) {
        remaining.indicatorWindowOwner = indicatorWindowOwner;
        remaining.indicatorWindowEpoch = epoch;
      }
      return true;
    } catch (error) {
      if (
        isAbortFailure(error, repairContext.signal)
        || this.currentGapRepairGeneration(series) !== repairGeneration
      ) return false;
      this.trackPendingGapRepair(series, range, attempts, dormant);
      const tracked = this.pendingGapRepairs.get(key);
      if (tracked) {
        tracked.indicatorWindowOwner = indicatorWindowOwner;
        tracked.indicatorWindowEpoch = epoch;
        const failureAttempts = (current?.failureAttempts ?? 0) + 1;
        tracked.failureAttempts = failureAttempts;
        tracked.nextPollAt = Date.now() + Math.min(
          ACTIVE_EXACT_REPAIR_ERROR_MAX_MS,
          ACTIVE_EXACT_REPAIR_POLL_MS * (2 ** Math.min(4, failureAttempts)),
        );
      }
      console.warn(`[GapRepair] Exact range request failed for ${key}:`, error);
      return false;
    } finally {
      this.releaseEpochLease(this.gapRepairInFlight, key, lease);
    }
  }

  async repairVisibleGaps(
    series: MarketSeries,
    rows: readonly KlineBar[] | null | undefined,
    visibleRange: VisibleTimeRangeLike | null = null,
    options: RepairVisibleGapOptions = {},
  ): Promise<GapRepairResult> {
    if (!this.shouldCommitActive(series) || !this.canPlanFrontendGaps(series)) {
      return { planned: 0, requested: 0, pending: this.pendingRepairCount(series) };
    }
    const epoch = this.currentEpoch(series);
    const repairGeneration = this.currentGapRepairGeneration(series);
    const key = this.seriesKey(series);
    const now = Date.now();
    const throttleMs = Math.max(0, Number(options.throttleMs ?? GAP_PLANNER_THROTTLE_MS) || 0);
    if (now < (this.gapPlannerNextAllowedAt.get(key) || 0)) {
      return { planned: 0, requested: 0, pending: this.pendingRepairCount(series) };
    }
    this.gapPlannerNextAllowedAt.set(key, now + throttleMs);
    const intervalSeconds = parseIntervalSeconds(series.interval);
    const { source = "visible-gap-planner", throttleMs: _throttleMs, ...planningOptions } = options;
    void _throttleMs;
    const plans = planGapRepairs(rows, intervalSeconds, {
      ...planningOptions,
      interval: series.interval,
      nowMs: now,
      visibleRange,
      excludedRanges: [
        ...(this.excludedRangesBySeries.get(key)?.ranges ?? []),
        ...this.terminalHistoryGaps.filter((gap) => gap.seriesKey === key).map(({ range }) => ({
          start_ms: secondsToMilliseconds(range.start), end_ms: secondsToMilliseconds(range.end),
        })),
      ],
    });
    let requested = 0;
    for (const plan of plans) {
      if (
        !this.shouldCommitActive(series)
        || !this.isCurrent(series, epoch)
        || this.currentGapRepairGeneration(series) !== repairGeneration
      ) break;
      if (await this.requestGapRepair(
        series,
        plan,
        source,
      )) requested += 1;
      if (
        !this.shouldCommitActive(series)
        || !this.isCurrent(series, epoch)
        || this.currentGapRepairGeneration(series) !== repairGeneration
      ) break;
    }
    return { planned: plans.length, requested, pending: this.pendingRepairCount(series) };
  }

  async pollPendingRepairs(
    series: MarketSeries,
    { force = false, maxRequests = 2 }: PollPendingRepairOptions = {},
  ): Promise<number> {
    if (!this.shouldCommitActive(series)) return 0;
    const repairGeneration = this.currentGapRepairGeneration(series);
    const now = Date.now();
    let requested = 0;
    const pendingBefore = this.getPendingBeforePage(series);
    if (
      pendingBefore
      && requested < maxRequests
      && (force || now >= (pendingBefore.nextPollAt ?? 0))
      && !this.isBeforePageFetchInFlight(series)
    ) {
      const attempts = Math.min(
        PENDING_REPAIR_MAX_ATTEMPTS,
        (pendingBefore.pollAttempts ?? 0) + 1,
      );
      const dormant = attempts >= PENDING_REPAIR_MAX_ATTEMPTS;
      pendingBefore.pollAttempts = attempts;
      pendingBefore.nextPollAt = now + (dormant
        ? PENDING_REPAIR_DORMANT_POLL_MS
        : PENDING_REPAIR_POLL_BASE_MS * (2 ** Math.min(4, attempts)));
      try {
        if (await this.refreshPendingBeforePage(
          series,
          pendingBefore,
          "pending-before-page-poll",
        )) requested += 1;
      } catch (error) {
        console.warn(`[GapRepair] Pending before-page poll failed for ${this.seriesKey(series)}:`, error);
      }
    }
    if (this.currentGapRepairGeneration(series) !== repairGeneration) return requested;

    const key = this.seriesKey(series);
    const due = [...this.pendingGapRepairs.values()]
      .filter((pending) => (
        this.seriesKey(pending.series) === key
        && !pending.terminalReason
        && (force || now >= pending.nextPollAt)
      ))
      .sort((left, right) => left.nextPollAt - right.nextPollAt);
    // An unresolved covering request cannot establish a child's availability
    // or admit its work. Only the verified proof above may retire its owner.
    for (const pending of due) {
      if (requested >= maxRequests) break;
      if (this.currentGapRepairGeneration(series) !== repairGeneration) break;
      if (this.pendingGapRepairs.get(this.gapRepairKey(series, pending.range)) !== pending) continue;
      if (await this.requestGapRepair(
        series,
        pending.range,
        "pending-gap-poll",
        "async",
        force,
      )) {
        requested += 1;
      }
      if (this.currentGapRepairGeneration(series) !== repairGeneration) break;
    }
    return requested;
  }

  private pendingDerivedRange(
    series: MarketSeries,
    baseEventRange: TimeRangeMs | null,
  ): TimeRangeMs | null {
    const candidates = [...this.pendingGapRepairs.values()]
      .filter((pending) => isSameSeries(pending.series, series));
    const timeline = createIntervalTimeline(series.interval);
    for (const pending of candidates) {
      const range = {
        start: secondsToMilliseconds(pending.range.start),
        end: secondsToMilliseconds(pending.range.end),
      };
      if (!baseEventRange || !timeline) return range;
      const end = timeline.end(pending.range.end);
      if (end === null) return range;
      const componentCoverage = {
        start: range.start,
        end: (end * 1_000 - 1) as TimeRangeMs["end"],
      };
      if (intersectRanges(baseEventRange, componentCoverage)) return range;
    }
    if (candidates.length === 1) {
      const only = candidates[0];
      if (only) {
        return {
          start: secondsToMilliseconds(only.range.start),
          end: secondsToMilliseconds(only.range.end),
        };
      }
    }
    return null;
  }

  handleBackfillCompleted(
    msg: BackfillCompletedMessage | null | undefined,
    {
      activeSeries = this.getActiveSeries(),
      loading = false,
      pendingInitial = null,
      getPendingInitial = () => pendingInitial,
      getCacheRows = () => [],
      getFallbackDays = () => null,
      onRecoveryProgress = () => {},
      cooldownMs = 3_000,
      completionMaxAttempts = 3,
    }: BackfillCompletedOptions = {},
  ): boolean {
    if (msg?.type !== "backfill_completed") return false;

    const detail = msg.detail || {};
    const baseEventSeries = {
      exchange: msg.exchange || activeSeries?.exchange,
      marketType: msg.market_type || activeSeries?.marketType,
      symbol: msg.symbol || activeSeries?.symbol,
      interval: msg.interval || activeSeries?.interval,
      providerId: msg.provider_id || activeSeries?.providerId,
      venue: msg.venue || activeSeries?.venue,
      assetClass: msg.asset_class || activeSeries?.assetClass,
      seriesVariant: msg.series_variant || activeSeries?.seriesVariant,
      priceAdjustment: msg.price_adjustment || activeSeries?.priceAdjustment,
      sessionVariant: msg.session_variant || activeSeries?.sessionVariant,
      volumeSemantics: msg.volume_semantics || activeSeries?.volumeSemantics,
    } as MarketSeries;
    if (
      !baseEventSeries.exchange
      || !baseEventSeries.marketType
      || !baseEventSeries.symbol
      || !baseEventSeries.interval
    ) {
      return false;
    }
    let eventSeries = baseEventSeries;
    let eventRange = eventRangeFromDetail(detail);
    const derivedIntervals = derivedIntervalsFromDetail(detail);
    if (
      activeSeries
      && !intervalsSemanticallyEquivalent(activeSeries.interval, baseEventSeries.interval)
      && sameInstrument(activeSeries, baseEventSeries)
      && derivedIntervals.some((interval) => (
        intervalsSemanticallyEquivalent(interval, activeSeries.interval)
      ))
    ) {
      eventSeries = activeSeries;
      eventRange = derivedTargetRangeFromDetail(detail, activeSeries.interval)
        || this.pendingDerivedRange(activeSeries, eventRange)
        || projectContinuousRangeToInterval(eventRange, activeSeries.interval);
    }
    let storageRevisionFloor: StorageRevisionFloor | null = null;
    if (detail.reason === "storage_history_changed") {
      const revision = detail.storage_revision;
      const version = parseMarketVersion(msg.stream_version ?? detail.stream_version, eventSeries);
      if (!version || typeof revision !== "number" || !Number.isSafeInteger(revision) || revision < 0) return true;
      storageRevisionFloor = { epoch: version.epoch, revision };
    }
    this.invalidateBeforePageAvailabilityFromObservation(eventSeries, {
      range: eventRange,
      revision: detail.availability_revision,
      revisionPresent: Object.prototype.hasOwnProperty.call(
        detail,
        "availability_revision",
      ),
    });
    const userVisibleReason = isUserVisibleBackfillReason(detail.reason);
    const pendingBeforePage = this.getPendingBeforePage(eventSeries);
    const isPendingInitial = Boolean(
      pendingInitial && isSameSeries(eventSeries, pendingInitial),
    );
    const isPendingLoadMore = Boolean(pendingBeforePage);

    if (!storageRevisionFloor && isPendingLoadMore && !isPendingInitial) {
      // A completion chunk is only a hint that the owned page may now be
      // readable. Do not fan each chunk out into an exact-range reload plus a
      // second full-page request; the runtime poll is the single validation
      // owner and will perform one non-blocking page probe.
      if (pendingBeforePage) pendingBeforePage.nextPollAt = Date.now();
      return true;
    }

    if (!storageRevisionFloor && isPendingInitial && pendingInitial?.range) {
      const initialRange = {
        start: millisecondsToSeconds(pendingInitial.range.start),
        end: millisecondsToSeconds(pendingInitial.range.end),
      };
      // Initial custom-interval backfills emit one completion per physical
      // base chunk. The exact-range poller already owns verification of the
      // whole requested window, so each completion only makes that poll due.
      // Reloading both the chunk and the full range here turned one 89m cold
      // start into dozens of K-line commits and downstream indicator refreshes.
      if (this.wakePendingGapRepairs(eventSeries, initialRange) > 0) return true;
    }

    if (!userVisibleReason && !isPendingInitial && !isPendingLoadMore) {
      return true;
    }

    const activeRows = getCacheRows(eventSeries) || [];
    const activeCoverage = activeCoverageMsFromRows(activeRows);
    if (storageRevisionFloor && !eventRange) eventRange = activeCoverage ?? pendingInitial?.range ?? null;
    const activeOverlap = intersectRanges(eventRange, activeCoverage);
    if (
      userVisibleReason
      && eventRange
      && activeCoverage
      && !activeOverlap
      && !isPendingInitial
      && !isPendingLoadMore
    ) {
      return true;
    }

    const fetchRange = isPendingInitial && pendingInitial
      ? pendingInitialFetchRange(eventRange, pendingInitial, activeCoverage)
      : pendingBeforePage
        ? pendingLoadMoreFetchRange(eventSeries, eventRange, pendingBeforePage, activeCoverage)
        : activeOverlap;
    if (!fetchRange && !isPendingInitial && pendingBeforePage && eventRange) {
      pendingBeforePage.nextPollAt = Date.now();
      return true;
    }
    const eventKey = this.backfillEventKey(eventSeries, detail, fetchRange, storageRevisionFloor);
    this.backfillRecovery.enqueue(this.seriesKey(eventSeries), {
      series: eventSeries,
      epoch: this.currentEpoch(eventSeries),
      range: fetchRange,
      storageRevisionFloor,
      detail,
      eventKeys: new Set([eventKey]),
      userVisibleReason,
      options: {
        activeSeries,
        loading,
        pendingInitial,
        getPendingInitial,
        getCacheRows,
        getFallbackDays,
        onRecoveryProgress,
        cooldownMs,
        completionMaxAttempts,
      },
    });

    return true;
  }

  async requestBeforePage(
    series: MarketSeries,
    {
      before,
      bars = 500,
      source = "history-before-page",
      signal,
      commit = "active",
      cooldownMs = 3_000,
      pendingCooldownMs = 2_000,
      errorCooldownMs = 3_000,
      indicatorWindowOwner,
    }: RequestBeforePageOptions = {},
  ): Promise<FeedResult> {
    if (this.isBeforePageExhausted(series, before)) {
      const availability = this.getBeforePageAvailability(series);
      this.clearPendingBeforePage(series);
      return {
        data: [],
        rows: [],
        skipped: true,
        reason: "history-exhausted",
        pending: false,
        has_more: false,
        history_state: "exhausted",
        complete: true,
        retryable: false,
        terminal_reason: availability?.terminalReason ?? null,
        availability_revision: availability?.availabilityRevision ?? null,
        retry_at_ms: availability?.retryAtMs ?? null,
      };
    }
    if (this.isBeforePageCoolingDown(series)) {
      return { skipped: true, reason: "cooldown", data: [], rows: [] };
    }
    const leaseKey = this.beforePageKey(series);
    const epoch = this.currentEpoch(series);
    const repairContext = this.repairGenerationContext(series);
    const linkedSignal = linkAbortSignals(signal, repairContext.signal);
    const lease = this.acquireEpochLease(
      this.beforePageFetchInFlight,
      leaseKey,
      epoch,
      repairContext.generation,
    );
    if (!lease) {
      linkedSignal.dispose();
      return { skipped: true, reason: "before-page-inflight", data: [], rows: [] };
    }

    try {
      const result = await this.getBars(series, {
        ...(before === undefined ? {} : { to: before }),
        countBack: bars,
        cacheMode: "prefer-cache",
        source,
        ...(linkedSignal.signal === undefined ? {} : { signal: linkedSignal.signal }),
        commit,
        requestScope: repairContext.requestScope,
        ...(indicatorWindowOwner === undefined ? {} : { indicatorWindowOwner }),
      });
      if (this.currentGapRepairGeneration(series) !== repairContext.generation) {
        return {
          ...result,
          data: [],
          rows: [],
          skipped: true,
          reason: "repair-cancelled",
          pending: false,
          stale: true,
        };
      }
      if (result.stale) return { ...result, pending: false };
      if (result.active === false || !this.shouldCommitActive(series)) {
        this.clearInactivePendingState(series);
        return { ...result, pending: false };
      }
      const rows = result?.data || [];
      const repairPending = isKlineResultRepairPending(result);

      if (repairPending) {
        this.updatePendingBeforePageFromResult(
          series,
          before as EpochSeconds,
          bars,
          result,
          { resetAttempts: this.getPendingBeforePage(series)?.before !== before },
        );
        this.setBeforePageCooldown(series, pendingCooldownMs);
        return { ...result, pending: true };
      }

      this.clearPendingBeforePage(series);
      this.setBeforePageCooldown(series, cooldownMs);
      return { ...result, pending: false, data: rows, rows };
    } catch (error) {
      if (
        isAbortFailure(error, linkedSignal.signal)
        || this.currentGapRepairGeneration(series) !== repairContext.generation
      ) {
        return {
          data: [],
          rows: [],
          skipped: true,
          reason: "repair-cancelled",
          pending: false,
          stale: true,
        };
      }
      this.setBeforePageCooldown(series, errorCooldownMs);
      throw error;
    } finally {
      linkedSignal.dispose();
      this.releaseEpochLease(this.beforePageFetchInFlight, leaseKey, lease);
    }
  }

  async getBars(
    series: MarketSeries,
    {
      from,
      to,
      countBack,
      compositionContract,
      days,
      fallbackDays,
      source = "bars",
      signal,
      commit = "active",
      repair = "async",
      waitMs = 0,
      maxWaitMs,
      intent,
      strict = false,
      requestScope,
      indicatorWindowOwner,
      priority = "foreground",
      cacheMode = "network-only",
    }: GetBarsOptions = {},
  ): Promise<FeedResult> {
    const plan = planBarsFetch({
      from,
      to,
      countBack,
      days,
      ...(fallbackDays === undefined ? {} : { fallbackDays }),
      intervalSeconds: parseIntervalSeconds(series.interval),
    });
    if (plan.type === "range") {
      const result = await this.getRange(series, {
        ...(compositionContract === undefined ? {} : { compositionContract }),
        start: plan.range.start,
        end: plan.range.end,
        repair,
        waitMs,
        strict,
        source,
        ...(signal === undefined ? {} : { signal }),
        commit,
        ...(requestScope === undefined ? {} : { requestScope }),
        ...(indicatorWindowOwner === undefined ? {} : { indicatorWindowOwner }),
        priority,
        cacheMode,
      });
      return { ...result, plan };
    }

    if (plan.type === "before") {
      const result = await this.getBefore(series, {
        ...(compositionContract === undefined ? {} : { compositionContract }),
        before: plan.before,
        bars: plan.bars,
        source,
        ...(signal === undefined ? {} : { signal }),
        commit,
        ...(requestScope === undefined ? {} : { requestScope }),
        ...(maxWaitMs === undefined ? {} : { maxWaitMs }),
        ...(indicatorWindowOwner === undefined ? {} : { indicatorWindowOwner }),
        priority,
        cacheMode,
      });
      return { ...result, plan };
    }

    const result = await this.getHistory(series, {
      ...(compositionContract === undefined ? {} : { compositionContract }),
      days: plan.days,
      countBack: plan.countBack,
      source,
      ...(signal === undefined ? {} : { signal }),
      commit,
      ...(requestScope === undefined ? {} : { requestScope }),
      ...(maxWaitMs === undefined ? {} : { maxWaitMs }),
      ...(intent === undefined ? {} : { intent }),
      ...(indicatorWindowOwner === undefined ? {} : { indicatorWindowOwner }),
      priority,
      cacheMode,
    });
    return { ...result, plan };
  }

  async getRecoveryHistory(
    series: MarketSeries,
    { countBack, source = "ws-reconnect-history" }: { countBack: number; source?: string },
  ): Promise<AppliedKlineResult> {
    const result = await this.getHistory(series, { countBack, source });
    const owner = result.indicatorWindowOwner;
    const epoch = result.indicatorWindowEpoch;
    if (!result.stale && result.active !== false && owner && epoch !== undefined
      && isKlineResultRepairPending(result)) {
      // Reconnection has no initial-load callback to settle this owner. Exact
      // proof is still required even when the returned timestamps look dense.
      this.trackPendingResultRepair(series, result, (settled) => {
        if (!this.isCurrent(series, epoch) || !this.shouldCommitActive(series)
          || !hasVerifiedRangeCoverage(settled)) return;
        this.commitMergedChartData(series.symbol, series.interval, [], {
          source: `${source}-settled`, deferIndicatorWindow: false,
          indicatorWindowOwner: owner, indicatorWindowEpoch: epoch,
        });
      });
    }
    return result;
  }

  async getHistory(
    series: MarketSeries,
    {
      days,
      countBack,
      materializedOnly,
      compositionContract,
      source = "history",
      signal,
      commit = "active",
      requestScope,
      maxWaitMs,
      intent,
      indicatorWindowOwner: requestedIndicatorWindowOwner,
      priority = "foreground",
      cacheMode = "network-only",
    }: GetHistoryOptions = {},
  ): Promise<AppliedKlineResult> {
    if (!this.isSeriesRequestAllowed(series)) return dataPlaneDisabledResult();
    if (!materializedOnly) {
      const required = compositionContract ?? this.historyCompositionContractFor(series);
      if (required === null) {
        materializedOnly = true;
        maxWaitMs = 0;
        intent = "viewport";
      } else compositionContract = required;
    }
    const epoch = this.currentEpoch(series);
    const transportGeneration = this.currentTransportGeneration(series);
    const indicatorWindowOwner = requestedIndicatorWindowOwner || this.indicatorWindowOwner(
      "history",
      series,
      epoch,
      [days, countBack, requestScope, maxWaitMs, intent, ...(materializedOnly ? ["materialized-only"] : []),
        ...(compositionContract !== undefined ? ["composed-history", compositionContract] : [])],
    );
    const transportDemand = this.transportDemandOptions(series);
    const clientContext = this.transportContext(series, epoch, requestScope, priority, `kline-history:${source}`);
    clientContext.cacheMode = cacheMode;
    const realtimeFence = this.beginRealtimeRequest(series);
    return this.runLogicalRequest(
      priority,
      `kline-history:${source}`,
      async () => {
      if (!this.isSeriesRequestAllowed(series)) return dataPlaneDisabledResult();
      const api = await this.resolveApi();
      if (!this.isSeriesRequestAllowed(series)) return dataPlaneDisabledResult();
      const result = await api.fetchKlinesHistory(
        series.symbol,
        series.interval,
        days,
        series.marketType,
        series.exchange,
        {
          clientContext,
          seriesIdentity: series,
          ...(countBack === undefined ? {} : { countBack }),
          ...(materializedOnly === undefined ? {} : { materializedOnly }),
          ...(compositionContract === undefined ? {} : { compositionContract }),
          ...(signal === undefined ? {} : { signal }),
          ...(maxWaitMs === undefined ? {} : { maxWaitMs }),
          ...(intent === undefined ? {} : { intent }),
          ...transportDemand,
        },
      );
      throwIfAborted(signal);
      return this.applyResult(series, { ...result, endpoint: "history" }, {
        epoch,
        source,
        commit,
        mode: "range",
        expectedRealtimeVersion: realtimeFence.version,
        transportGeneration,
        indicatorWindowOwner,
      });
      },
      signal,
    ).finally(() => {
      this.endRealtimeRequest(realtimeFence);
    });
  }

  async getBefore(
    series: MarketSeries,
    {
      before,
      bars = 500,
      compositionContract,
      source = "before",
      signal,
      commit = "active",
      requestScope,
      maxWaitMs,
      indicatorWindowOwner: requestedIndicatorWindowOwner,
      priority = "foreground",
      cacheMode = "network-only",
    }: GetBeforeOptions = {},
  ): Promise<AppliedKlineResult> {
    if (!this.isSeriesRequestAllowed(series)) return dataPlaneDisabledResult();
    const required = compositionContract ?? this.historyCompositionContractFor(series);
    if (required === null) throw new Error("History is unavailable for this interval");
    compositionContract = required;
    const epoch = this.currentEpoch(series);
    const transportGeneration = this.currentTransportGeneration(series);
    const indicatorWindowOwner = requestedIndicatorWindowOwner || this.indicatorWindowOwner(
      "before",
      series,
      epoch,
      [before, bars, requestScope, ...(compositionContract !== undefined ? ["composed-history", compositionContract] : [])],
    );
    const transportDemand = this.transportDemandOptions(series);
    const clientContext = this.transportContext(series, epoch, requestScope, priority, `kline-before:${source}`);
    clientContext.cacheMode = cacheMode;
    const realtimeFence = this.beginRealtimeRequest(series);
    return this.runLogicalRequest(
      priority,
      `kline-before:${source}`,
      async () => {
      if (!this.isSeriesRequestAllowed(series)) return dataPlaneDisabledResult();
      const api = await this.resolveApi();
      if (!this.isSeriesRequestAllowed(series)) return dataPlaneDisabledResult();
      const result = await api.fetchKlinesBefore(
        series.symbol,
        series.interval,
        before,
        bars,
        series.marketType,
        series.exchange,
        {
          clientContext,
          seriesIdentity: series,
          ...(signal === undefined ? {} : { signal }),
          ...(maxWaitMs === undefined ? {} : { maxWaitMs }),
          ...(compositionContract === undefined ? {} : { compositionContract }),
          ...transportDemand,
        },
      );
      throwIfAborted(signal);
      const applied = this.applyResult(series, { ...result, endpoint: "before" }, {
        epoch,
        source,
        commit,
        mode: "range",
        expectedRealtimeVersion: realtimeFence.version,
        transportGeneration,
        indicatorWindowOwner,
      });
      if (!applied.stale) this.updateBeforePageAvailability(series, before, applied);
      return applied;
      },
      signal,
    ).finally(() => {
      this.endRealtimeRequest(realtimeFence);
    });
  }

  async getRange(
    series: MarketSeries,
    {
      start,
      end,
      startSec,
      endSec,
      repair = "async",
      waitMs = 0,
      strict = false,
      source = "range",
      signal,
      commit = "active",
      maxPages = 20,
      requestScope,
      indicatorWindowOwner: requestedIndicatorWindowOwner,
      priority = "foreground",
      cacheMode = "network-only",
      storageRevisionFloor,
      compositionContract,
    }: GetRangeOptions = {},
  ): Promise<FeedResult> {
    const range = normalizeRangeSec({ start, end, startSec, endSec });
    if (!range) {
      return { data: [], rows: [], skipped: true, reason: "invalid-range" };
    }
    if (!this.isSeriesRequestAllowed(series)) return dataPlaneDisabledResult();
    const required = compositionContract ?? this.historyCompositionContractFor(series);
    if (required === null) throw new Error("History is unavailable for this interval");
    compositionContract = required;
    const epoch = this.currentEpoch(series);
    const transportGeneration = this.currentTransportGeneration(series);
    const indicatorWindowOwner = requestedIndicatorWindowOwner || this.indicatorWindowOwner(
      "range",
      series,
      epoch,
      [range.start, range.end, requestScope, ...(compositionContract !== undefined ? ["composed-history", compositionContract] : [])],
    );
    const transportDemand = this.transportDemandOptions(series);
    const clientContext = this.transportContext(series, epoch, requestScope, priority, `kline-range:${source}`);
    clientContext.cacheMode = cacheMode;
    const realtimeFence = this.beginRealtimeRequest(series);
    return this.runLogicalRequest(
      priority,
      `kline-range:${source}`,
      async () => {
      if (!this.isSeriesRequestAllowed(series)) return dataPlaneDisabledResult();
      const api = await this.resolveApi();
      const pages: AppliedKlineResult[] = [];
      const combinedByTime = new Map<EpochSeconds, KlineBar>();
      const pageLimit = Math.max(1, Math.floor(Number(maxPages) || 1));
      let pageEnd = range.end;
      let finalResult: AppliedKlineResult | null = null;
      let paginationStopReason: FeedResult["pagination_stop_reason"];

      for (let page = 0; page < pageLimit && pageEnd >= range.start; page += 1) {
        if (!this.isSeriesRequestAllowed(series)) return dataPlaneDisabledResult();
        throwIfAborted(signal);
        const result = await api.fetchKlinesRange(
          series.symbol,
          series.interval,
          range.start,
          pageEnd,
          series.marketType,
          series.exchange,
          {
            clientContext,
            seriesIdentity: series,
            repair,
            waitMs,
            strict,
            ...(storageRevisionFloor ? { storageRevisionFloor } : {}),
            ...(compositionContract === undefined ? {} : { compositionContract }),
            ...(signal === undefined ? {} : { signal }),
            ...transportDemand,
          },
        );
        throwIfAborted(signal);
        if (storageRevisionFloor && !meetsStorageRevisionFloor(result, series, storageRevisionFloor)) {
          return { data: [], rows: [], reason: "storage-revision-pending",
            history_state: "pending", complete: false, retryable: true } satisfies FeedResult;
        }
        const applied = this.applyResult(series, { ...result, endpoint: "range" }, {
          epoch,
          source,
          commit,
          mode: "range",
          expectedRealtimeVersion: realtimeFence.version,
          transportGeneration,
          indicatorWindowOwner,
        });
        finalResult = applied;
        pages.push(applied);
        for (const row of rowsFromResult(applied)) {
          if (row?.time != null) combinedByTime.set(row.time, row);
        }
        if (applied.stale || !result.truncated) break;
        if (page + 1 >= pageLimit) {
          paginationStopReason = "cap";
          break;
        }
        if (result.next_end_ms == null) {
          paginationStopReason = "missing-cursor";
          break;
        }
        const nextEndMs = toEpochMilliseconds(result.next_end_ms);
        const nextEnd = nextEndMs == null ? null : millisecondsToSeconds(nextEndMs);
        if (nextEnd == null || nextEnd >= pageEnd) {
          paginationStopReason = "stalled-cursor";
          break;
        }
        if (nextEnd < range.start) break;
        pageEnd = nextEnd;
      }

      const combinedRows = Array.from(combinedByTime.values())
        .sort((left, right) => left.time - right.time);
      const combinedMissing = mergeStructuredRanges(
        pages.flatMap((page) => missingRanges(page)),
      );
      const combinedExcluded = mergeStructuredRanges(
        pages.flatMap((page) => page.excluded_ranges || []),
      );
      const incompletePagination = paginationStopReason !== undefined;
      const pageHasRealPendingWork = (page: AppliedKlineResult): boolean => {
        if (missingRanges(page).length > 0) return true;
        // A capped page may advertise complete=false / pending solely because
        // its original request extended beyond this cursor. Once all cursors
        // are consumed, that is pagination metadata rather than repair work.
        if (page.truncated) return false;
        return isKlineResultRepairPending({ ...page, truncated: false });
      };
      const semanticPending = pages.some(pageHasRealPendingWork);
      const anyVerifiedFalse = pages.some((page) => (
        page.verified_contiguous === false
        && (!page.truncated || missingRanges(page).length > 0)
      ));
      const allExplicitlyVerified = pages.length > 0
        && pages.every((page) => (
          page.verified_contiguous === true
          || (page.truncated && missingRanges(page).length === 0)
        ));
      const combinedAllRowsFinal = pages.length > 0
        && pages.every((page) => page.all_rows_final === true);
      const combinedHasTailGap = pages.some((page) => page.has_tail_gap === true)
        ? true
        : pages.length > 0 && pages.every((page) => page.has_tail_gap === false)
          ? false
          : undefined;
      const verifiedContiguous = incompletePagination || combinedMissing.length > 0 || anyVerifiedFalse
        ? false
        : (allExplicitlyVerified ? true : finalResult?.verified_contiguous);
      const pending = incompletePagination || semanticPending || verifiedContiguous === false;
      // Incomplete coverage is not permission to retry an unavailable source.
      // Preserve the blocking page's availability verdict through aggregation;
      // the consumer still retains its unresolved coverage obligation.
      const unavailablePage = !incompletePagination
        ? pages.find((page) => recoveryRetryDecision(page, Date.now()) !== null)
        : undefined;
      const combinedResult: FeedResult = {
        ...(finalResult || {}),
        data: combinedRows,
        rows: combinedRows,
        pages,
        pageCount: pages.length,
        start_ms: secondsToMilliseconds(range.start),
        end_ms: secondsToMilliseconds(range.end),
        all_rows_final: combinedAllRowsFinal,
        ...(combinedHasTailGap === undefined ? {} : { has_tail_gap: combinedHasTailGap }),
        truncated: incompletePagination,
        ...(paginationStopReason === undefined ? {} : { pagination_stop_reason: paginationStopReason }),
        ...(combinedMissing.length === 0 ? {} : { missing_ranges: combinedMissing }),
        ...(combinedExcluded.length === 0 ? {} : { excluded_ranges: combinedExcluded }),
        ...(verifiedContiguous === undefined ? {} : { verified_contiguous: verifiedContiguous }),
        ...(pending ? {
          complete: false,
          retryable: unavailablePage || paginationStopReason === "missing-cursor"
            || paginationStopReason === "stalled-cursor"
            ? false
            : true,
          history_state: unavailablePage?.history_state ?? "pending" as const,
          ...(unavailablePage ? {
            terminal_reason: unavailablePage.terminal_reason,
            retry_at_ms: unavailablePage.retry_at_ms,
          } : {}),
          ...(paginationStopReason === "missing-cursor"
            || paginationStopReason === "stalled-cursor"
            ? { terminal_reason: `pagination_${paginationStopReason}` }
            : {}),
        } : {}),
        ...(finalResult?.plan === undefined ? {} : { plan: finalResult.plan }),
        indicatorWindowOwner,
        indicatorWindowEpoch: epoch,
      };
      if (combinedHasTailGap === undefined) {
        // Do not inherit the final page's verdict when any earlier page was
        // silent. Undefined remains compatible with legacy range responses,
        // while the explicit capped-parent proof still fails closed.
        delete combinedResult.has_tail_gap;
      }
      const terminalPagination = paginationStopReason === "missing-cursor"
        || paginationStopReason === "stalled-cursor";
      if (
        terminalPagination
        && this.isCurrent(series, epoch)
        && transportGeneration === this.currentTransportGeneration(series)
        && (commit === "always" || (commit === "active" && this.shouldCommitActive(series)))
      ) {
        this.commitMergedChartData(series.symbol, series.interval, [], {
          source,
          deferIndicatorWindow: false,
          indicatorWindowOwner,
          indicatorWindowEpoch: epoch,
        });
      }
      combinedResult.endpoint = "range";
      combinedResult.quality = assessKlineQuality(combinedResult, "range");
      if ((commit === "active" || commit === "always")
          && !combinedResult.stale && this.isCurrent(series, epoch)
          && transportGeneration === this.currentTransportGeneration(series) && this.shouldCommitActive(series)) {
        this.resolveVerifiedPendingGapRepairs(series, range, combinedResult, true);
      }
      return combinedResult;
      },
      signal,
    ).finally(() => {
      this.endRealtimeRequest(realtimeFence);
    });
  }

  async getLatest(
    series: MarketSeries,
    {
      limit = 2,
      source = "latest",
      apiSource = "",
      signal,
      commit = "patch-active",
      priority = "foreground",
      repair = "none",
      waitMs,
    }: GetLatestOptions = {},
  ): Promise<AppliedKlineResult> {
    if (!this.isSeriesRequestAllowed(series)) return dataPlaneDisabledResult();
    const epoch = this.currentEpoch(series);
    const transportGeneration = this.currentTransportGeneration(series);
    const transportDemand = this.transportDemandOptions(series);
    const clientContext = this.transportContext(series, epoch, undefined, priority, `kline-latest:${source}`);
    const realtimeFence = this.beginRealtimeRequest(series);
    return this.runLogicalRequest(
      priority,
      `kline-latest:${source}`,
      async () => {
      if (!this.isSeriesRequestAllowed(series)) return dataPlaneDisabledResult();
      const api = await this.resolveApi();
      if (!this.isSeriesRequestAllowed(series)) return dataPlaneDisabledResult();
      const result = await api.fetchLatestKlines(
        series.symbol,
        series.interval,
        limit,
        series.marketType,
        series.exchange,
        apiSource,
        {
          clientContext,
          seriesIdentity: series,
          ...(signal === undefined ? {} : { signal }),
          repair,
          ...(waitMs === undefined ? {} : { waitMs }),
          ...transportDemand,
        },
      );
      throwIfAborted(signal);
      return this.applyResult(series, { ...result, endpoint: "latest" }, {
        epoch,
        source,
        commit,
        mode: "tick",
        expectedRealtimeVersion: realtimeFence.version,
        transportGeneration,
      });
      },
      signal,
    ).finally(() => {
      this.endRealtimeRequest(realtimeFence);
    });
  }

  applyResult(
    series: MarketSeries,
    result: KlineFetchResult,
    {
      epoch,
      transportGeneration,
      source,
      commit,
      mode,
      expectedRealtimeVersion,
      indicatorWindowOwner,
    }: ApplyResultOptions,
  ): AppliedKlineResult {
    const endpoint = result.endpoint === "before" || result.endpoint === "range" || result.endpoint === "latest"
      ? result.endpoint : "history";
    let quality = assessKlineQuality(result, endpoint);
    result = { ...result, quality };
    const rawRows = rowsFromResult(result);
    const active = this.shouldCommitActive(series);
    if (!this.isCurrent(series, epoch)
        || (transportGeneration !== undefined && transportGeneration !== this.currentTransportGeneration(series))) {
      return {
        ...result,
        data: rawRows,
        rows: rawRows,
        committed: false,
        stale: true,
        active,
        ...(indicatorWindowOwner ? { indicatorWindowOwner, indicatorWindowEpoch: epoch } : {}),
      };
    }
    const rows = this.reconcileRealtimeRows(
      series,
      result,
      rawRows,
      expectedRealtimeVersion,
    );

    quality = assessKlineQuality({ ...result, data: rows }, endpoint);
    result = { ...result, quality };
    this.invalidateBeforePageAvailabilityFromObservation(series, {
      rows,
      revision: result.availability_revision,
      revisionPresent: Object.prototype.hasOwnProperty.call(
        result,
        "availability_revision",
      ),
    });
    this.recordExcludedRanges(series, result);

    if (rows.length > 0) {
      if (commit === "always" || (commit === "active" && active)) {
        this.commitMergedChartData(series.symbol, series.interval, rows, {
          source,
          quality,
          deferIndicatorWindow: isKlineResultRepairPending(result),
          ...(indicatorWindowOwner ? { indicatorWindowOwner, indicatorWindowEpoch: epoch } : {}),
        });
        return {
          ...result,
          data: rows,
          rows,
          committed: true,
          stale: false,
          active,
          ...(indicatorWindowOwner ? { indicatorWindowOwner, indicatorWindowEpoch: epoch } : {}),
        };
      }
      if (commit === "patch-active" && active) {
        this.commitPatchedChartData(series.symbol, series.interval, rows, {
          seedIfEmpty: true,
          source,
          quality,
        });
        return { ...result, data: rows, rows, committed: true, stale: false, active };
      }
      if (commit === "none") {
        // Snapshot callers own an atomic replacement and must not mutate the
        // active/cache window before they have revalidated session ownership.
      } else if (commit === "patch-cache") {
        for (const row of rows) {
          this.patchCacheTick(series.symbol, series.interval, row, {
            marketType: series.marketType,
            exchange: series.exchange,
          quality,
          });
        }
      } else {
        this.mergeCacheData(series.symbol, series.interval, rows, {
          marketType: series.marketType,
          exchange: series.exchange,
          quality,
        });
      }
    }

    if (
      rows.length === 0
      && (commit === "always" || (commit === "active" && active))
      && !isKlineResultRepairPending(result)
      && (
        result.complete === true
        || result.retryable === false
        || result.history_state === "ready"
        || result.history_state === "exhausted"
      )
    ) {
      // A terminal/settled probe may legitimately contain no new rows. Give
      // the chart owner a chance to publish (or discard) indicator deltas that
      // were staged by earlier partial commits for this exact series.
      this.commitMergedChartData(series.symbol, series.interval, [], {
        source,
        quality,
        deferIndicatorWindow: false,
        ...(indicatorWindowOwner ? { indicatorWindowOwner, indicatorWindowEpoch: epoch } : {}),
      });
    }

    return {
      ...result,
      data: rows,
      rows,
      committed: false,
      stale: false,
      active,
      mode,
      ...(indicatorWindowOwner ? { indicatorWindowOwner, indicatorWindowEpoch: epoch } : {}),
    };
  }
}
