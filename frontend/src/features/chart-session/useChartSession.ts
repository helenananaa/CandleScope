import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { t } from "../../i18n/index.js";
import { useCustomIntervals } from "./customIntervalStore.js";
import {
  buildSortedIntervals,
  getBaseWsIntervals,
  getBasisUnknownIntervals,
  getExchangeConfig,
  getNativeIntervals,
  isNativeIntervalSupported,
  useExchangeCatalog,
} from "./exchangeCatalogRuntime.js";
import {
  canonicalizeIntervalValue,
  formatIntervalLabel,
  intervalsSemanticallyEquivalent,
} from "../../utils/intervals.js";
import { useIntervalNoticeRuntime } from "./intervalNoticeRuntime.js";
import { loadInitialChartSession, updateUserPref } from "./chartSessionModel.js";
import {
  canResolveIntervalForSeriesIdentity,
  hasTradeCandleSource,
  getExchangeMarketTypes,
  getFallbackIntervalAfterCustomClear,
  getFallbackIntervalAfterCustomRemove,
  isExchangeIntervalCapabilityAvailable,
  resolveRequestedInterval,
} from "./intervalPolicy.js";
import {
  buildChartSessionKey,
  CHART_SESSION_TRANSITION_TYPES,
  createChartSessionTransition,
  decideControlledSessionApply,
} from "./chartSessionTransition.js";
import { buildChartDatasetKey } from "./chartDatasetKey.js";
import { buildRealtimeTrackedIntervals } from "./trackedIntervalsPolicy.js";
import { useFavoriteIntervals } from "./intervalFavoritesStore.js";
import { rankWarmIntervals, recordIntervalUse, useIntervalUsage } from "./intervalUsageStore.js";
import { getVisibleRangeForInterval, saveVisibleRangeForInterval } from "./visibleRangeStorage.js";
import {
  isLegacyKlineSeriesIdentity,
  klineSeriesIdentityKey,
  resolveKlineSeriesIdentity,
  type ResolvedKlineSeriesIdentity,
} from "../market-data/klineSeriesIdentity.js";
import type {
  ChartSession,
  ChartSessionRuntime,
  ChartSessionTransition,
  ChartSessionTransitionType,
  CreateCustomIntervalResult,
  CustomIntervalRecord,
  ExchangeId,
  IntervalString,
  MarketType,
  SelectSymbolInput,
  SymbolCode,
  UseChartSessionOptions,
} from "./chartSessionTypes.js";

function unavailableIntervalMessage(
  exchange: ExchangeId,
  marketType: MarketType,
  interval: IntervalString,
): string {
  return t("interval.cannotComposeSession", { exchange, marketType, interval });
}

export function useChartSession({
  chartSurfaceActions,
  exchangeCatalogEnabled = true,
  initialSession: configuredInitialSession = null,
  controlledSession = null,
  onSessionChange = null,
  onSelectionIntent = null,
  onPreviewSeries = null,
  onCancelPreview = null,
  visibleRangeScope = null,
}: UseChartSessionOptions = {}): ChartSessionRuntime {
  const [initialSession] = useState(() => {
    const fallback = loadInitialChartSession();
    const configuredInterval = canonicalizeIntervalValue(configuredInitialSession?.interval);
    return {
      exchange: configuredInitialSession?.exchange || fallback.exchange,
      marketType: configuredInitialSession?.marketType || fallback.marketType,
      symbol: configuredInitialSession?.symbol || fallback.symbol,
      interval: configuredInterval || fallback.interval,
    };
  });
  const [symbol, setSymbol] = useState(initialSession.symbol);
  const [exchange, setExchange] = useState(initialSession.exchange);
  const [marketType, setMarketType] = useState(initialSession.marketType);
  const [interval, setInterval] = useState(initialSession.interval);
  const [seriesIdentity, setSeriesIdentity] = useState<ResolvedKlineSeriesIdentity>(() => (
    resolveKlineSeriesIdentity(
      initialSession.exchange,
      configuredInitialSession || undefined,
    )
  ));
  const [lastTransition, setLastTransition] = useState<ChartSessionTransition | null>(null);
  const intervalUsage = useIntervalUsage();
  const favoriteIntervals = useFavoriteIntervals();
  const transitionIdRef = useRef(0);
  const controlledInterval = canonicalizeIntervalValue(controlledSession?.interval);
  const controlledSessionKey = controlledSession && controlledInterval
    ? buildChartSessionKey({ ...controlledSession, interval: controlledInterval })
    : null;
  const lastControlledSessionKeyRef = useRef(controlledSessionKey);

  const { exchangeCatalog, exchangeCatalogStatus } = useExchangeCatalog(exchangeCatalogEnabled);
  const {
    customIntervalRecords,
    savedCustomIntervals,
    addCustomInterval,
    markIntervalUsed,
    removeCustomInterval,
    restoreCustomInterval,
    togglePinCustomInterval,
    clearCustomIntervals,
  } = useCustomIntervals();
  const { intervalNotice, showIntervalNotice } = useIntervalNoticeRuntime();
  const lastRemovedIntervalRef = useRef<CustomIntervalRecord | null>(null);

  const intervalRef = useRef(interval);
  useEffect(() => {
    intervalRef.current = interval;
  }, [interval]);

  const exchangeConfig = useMemo(
    () => getExchangeConfig(exchange, exchangeCatalog),
    [exchange, exchangeCatalog],
  );
  const exchangeMarketTypes = useMemo(
    () => getExchangeMarketTypes(exchangeConfig),
    [exchangeConfig],
  );
  const exchangeLimitations = exchangeConfig.knownLimitations || [];
  const nativeIntervals = useMemo(
    () => getNativeIntervals(exchange, exchangeCatalog, marketType, "history"),
    [exchange, exchangeCatalog, marketType],
  );
  const nativeIntervalValues = useMemo(
    () => nativeIntervals.map((item) => item.value),
    [nativeIntervals],
  );
  const basisUnknownIntervals = useMemo(
    () => getBasisUnknownIntervals(exchange, exchangeCatalog, marketType, "history"),
    [exchange, exchangeCatalog, marketType],
  );
  const basisUnknownRealtimeIntervals = useMemo(
    () => getBasisUnknownIntervals(exchange, exchangeCatalog, marketType, "realtime"),
    [exchange, exchangeCatalog, marketType],
  );
  const tradeCandlesAvailable = isLegacyKlineSeriesIdentity(exchange, seriesIdentity) && hasTradeCandleSource(exchangeCatalog, exchange, marketType);
  const derivedIntervalsAvailable = isLegacyKlineSeriesIdentity(exchange, seriesIdentity);
  const exchangeCapabilityAvailable = isExchangeIntervalCapabilityAvailable(
    exchangeCatalogStatus,
    exchangeCatalog,
    exchange,
    nativeIntervals,
  );
  const historyIntervalAvailable = useMemo(
    () => exchangeCapabilityAvailable
      && canResolveIntervalForSeriesIdentity(
        exchange,
        interval,
        nativeIntervalValues,
        seriesIdentity,
        tradeCandlesAvailable,
        basisUnknownIntervals,
      ),
    [basisUnknownIntervals, exchange, exchangeCapabilityAvailable, interval, nativeIntervalValues, seriesIdentity, tradeCandlesAvailable],
  );
  const intervalGroups = useMemo(
    () => buildSortedIntervals(
      derivedIntervalsAvailable ? savedCustomIntervals : [],
      exchange,
      exchangeCatalog,
      marketType,
    ),
    [derivedIntervalsAvailable, exchange, exchangeCatalog, marketType, savedCustomIntervals],
  );
  const baseWsIntervals = useMemo(
    () => getBaseWsIntervals(exchange, exchangeCatalog, marketType),
    [exchange, exchangeCatalog, marketType],
  );
  const realtimeIntervalAvailable = useMemo(
    () => exchangeCapabilityAvailable
      && canResolveIntervalForSeriesIdentity(
        exchange,
        interval,
        baseWsIntervals,
        seriesIdentity,
        tradeCandlesAvailable,
        basisUnknownRealtimeIntervals,
      ),
    [baseWsIntervals, basisUnknownRealtimeIntervals, exchange, exchangeCapabilityAvailable, interval, seriesIdentity, tradeCandlesAvailable],
  );
  const marketDataReady = exchangeCatalogStatus !== "loading" && historyIntervalAvailable;
  const webSocketReady = marketDataReady && realtimeIntervalAvailable;
  const trackedIntervals = useMemo(
    () => webSocketReady
      ? buildRealtimeTrackedIntervals(interval, baseWsIntervals, "1m", tradeCandlesAvailable, basisUnknownRealtimeIntervals)
      : [],
    [baseWsIntervals, basisUnknownRealtimeIntervals, interval, webSocketReady, tradeCandlesAvailable],
  );
  const prefetchIntervals = useMemo(
    () => rankWarmIntervals({ available: Array.from(new Set([
      ...nativeIntervals.map((item) => item.value),
      ...savedCustomIntervals.filter((candidate) => (
        canResolveIntervalForSeriesIdentity(
          exchange,
          candidate,
          nativeIntervalValues,
          seriesIdentity,
          tradeCandlesAvailable,
          basisUnknownIntervals,
        )
      )),
      ...(canResolveIntervalForSeriesIdentity(
        exchange,
        interval,
        nativeIntervalValues,
        seriesIdentity,
        tradeCandlesAvailable,
        basisUnknownIntervals,
      ) ? [interval] : []),
    ])), active: interval, pinned: [...favoriteIntervals, ...customIntervalRecords.filter(item => item.pinned).map(item => item.value)],
      usage: intervalUsage }),
    [basisUnknownIntervals, customIntervalRecords, exchange, favoriteIntervals, interval, intervalUsage, nativeIntervalValues, nativeIntervals, savedCustomIntervals, seriesIdentity, tradeCandlesAvailable],
  );
  const trackedIntervalsRef = useRef(trackedIntervals);
  useEffect(() => {
    trackedIntervalsRef.current = trackedIntervals;
  }, [trackedIntervals]);

  const datasetKey = useMemo(
    () => buildChartDatasetKey({
      exchange,
      marketType,
      symbol,
      interval,
      ...seriesIdentity,
    }),
    [exchange, interval, marketType, seriesIdentity, symbol],
  );
  const savedVisibleRange = useMemo(
    () => getVisibleRangeForInterval(
      symbol,
      interval,
      marketType,
      exchange,
      visibleRangeScope,
    ),
    [exchange, interval, marketType, symbol, visibleRangeScope],
  );
  const sessionKey = useMemo(
    () => buildChartSessionKey({
      exchange,
      marketType,
      symbol,
      interval,
      ...seriesIdentity,
    }),
    [exchange, interval, marketType, seriesIdentity, symbol],
  );
  const visibleRangeDataMetaRef = useRef<unknown>(null);

  useEffect(() => {
    onSessionChange?.({ exchange, marketType, symbol, interval, ...seriesIdentity });
  }, [exchange, interval, marketType, onSessionChange, seriesIdentity, symbol]);

  const publishTransition = useCallback((
    type: ChartSessionTransitionType,
    nextSession: Partial<ChartSession>,
  ): void => {
    const from = { exchange, marketType, symbol, interval, ...seriesIdentity };
    const to = {
      ...from,
      ...nextSession,
      exchange: nextSession.exchange ?? exchange,
      marketType: nextSession.marketType ?? marketType,
      symbol: nextSession.symbol ?? symbol,
      interval: nextSession.interval ?? interval,
    };
    transitionIdRef.current += 1;
    const transition = createChartSessionTransition({
      id: transitionIdRef.current,
      type,
      from,
      to,
    });
    onSelectionIntent?.(transition);
    setLastTransition(transition);
  }, [exchange, interval, marketType, onSelectionIntent, seriesIdentity, symbol]);

  useEffect(() => {
    if (!controlledSession || !controlledInterval || !controlledSessionKey) return;
    const decision = decideControlledSessionApply(
      controlledSessionKey,
      sessionKey,
      lastControlledSessionKeyRef.current,
    );
    if (decision === "hold") return;
    lastControlledSessionKeyRef.current = controlledSessionKey;
    if (decision === "ack") return;
    const nextSession = { ...controlledSession, interval: controlledInterval };
    const identityChanged = nextSession.exchange !== exchange
      || nextSession.marketType !== marketType
      || nextSession.symbol !== symbol;
    publishTransition(
      identityChanged
        ? CHART_SESSION_TRANSITION_TYPES.SYMBOL_CHANGE
        : CHART_SESSION_TRANSITION_TYPES.INTERVAL_CHANGE,
      nextSession,
    );
    setExchange(nextSession.exchange);
    setMarketType(nextSession.marketType);
    setSymbol(nextSession.symbol);
    setInterval(nextSession.interval);
    setSeriesIdentity(resolveKlineSeriesIdentity(nextSession.exchange, nextSession));
  }, [
    controlledSession,
    controlledInterval,
    controlledSessionKey,
    exchange,
    interval,
    marketType,
    publishTransition,
    sessionKey,
    symbol,
  ]);

  const setDatasetVersionCompat = useCallback((): void => {}, []);

  const refreshDataset = useCallback((): void => {}, []);

  const saveCurrentVisibleRange = useCallback((
    dataMeta: unknown = visibleRangeDataMetaRef.current,
  ): void => {
    const range = chartSurfaceActions?.getVisibleRange?.();
    if (!range) return;
    saveVisibleRangeForInterval(
      symbol,
      interval,
      range,
      marketType,
      exchange,
      dataMeta,
      visibleRangeScope,
    );
  }, [chartSurfaceActions, exchange, interval, marketType, symbol, visibleRangeScope]);

  const handleVisibleRangeChange = useCallback((range: unknown, dataMeta: unknown = null): void => {
    if (dataMeta) {
      visibleRangeDataMetaRef.current = dataMeta;
    }
    saveVisibleRangeForInterval(
      symbol,
      interval,
      range,
      marketType,
      exchange,
      dataMeta ?? visibleRangeDataMetaRef.current,
      visibleRangeScope,
    );
  }, [exchange, interval, marketType, symbol, visibleRangeScope]);

  const updateVisibleRangeDataMeta = useCallback((dataMeta: unknown): void => {
    visibleRangeDataMetaRef.current = dataMeta ?? null;
  }, []);

  useEffect(() => {
    const handleBeforeUnload = () => {
      saveCurrentVisibleRange();
    };
    window.addEventListener("beforeunload", handleBeforeUnload);
    return () => window.removeEventListener("beforeunload", handleBeforeUnload);
  }, [saveCurrentVisibleRange]);

  const resolveSymbolTarget = useCallback((newSymbolOrObj: SymbolCode | SelectSymbolInput): ChartSession => {
    let nextSymbol: SymbolCode;
    let nextMarketType: MarketType;
    let nextExchange: ExchangeId;
    let nextSeriesIdentity: ResolvedKlineSeriesIdentity;
    if (typeof newSymbolOrObj === "object" && newSymbolOrObj !== null) {
      nextSymbol = newSymbolOrObj.symbol;
      nextMarketType = newSymbolOrObj.marketType || "spot";
      nextExchange = newSymbolOrObj.exchange || "binance";
      nextSeriesIdentity = resolveKlineSeriesIdentity(nextExchange, newSymbolOrObj);
    } else {
      nextSymbol = newSymbolOrObj;
      nextMarketType = marketType;
      nextExchange = exchange;
      nextSeriesIdentity = resolveKlineSeriesIdentity(nextExchange);
    }
    const nextInterval = resolveRequestedInterval({
      interval,
      nativeIntervals: getNativeIntervals(nextExchange, exchangeCatalog, nextMarketType, "history"),
    });

    return { exchange: nextExchange, marketType: nextMarketType, symbol: nextSymbol, interval: nextInterval, ...nextSeriesIdentity };
  }, [exchange, exchangeCatalog, interval, marketType]);

  const previewSymbol = useCallback((input: SymbolCode | SelectSymbolInput): void => {
    if (!onPreviewSeries || exchangeCatalogStatus !== "ready") return;
    const target = resolveSymbolTarget(input);
    if (buildChartSessionKey(target) === sessionKey) return;
    const native = getNativeIntervals(target.exchange, exchangeCatalog, target.marketType, "history").map(item => item.value);
    const basisUnknown = getBasisUnknownIntervals(target.exchange, exchangeCatalog, target.marketType, "history");
    if (native.length && canResolveIntervalForSeriesIdentity(target.exchange, target.interval, native, target, false, basisUnknown)) {
      onPreviewSeries(target, native);
    }
  }, [exchangeCatalog, exchangeCatalogStatus, onPreviewSeries, resolveSymbolTarget, sessionKey]);

  const previewInterval = useCallback((nextInterval: IntervalString): void => {
    const canonical = canonicalizeIntervalValue(nextInterval);
    if (!onPreviewSeries || !exchangeCapabilityAvailable || exchangeCatalogStatus !== "ready" || !canonical || canonical === interval
      || !canResolveIntervalForSeriesIdentity(exchange, canonical, nativeIntervalValues, seriesIdentity, false, basisUnknownIntervals)) return;
    onPreviewSeries({ exchange, marketType, symbol, interval: canonical, ...seriesIdentity }, nativeIntervalValues);
  }, [basisUnknownIntervals, exchange, exchangeCapabilityAvailable, exchangeCatalogStatus, interval, marketType, nativeIntervalValues, onPreviewSeries, seriesIdentity, symbol]);
  const cancelPreview = useCallback(() => onCancelPreview?.(), [onCancelPreview]);

  const selectSymbol = useCallback((newSymbolOrObj: SymbolCode | SelectSymbolInput): void => {
    const target = resolveSymbolTarget(newSymbolOrObj);
    const { symbol: nextSymbol, exchange: nextExchange, marketType: nextMarketType, interval: nextInterval } = target;
    const nextSeriesIdentity = resolveKlineSeriesIdentity(nextExchange, target);
    if (
      nextSymbol === symbol
      && nextMarketType === marketType
      && nextExchange === exchange
      && klineSeriesIdentityKey(nextExchange, nextSeriesIdentity)
        === klineSeriesIdentityKey(exchange, seriesIdentity)
    ) return;

    updateUserPref("lastSymbol", nextSymbol);
    updateUserPref("lastMarketType", nextMarketType);
    updateUserPref("lastExchange", nextExchange);
    updateUserPref("lastInterval", nextInterval);

    publishTransition(CHART_SESSION_TRANSITION_TYPES.SYMBOL_CHANGE, {
      exchange: nextExchange,
      marketType: nextMarketType,
      symbol: nextSymbol,
      interval: nextInterval,
      ...nextSeriesIdentity,
    });

    setExchange(nextExchange);
    setMarketType(nextMarketType);
    setSymbol(nextSymbol);
    setInterval(nextInterval);
    setSeriesIdentity(nextSeriesIdentity);
  }, [
    resolveSymbolTarget,
    exchange,
    marketType,
    publishTransition,
    seriesIdentity,
    symbol,
  ]);

  const selectInterval = useCallback((nextInterval: IntervalString): void => {
    const canonicalInterval = canonicalizeIntervalValue(nextInterval);
    if (!canonicalInterval || intervalsSemanticallyEquivalent(canonicalInterval, interval)) return;
    if (exchangeCatalogStatus === "loading") {
      showIntervalNotice({ type: "info", text: t("interval.capabilityLoading") });
      return;
    }
    if (!exchangeCapabilityAvailable || !canResolveIntervalForSeriesIdentity(
      exchange,
      canonicalInterval,
      nativeIntervalValues,
      seriesIdentity,
      tradeCandlesAvailable,
      basisUnknownIntervals,
    )) {
      showIntervalNotice({
        type: "error",
        text: unavailableIntervalMessage(exchange, marketType, canonicalInterval),
      });
      return;
    }
    saveCurrentVisibleRange();
    publishTransition(CHART_SESSION_TRANSITION_TYPES.INTERVAL_CHANGE, { interval: canonicalInterval });
    setInterval(canonicalInterval);
    markIntervalUsed(canonicalInterval);
    recordIntervalUse(canonicalInterval);
    updateUserPref("lastInterval", canonicalInterval);
  }, [basisUnknownIntervals, exchange, exchangeCapabilityAvailable, exchangeCatalogStatus, interval, markIntervalUsed, marketType, nativeIntervalValues, publishTransition, saveCurrentVisibleRange, seriesIdentity, showIntervalNotice, tradeCandlesAvailable]);

  const selectMarketType = useCallback((nextMarketType: MarketType): void => {
    if (!nextMarketType || nextMarketType === marketType) return;
    const nextNativeIntervals = getNativeIntervals(
      exchange,
      exchangeCatalog,
      nextMarketType,
      "history",
    );
    const nextSeriesIdentity = resolveKlineSeriesIdentity(exchange);
    const nextInterval = resolveRequestedInterval({
      interval,
      nativeIntervals: nextNativeIntervals,
    });
    publishTransition(CHART_SESSION_TRANSITION_TYPES.MARKET_TYPE_CHANGE, {
      marketType: nextMarketType,
      interval: nextInterval,
      ...nextSeriesIdentity,
    });
    setMarketType(nextMarketType);
    setInterval(nextInterval);
    setSeriesIdentity(nextSeriesIdentity);
    updateUserPref("lastMarketType", nextMarketType);
    updateUserPref("lastInterval", nextInterval);
  }, [exchange, exchangeCatalog, interval, marketType, publishTransition]);

  // Keep restored/controlled identities intact when capabilities load or change.
  // Readiness gates data work; the chart shows an explicit unavailable state.

  const createCustomInterval = useCallback((
    nextInterval: IntervalString,
    anchorTimeMs?: number,
  ): CreateCustomIntervalResult => {
    if (exchangeCatalogStatus === "loading") {
      return { ok: false, message: t("interval.capabilityLoading") };
    }
    if (!exchangeCapabilityAvailable) {
      return { ok: false, message: t("interval.noHistoryCapability") };
    }
    if (isNativeIntervalSupported(exchange, nextInterval, exchangeCatalog, marketType, "history")) {
      selectInterval(nextInterval);
      return { ok: true, added: false };
    }
    if (!canResolveIntervalForSeriesIdentity(
      exchange,
      nextInterval,
      nativeIntervalValues,
      seriesIdentity,
      tradeCandlesAvailable,
      basisUnknownIntervals,
    )) {
      return {
        ok: false,
        message: unavailableIntervalMessage(exchange, marketType, nextInterval),
      };
    }
    const result = addCustomInterval(nextInterval, { markUsed: true, ...(anchorTimeMs === undefined ? {} : { anchorTimeMs }) });
    if (!result.ok) return { ok: false, message: t("interval.invalidPeriod") };
    selectInterval(result.value);
    showIntervalNotice({ type: "success", text: t("interval.addedAndSwitched", { value: formatIntervalLabel(result.value) }) });
    return { ok: true, added: result.added };
  }, [addCustomInterval, basisUnknownIntervals, exchange, exchangeCapabilityAvailable, exchangeCatalog, exchangeCatalogStatus, marketType, nativeIntervalValues, selectInterval, seriesIdentity, showIntervalNotice, tradeCandlesAvailable]);

  const removeCustomIntervalAction = useCallback((removedInterval: IntervalString): void => {
    const removed = removeCustomInterval(removedInterval);
    if (!removed) return;
    lastRemovedIntervalRef.current = removed;
    if (interval === removedInterval) {
      selectInterval(getFallbackIntervalAfterCustomRemove({
        removedInterval,
        customIntervalRecords,
        nativeIntervals,
        exchange,
        marketType,
        exchangeCatalog,
        isNativeIntervalSupported,
        seriesIdentity,
        basisUnknownIntervals,
      }));
    }
    showIntervalNotice({
      type: "warning",
      text: t("interval.deleted", { value: removedInterval }),
      actionLabel: t("interval.undo"),
      duration: 6500,
    });
  }, [basisUnknownIntervals, customIntervalRecords, exchange, exchangeCatalog, interval, marketType, nativeIntervals, removeCustomInterval, selectInterval, seriesIdentity, showIntervalNotice]);

  const restoreCustomIntervalAction = useCallback((): void => {
    const restored = restoreCustomInterval(lastRemovedIntervalRef.current);
    if (!restored) return;
    lastRemovedIntervalRef.current = null;
    showIntervalNotice({ type: "success", text: t("interval.restored", { value: restored.value }) });
  }, [restoreCustomInterval, showIntervalNotice]);

  const clearCustomIntervalsAction = useCallback((): void => {
    const removed = clearCustomIntervals();
    if (removed.length === 0) return;
    const currentWasRemoved = removed.some((record) => record.value === interval);
    lastRemovedIntervalRef.current = removed[removed.length - 1] || null;
    if (currentWasRemoved) {
      selectInterval(getFallbackIntervalAfterCustomClear({ interval, nativeIntervals }));
    }
    showIntervalNotice({
      type: "warning",
      text: t("interval.clearedNotice", { count: removed.length }),
      actionLabel: t("interval.undoLast"),
      duration: 6500,
    });
  }, [clearCustomIntervals, interval, nativeIntervals, selectInterval, showIntervalNotice]);

  return {
    view: {
      symbol,
      exchange,
      marketType,
      interval,
      ...seriesIdentity,
      sessionKey,
      datasetKey,
      datasetVersion: 0,
      exchangeCatalog,
      exchangeConfig,
      exchangeMarketTypes,
      nativeIntervals,
      basisUnknownIntervals,
      intervalGroups,
      baseWsIntervals,
      trackedIntervals,
      prefetchIntervals,
      customIntervalRecords,
      savedCustomIntervals,
      intervalNotice,
      savedVisibleRange,
    },
    actions: {
      selectSymbol,
      previewSymbol,
      previewInterval,
      cancelPreview,
      selectInterval,
      selectMarketType,
      refreshDataset,
      setDatasetVersion: setDatasetVersionCompat,
      saveCurrentVisibleRange,
      handleVisibleRangeChange,
      updateVisibleRangeDataMeta,
      createCustomInterval,
      removeCustomInterval: removeCustomIntervalAction,
      restoreCustomInterval: restoreCustomIntervalAction,
      clearCustomIntervals: clearCustomIntervalsAction,
      togglePinCustomInterval,
    },
    status: {
      exchangeCatalogStatus,
      exchangeLimitations,
      exchangeCapabilityAvailable,
      tradeCandlesAvailable,
      historyIntervalAvailable,
      realtimeIntervalAvailable,
      marketDataReady,
      webSocketReady,
    },
    events: {
      transitionToken: lastTransition?.id ?? 0,
      lastTransition,
    },
    refs: {
      intervalRef,
      trackedIntervalsRef,
    },
  };
}
