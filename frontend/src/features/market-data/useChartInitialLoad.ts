import { t } from "../../i18n/index.js";
import { validateKlineDomain } from "../../utils/klineDomainPolicy.js";
import { assessKlineQuality, isKlineTailFresh } from "./quality/klineQualityPolicy.js";
import { useCallback, useEffect, useRef } from "react";
import type { Dispatch, MutableRefObject, SetStateAction } from "react";
import { markPerf, recordPerfEvent } from "../../runtime/performance/perfMarks.js";
import {
  intervalsSemanticallyEquivalent,
  type IntervalString,
} from "../../utils/intervals.js";
import type { ExchangeId, MarketType, SymbolCode } from "../../utils/symbolKey.js";
import type { InitialRowsResolution } from "./manager/initialMarketRows.js";
import type {
  CommitChartData,
  FeedCommitMeta,
  FeedResult,
  KlineFetchResult,
  PendingInitialSeries,
} from "./klineContracts.js";
import type {
  CachedChartDataActivation,
  KlineBar,
  TimeRangeSec,
} from "./marketDataTypes.js";
import { numericRange } from "./rangeRuntime.js";
import {
  isKlineResultRepairPending,
  type SeriesDataFeed,
} from "./feed/seriesDataFeed.js";
import {
  initialRepairRetryMode,
  reconcileInitialRepairRetry,
} from "./feed/initialRepairRetryPolicy.js";
import { planTargetBarRequest } from "./intervalRequestBudget.js";
import { planComposedHistoryPage, type ComposedHistoryCapability } from "./composedHistoryAdmission.js";
import type { KlineSeriesIdentityInput } from "./klineSeriesIdentity.js";

const INITIAL_BACKFILL_RETRY_MS = 3_000;
const INITIAL_BACKFILL_TIMEOUT_MS = 10_000;
const INITIAL_BACKFILL_MAX_WAIT_MS = 60_000;
export const INITIAL_HISTORY_COUNT_BACK = 1_500;
export const INITIAL_VIEWPORT_COUNT_BACK = 500;
export const STAGED_INITIAL_VIEWPORT_COUNT_BACK = 128;
// A 4x4 Cell is only about 300 CSS px wide at the release viewport. 128 bars
// preserves enough context for the shipped MA/RSI/SMA fixtures, then the
// focused Cell uses the existing serialized hydration lane to reach 1,500.
// At the 1,920 px release viewport a 4x4 plot is about 320 CSS pixels wide.
// Sixty-four bars cover it at roughly 5 px/bar; the active cell still hydrates
// to the normal 1,500-bar history after first paint.
export const DENSE_WORKSPACE_VIEWPORT_COUNT_BACK = 64;
export const DENSE_WORKSPACE_CELL_THRESHOLD = 8;

export function shouldEnableWorkspaceIntervalPrefetch(cellCount: number): boolean {
  return Math.max(0, Math.floor(Number(cellCount) || 0)) < DENSE_WORKSPACE_CELL_THRESHOLD;
}
/**
 * The first viewport request is a non-blocking storage probe. A populated
 * page can paint immediately without occupying one of the browser's limited
 * HTTP/1.1 connection slots while a tail repair runs. Empty/pending results
 * enter the existing bounded retry path below, where the long-poll budget is
 * useful for cold backfill.
 */
export const INITIAL_VIEWPORT_PROBE_WAIT_MS = 0;
export const INITIAL_VIEWPORT_MAX_WAIT_MS = 1_500;
export const INITIAL_HISTORY_SOURCE_ROW_BUDGET = 20_000;
export const WARM_CACHE_REVALIDATE_TTL_MS = 60_000;

type ResolveInitialRows = (
  symbol: SymbolCode,
  interval: IntervalString,
  marketType: MarketType,
  exchange: ExchangeId,
) => InitialRowsResolution | null | undefined;

type ReplaceChartData = (
  symbol: SymbolCode,
  interval: IntervalString,
  rows: KlineBar[],
  meta?: { cache?: boolean; source?: string },
) => void;

type ActivateCachedChartData = (
  symbol: SymbolCode,
  interval: IntervalString,
  meta?: { source?: string },
) => CachedChartDataActivation | null;

export function canUseWarmCacheWithoutImmediateRevalidation(
  activation: Pick<
    CachedChartDataActivation,
    | "coverage"
    | "historyComplete"
    | "historyRepairPending"
    | "historyValidatedCountBack"
    | "lastTailUpdatedMs"
    | "lastValidatedMs"
    | "rightTruncated"
    | "rows"
  > | null | undefined,
  requiredCountBack: number,
  nowMs = Date.now(),
): boolean {
  if (!activation || !Array.isArray(activation.rows) || activation.rows.length === 0) return false;
  if (!activation.historyComplete || activation.historyRepairPending) return false;
  if (activation.rightTruncated || (activation.coverage?.gaps?.length || 0) > 0) return false;
  const validatedCountBack = Number(activation.historyValidatedCountBack);
  const targetCountBack = Number(requiredCountBack);
  if (
    !Number.isSafeInteger(validatedCountBack)
    || !Number.isSafeInteger(targetCountBack)
    || targetCountBack <= 0
    || validatedCountBack < targetCountBack
  ) return false;
  const lastValidatedMs = activation.lastValidatedMs == null
    ? Number.NEGATIVE_INFINITY
    : Number(activation.lastValidatedMs);
  const lastTailUpdatedMs = activation.lastTailUpdatedMs == null
    ? Number.NEGATIVE_INFINITY
    : Number(activation.lastTailUpdatedMs);
  const freshnessMs = Math.max(
    Number.isFinite(lastValidatedMs) ? lastValidatedMs : Number.NEGATIVE_INFINITY,
    Number.isFinite(lastTailUpdatedMs) ? lastTailUpdatedMs : Number.NEGATIVE_INFINITY,
  );
  const currentMs = Number(nowMs);
  if (!Number.isFinite(freshnessMs) || !Number.isFinite(currentMs)) return false;
  const ageMs = currentMs - freshnessMs;
  return ageMs >= 0 && ageMs <= WARM_CACHE_REVALIDATE_TTL_MS;
}

function isSuppressedShortPage(result: KlineFetchResult | null | undefined, countBack: number): boolean {
  return result?.terminal_reason === "gap_ledger_failed"
    && (result.data?.length ?? 0) < countBack;
}

export function initialHistoryCacheProof(
  result: KlineFetchResult | null | undefined,
  validatedCountBack: number,
): Pick<
  FeedCommitMeta,
  "historyComplete" | "historyRepairPending" | "historyValidatedCountBack"
> {
  // The available suffix may be verified even though failed older buckets
  // are excluded until the server deadline. It cannot certify the whole page.
  const explicitlyComplete = !isSuppressedShortPage(result, validatedCountBack)
    && assessKlineQuality(result, result?.endpoint ?? "history").complete;
  return {
    historyComplete: explicitlyComplete,
    historyRepairPending: !explicitlyComplete && isKlineResultRepairPending(result),
    historyValidatedCountBack: explicitlyComplete
      ? Math.max(0, Math.floor(Number(validatedCountBack) || 0))
      : null,
  };
}

export function canFinalizePendingInitialHistory(
  pendingInitial: PendingInitialSeries,
  result: KlineFetchResult | null | undefined,
): boolean {
  const pendingRange = pendingInitial.range;
  const resultRange = numericRange(result?.start_ms, result?.end_ms);
  if (
    !pendingRange
    || !resultRange
    || resultRange.start > pendingRange.start
    || resultRange.end < pendingRange.end
  ) return false;
  return initialHistoryCacheProof(
    result,
    Number(pendingInitial.countBack) || 0,
  ).historyComplete === true;
}

export type LoadChartData = (
  symbol: SymbolCode,
  interval: IntervalString,
  marketType?: MarketType,
  exchange?: ExchangeId,
) => Promise<void>;

export interface UseChartInitialLoadOptions {
  enabled: boolean;
  exchange: ExchangeId;
  marketType: MarketType;
  seriesIdentity?: KlineSeriesIdentityInput;
  nativeIntervalValues: readonly IntervalString[];
  tradeCandlesAvailable?: boolean;
  historyComposition?: ComposedHistoryCapability | null;
  initialViewportCountBackCap?: number;
  sharedCacheOwnsHealth?: boolean;
  getFromCache(symbol: SymbolCode, interval: IntervalString): KlineBar[];
  resolveInitialRows?: ResolveInitialRows | null;
  seriesDataFeed: SeriesDataFeed;
  activateCachedChartData: ActivateCachedChartData;
  detachActiveChartData(symbol: SymbolCode, interval: IntervalString, source?: string): void;
  replaceChartData: ReplaceChartData;
  markChartDataTransition(symbol: SymbolCode, interval: IntervalString, reason: string): void;
  commitMergedChartData: CommitChartData;
  commitPatchedChartData: CommitChartData;
  pendingInitialHistoryRef: MutableRefObject<PendingInitialSeries | null>;
  setInitialHistoryPending: Dispatch<SetStateAction<boolean>>;
  updateLastPrice(candidate: KlineBar, interval: IntervalString): void;
  setConnectionStatus: Dispatch<SetStateAction<string>>;
  setLoading: Dispatch<SetStateAction<boolean>>;
  setError: Dispatch<SetStateAction<unknown | null>>;
  setLoadingMoreLeft: Dispatch<SetStateAction<boolean>>;
  setHasMoreLeft: Dispatch<SetStateAction<boolean>>;
  setCrosshairData(value: null): void;
  setDataSource: Dispatch<SetStateAction<string | null>>;
}

export function shouldRequestInitialLatest(
  interval: IntervalString,
  nativeIntervalValues: readonly IntervalString[],
): boolean {
  return nativeIntervalValues.some((nativeInterval) => (
    intervalsSemanticallyEquivalent(interval, nativeInterval)
  ));
}

export interface InitialLoadReadiness {
  initialPaintReady: boolean;
  tailFresh: boolean;
}

/**
 * Decide whether the bounded native-interval tail request is still useful
 * after the non-blocking history probe. Rendering old storage rows and proving
 * that the right edge is current are separate readiness states: a renderable
 * page must not suppress the tail fast path while its repair is pending.
 */
export function shouldRequestInitialLatestForReadiness(
  interval: IntervalString,
  nativeIntervalValues: readonly IntervalString[],
  readiness: InitialLoadReadiness,
): boolean {
  return shouldRequestInitialLatest(interval, nativeIntervalValues)
    && !readiness.tailFresh;
}

export function isInitialHistoryTailFresh(
  result: KlineFetchResult | null | undefined,
): boolean {
  return isKlineTailFresh(result);
}

export function canCommitInitialFeedResult({
  aborted = false,
  active = false,
  currentEpoch = -1,
  expectedEpoch = -1,
  resultActive = true,
  stale = false,
}: {
  aborted?: boolean;
  active?: boolean;
  currentEpoch?: number;
  expectedEpoch?: number;
  resultActive?: boolean;
  stale?: boolean;
} = {}): boolean {
  return !aborted
    && active
    && resultActive !== false
    && !stale
    && currentEpoch === expectedEpoch;
}

export function planInitialHistoryCountBack(
  interval: IntervalString,
  nativeIntervalValues: readonly IntervalString[],
  tradeCandlesAvailable = false,
  historyComposition?: ComposedHistoryCapability | null,
): number {
  const admission = planInitialHistoryAdmission(interval, nativeIntervalValues, tradeCandlesAvailable, historyComposition);
  return admission.materializedOnly ? 0 : admission.historyCountBack;
}

function initialTargetPlan(interval: IntervalString, nativeIntervalValues: readonly IntervalString[],
  tradeCandlesAvailable: boolean) {
  return planTargetBarRequest({
    desiredTargetBars: INITIAL_HISTORY_COUNT_BACK,
    interval,
    nativeIntervals: nativeIntervalValues,
    tradeCandlesAvailable,
    sourceRowBudget: INITIAL_HISTORY_SOURCE_ROW_BUDGET,
  });
}

export function planInitialViewportCountBack(
  interval: IntervalString,
  nativeIntervalValues: readonly IntervalString[],
  tradeCandlesAvailable = false,
  historyComposition?: ComposedHistoryCapability | null,
): number {
  const admission = planInitialHistoryAdmission(interval, nativeIntervalValues, tradeCandlesAvailable, historyComposition);
  // Materialized probes cannot start the source-backed hydration lane.
  return admission.materializedOnly ? 0 : admission.viewportCountBack;
}

export function planInitialHistoryAdmission(
  interval: IntervalString,
  nativeIntervalValues: readonly IntervalString[],
  tradeCandlesAvailable = false,
  historyComposition?: ComposedHistoryCapability | null,
): { historyCountBack: number; viewportCountBack: number; materializedOnly: boolean; compositionContract?: string } {
  const plan = initialTargetPlan(interval, nativeIntervalValues, tradeCandlesAvailable);
  if (plan.blockedReason === null && plan.targetBars === 0) {
    const composed = planComposedHistoryPage(interval, historyComposition, INITIAL_HISTORY_COUNT_BACK,
      INITIAL_HISTORY_SOURCE_ROW_BUDGET);
    if (composed) return { historyCountBack: composed.targetBars,
      viewportCountBack: Math.min(STAGED_INITIAL_VIEWPORT_COUNT_BACK, composed.targetBars),
      materializedOnly: false, compositionContract: composed.compositionContract };
  }
  // Only a resolved route that exceeds the source budget may use this escape
  // hatch. It permits a bounded target read, never a larger base-history read.
  const materializedOnly = plan.blockedReason === null && plan.targetBars === 0;
  const historyCountBack = materializedOnly ? INITIAL_VIEWPORT_COUNT_BACK : plan.targetBars;
  // Stage regular low-fanout derived periods and multi-day native periods.
  // Keep expensive irregular intervals on their existing budgeted admission.
  const staged = !materializedOnly && plan.blockedReason === null && (
    (plan.derived && plan.sourceFactor > 1 && plan.sourceFactor <= 5)
    || /^[2-5]d$/.test(interval)
  );
  return {
    historyCountBack,
    viewportCountBack: Math.min(
      staged ? STAGED_INITIAL_VIEWPORT_COUNT_BACK : INITIAL_VIEWPORT_COUNT_BACK,
      historyCountBack,
    ),
    materializedOnly,
  };
}

export function initialViewportCountBackCapForCellCount(
  visibleCellCount: number,
): number | undefined {
  return Number.isFinite(visibleCellCount)
    && Math.floor(visibleCellCount) >= DENSE_WORKSPACE_CELL_THRESHOLD
    ? DENSE_WORKSPACE_VIEWPORT_COUNT_BACK
    : undefined;
}

/**
 * Release the indicator-window owner created by the original initial-history
 * request. Exact gap polling intentionally owns a separate token, so settling
 * the child repair does not by itself release this parent lifecycle.
 *
 * The caller must first prove that the pending initial request still belongs
 * to the active session. An empty commit is enough: the chart window buffer
 * publishes the staged union and flips `indicatorWindowDeferred` to false
 * without replacing the partially rendered K-lines.
 */
export function releasePendingInitialIndicatorWindow(
  commitMergedChartData: CommitChartData,
  pendingInitial: PendingInitialSeries,
  source: string,
  settledResult?: KlineFetchResult | null,
): boolean {
  const owner = String(pendingInitial.indicatorWindowOwner || "").trim();
  const settledProof = source === "initial-history-settled"
    && canFinalizePendingInitialHistory(pendingInitial, settledResult)
    ? initialHistoryCacheProof(settledResult, Number(pendingInitial.countBack) || 0)
    : null;
  const historyProof = source === "initial-history-settled"
    ? settledProof?.historyComplete === true
      ? settledProof
      : {
          // All tracked children may be gone while their combined quality
          // proof is still incomplete. Release rendering ownership, but do not
          // promote one child (or an unproven aggregate) to the full countBack.
          historyComplete: false,
          historyRepairPending: false,
          historyValidatedCountBack: null,
        }
    : source === "initial-history-terminal"
      ? {
          historyComplete: false,
          historyRepairPending: false,
          historyValidatedCountBack: null,
        }
      : {};
  if (!owner && Object.keys(historyProof).length === 0) return false;
  commitMergedChartData(
    pendingInitial.symbol,
    pendingInitial.interval,
    [],
    {
      source,
      ...(settledResult?.quality ? { quality: settledResult.quality } : {}),
      deferIndicatorWindow: false,
      ...(owner ? { indicatorWindowOwner: owner, indicatorWindowEpoch: pendingInitial.indicatorWindowEpoch } : {}),
      ...historyProof,
    },
  );
  return Boolean(owner);
}

export function useChartInitialLoad({
  sharedCacheOwnsHealth = false,
  enabled,
  exchange,
  marketType,
  seriesIdentity,
  nativeIntervalValues,
  tradeCandlesAvailable = false,
  historyComposition,
  initialViewportCountBackCap,
  getFromCache,
  resolveInitialRows,
  seriesDataFeed,
  activateCachedChartData,
  detachActiveChartData,
  replaceChartData,
  markChartDataTransition,
  commitMergedChartData,
  commitPatchedChartData,
  pendingInitialHistoryRef,
  setInitialHistoryPending,
  updateLastPrice,
  setConnectionStatus,
  setLoading,
  setError,
  setLoadingMoreLeft,
  setHasMoreLeft,
  setCrosshairData,
  setDataSource,
}: UseChartInitialLoadOptions): LoadChartData {
  const abortRef = useRef<AbortController | null>(null);

  useEffect(() => {
    if (!enabled) {
      abortRef.current?.abort();
      abortRef.current = null;
      return undefined;
    }
    return () => {
      abortRef.current?.abort();
      abortRef.current = null;
    };
  }, [enabled]);

  return useCallback(async (
    sym: SymbolCode,
    intv: IntervalString,
    mt: MarketType = marketType,
    ex: ExchangeId = exchange,
  ) => {
    if (!enabled) return;
    markPerf("chart.initialLoad.start", { exchange: ex, marketType: mt, symbol: sym, interval: intv });
    if (abortRef.current) abortRef.current.abort();
    const controller = new AbortController();
    abortRef.current = controller;
    setInitialHistoryPending(true);

    const initialRows = resolveInitialRows?.(sym, intv, mt, ex) || {
      rows: getFromCache(sym, intv),
      tier: undefined,
      source: "memory-cache-hit",
      needsRepair: false,
    };
    // Shared seeds are provisional inputs too. Do not derive a quote
    // or warm-cache shortcut from a row the owned writer would quarantine.
    const cached = initialRows.rows?.every((row) => !validateKlineDomain(row)) ? initialRows.rows : [];
    const hasCacheHit = cached && cached.length > 0;
    let initialPaintReady = false;
    let tailFresh = false;
    let initialRetryStarted = false;
    // Retain the latest failed history request for the terminal diagnostic.
    // A later valid response (even empty) supersedes an earlier transport error.
    let lastHistoryFailure: unknown = null;
    let stopInitialHistoryRetry: (() => void) | null = null;
    let deferredRetry: ReturnType<typeof setTimeout> | null = null;
    let lastRetriedDeadline = 0;
    let trackedInitialRepairRange: TimeRangeSec | null = null;
    let ownedPendingInitial: PendingInitialSeries | null = null;
    let warmActivation: CachedChartDataActivation | null = null;
    const markInitialDataShown = () => {
      initialPaintReady = true;
    };

    if (hasCacheHit) {
      warmActivation = initialRows.tier === "market-data-memory"
        ? activateCachedChartData(sym, intv, {
            source: initialRows.source || "memory-cache-hit",
          })
        : null;
      const displayedRows = warmActivation?.rows || cached;
      if (!warmActivation) {
        replaceChartData(sym, intv, displayedRows, {
          cache: initialRows.tier === "shared-market",
          source: initialRows.source || "memory-cache-hit",
        });
      }
      const cachedLatest = displayedRows.at(-1);
      // A cached history viewport can end days before the live market.
      if (cachedLatest && !warmActivation?.rightTruncated) updateLastPrice(cachedLatest, intv);
      setConnectionStatus(initialRows.needsRepair ? "loading" : "connected");
      setDataSource(initialRows.source || "memory-cache-hit");
      setLoading(false);
      setError(null);
      markInitialDataShown();
    } else {
      markChartDataTransition(sym, intv, "load-start-optimistic");
      detachActiveChartData(sym, intv, "load-start-cold-detach");
      setLoading(true);
      setError(null);
      setConnectionStatus("loading");
    }

    setLoadingMoreLeft(false);
    setHasMoreLeft(true);
    setCrosshairData(null);
    pendingInitialHistoryRef.current = null;

    const series = {
      exchange: ex,
      marketType: mt,
      symbol: sym,
      interval: intv,
      ...(ex === exchange && mt === marketType ? seriesIdentity : {}),
    };
    const initialAdmission = planInitialHistoryAdmission(intv, nativeIntervalValues, tradeCandlesAvailable,
      ex === exchange && mt === marketType ? historyComposition : null);
    const initialHistoryCountBack = initialAdmission.historyCountBack;
    const plannedViewportCountBack = initialAdmission.viewportCountBack;
    const initialViewportCountBack = initialViewportCountBackCap == null
      ? plannedViewportCountBack
      : Math.min(
          plannedViewportCountBack,
          Math.max(1, Math.floor(initialViewportCountBackCap)),
        );
    const initialEpoch = seriesDataFeed.beginEpoch(series);
    controller.signal.addEventListener("abort", () => {
      clearDeferredRetry();
      seriesDataFeed.cancelSeriesRepairs(series);
      trackedInitialRepairRange = null;
      setInitialHistoryPending(false);
    }, { once: true });
    if (!sharedCacheOwnsHealth && canUseWarmCacheWithoutImmediateRevalidation(
      warmActivation,
      initialHistoryCountBack,
    )) {
      markPerf("chart.initialLoad.warmActivation", {
        exchange: ex,
        marketType: mt,
        symbol: sym,
        interval: intv,
        bars: warmActivation?.rows.length || 0,
        revision: warmActivation?.revision ?? null,
      });
      setInitialHistoryPending(false);
      return;
    }
    if (initialViewportCountBack <= 0) {
      setInitialHistoryPending(false);
      setHasMoreLeft(false);
      setLoading(false);
      if (!hasCacheHit) {
        setConnectionStatus("disconnected");
        setError(new Error(`K-line interval ${intv} exceeds the safe source-history budget`));
      }
      return;
    }

    function ownsInitialResult(result: FeedResult | null | undefined): boolean {
      return canCommitInitialFeedResult({
        aborted: controller.signal.aborted,
        active: seriesDataFeed.shouldCommitActive(series),
        currentEpoch: seriesDataFeed.currentEpoch(series),
        expectedEpoch: initialEpoch,
        resultActive: result?.active !== false,
        stale: result?.stale === true,
      });
    }

    function relinquishInitialOwnership(): void {
      if (controller.signal.aborted) return;
      clearDeferredRetry();
      stopInitialHistoryRetry?.();
      seriesDataFeed.clearPendingResultRepair(series, trackedInitialRepairRange);
      trackedInitialRepairRange = null;
      if (
        ownedPendingInitial
        && pendingInitialHistoryRef.current === ownedPendingInitial
      ) {
        pendingInitialHistoryRef.current = null;
      }
      ownedPendingInitial = null;
      setInitialHistoryPending(false);
    }

    function clearDeferredRetry(): void {
      if (deferredRetry != null) clearTimeout(deferredRetry);
      deferredRetry = null;
    }

    // Do not run the 10s/60s active retry timers during a server cooldown.
    // An expired response in transit may wake once, never in a tight loop.
    function deferSuppressedPage(result: FeedResult): void {
      const deadline = result.retry_at_ms;
      if (initialAdmission.materializedOnly || result.retryable !== false
        || !isSuppressedShortPage(result, initialViewportCountBack)
        || deadline == null || !Number.isFinite(deadline) || deadline <= lastRetriedDeadline) return;
      const delay = deadline - Date.now();
      if (delay > 2_147_483_647) return;
      deferredRetry = setTimeout(() => {
        deferredRetry = null;
        if (!ownsInitialResult(undefined)) return;
        lastRetriedDeadline = deadline;
        setInitialHistoryPending(true);
        startInitialHistoryRetry(0);
      }, Math.max(0, delay));
    }

    let historyEndedEmpty = false;
    function commitQuickResult(quickResult: FeedResult | null | undefined): void {
      if (!ownsInitialResult(quickResult)) {
        relinquishInitialOwnership();
        return;
      }
      if (!quickResult?.data?.length) return;
      markPerf("chart.initialLoad.latest.commit", {
        source: quickResult.source || "unknown",
        bars: quickResult.data.length,
      });
      if (!quickResult.committed) {
        commitPatchedChartData(sym, intv, quickResult.data, {
          seedIfEmpty: true,
          source: "initial-latest",
          ...(quickResult.quality ? { quality: quickResult.quality } : {}),
        });
      }
      if (historyEndedEmpty) setError(null);
      const latestTick = quickResult.data[quickResult.data.length - 1];
      if (latestTick) updateLastPrice(latestTick, intv);
      setDataSource(quickResult.source || "unknown");
      // /latest may legally return stale storage while a bounded repair is in
      // flight. Only the explicit history-quality contract can prove freshness.
      tailFresh = isInitialHistoryTailFresh(quickResult);

      if (!initialPaintReady) {
        setLoading(false);
        markInitialDataShown();
      }
    }

    function commitHistoryResult(
      historyResult: FeedResult | null | undefined,
      readOnlyProbe = false,
    ): boolean {
      if (!ownsInitialResult(historyResult)) {
        // A stream disconnect fences HTTP reads without changing the
        // active chart's epoch. Its latest-two recovery cannot satisfy
        // this viewport. Discard the response and keep the bounded retry.
        if (historyResult?.stale && historyResult.active && ownsInitialResult(undefined)) {
          startInitialHistoryRetry();
          return false;
        }
        relinquishInitialOwnership();
        return false;
      }
      clearDeferredRetry();
      const repairPending = isKlineResultRepairPending(historyResult);
      tailFresh = isInitialHistoryTailFresh(historyResult);
      let terminalFailed = false;

      recordPerfEvent("chart.initialLoad.history.result", {
        source: historyResult?.source || "unknown",
        bars: historyResult?.data?.length || 0,
        hasTailGap: Boolean(historyResult?.has_tail_gap),
      });

      if (repairPending && historyResult) {
        const pendingInitial = {
          ...series,
          countBack: initialViewportCountBack,
          ...(historyResult.indicatorWindowOwner
            ? { indicatorWindowOwner: historyResult.indicatorWindowOwner, indicatorWindowEpoch: historyResult.indicatorWindowEpoch }
            : {}),
          range: historyResult.start_ms != null && historyResult.end_ms != null
            ? numericRange(historyResult.start_ms, historyResult.end_ms)
            : null,
        };
        ownedPendingInitial = pendingInitial;
        pendingInitialHistoryRef.current = pendingInitial;
        const previousTrackedRange = trackedInitialRepairRange;
        const finalizePending = (settledResult: KlineFetchResult) => {
          if (
            controller.signal.aborted
            || !seriesDataFeed.isCurrent(series, initialEpoch)
            || !seriesDataFeed.shouldCommitActive(series)
            || pendingInitialHistoryRef.current !== pendingInitial
          ) return;
          if (!canFinalizePendingInitialHistory(pendingInitial, settledResult)) {
            // A defensive fallback for any non-cap resolution path that emits
            // a usable-but-unproven range. Keep the initial lifecycle pending
            // and restore viewport-countBack retry ownership.
            trackedInitialRepairRange = null;
            setConnectionStatus("loading");
            startInitialHistoryRetry();
            return;
          }
          pendingInitialHistoryRef.current = null;
          ownedPendingInitial = null;
          setInitialHistoryPending(false);
          trackedInitialRepairRange = null;
          stopInitialHistoryRetry?.();
          releasePendingInitialIndicatorWindow(
            commitMergedChartData,
            pendingInitial,
            "initial-history-settled",
            settledResult,
          );
          const repairedRows = getFromCache(sym, intv);
          const latest = repairedRows.at(-1);
          if (latest) updateLastPrice(latest, intv);
          setError(null);
          setConnectionStatus("connected");
          setLoading(false);
        };
        const failPending = () => {
          if (
            controller.signal.aborted
            || !seriesDataFeed.isCurrent(series, initialEpoch)
            || !seriesDataFeed.shouldCommitActive(series)
            || pendingInitialHistoryRef.current !== pendingInitial
          ) return;
          terminalFailed = true;
          pendingInitialHistoryRef.current = null;
          ownedPendingInitial = null;
          setInitialHistoryPending(false);
          trackedInitialRepairRange = null;
          stopInitialHistoryRetry?.();
          releasePendingInitialIndicatorWindow(
            commitMergedChartData,
            pendingInitial,
            "initial-history-terminal",
          );
          if (getFromCache(sym, intv).length === 0) {
            historyEndedEmpty = true;
            setError(new Error(t("status.noMoreHistory")));
          }
          setConnectionStatus("connected");
          setLoading(false);
        };
        // A read-only viewport probe can describe a gap without scheduling
        // repair. Exact polling has no completion to wait for until admitted.
        let trackedRange = readOnlyProbe && historyResult.backfill_triggered === false
          ? null
          : seriesDataFeed.trackPendingResultRepair(
            series,
            historyResult,
            finalizePending,
            failPending,
          );
        if (terminalFailed) {
          trackedRange = null;
        } else if (
          previousTrackedRange
          && (
            !trackedRange
            || previousTrackedRange.start !== trackedRange.start
            || previousTrackedRange.end !== trackedRange.end
          )
        ) {
          seriesDataFeed.clearPendingResultRepair(series, previousTrackedRange);
          trackedRange = seriesDataFeed.trackPendingResultRepair(
            series,
            historyResult,
            finalizePending,
            failPending,
          );
        }
        trackedInitialRepairRange = trackedRange;
      } else if (!repairPending) {
        pendingInitialHistoryRef.current = null;
        ownedPendingInitial = null;
        setInitialHistoryPending(false);
        seriesDataFeed.clearPendingResultRepair(series, trackedInitialRepairRange);
        trackedInitialRepairRange = null;
        if (historyResult) deferSuppressedPage(historyResult);
        if (historyResult?.history_state === "exhausted") {
          seriesDataFeed.trackTerminalHistoryGaps(series, historyResult);
        }
      }

      const retryMode = initialRepairRetryMode({
        repairPending,
        exactRangeTracked: trackedInitialRepairRange != null,
        terminal: terminalFailed,
      });
      reconcileInitialRepairRetry(retryMode, {
        // A successful zero-wait probe submitted no work. For a large
        // budget-limited chart, admit the first real fetch on the next turn
        // instead of leaving the pane idle for a retry interval. Preserve
        // backoff for errors, partial pages and every subsequent attempt.
        startBroadRetry: () => startInitialHistoryRetry(
          readOnlyProbe && historyResult?.backfill_triggered === false
            && historyResult.data.length === 0 && initialHistoryCountBack < INITIAL_VIEWPORT_COUNT_BACK
            && initialViewportCountBackCap == null
            ? 0 : INITIAL_BACKFILL_RETRY_MS,
        ),
        stopBroadRetry: () => stopInitialHistoryRetry?.(),
      });

      const historyProof = initialHistoryCacheProof(
        historyResult,
        initialViewportCountBack,
      );
      const historyCommitMeta: FeedCommitMeta = {
        ...(historyResult?.quality ? { quality: historyResult.quality } : {}),
        source: "initial-history",
        deferIndicatorWindow: repairPending && !terminalFailed,
        ...(historyResult?.indicatorWindowOwner
          ? { indicatorWindowOwner: historyResult.indicatorWindowOwner, indicatorWindowEpoch: historyResult.indicatorWindowEpoch }
          : {}),
        ...historyProof,
      };

      if (!historyResult?.data?.length) {
        if (historyResult) {
          commitMergedChartData(sym, intv, [], historyCommitMeta);
        }
        recordPerfEvent("chart.initialLoad.history.empty", {
          exchange: ex,
          marketType: mt,
          symbol: sym,
          interval: intv,
        });
        if (!repairPending || terminalFailed) {
          if (historyResult?.history_state === "exhausted" && deferredRetry == null) setHasMoreLeft(false);
          setConnectionStatus("connected");
          setLoading(false);
        }
        return true;
      }

      markPerf("chart.initialLoad.history.commit", {
        source: historyResult.source || "unknown",
        bars: historyResult.data.length,
      });
      if (!historyResult.committed) {
        commitMergedChartData(sym, intv, historyResult.data, historyCommitMeta);
      } else {
        // SeriesDataFeed already applied the rows. Persist the initial-history
        // proof without mutating the store or forcing a second chart dataset.
        commitMergedChartData(sym, intv, [], historyCommitMeta);
      }
      const latest = historyResult.data[historyResult.data.length - 1];
      if (latest) updateLastPrice(latest, intv);
      setError(null);
      setDataSource(historyResult.source || "unknown");
      setConnectionStatus(
        historyResult.source === "mock" || (repairPending && !terminalFailed) ? "loading" : "connected",
      );

      if (!initialPaintReady) {
        markInitialDataShown();
      }
      setLoading(false);
      if (!initialAdmission.materializedOnly) {
        void seriesDataFeed.repairVisibleGaps(series, historyResult.data, null, {
          source: "initial-held-gap-planner",
        });
      }
      return true;
    }

    function startInitialHistoryRetry(firstDelayMs = INITIAL_BACKFILL_RETRY_MS): void {
      if (initialRetryStarted) return;
      if (!ownsInitialResult(undefined)) {
        relinquishInitialOwnership();
        return;
      }
      initialRetryStarted = true;
      markPerf("chart.initialLoad.retry.start", { exchange: ex, marketType: mt, symbol: sym, interval: intv });
      setConnectionStatus("loading");

      let retryTimer: ReturnType<typeof setTimeout> | null = null;
      let safetyTimer: ReturnType<typeof setTimeout> | null = null;
      let stoppedRetrying = false;
      let abortListener: (() => void) | null = null;
      const retryStartedAt = Date.now();
      const stopRetrying = () => {
        if (stoppedRetrying) return;
        stoppedRetrying = true;
        if (retryTimer) clearTimeout(retryTimer);
        if (safetyTimer) clearTimeout(safetyTimer);
        if (abortListener) {
          controller.signal.removeEventListener("abort", abortListener);
          abortListener = null;
        }
        if (stopInitialHistoryRetry === stopRetrying) {
          stopInitialHistoryRetry = null;
          initialRetryStarted = false;
        }
      };
      stopInitialHistoryRetry = stopRetrying;

      const retryInitialHistory = async () => {
        if (controller.signal.aborted || stoppedRetrying) return false;
        if (!ownsInitialResult(undefined)) {
          stopRetrying();
          return false;
        }
        try {
          const retryResult = await seriesDataFeed.getBars(series, {
            countBack: initialViewportCountBack,
            ...(initialAdmission.compositionContract ? { compositionContract: initialAdmission.compositionContract } : {}),
            maxWaitMs: INITIAL_VIEWPORT_MAX_WAIT_MS,
            intent: "viewport",
            source: "initial-history-retry",
            // A longer transport wait is still the original viewport load.
            // Reuse its owner so a settled retry releases the nonblocking
            // probe's pending indicator window instead of orphaning it.
            ...(ownedPendingInitial?.indicatorWindowOwner
              ? { indicatorWindowOwner: ownedPendingInitial.indicatorWindowOwner }
              : {}),
            signal: controller.signal,
          });
          if (controller.signal.aborted || stoppedRetrying) return false;
          if (retryResult) {
            lastHistoryFailure = null;
            markPerf("chart.initialLoad.retry.success", {
              source: retryResult.source || "unknown",
              bars: retryResult.data?.length || 0,
            });
            if (!commitHistoryResult(retryResult)) return false;
            return !isKlineResultRepairPending(retryResult);
          }
        } catch (retryErr) {
          if (!controller.signal.aborted && !stoppedRetrying) lastHistoryFailure = retryErr;
          console.warn("Initial history retry failed:", retryErr);
        }
        return false;
      };

      const scheduleRetry = (delayMs = INITIAL_BACKFILL_RETRY_MS) => {
        if (controller.signal.aborted || stoppedRetrying) return;
        retryTimer = setTimeout(async () => {
          retryTimer = null;
          const loaded = await retryInitialHistory();
          if (loaded) {
            stopRetrying();
            return;
          }
          if (Date.now() - retryStartedAt < INITIAL_BACKFILL_MAX_WAIT_MS) {
            scheduleRetry();
          } else {
            setInitialHistoryPending(false);
            stopRetrying();
          }
        }, delayMs);
      };

      scheduleRetry(firstDelayMs);

      safetyTimer = setTimeout(async () => {
        if (controller.signal.aborted) return;
        if (await retryInitialHistory()) return;
        if (controller.signal.aborted || stoppedRetrying) return;
        if (!initialPaintReady) {
          markPerf("chart.initialLoad.retry.timeout", { exchange: ex, marketType: mt, symbol: sym, interval: intv });
          setError(lastHistoryFailure ?? new Error(`K-line history unavailable for ${sym}@${intv}`));
          setConnectionStatus("disconnected");
          setLoading(false);
        }
      }, INITIAL_BACKFILL_TIMEOUT_MS);

      abortListener = () => {
        stopRetrying();
      };
      controller.signal.addEventListener("abort", abortListener, { once: true });
    }

    if (initialAdmission.materializedOnly) {
      try {
        const result = await seriesDataFeed.getHistory(series, {
          countBack: initialViewportCountBack,
          materializedOnly: true,
          maxWaitMs: 0,
          source: "initial-materialized-history",
          signal: controller.signal,
          commit: "none",
        });
        if (!ownsInitialResult(result)) {
          relinquishInitialOwnership();
          return;
        }
        if (
          result.data.length > 0
          && initialHistoryCacheProof(result, initialViewportCountBack).historyComplete
        ) {
          commitHistoryResult(result);
          return;
        }
        // A partial/missing target must not start the ordinary repair retry
        // loop: this route has no admitted source-history budget.
        setHasMoreLeft(false);
        setInitialHistoryPending(false);
        setLoading(false);
        if (!hasCacheHit) {
          setConnectionStatus("disconnected");
          setError(new Error(`No complete stored history is available for ${intv}; preparing it exceeds the current history limit`));
        }
      } catch (error) {
        if (ownsInitialResult(undefined)) {
          setInitialHistoryPending(false);
          setLoading(false);
          setError(error instanceof Error ? error : new Error(String(error)));
          if (!hasCacheHit) setConnectionStatus("disconnected");
        }
      }
      return;
    }

    markPerf("chart.initialLoad.history.request", {
      exchange: ex,
      marketType: mt,
      symbol: sym,
      interval: intv,
      countBack: initialViewportCountBack,
    });

    try {
      const result = await seriesDataFeed.getBars(series, {
        countBack: initialViewportCountBack,
        ...(initialAdmission.compositionContract ? { compositionContract: initialAdmission.compositionContract } : {}),
        maxWaitMs: INITIAL_VIEWPORT_PROBE_WAIT_MS,
        intent: "viewport",
        source: "initial-history",
        cacheMode: "prefer-cache",
        signal: controller.signal,
      });
      markPerf("chart.initialLoad.history.response", {
        source: result?.source || "unknown",
        bars: result?.data?.length || 0,
      });
      if (!commitHistoryResult(result, true)) return;
    } catch (historyError) {
      if (!controller.signal.aborted) {
        lastHistoryFailure = historyError;
        startInitialHistoryRetry();
      }
    }
    if (!ownsInitialResult(undefined)) {
      relinquishInitialOwnership();
      return;
    }

    // A proven-fresh warm storage page avoids duplicate bootstrap traffic.
    // Renderable-but-stale rows are only initial-paint ready: keep them visible
    // while a bounded native tail request patches the current right edge.
    if (shouldRequestInitialLatestForReadiness(intv, nativeIntervalValues, {
      initialPaintReady,
      tailFresh,
    })) {
      markPerf("chart.initialLoad.latest.request", {
        exchange: ex,
        marketType: mt,
        symbol: sym,
        interval: intv,
        limit: 5,
      });
      await seriesDataFeed.getLatest(series, {
        limit: 5,
        source: "initial-latest",
        signal: controller.signal,
        commit: "patch-active",
        repair: "wait",
        waitMs: INITIAL_VIEWPORT_MAX_WAIT_MS,
      }).then((result) => {
        markPerf("chart.initialLoad.latest.response", {
          source: result?.source || "unknown",
          bars: result?.data?.length || 0,
        });
        commitQuickResult(result);
      }).catch(() => null);
    } else {
      markPerf("chart.initialLoad.latest.skipped", {
        exchange: ex,
        marketType: mt,
        symbol: sym,
        interval: intv,
        reason: tailFresh
          ? "viewport-history-tail-already-fresh"
          : "derived-interval-history-owns-tail",
      });
    }
  }, [
    sharedCacheOwnsHealth,
    activateCachedChartData,
    commitMergedChartData,
    commitPatchedChartData,
    detachActiveChartData,
    enabled,
    exchange,
    getFromCache,
    markChartDataTransition,
    marketType,
    nativeIntervalValues,
    tradeCandlesAvailable,
    historyComposition,
    initialViewportCountBackCap,
    pendingInitialHistoryRef,
    replaceChartData,
    resolveInitialRows,
    seriesDataFeed,
    seriesIdentity,
    setConnectionStatus,
    setCrosshairData,
    setDataSource,
    setError,
    setHasMoreLeft,
    setInitialHistoryPending,
    setLoading,
    setLoadingMoreLeft,
    updateLastPrice,
  ]);
}
