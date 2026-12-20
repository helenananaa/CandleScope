import { describeError } from "../../i18n/serverErrors.js";
import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { t, type LocaleId } from "../../i18n/index.js";
import { useLocale } from "../../i18n/useLocale.js";
import type { ChartSessionRuntime } from "../chart-session/chartSessionTypes.js";
import type { ChartDataCommitMeta } from "../market-data/useChartDataRuntime.js";
import type { SeriesWindowView } from "../market-data/window/seriesWindowView.js";
import { canonicalizeIntervalValue, parseIntervalSeconds } from "../../utils/intervals.js";
import { buildSeriesWindowKey } from "../market-data/window/seriesWindowKey.js";
import {
  fetchAdvancedMarketHistory,
  fetchAdvancedMarketSnapshot,
  getAdvancedMarketStreamUrl,
} from "./advancedMarketDataApi.js";
import { advancedMarketDataStore, MAX_METRIC_RECORDS } from "./advancedMarketDataStore.js";
import {
  clampHistoryRangeToNow,
  HistoryGapRetryBudget,
  coverageRangesForHistoryPage,
  mergeHistoryCoverage,
  nextUncoveredHistoryRange,
  observationHistoryWindowKey,
  OBSERVATIONS_ONLY_HISTORY,
  OpenInterestHistoryRetryBudget,
  openInterestSampleCells,
  type MarketHistoryRange,
} from "./marketHistoryCoverage.js";
import { MarketStreamController } from "./marketStreamController.js";
import { resolveOpenInterestPeriod } from "./metricPaneProjection.js";
import { resolveAdvancedMarketCapabilities } from "./advancedMarketCapabilities.js";
import { useMarketMetricSelection } from "./marketMetricSelectionStore.js";
import {
  buildAdvancedMarketIdentityKey,
  normalizeAdvancedMarketIdentity,
  type AdvancedMarketChannel,
  type AdvancedMarketConnectionStatus,
  type AdvancedMarketIdentity,
  type AdvancedMarketRuntime,
  type AdvancedMarketStudyView,
} from "./advancedMarketDataTypes.js";
import type {
  MarketMetricId,
  MarketStateMetricChannel,
} from "./marketMetricSelectionTypes.js";
import { isMarketStateMetricChannel } from "./marketMetricSelectionTypes.js";
import { resolveLiquidationCapability } from "../liquidations/liquidationCapability.js";
import { useLiquidationRuntime } from "../liquidations/useLiquidationRuntime.js";

interface UseAdvancedMarketDataRuntimeOptions {
  session: ChartSessionRuntime;
  dataMeta: ChartDataCommitMeta;
  seriesStore: SeriesWindowView | null;
}

interface ActiveRuntimeContext {
  enabled: boolean;
  identity: AdvancedMarketIdentity;
  identityKey: string;
  interval: string;
  historyContextKey: string;
  metricChannels: readonly MarketStateMetricChannel[];
  requestedChannels: readonly AdvancedMarketChannel[];
  requestedChannelSignature: string;
  seriesReady: boolean;
}

interface OwnedConnectionState {
  identityKey: string;
  status: AdvancedMarketConnectionStatus;
}

interface OwnedStreamErrorState {
  identityKey: string;
  error: string | null;
}

interface OwnedHistoryErrorState {
  historyContextKey: string;
  errors: Partial<Record<MarketStateMetricChannel, string>>;
}

const MAX_HISTORY_PAGES_PER_LOAD = 8;
const HISTORY_RETRY_DELAY_MS = 30_000;
const HISTORY_CONTINUATION_DELAY_MS = 50;
const MAX_OBSERVATION_HISTORY_WINDOWS = 128;
const INITIAL_HISTORY_TAIL_BARS = 120;
const INITIAL_HISTORY_TAIL_DURATION_MS = 10 * 24 * 60 * 60 * 1000;
const EMPTY_HISTORY_ERRORS: Partial<Record<MarketStateMetricChannel, string>> = Object.freeze({});
const SUMMARY_CHANNELS: readonly AdvancedMarketChannel[] = [
  "mark_price",
  "index_price",
  "basis",
];
function marketStudyCatalog(locale: LocaleId): Record<MarketMetricId, {
  name: string;
  description: string;
}> {
  return {
    "market:funding-rate": {
      name: t("study.funding", {}, locale),
      description: t("study.fundingDesc", {}, locale),
    },
    "market:open-interest": {
      name: t("study.oi", {}, locale),
      description: t("study.oiDesc", {}, locale),
    },
    "market:liquidations": {
      name: t("study.liq", {}, locale),
      description: t("study.liqDesc", {}, locale),
    },
  };
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

export function supportsAdvancedMarketData(session: ChartSessionRuntime): boolean {
  return resolveAdvancedMarketCapabilities({
    marketType: session.view.marketType,
    raw: session.view.exchangeConfig.raw,
  }).summarySupported;
}

function parseVisibleTimeRange(range: unknown): MarketHistoryRange | null {
  if (!isRecord(range) || !isRecord(range.time)) return null;
  const from = Number(range.time.from);
  const to = Number(range.time.to);
  if (!Number.isFinite(from) || !Number.isFinite(to)) return null;
  return clampHistoryRangeToNow({
    startMs: Math.max(0, Math.floor(Math.min(from, to) * 1000)),
    endMs: Math.max(0, Math.ceil(Math.max(from, to) * 1000)),
  });
}

function isAbortError(error: unknown): boolean {
  return error instanceof DOMException && error.name === "AbortError";
}

export function buildAdvancedMarketHistoryContextKey(
  identityKey: string,
  interval: string,
  channels: readonly MarketStateMetricChannel[],
): string {
  return `${identityKey}|${canonicalizeIntervalValue(interval) || interval}|${channels.join("|")}`;
}

export function buildTailFirstHistoryRanges(
  requested: MarketHistoryRange,
  barTimesSeconds: readonly number[],
  tailBars: number = INITIAL_HISTORY_TAIL_BARS,
  maxTailDurationMs: number = INITIAL_HISTORY_TAIL_DURATION_MS,
): MarketHistoryRange[] {
  const startMs = Math.max(0, Math.floor(Math.min(requested.startMs, requested.endMs)));
  const endMs = Math.max(startMs, Math.ceil(Math.max(requested.startMs, requested.endMs)));
  const boundedTailBars = Math.max(1, Math.floor(tailBars));
  const tailIndex = Math.max(0, barTimesSeconds.length - boundedTailBars);
  const tailTime = Number(barTimesSeconds[tailIndex]);
  if (!Number.isFinite(tailTime)) return [{ startMs, endMs }];
  const durationFloorMs = endMs - Math.max(1, Math.floor(maxTailDurationMs));
  const tailStartMs = Math.max(
    startMs,
    Math.min(endMs, Math.max(Math.floor(tailTime * 1000), durationFloorMs)),
  );
  if (tailStartMs <= startMs) return [{ startMs, endMs }];
  return [
    { startMs: tailStartMs, endMs },
    { startMs, endMs: tailStartMs - 1 },
  ];
}

export interface AdvancedMarketHistoryRequestGuard {
  aborted: boolean;
  disposed: boolean;
  expectedGeneration: number;
  currentGeneration: number;
  expectedHistoryContextKey: string;
  currentHistoryContextKey: string;
  expectedIdentityKey: string;
  currentIdentityKey: string;
  expectedInterval: string;
  currentInterval: string;
  channel: MarketStateMetricChannel;
  period: string | null;
  currentMetricChannels: readonly MarketStateMetricChannel[];
  seriesReady: boolean;
}

export function isAdvancedMarketHistoryRequestCurrent({
  aborted,
  disposed,
  expectedGeneration,
  currentGeneration,
  expectedHistoryContextKey,
  currentHistoryContextKey,
  expectedIdentityKey,
  currentIdentityKey,
  expectedInterval,
  currentInterval,
  channel,
  period,
  currentMetricChannels,
  seriesReady,
}: AdvancedMarketHistoryRequestGuard): boolean {
  return !disposed
    && !aborted
    && currentGeneration === expectedGeneration
    && currentHistoryContextKey === expectedHistoryContextKey
    && currentIdentityKey === expectedIdentityKey
    && currentInterval === expectedInterval
    && seriesReady
    && currentMetricChannels.includes(channel)
    && (channel !== "open_interest" || resolveOpenInterestPeriod(currentInterval) === period);
}

export function useAdvancedMarketDataRuntime({
  session,
  dataMeta,
  seriesStore,
}: UseAdvancedMarketDataRuntimeOptions): AdvancedMarketRuntime {
  const locale = useLocale();
  const identity = useMemo(() => normalizeAdvancedMarketIdentity({
    exchange: session.view.exchange,
    marketType: session.view.marketType,
    symbol: session.view.symbol,
  }), [session.view.exchange, session.view.marketType, session.view.symbol]);
  const identityKey = useMemo(() => buildAdvancedMarketIdentityKey(identity), [identity]);
  const interval = session.view.interval;
  const seriesKey = String(buildSeriesWindowKey(session.view));
  const capabilitySnapshot = useMemo(() => {
    void locale;
    return resolveAdvancedMarketCapabilities({
      marketType: session.view.marketType,
      raw: session.view.exchangeConfig.raw,
    });
  }, [locale, session.view.exchangeConfig.raw, session.view.marketType]);
  const liquidationCapability = useMemo(() => {
    void locale;
    return resolveLiquidationCapability({
      marketType: session.view.marketType,
      interval,
      raw: session.view.exchangeConfig.raw,
    });
  }, [interval, locale, session.view.exchangeConfig.raw, session.view.marketType]);
  const {
    selections: metricSelections,
    add: addMarketStudy,
    remove: removeMarketStudy,
    toggleVisibility: toggleMarketStudyVisibility,
  } = useMarketMetricSelection();
  const metricCapabilities = useMemo(() => ({
    funding_rate: {
      supported: capabilitySnapshot.channels.funding_rate.supported,
      reason: capabilitySnapshot.channels.funding_rate.reason,
    },
    open_interest: {
      supported: capabilitySnapshot.channels.open_interest.supported,
      reason: capabilitySnapshot.channels.open_interest.reason,
    },
    liquidation: liquidationCapability,
  }), [capabilitySnapshot, liquidationCapability]);
  const activeMetricChannels = useMemo<MarketStateMetricChannel[]>(() => (
    metricSelections
      .filter((item) => (
        item.added
        && item.visible
        && isMarketStateMetricChannel(item.channel)
        && metricCapabilities[item.channel].supported
      ))
      .map((item) => item.channel)
      .filter(isMarketStateMetricChannel)
  ), [metricCapabilities, metricSelections]);
  const liquidationSelection = metricSelections.find((item) => item.channel === "liquidation");
  const activeRealtimeMetricChannels = useMemo(() => (
    activeMetricChannels.filter((channel) => capabilitySnapshot.channels[channel].realtime)
  ), [activeMetricChannels, capabilitySnapshot]);
  const activeHistoryMetricChannels = useMemo(() => (
    activeMetricChannels.filter((channel) => capabilitySnapshot.channels[channel].history)
  ), [activeMetricChannels, capabilitySnapshot]);
  const metricChannelSignature = activeHistoryMetricChannels.join("|");
  const summaryEnabled = capabilitySnapshot.summarySupported;
  const metricsEnabled = activeMetricChannels.length > 0;
  const requestedChannels = useMemo<AdvancedMarketChannel[]>(() => [
    ...(summaryEnabled ? SUMMARY_CHANNELS : []),
    ...activeRealtimeMetricChannels,
  ], [activeRealtimeMetricChannels, summaryEnabled]);
  const requestedChannelSignature = requestedChannels.join("|");
  const streamEnabled = requestedChannels.length > 0;
  const enabled = streamEnabled || activeHistoryMetricChannels.length > 0;
  const historyContextKey = buildAdvancedMarketHistoryContextKey(
    `${identityKey}|${seriesKey}`,
    interval,
    activeHistoryMetricChannels,
  );
  const seriesReady = String(seriesStore?.seriesKey || "") === seriesKey
    && String(dataMeta.seriesKey || "") === seriesKey;
  const liquidations = useLiquidationRuntime({
    identity,
    identityKey,
    interval,
    seriesKey,
    dataMeta,
    seriesStore,
    added: liquidationSelection?.added === true,
    visible: liquidationSelection?.visible === true,
    supported: liquidationCapability.supported,
  });
  const [retryToken, setRetryToken] = useState(0);
  const [historyRetryToken, setHistoryRetryToken] = useState(0);
  const [connectionState, setConnectionState] = useState<OwnedConnectionState>(() => ({
    identityKey,
    status: streamEnabled ? "connecting" : "disabled",
  }));
  const [streamErrorState, setStreamErrorState] = useState<OwnedStreamErrorState>(() => ({
    identityKey,
    error: null,
  }));
  const [historyErrorState, setHistoryErrorState] = useState<OwnedHistoryErrorState>(() => ({
    historyContextKey,
    errors: {},
  }));
  const [oiRefreshFallbackContextKey, setOiRefreshFallbackContextKey] = useState<string | null>(null);
  const connectionStatus: AdvancedMarketConnectionStatus = !streamEnabled
    ? "disabled"
    : connectionState.identityKey !== identityKey || connectionState.status === "disabled"
      ? "connecting"
      : connectionState.status;
  const streamError = streamEnabled && streamErrorState.identityKey === identityKey
    ? streamErrorState.error
    : null;
  const historyErrors = historyErrorState.historyContextKey === historyContextKey
    ? historyErrorState.errors
    : EMPTY_HISTORY_ERRORS;
  const streamGenerationRef = useRef(0);
  const historyGenerationRef = useRef(0);
  const disposedRef = useRef(false);
  const activeRef = useRef<ActiveRuntimeContext>({
    enabled,
    identity,
    identityKey,
    interval,
    historyContextKey,
    metricChannels: activeHistoryMetricChannels,
    requestedChannels,
    requestedChannelSignature,
    seriesReady,
  });
  const historyAbortControllersRef = useRef(new Set<AbortController>());
  const inFlightRef = useRef(new Set<string>());
  const inFlightCoverageRef = useRef(new Map<string, MarketHistoryRange[]>());
  const coverageRef = useRef(new Map<string, MarketHistoryRange[]>());
  const observedHistoryWindowsRef = useRef(new Map<string, Set<string>>());
  const coverageIdentityRef = useRef(identityKey);
  const historyRetryTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const historyContinuationTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const historyGapBudgetRef = useRef(new HistoryGapRetryBudget());
  const oiHistoryRetryBudgetRef = useRef(new OpenInterestHistoryRetryBudget());
  const historyRefreshRef = useRef<boolean | MarketStateMetricChannel>(false);
  const coverageExpiryRef = useRef(new Map<string, number>());
  const streamRef = useRef<MarketStreamController | null>(null);

  // Publish only committed chart state. Layout effects run before passive
  // request effects, without leaking values from an abandoned concurrent render.
  useLayoutEffect(() => {
    activeRef.current = {
      enabled,
      identity,
      identityKey,
      interval,
      historyContextKey,
      metricChannels: activeHistoryMetricChannels,
      requestedChannels,
      requestedChannelSignature,
      seriesReady,
    };
  }, [
    activeHistoryMetricChannels,
    enabled,
    historyContextKey,
    identity,
    identityKey,
    interval,
    requestedChannels,
    requestedChannelSignature,
    seriesReady,
  ]);

  const clearHistoryRetryTimer = useCallback(() => {
    if (historyRetryTimerRef.current === null) return;
    clearTimeout(historyRetryTimerRef.current);
    historyRetryTimerRef.current = null;
  }, []);

  const clearHistoryContinuationTimer = useCallback(() => {
    if (historyContinuationTimerRef.current === null) return;
    clearTimeout(historyContinuationTimerRef.current);
    historyContinuationTimerRef.current = null;
  }, []);

  const invalidateHistoryRequests = useCallback((clearCoverage = false) => {
    historyGenerationRef.current += 1;
    for (const controller of historyAbortControllersRef.current) controller.abort();
    historyAbortControllersRef.current = new Set();
    inFlightRef.current = new Set();
    inFlightCoverageRef.current = new Map();
    historyGapBudgetRef.current.clear();
    oiHistoryRetryBudgetRef.current.clear();
    clearHistoryRetryTimer();
    clearHistoryContinuationTimer();
    if (clearCoverage) {
      coverageRef.current = new Map();
      observedHistoryWindowsRef.current.clear();
      coverageExpiryRef.current.clear();
    }
  }, [clearHistoryContinuationTimer, clearHistoryRetryTimer]);

  const scheduleHistoryRetry = useCallback((
    expectedHistoryContextKey: string,
    expectedHistoryGeneration: number,
    delayMs = HISTORY_RETRY_DELAY_MS,
  ) => {
    if (disposedRef.current
      || historyGenerationRef.current !== expectedHistoryGeneration
      || activeRef.current.historyContextKey !== expectedHistoryContextKey
      || historyRetryTimerRef.current !== null) return;
    historyRetryTimerRef.current = setTimeout(() => {
      historyRetryTimerRef.current = null;
      if (disposedRef.current
        || historyGenerationRef.current !== expectedHistoryGeneration
        || activeRef.current.historyContextKey !== expectedHistoryContextKey) return;
      setHistoryRetryToken((value) => value + 1);
    }, delayMs);
  }, []);

  const scheduleHistoryContinuation = useCallback((
    expectedHistoryContextKey: string,
    expectedHistoryGeneration: number,
  ) => {
    if (disposedRef.current
      || historyGenerationRef.current !== expectedHistoryGeneration
      || activeRef.current.historyContextKey !== expectedHistoryContextKey
      || historyContinuationTimerRef.current !== null) return;
    historyContinuationTimerRef.current = setTimeout(() => {
      historyContinuationTimerRef.current = null;
      if (disposedRef.current
        || historyGenerationRef.current !== expectedHistoryGeneration
        || activeRef.current.historyContextKey !== expectedHistoryContextKey) return;
      setHistoryRetryToken((value) => value + 1);
    }, HISTORY_CONTINUATION_DELAY_MS);
  }, []);

  useLayoutEffect(() => {
    disposedRef.current = false;
    return () => {
      disposedRef.current = true;
      streamGenerationRef.current += 1;
      invalidateHistoryRequests(true);
    };
  }, [invalidateHistoryRequests]);

  const loadHistory = useCallback((requested: MarketHistoryRange): boolean => {
    const context = activeRef.current;
    if (!context.enabled || !context.seriesReady || context.metricChannels.length === 0) {
      return false;
    }
    const inFlight = inFlightRef.current;
    const inFlightCoverage = inFlightCoverageRef.current;
    const coverage = coverageRef.current;
    for (const [key, deadline] of coverageExpiryRef.current) {
      if (deadline <= Date.now()) {
        coverage.delete(key);
        coverageExpiryRef.current.delete(key);
      } else {
        scheduleHistoryRetry(context.historyContextKey, historyGenerationRef.current);
      }
    }
    const refresh = historyRefreshRef.current;
    historyRefreshRef.current = false;
    const oiPeriod = resolveOpenInterestPeriod(context.interval);
    const expectedHistoryGeneration = historyGenerationRef.current;
    const expectedHistoryContextKey = context.historyContextKey;
    const requests: Array<{
      channel: MarketStateMetricChannel;
      period: string | null;
      view: "hybrid" | null;
      limit: number;
      direction: "forward" | "backward";
    }> = [];
    if (context.metricChannels.includes("funding_rate")) {
      const hybrid = capabilitySnapshot.hybridFunding;
      requests.push({
        channel: "funding_rate" as const,
        period: hybrid ? context.interval : null,
        view: hybrid ? "hybrid" : null,
        limit: 1000,
        direction: "forward" as const,
      });
    }
    if (context.metricChannels.includes("open_interest")) {
      requests.push({
        channel: "open_interest" as const,
        period: oiPeriod,
        view: null,
        limit: 500,
        direction: "backward" as const,
      });
    }
    let scheduled = false;
    for (const descriptor of requests) {
      const nativeOi = descriptor.channel === "open_interest" && capabilitySnapshot.openInterestGrid;
      const observationHistory = !nativeOi && capabilitySnapshot.channels[descriptor.channel].observationsOnly;
      const forceRefresh = (nativeOi || observationHistory) && (refresh === true || refresh === descriptor.channel);
      const stepMs = nativeOi ? (parseIntervalSeconds(oiPeriod) ?? 0) * 1000 : 0;
      const oiBudget = oiHistoryRetryBudgetRef.current;
      const deferredRanges = (range: MarketHistoryRange) => {
        if (!stepMs) return [];
        const nowMs = Date.now();
        const { ranges, retryAt } = oiBudget.deferred(range, stepMs, nowMs);
        if (retryAt !== null) {
          scheduleHistoryRetry(expectedHistoryContextKey, expectedHistoryGeneration, retryAt - nowMs);
        }
        return ranges;
      };
      const coverageKey = [
        context.identityKey,
        descriptor.channel,
        descriptor.period || "none",
        descriptor.view || "sparse",
      ].join(":");
      const requestRange = nextUncoveredHistoryRange(
        [
          ...(coverage.get(coverageKey) || []),
          ...(inFlightCoverage.get(coverageKey) || []),
          ...deferredRanges(requested),
        ],
        requested,
      );
      if (!requestRange) continue;
      const observationWindow = observationHistory
        ? observationHistoryWindowKey(requested,
          (parseIntervalSeconds(descriptor.period || context.interval) ?? 60) * 1000)
        : null;
      const observedWindows = observedHistoryWindowsRef.current;
      if (observationWindow && observedWindows.get(coverageKey)?.has(observationWindow)) continue;
      const requestKey = `${coverageKey}:${observationWindow ?? `${requestRange.startMs}:${requestRange.endMs}`}`;
      const recordObservationAttempt = () => {
        if (observationWindow === null) return;
        const windows = observedWindows.get(coverageKey) || new Set<string>();
        windows.add(observationWindow);
        if (windows.size > MAX_OBSERVATION_HISTORY_WINDOWS) windows.delete(windows.values().next().value!);
        observedWindows.set(coverageKey, windows);
      };
      if (inFlight.has(requestKey)) continue;
      scheduled = true;
      const sampleCells = stepMs ? openInterestSampleCells(requestRange, stepMs) : null;
      const inFlightRange = sampleCells ? { ...requestRange, endMs: sampleCells.endMs } : requestRange;
      inFlight.add(requestKey);
      inFlightCoverage.set(coverageKey, [
        ...(inFlightCoverage.get(coverageKey) || []),
        inFlightRange,
      ]);
      const clearHistoryError = () => setHistoryErrorState((current) => {
        if (disposedRef.current
          || historyGenerationRef.current !== expectedHistoryGeneration
          || activeRef.current.historyContextKey !== expectedHistoryContextKey) return current;
        const errors = current.historyContextKey === expectedHistoryContextKey
          ? current.errors
          : {};
        if (!(descriptor.channel in errors)) {
          return current.historyContextKey === expectedHistoryContextKey
            ? current
            : { historyContextKey: expectedHistoryContextKey, errors: {} };
        }
        const next = { ...errors };
        delete next[descriptor.channel];
        return { historyContextKey: expectedHistoryContextKey, errors: next };
      });
      const controller = new AbortController();
      const controllers = historyAbortControllersRef.current;
      controllers.add(controller);
      const isCurrentRequest = (): boolean => {
        const current = activeRef.current;
        return isAdvancedMarketHistoryRequestCurrent({
          aborted: controller.signal.aborted,
          disposed: disposedRef.current,
          expectedGeneration: expectedHistoryGeneration,
          currentGeneration: historyGenerationRef.current,
          expectedHistoryContextKey,
          currentHistoryContextKey: current.historyContextKey,
          expectedIdentityKey: context.identityKey,
          currentIdentityKey: current.identityKey,
          expectedInterval: context.interval,
          currentInterval: current.interval,
          channel: descriptor.channel,
          period: descriptor.period,
          currentMetricChannels: current.metricChannels,
          seriesReady: current.seriesReady,
        });
      };
      let lastGapKey: string | null = null;
      let lastPageRange: MarketHistoryRange | null = null;
      const failOiRange = (range: MarketHistoryRange): boolean => (
        oiBudget.fail(range, stepMs, Date.now(), HISTORY_RETRY_DELAY_MS)
      );
      const nextPage = () => nextUncoveredHistoryRange(
        [...(coverage.get(coverageKey) || []), ...deferredRanges(requestRange)],
        requestRange,
      );
      void (async () => {
        try {
          let observationPage: MarketHistoryRange | null = null;
          let observationFallback = false;
          const observationPages = Math.ceil(MAX_METRIC_RECORDS / descriptor.limit);
          for (let page = 0; page < (observationPage ? observationPages : MAX_HISTORY_PAGES_PER_LOAD); page += 1) {
            if (!isCurrentRequest()) return;
            const pageRange: MarketHistoryRange | null = observationPage ?? nextPage();
            if (!pageRange) return;
            const gapKey = `${coverageKey}:${pageRange.startMs}:${pageRange.endMs}`;
            lastGapKey = gapKey;
            lastPageRange = pageRange;
            if (historyGapBudgetRef.current.blocked(gapKey)) return;
            const payload = await fetchAdvancedMarketHistory(
              context.identity,
              descriptor.channel,
              {
                period: descriptor.period,
                view: descriptor.view,
                startMs: pageRange.startMs,
                endMs: pageRange.endMs,
                limit: descriptor.limit,
                signal: controller.signal,
                ...(observationPage ? { mode: "local_only" as const } : forceRefresh ? { mode: "refresh" as const } : {}),
              },
            );
            if (!isCurrentRequest()) return;
            const deadline = payload.coverage.revalidate_after_ms;
            if (deadline !== undefined) {
              coverageExpiryRef.current.set(coverageKey, Math.min(
                coverageExpiryRef.current.get(coverageKey) ?? deadline, deadline,
              ));
              scheduleHistoryRetry(expectedHistoryContextKey, expectedHistoryGeneration);
            }
            advancedMarketDataStore.mergeMetricHistory(
              context.identity,
              descriptor.channel,
              payload.data,
              descriptor.period,
            );
            if (payload.coverage.basis === OBSERVATIONS_ONLY_HISTORY) {
              // A cursor only proves more local observations, never provider coverage.
              // Follow it without triggering another upstream fill or refresh.
              observationFallback ||= !!payload.fallback;
              const { next_start_ms: start, next_end_ms: end } = payload;
              if (payload.has_more && page + 1 < observationPages) {
                if (descriptor.direction === "backward" && end != null && end >= pageRange.startMs && end < pageRange.endMs) {
                  observationPage = { startMs: pageRange.startMs, endMs: end };
                  continue;
                }
                if (descriptor.direction === "forward" && start != null && start > pageRange.startMs && start <= pageRange.endMs) {
                  observationPage = { startMs: start, endMs: pageRange.endMs };
                  continue;
                }
              }
              recordObservationAttempt();
              if (observationFallback) {
                setHistoryErrorState((current) => !isCurrentRequest() ? current : ({
                  historyContextKey: expectedHistoryContextKey,
                  errors: {
                    ...(current.historyContextKey === expectedHistoryContextKey ? current.errors : {}),
                    [descriptor.channel]: locale === "zh-CN" ? "来源请求失败，正在显示本地观测。"
                      : "The source request failed. Showing local observations.",
                  },
                }));
              } else {
                clearHistoryError();
              }
              return;
            }
            const covered = coverageRangesForHistoryPage(
              pageRange,
              payload,
              descriptor.direction,
            );
            for (const range of covered) {
              coverage.set(
                coverageKey,
                mergeHistoryCoverage(coverage.get(coverageKey) || [], range),
              );
            }
            if (stepMs) oiBudget.accept(payload.coverage.ranges || []);
            if (payload.fallback === true || payload.retryable === true || covered.length === 0) {
              const explicit = payload.coverage.ranges !== undefined;
              const refreshFallback = explicit && forceRefresh && payload.fallback === true
                && !nextUncoveredHistoryRange(coverage.get(coverageKey) || [], pageRange);
              if (refreshFallback) {
                // Background gap fills must not overwrite the explicit refresh result.
                setOiRefreshFallbackContextKey((current) => (
                  isCurrentRequest() ? expectedHistoryContextKey : current
                ));
                return;
              }
              let retryAllowed;
              if (stepMs && explicit) {
                retryAllowed = false;
                for (const gap of payload.coverage.missing_ranges || []) {
                  const startMs = Math.max(pageRange.startMs, gap.start_ms);
                  const endMs = Math.min(pageRange.endMs, gap.end_ms);
                  if (startMs <= endMs && failOiRange({ startMs, endMs })) retryAllowed = true;
                }
              } else {
                retryAllowed = !explicit || historyGapBudgetRef.current.fail(gapKey);
              }
              if (explicit) {
                const message = locale === "zh-CN"
                    ? (retryAllowed ? "部分历史尚未取得，正在重试。" : "部分历史尚未取得，请点击重试。")
                    : (retryAllowed ? "Some history is missing; retrying." : "Some history is missing. Select Retry to try again.");
                setHistoryErrorState((current) => !isCurrentRequest() ? current : ({
                  historyContextKey: expectedHistoryContextKey,
                  errors: {
                    ...(current.historyContextKey === expectedHistoryContextKey ? current.errors : {}),
                    [descriptor.channel]: message,
                  },
                }));
              }
              if (retryAllowed) scheduleHistoryRetry(expectedHistoryContextKey, expectedHistoryGeneration);
              return;
            }
            const unavailableHistory = payload.coverage.ranges !== undefined
              && payload.excluded_ranges?.some((range) => range.reason !== "future");
            if (unavailableHistory) {
              setHistoryErrorState((current) => !isCurrentRequest() ? current : ({
                historyContextKey: expectedHistoryContextKey,
                errors: {
                  ...(current.historyContextKey === expectedHistoryContextKey ? current.errors : {}),
                  [descriptor.channel]: locale === "zh-CN"
                    ? "部分历史超出来源可查询范围，已有本地数据仍可用。"
                    : "Some history is outside the source's available range. Existing local data remains available.",
                },
              }));
            } else {
              clearHistoryError();
            }
          }
          if (nextPage()) {
            scheduleHistoryContinuation(expectedHistoryContextKey, expectedHistoryGeneration);
          }
        } catch (error: unknown) {
          if (isAbortError(error) || !isCurrentRequest()) return;
          console.warn(`Advanced market ${descriptor.channel} history failed:`, error);
          setHistoryErrorState((current) => {
            if (!isCurrentRequest()) return current;
            const errors = current.historyContextKey === expectedHistoryContextKey
              ? current.errors
              : {};
            return {
              historyContextKey: expectedHistoryContextKey,
              errors: {
                ...errors,
                [descriptor.channel]: error instanceof Error ? describeError(error, error.message) : String(error),
              },
            };
          });
          if (observationHistory) {
            recordObservationAttempt();
            return;
          }
          const retryAllowed = stepMs && lastPageRange && openInterestSampleCells(lastPageRange, stepMs)
            ? failOiRange(lastPageRange)
            : lastGapKey === null || historyGapBudgetRef.current.fail(lastGapKey);
          if (!nativeOi || retryAllowed) {
            scheduleHistoryRetry(expectedHistoryContextKey, expectedHistoryGeneration);
          }
        } finally {
          inFlight.delete(requestKey);
          const remainingRanges = (inFlightCoverage.get(coverageKey) || []).filter(
            (range) => range !== inFlightRange,
          );
          if (remainingRanges.length > 0) inFlightCoverage.set(coverageKey, remainingRanges);
          else inFlightCoverage.delete(coverageKey);
          controllers.delete(controller);
          if (stepMs && requestRange.endMs < requested.endMs && isCurrentRequest()) {
            const nextRange = nextUncoveredHistoryRange([
              ...(coverage.get(coverageKey) || []),
              ...remainingRanges,
              ...deferredRanges(requested),
            ], requested);
            if (nextRange && nextRange.startMs > requestRange.endMs) {
              scheduleHistoryContinuation(expectedHistoryContextKey, expectedHistoryGeneration);
            }
          }
        }
      })();
    }
    return scheduled;
  }, [capabilitySnapshot, locale, scheduleHistoryContinuation, scheduleHistoryRetry]);

  const ensureVisibleRange = useCallback((range: unknown): boolean => {
    const requested = parseVisibleTimeRange(range);
    const marketScheduled = requested ? loadHistory(requested) : false;
    const liquidationScheduled = liquidations.ensureVisibleRange(range);
    return marketScheduled || liquidationScheduled;
  }, [liquidations, loadHistory]);

  const retry = useCallback(() => {
    invalidateHistoryRequests(true);
    historyRefreshRef.current = true;
    setOiRefreshFallbackContextKey(null);
    setConnectionState({
      identityKey,
      status: streamEnabled ? "connecting" : "disabled",
    });
    setStreamErrorState({ identityKey, error: null });
    setHistoryErrorState({ historyContextKey, errors: {} });
    setRetryToken((value) => value + 1);
    liquidations.retry();
  }, [historyContextKey, identityKey, invalidateHistoryRequests, liquidations, streamEnabled]);

  const retryMarketHistory = useCallback((channel: MarketStateMetricChannel) => {
    const context = activeRef.current;
    const nativeOi = channel === "open_interest" && capabilitySnapshot.openInterestGrid;
    if (!context.metricChannels.includes(channel)
      || (!nativeOi && !capabilitySnapshot.channels[channel].observationsOnly)) return;
    invalidateHistoryRequests();
    const period = channel === "open_interest" ? resolveOpenInterestPeriod(context.interval) : "none";
    const coverageKey = [context.identityKey, channel, period, "sparse"].join(":");
    coverageRef.current.delete(coverageKey);
    coverageExpiryRef.current.delete(coverageKey);
    observedHistoryWindowsRef.current.delete(coverageKey);
    historyRefreshRef.current = channel;
    if (nativeOi) setOiRefreshFallbackContextKey(null);
    setHistoryRetryToken((value) => value + 1);
  }, [capabilitySnapshot, invalidateHistoryRequests]);

  useEffect(() => {
    const identityChanged = coverageIdentityRef.current !== identityKey;
    coverageIdentityRef.current = identityKey;
    setOiRefreshFallbackContextKey(null);
    invalidateHistoryRequests(identityChanged);
    if (!disposedRef.current) {
      setHistoryErrorState({ historyContextKey, errors: {} });
    }
  }, [historyContextKey, identityKey, invalidateHistoryRequests]);

  useEffect(() => {
    streamGenerationRef.current += 1;
    const generation = streamGenerationRef.current;
    const isCurrentStream = (): boolean => !disposedRef.current
      && streamGenerationRef.current === generation
      && activeRef.current.identityKey === identityKey;

    if (!streamEnabled) {
      streamRef.current = null;
      setConnectionState({ identityKey, status: "disabled" });
      setStreamErrorState({ identityKey, error: null });
      advancedMarketDataStore.setConnectionStatus(identity, "disabled");
      return undefined;
    }

    setConnectionState({ identityKey, status: "connecting" });
    setStreamErrorState({ identityKey, error: null });
    advancedMarketDataStore.setConnectionStatus(identity, "connecting");
    const stream = new MarketStreamController({
      url: getAdvancedMarketStreamUrl(),
      identity,
      channels: activeRef.current.requestedChannels,
      onRecords: (records) => {
        if (isCurrentStream()) {
          advancedMarketDataStore.applyRecords(identity, records);
        }
      },
      onStatus: (status) => {
        if (isCurrentStream()) {
          setConnectionState({ identityKey, status });
          if (status === "live") setStreamErrorState({ identityKey, error: null });
          advancedMarketDataStore.setConnectionStatus(identity, status);
        }
      },
      onError: (error) => {
        if (isCurrentStream()) {
          console.warn("Advanced market stream error:", error);
          setStreamErrorState({
            identityKey,
            error: error instanceof Error ? describeError(error, error.message) : String(error),
          });
        }
      },
    });
    streamRef.current = stream;
    stream.start();

    return () => {
      if (streamGenerationRef.current === generation) streamGenerationRef.current += 1;
      stream.close();
      if (streamRef.current === stream) streamRef.current = null;
      advancedMarketDataStore.setConnectionStatus(identity, "disconnected");
    };
  }, [identity, identityKey, retryToken, streamEnabled]);

  useEffect(() => {
    streamRef.current?.setChannels(requestedChannels);
  }, [requestedChannelSignature, requestedChannels]);

  useEffect(() => {
    if (!streamEnabled || requestedChannels.length === 0) return undefined;
    const controller = new AbortController();
    const expectedChannelSignature = requestedChannelSignature;
    void fetchAdvancedMarketSnapshot(identity, requestedChannels, controller.signal)
      .then((payload) => {
        if (!disposedRef.current
          && !controller.signal.aborted
          && activeRef.current.identityKey === identityKey
          && activeRef.current.requestedChannelSignature === expectedChannelSignature) {
          advancedMarketDataStore.applyRecords(identity, payload.data);
        }
      })
      .catch((error: unknown) => {
        if (!isAbortError(error)
          && !disposedRef.current
          && activeRef.current.identityKey === identityKey
          && activeRef.current.requestedChannelSignature === expectedChannelSignature) {
          console.warn("Advanced market snapshot failed:", error);
        }
      });
    return () => controller.abort();
  }, [identity, identityKey, requestedChannelSignature, requestedChannels, retryToken, streamEnabled]);

  useEffect(() => {
    if (!metricsEnabled || !seriesReady) return;
    if (dataMeta.firstTime == null || dataMeta.lastTime == null) return;
    const firstTime = Number(dataMeta.firstTime);
    const lastTime = Number(dataMeta.lastTime);
    if (!Number.isFinite(firstTime) || !Number.isFinite(lastTime)) return;
    const fullRange = {
      startMs: Math.max(0, Math.floor(firstTime * 1000)),
      endMs: Math.max(0, Math.ceil(lastTime * 1000)),
    };
    const barTimes = (seriesStore?.snapshot() || []).map((row) => Number(row.time));
    for (const range of buildTailFirstHistoryRanges(fullRange, barTimes)) {
      loadHistory(range);
    }
  }, [
    dataMeta.firstTime,
    dataMeta.lastTime,
    historyRetryToken,
    loadHistory,
    metricChannelSignature,
    metricsEnabled,
    retryToken,
    seriesStore,
    seriesReady,
    interval,
  ]);

  const marketStudies = useMemo<AdvancedMarketStudyView[]>(() => (
    metricSelections.map((item) => {
      const catalog = marketStudyCatalog(locale)[item.id];
      const capability = metricCapabilities[item.channel];
      const isLiquidation = item.channel === "liquidation";
      const stateCapability = isMarketStateMetricChannel(item.channel)
        ? capabilitySnapshot.channels[item.channel]
        : null;
      const nativeOi = item.channel === "open_interest" && capabilitySnapshot.openInterestGrid;
      const observationHistory = stateCapability?.observationsOnly && !nativeOi;
      const oiRefreshFallback = item.channel === "open_interest"
        && oiRefreshFallbackContextKey === historyContextKey
        ? (locale === "zh-CN" ? "刷新未完成，正在展示本地历史。"
          : "Refresh incomplete. Showing local history.")
        : null;
      const studyError = isLiquidation
        ? liquidations.view.historyError || liquidations.view.error
        : (stateCapability?.history ? oiRefreshFallback || historyErrors[item.channel] : null)
          || (stateCapability?.realtime ? streamError : null)
          || null;
      const error = item.visible ? studyError : null;
      const studyConnectionStatus = isLiquidation
        ? liquidations.view.connectionStatus
        : connectionStatus;
      let status: AdvancedMarketStudyView["status"] = "available";
      if (!capability.supported) status = "unavailable";
      else if (!item.added) status = "available";
      else if (!item.visible) status = "hidden";
      else if (error) status = "error";
      else if (stateCapability?.history && !stateCapability.realtime) status = "active";
      else if (studyConnectionStatus === "live") status = "active";
      else status = "loading";
      return {
        ...item,
        ...catalog,
        category: "contract-data" as const,
        paneTarget: "sub" as const,
        supported: capability.supported,
        supportReason: capability.reason,
        canRefreshHistory: !!stateCapability?.history && (nativeOi || !!observationHistory),
        ...(observationHistory ? {
          historyNote: locale === "zh-CN" ? "仅显示来源返回的观测，历史覆盖未经验证。"
            : "Showing available observations. Historical coverage is unverified.",
        } : {}),
        status,
        error,
      };
    })
  ), [
    connectionStatus,
    capabilitySnapshot,
    historyContextKey,
    historyErrors,
    oiRefreshFallbackContextKey,
    liquidations.view.connectionStatus,
    liquidations.view.error,
    liquidations.view.historyError,
    locale,
    metricCapabilities,
    metricSelections,
    streamError,
  ]);

  const view = useMemo(() => ({
    enabled: enabled || liquidations.view.enabled,
    summaryEnabled,
    metricsEnabled: metricsEnabled || (
      liquidationSelection?.visible === true && liquidationCapability.supported
    ),
    stateMetricsEnabled: metricsEnabled,
    identity,
    identityKey,
    interval,
    seriesKey,
    seriesStore,
    marketStudies,
    metricCapabilities,
    liquidations: liquidations.view,
  }), [
    enabled,
    identity,
    identityKey,
    interval,
    liquidationCapability.supported,
    liquidationSelection?.visible,
    liquidations.view,
    marketStudies,
    metricCapabilities,
    metricsEnabled,
    seriesKey,
    seriesStore,
    summaryEnabled,
  ]);

  return useMemo(() => ({
    view,
    actions: {
      ensureVisibleRange,
      retry,
      retryMarketHistory,
      addMarketStudy,
      removeMarketStudy,
      toggleMarketStudyVisibility,
    },
    status: { enabled: enabled || liquidations.view.enabled, connectionStatus },
  }), [
    addMarketStudy,
    connectionStatus,
    enabled,
    ensureVisibleRange,
    liquidations.view.enabled,
    removeMarketStudy,
    retry,
    retryMarketHistory,
    toggleMarketStudyVisibility,
    view,
  ]);
}
