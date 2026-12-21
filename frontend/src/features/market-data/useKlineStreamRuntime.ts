import { assessRealtimeEffect } from "./quality/klineQualityPolicy.js";
import { useEffect, useLayoutEffect, useRef } from "react";
import type { Dispatch, MutableRefObject, SetStateAction } from "react";
import { markPerfOnce, recordPerfEvent } from "../../runtime/performance/perfMarks.js";
import {
  canonicalizeIntervalValue,
  intervalsSemanticallyEquivalent,
} from "../../utils/intervals.js";
import type { IntervalString } from "../../utils/intervals.js";
import type { ExchangeId, MarketType, SymbolCode } from "../../utils/symbolKey.js";
import type {
  BackfillCompletedMessage,
  CommitChartData,
  KlineStreamControlMessage,
  KlineStreamController,
  PatchCacheTick,
} from "./klineContracts.js";
import { upstreamAvailabilityOf } from "./klineContracts.js";
import { observeMarketWindowVisibility } from "./marketWindowVisibility.js";
import type { KlineSeriesIdentityInput } from "./klineSeriesIdentity.js";
import type { KlineBar } from "./marketDataTypes.js";
import { KlineConsumerRecovery, storedHistoryChangeOf } from "./feed/klineConsumerRecovery.js";
import type { SeriesDataFeed } from "./feed/seriesDataFeed.js";
import { planTargetBarRequest } from "./intervalRequestBudget.js";
import { planInitialViewportCountBack } from "./useChartInitialLoad.js";

const WS_RECONNECT_BASE_DELAY = 2_000;
const WS_RECONNECT_MAX_DELAY = 60_000;
const WS_MAX_RECONNECT_ATTEMPTS = 20;
const WS_PING_INTERVAL = 30_000;
export const WS_KLINE_FRESHNESS_MS = 30_000;
/**
 * Freshness for a feed whose live K-lines arrive about once a minute (Alpaca's
 * IEX minute bars, protocol feature ``ws.kline.minute_cadence``): one bar a
 * minute is a healthy stream, not a stale one.
 */
export const WS_MINUTE_CADENCE_KLINE_FRESHNESS_MS = 150_000;

const KLINE_MINUTE_CADENCE_FEATURE = "ws.kline.minute_cadence";

/** The live-status freshness window for an exchange's declared protocol features. */
export function klineFreshnessMsFor(protocolFeatures: ReadonlySet<string>): number {
  return sharedKlineFreshnessMsFor(protocolFeatures) ?? WS_KLINE_FRESHNESS_MS;
}

/**
 * The shared market cache's freshness for the exchange's series
 * (``SharedMarketCache.setStreamFreshness``); null keeps the cache's default.
 */
export function sharedKlineFreshnessMsFor(protocolFeatures: ReadonlySet<string>): number | null {
  return protocolFeatures.has(KLINE_MINUTE_CADENCE_FEATURE) ? WS_MINUTE_CADENCE_KLINE_FRESHNESS_MS : null;
}
const WS_INITIAL_FALLBACK_DELAY = 4_000;
const POLLING_INTERVAL_MS = 1_000;
// Check repair deadlines and stream freshness locally. The feed still owns
// network backoff and single-flight requests.
const PENDING_REPAIR_POLL_INTERVAL_MS = 500;
const HELD_WINDOW_GAP_SCAN_INTERVAL_MS = 15_000;
const WS_RECOVERY_COUNT_BACK = 1_500;
export const WS_RECOVERY_SOURCE_ROW_BUDGET = 20_000;

export function planKlineRecoveryCountBack(
  interval: IntervalString,
  nativeIntervalValues: readonly IntervalString[],
  desiredCountBack = WS_RECOVERY_COUNT_BACK,
  tradeCandlesAvailable = false,
): number {
  return planTargetBarRequest({
    desiredTargetBars: desiredCountBack,
    interval,
    nativeIntervals: nativeIntervalValues,
    tradeCandlesAvailable,
    sourceRowBudget: WS_RECOVERY_SOURCE_ROW_BUDGET,
  })?.targetBars ?? desiredCountBack;
}

export function planHeldKlineRecoveryCountBack(
  interval: IntervalString,
  nativeIntervalValues: readonly IntervalString[],
  heldBarCount: number,
  tradeCandlesAvailable = false,
): number {
  // A reconnect must not deepen an unfinished viewport into full history.
  // Retain already loaded depth; the normal hydration lane owns expansion.
  const viewport = planInitialViewportCountBack(interval, nativeIntervalValues, tradeCandlesAvailable);
  const held = Number.isFinite(heldBarCount) ? Math.max(0, Math.floor(heldBarCount)) : 0;
  return planKlineRecoveryCountBack(interval, nativeIntervalValues,
    Math.max(viewport, Math.min(WS_RECOVERY_COUNT_BACK, held)), tradeCandlesAvailable);
}

export type KlineWebSocketStatus =
  | "idle"
  | "connecting"
  | "loading"
  | "live"
  | "fallback"
  | "reconnecting"
  /** The backend reports the exchange unreachable for this instrument. */
  | "offline";

export interface KlineTransportConditions {
  upstreamOffline: boolean;
  windowVisible: boolean;
  consumerRecoveryRequired: boolean;
}

/**
 * Final transport status shown for a chart. An exchange outage outranks every
 * local state: held bars may still render, but nothing can make them current
 * until the backend reports the exchange reachable again.
 */
export function resolveKlineTransportStatus(
  next: KlineWebSocketStatus,
  conditions: KlineTransportConditions,
): KlineWebSocketStatus {
  if (next === "idle") return next;
  if (conditions.upstreamOffline) return "offline";
  if (next === "offline") return "reconnecting";
  return !conditions.windowVisible || conditions.consumerRecoveryRequired ? "reconnecting" : next;
}

export interface KlineStreamAcknowledgementState {
  activeIntervals: IntervalString[];
  rejectedIntervals: IntervalString[];
  lastObservedAt: Record<string, number>;
}

function canonicalIntervals(intervals: readonly IntervalString[] = []): IntervalString[] {
  const canonical: IntervalString[] = [];
  const seen = new Set<IntervalString>();
  intervals.forEach((interval) => {
    const value = canonicalizeIntervalValue(interval) || String(interval || "").trim();
    if (!value || seen.has(value)) return;
    seen.add(value);
    canonical.push(value);
  });
  return canonical;
}

export function createKlineStreamAcknowledgementState(): KlineStreamAcknowledgementState {
  return { activeIntervals: [], rejectedIntervals: [], lastObservedAt: {} };
}

export function reduceKlineStreamControlMessage(
  previous: KlineStreamAcknowledgementState,
  message: KlineStreamControlMessage,
): KlineStreamAcknowledgementState {
  const active = new Set(canonicalIntervals(previous.activeIntervals));
  const rejected = new Set(canonicalIntervals(previous.rejectedIntervals));
  const accepted = canonicalIntervals(message.intervals);
  const requested = canonicalIntervals(message.requested_intervals);
  const failed = canonicalIntervals(message.failed?.map((failure) => failure.interval));

  if (message.active_intervals !== undefined) {
    active.clear();
    canonicalIntervals(message.active_intervals).forEach((interval) => active.add(interval));
  } else if (message.type === "subscribed") {
    accepted.forEach((interval) => active.add(interval));
  } else if (message.type === "unsubscribed") {
    accepted.forEach((interval) => active.delete(interval));
  }

  accepted.forEach((interval) => rejected.delete(interval));
  failed.forEach((interval) => {
    active.delete(interval);
    rejected.add(interval);
  });

  if (message.type === "subscribed" && message.requested_intervals !== undefined) {
    requested.forEach((interval) => {
      if (!active.has(interval)) rejected.add(interval);
    });
  }

  return {
    activeIntervals: Array.from(active),
    rejectedIntervals: Array.from(rejected),
    lastObservedAt: Object.fromEntries(Object.entries(previous.lastObservedAt)
      .filter(([interval]) => active.has(interval))),
  };
}

export function acknowledgeKlineStreamInterval(
  previous: KlineStreamAcknowledgementState,
  interval: IntervalString,
  nowMs = Date.now(),
): KlineStreamAcknowledgementState {
  const canonical = canonicalizeIntervalValue(interval) || String(interval || "").trim();
  if (!canonical) return previous;
  const active = new Set(canonicalIntervals(previous.activeIntervals));
  const rejected = new Set(canonicalIntervals(previous.rejectedIntervals));
  active.add(canonical);
  rejected.delete(canonical);
  return {
    activeIntervals: Array.from(active),
    rejectedIntervals: Array.from(rejected),
    lastObservedAt: { ...previous.lastObservedAt, [canonical]: nowMs },
  };
}

export function retainTrackedKlineStreamRejections(
  previous: KlineStreamAcknowledgementState,
  trackedIntervals: readonly IntervalString[],
): KlineStreamAcknowledgementState {
  const tracked = new Set(canonicalIntervals(trackedIntervals));
  return {
    activeIntervals: previous.activeIntervals,
    rejectedIntervals: previous.rejectedIntervals.filter((interval) => tracked.has(interval)),
    lastObservedAt: Object.fromEntries(Object.entries(previous.lastObservedAt)
      .filter(([interval]) => tracked.has(interval))),
  };
}

export function getKlineStreamIntervalStatus(
  state: KlineStreamAcknowledgementState,
  interval: IntervalString,
  nowMs = Date.now(),
  sharedStreamCurrent = false,
  freshnessMs = WS_KLINE_FRESHNESS_MS,
): Extract<KlineWebSocketStatus, "connecting" | "loading" | "live" | "fallback"> {
  if (state.activeIntervals.some((candidate) => (
    intervalsSemanticallyEquivalent(candidate, interval)
  ))) {
    const canonical = canonicalizeIntervalValue(interval) || interval;
    const observedAt = state.lastObservedAt[canonical];
    return sharedStreamCurrent || (observedAt !== undefined && nowMs - observedAt >= 0 && nowMs - observedAt < freshnessMs)
      ? "live" : "loading";
  }
  if (state.rejectedIntervals.some((candidate) => (
    intervalsSemanticallyEquivalent(candidate, interval)
  ))) return "fallback";
  return "connecting";
}

export interface UseKlineStreamRuntimeOptions {
  enabled: boolean;
  historyReady: boolean;
  webSocketEnabled: boolean;
  symbol: SymbolCode;
  exchange: ExchangeId;
  marketType: MarketType;
  seriesIdentity?: KlineSeriesIdentityInput;
  nativeIntervalValues: readonly IntervalString[];
  tradeCandlesAvailable?: boolean;
  trackedIntervals: readonly IntervalString[];
  intervalRef: MutableRefObject<IntervalString>;
  seriesDataFeed: SeriesDataFeed;
  commitPatchedChartData: CommitChartData;
  patchCacheTick: PatchCacheTick;
  getCacheRows(series: {
    exchange: ExchangeId;
    marketType: MarketType;
    symbol: SymbolCode;
    interval: IntervalString;
  }): KlineBar[];
  updateLastPrice(candidate: KlineBar, interval: IntervalString): void;
  updateRealtimePrice(closePrice: number): void;
  handleBackfillCompleted(message: BackfillCompletedMessage): boolean;
  setWsStatus: Dispatch<SetStateAction<KlineWebSocketStatus>>;
  isRightTruncated(interval: IntervalString): boolean;
  hasCurrentSharedStream?(interval: IntervalString): boolean;
  /** How long an observed K-line keeps the stream live (``klineFreshnessMsFor``). */
  klineFreshnessMs?: number;
}

export function useKlineStreamRuntime({
  enabled,
  historyReady,
  webSocketEnabled,
  symbol,
  exchange,
  marketType,
  seriesIdentity,
  nativeIntervalValues,
  tradeCandlesAvailable = false,
  trackedIntervals,
  intervalRef,
  seriesDataFeed,
  commitPatchedChartData,
  patchCacheTick,
  getCacheRows,
  updateLastPrice,
  updateRealtimePrice,
  handleBackfillCompleted,
  setWsStatus,
  hasCurrentSharedStream,
  isRightTruncated,
  klineFreshnessMs = WS_KLINE_FRESHNESS_MS,
}: UseKlineStreamRuntimeOptions): void {
  const subscriptionRef = useRef<KlineStreamController | null>(null);
  const trackedIntervalsRef = useRef(trackedIntervals);
  const reconcileTrackedIntervalsRef = useRef<((
    intervals: readonly IntervalString[],
  ) => void) | null>(null);

  useEffect(() => {
    trackedIntervalsRef.current = trackedIntervals;
  }, [trackedIntervals]);

  useLayoutEffect(() => {
    const streamSeries = { exchange, marketType, symbol, ...seriesIdentity };
    const intervalStatus = (
      state: KlineStreamAcknowledgementState,
      interval: IntervalString,
      nowMs = Date.now(),
      sharedStreamCurrent = false,
    ) => getKlineStreamIntervalStatus(state, interval, nowMs, sharedStreamCurrent, klineFreshnessMs);
    const startPendingRepairPolling = (recoverConsumer?: () => void, checkFreshness?: () => void) => {
      let inFlight = false;
      // Query-triggered repairs may not emit a stream completion event.
      const timer = setInterval(() => {
        checkFreshness?.();
        if (inFlight) return;
        recoverConsumer?.();
        const series = { ...streamSeries, interval: intervalRef.current };
        if (seriesDataFeed.pendingRepairCount(series) === 0) return;
        inFlight = true;
        void seriesDataFeed.pollPendingRepairs(series, { maxRequests: 2 })
          .finally(() => { inFlight = false; });
      }, PENDING_REPAIR_POLL_INTERVAL_MS);
      return () => clearInterval(timer);
    };
    if (!enabled) {
      setWsStatus("idle");
      return historyReady ? startPendingRepairPolling() : undefined;
    }
    let active = true;
    const consumerRecovery = new KlineConsumerRecovery({ windowRows: (series) => getCacheRows(series) });
    let nextConsumerRecoveryAt = 0;
    let windowVisible = true;
    let upstreamOffline = false;
    let suspendedAt: number | null = null;
    const suspendedTails = new Map<string, readonly KlineBar[]>();
    const setTransportStatus: typeof setWsStatus = (status) => setWsStatus((previous) => {
      const next = typeof status === "function" ? status(previous) : status;
      return resolveKlineTransportStatus(next, {
        upstreamOffline,
        windowVisible,
        consumerRecoveryRequired: !isRightTruncated(intervalRef.current)
          && consumerRecovery.requiredFor(intervalRef.current),
      });
    });
    let subscription: KlineStreamController | null = null;
    let reconnectTimer: ReturnType<typeof setTimeout> | null = null;
    let pingTimer: ReturnType<typeof setInterval> | null = null;
    let pollInterval: ReturnType<typeof setInterval> | null = null;
    let heldWindowGapScanInterval: ReturnType<typeof setInterval> | null = null;
    let pollingInFlight = false;
    let reconnectDelay = WS_RECONNECT_BASE_DELAY;
    let reconnectAttempts = 0;
    let needsReconnectHistory = false;
    let acknowledgementState = createKlineStreamAcknowledgementState();
    // A newly joined chart can use the owner's still-current observation.
    // Query it each time; do not manufacture a new per-chart freshness time.
    const currentStatus = (interval: IntervalString) => intervalStatus(acknowledgementState, interval,
      Date.now(), hasCurrentSharedStream?.(interval) ?? false);

    const stopPing = () => {
      if (pingTimer) {
        clearInterval(pingTimer);
        pingTimer = null;
      }
    };

    const startPing = () => {
      stopPing();
      pingTimer = setInterval(() => {
        subscription?.sendPing();
        // A healthy local socket/ACK does not establish a healthy upstream.
        // Recheck observed data on the existing heartbeat, without treating
        // an inactive market as proof that its connection is disconnected.
        applyAcknowledgedStatus();
      }, WS_PING_INTERVAL);
    };

    const stopPolling = () => {
      if (pollInterval) {
        clearInterval(pollInterval);
        pollInterval = null;
      }
    };

    const startPolling = () => {
      if (pollInterval) return;
      recordPerfEvent("ws.kline.polling.start", { symbol, marketType, exchange });
      pollInterval = setInterval(async () => {
        if (!active) return;
        if (pollingInFlight) return;
        pollingInFlight = true;
        try {
          const currentIntv = intervalRef.current;
          const result = await seriesDataFeed.getLatest(
            { ...streamSeries, interval: currentIntv },
            { limit: 2, source: "polling-latest", commit: "patch-active" },
          );
          if (
            !active
            || !intervalsSemanticallyEquivalent(currentIntv, intervalRef.current)
            || result.stale
            || result.active === false
            || !result?.data?.length
          ) return;

          const latestTick = result.data[result.data.length - 1];
          if (latestTick) updateLastPrice(latestTick, currentIntv);
          const acknowledgedStatus = currentStatus(currentIntv);
          setTransportStatus((previous) => {
            if (acknowledgedStatus === "live") return "live";
            if (acknowledgedStatus === "fallback") return "fallback";
            if (acknowledgedStatus === "loading") return "loading";
            return previous === "connecting" || previous === "reconnecting"
              ? previous
              : "fallback";
          });
        } catch (pollErr) {
          console.warn("Polling fallback failed:", pollErr);
        } finally {
          pollingInFlight = false;
        }
      }, POLLING_INTERVAL_MS);
    };

    const applyAcknowledgedStatus = () => {
      if (!webSocketEnabled) {
        startPolling();
        setTransportStatus("fallback");
        return;
      }
      const currentIntv = intervalRef.current;
      const status = currentStatus(currentIntv);
      if (status === "live") {
        stopPolling();
        setTransportStatus("live");
        markPerfOnce("ws.kline.live", {
          symbol,
          marketType,
          exchange,
          interval: currentIntv,
          source: "observed-kline",
        });
        return;
      }
      startPolling();
      setTransportStatus(status);
    };

    const applyUpstreamAvailability = (offline: boolean) => {
      if (upstreamOffline === offline) return;
      upstreamOffline = offline;
      recordPerfEvent(offline ? "ws.kline.upstreamOffline" : "ws.kline.upstreamOnline", {
        symbol, marketType, exchange,
      });
      if (offline) {
        // Held bars stay visible but are no longer current. Only data observed
        // after the exchange returns may claim live again.
        acknowledgementState = { ...acknowledgementState, lastObservedAt: {} };
        setTransportStatus("offline");
        return;
      }
      applyAcknowledgedStatus();
    };

    const recoverConsumer = () => {
      if (!active || !consumerRecovery.required || Date.now() < nextConsumerRecoveryAt) return;
      nextConsumerRecoveryAt = Date.now() + 10_000;
      void consumerRecovery.recover(seriesDataFeed, (candidate) => {
        const status = intervalStatus(acknowledgementState, candidate);
        // ACK permits a readback. Only observed current data establishes live.
        return !webSocketEnabled || status === "loading" || status === "live";
      }).then((resumed) => {
        if (!active) return;
        for (const result of resumed) {
          if (intervalsSemanticallyEquivalent(result.series.interval, intervalRef.current)) {
            updateLastPrice(result.latest, result.series.interval);
          }
        }
        setTransportStatus(currentStatus(intervalRef.current));
      });
    };

    const reconcileTrackedIntervals = (intervals: readonly IntervalString[]) => {
      acknowledgementState = retainTrackedKlineStreamRejections(
        acknowledgementState,
        intervals,
      );
      applyAcknowledgedStatus();
    };
    reconcileTrackedIntervalsRef.current = reconcileTrackedIntervals;

    const clearReconnectTimer = () => {
      if (reconnectTimer === null) return;
      clearTimeout(reconnectTimer);
      reconnectTimer = null;
    };

    const scheduleReconnect = () => {
      clearReconnectTimer();
      reconnectAttempts += 1;
      if (reconnectAttempts > WS_MAX_RECONNECT_ATTEMPTS) {
        console.warn(`WS: exceeded ${WS_MAX_RECONNECT_ATTEMPTS} reconnect attempts, staying on polling fallback`);
        setTransportStatus("fallback");
        return;
      }

      console.log(`WS: scheduling reconnect #${reconnectAttempts} in ${reconnectDelay}ms`);
      setTransportStatus("reconnecting");
      reconnectTimer = setTimeout(() => {
        reconnectTimer = null;
        connect();
      }, reconnectDelay);

      reconnectDelay = Math.min(reconnectDelay * 2, WS_RECONNECT_MAX_DELAY);
    };

    const connect = () => {
      if (!active || !webSocketEnabled) return;
      setTransportStatus("connecting");

      if (subscription) {
        subscription.close();
        subscription = null;
      }

      try {
        subscription = seriesDataFeed.subscribeBars(
          streamSeries,
          {
            intervals: trackedIntervalsRef.current,
            onOpen: () => {
              if (!active) return;
              markPerfOnce("ws.kline.open", { symbol, marketType, exchange });
              acknowledgementState = createKlineStreamAcknowledgementState();

              const isReconnection = needsReconnectHistory || reconnectAttempts > 0;
              needsReconnectHistory = false;
              // A new backend subscription re-reports exchange availability.
              upstreamOffline = false;
              clearReconnectTimer();
              reconnectDelay = WS_RECONNECT_BASE_DELAY;
              reconnectAttempts = 0;

              setTransportStatus("connecting");
              startPing();

              if (isReconnection && !isRightTruncated(intervalRef.current)) {
                const currentIntv = intervalRef.current;
                const recoveryCountBack = planHeldKlineRecoveryCountBack(
                  currentIntv,
                  nativeIntervalValues,
                  getCacheRows({ ...streamSeries, interval: currentIntv }).length,
                  tradeCandlesAvailable,
                );
                console.log(`[WS-Recovery] Reconnected, reloading recent bars for ${symbol}@${currentIntv}`);
                if (recoveryCountBack <= 0) {
                  console.warn(`[WS-Recovery] Skipped ${currentIntv}; source-history budget exceeded`);
                } else seriesDataFeed.getRecoveryHistory(
                  { ...streamSeries, interval: currentIntv },
                  { countBack: recoveryCountBack, source: "ws-reconnect-history" },
                )
                  .then((result) => {
                    if (
                      !active
                      || result.stale
                      || result.active === false
                    ) return;
                    const latest = result.data[result.data.length - 1];
                    if (latest) updateLastPrice(latest, currentIntv);
                    void seriesDataFeed.repairVisibleGaps(
                      { ...streamSeries, interval: currentIntv },
                      result.data,
                      null,
                      { source: "ws-reconnect-gap-planner" },
                    );
                    void seriesDataFeed.pollPendingRepairs(
                      { ...streamSeries, interval: currentIntv },
                      { force: true },
                    );
                    console.log(`[WS-Recovery] Reloaded ${result.data.length} bars after reconnect`);
                  })
                  .catch((err) => {
                    console.warn("[WS-Recovery] Failed to recover after reconnect:", err);
                  });
              }
            },
            onStreamStatus: (msg) => {
              if (!active) return;
              const upstream = upstreamAvailabilityOf(msg);
              if (upstream) {
                applyUpstreamAvailability(upstream === "offline");
                return;
              }
              if (intervalsSemanticallyEquivalent(msg.interval, intervalRef.current)) {
                if (
                  msg.status === "live"
                  && intervalStatus(
                    acknowledgementState,
                    intervalRef.current,
                  ) === "live"
                ) {
                  stopPolling();
                  setTransportStatus("live");
                }
                if (msg.status === "reconnecting" || msg.status === "source_gap") {
                  const canonical = canonicalizeIntervalValue(msg.interval || "");
                  if (canonical) delete acknowledgementState.lastObservedAt[canonical];
                  if (msg.status === "reconnecting") startPolling();
                  setTransportStatus("reconnecting");
                }
              }
            },
            onControlMessage: (message) => {
              if (!active) return;
              const previousIntervals = acknowledgementState.activeIntervals;
              acknowledgementState = reduceKlineStreamControlMessage(
                acknowledgementState,
                message,
              );
              applyAcknowledgedStatus();
              if (acknowledgementState.activeIntervals.some((interval) => !previousIntervals.includes(interval))) {
                nextConsumerRecoveryAt = 0;
              }
              recoverConsumer();
            },
            onBackfillCompleted: (msg) => {
              if (!active) return false;
              const handled = handleBackfillCompleted(msg);
              if (handled && (!msg.symbol || msg.symbol === symbol)
                && (!msg.exchange || msg.exchange === exchange)
                && (!msg.market_type || msg.market_type === marketType)) {
                consumerRecovery.observeAvailability(storedHistoryChangeOf(msg));
                recoverConsumer();
              }
              return handled;
            },
            onKline: ({ interval: msgInterval, tick, message }) => {
              if (!active) return;
              const currentIntv = intervalRef.current;

              const series = { ...streamSeries, interval: msgInterval };
              const heldRows = getCacheRows(series);
              const latest = heldRows.at(-1);
              // The normal forming path is O(1); only historical events search.
              const held = latest?.time === tick.time ? latest
                : latest && tick.time < latest.time ? heldRows.find((row) => row.time === tick.time) : undefined;
              const effect = assessRealtimeEffect(tick, message.event_type, held, latest?.time ?? null);
              const fresh = message.continuity_replayed !== true;
              if (!effect.accepted) return;
              // A staged recovery read of this bucket is older than the amendment.
              const amended = message.event_type === "bar.amended";
              if (amended) consumerRecovery.observeAmendment(series, tick);
              if (effect.requiresReadback && held) {
                consumerRecovery.capture(seriesDataFeed, series, [held]);
              }
              if (fresh && effect.updatesFreshness) {
                acknowledgementState = acknowledgeKlineStreamInterval(
                  acknowledgementState,
                  msgInterval,
                );
                // A forming row linked to a verified closed-range readback ends
                // recovery here; the tick commit below then re-reads the label.
                consumerRecovery.observeRealtime(seriesDataFeed, series, tick, message.stream_version);
              }

              if (fresh && effect.updatesQuote && msgInterval === "1m" && tick.close != null) {
                updateRealtimePrice(tick.close);
              }

              // Fence both the rendered interval and background tracked/base
              // intervals before either store path observes the realtime row.
              seriesDataFeed.recordRealtimeRows(
                { ...streamSeries, interval: msgInterval },
                [tick],
              );

              const currentIntervalTick = intervalsSemanticallyEquivalent(msgInterval, currentIntv);
              const commitTick = () => {
                if (!active) return;
                if (currentIntervalTick) {
                  applyAcknowledgedStatus();
                  // The active interval shares one window store with the cache;
                  // commitPatchedChartData applies the tick and keeps React
                  // meta (barCount, coverage) in sync. Applying it twice via
                  // patchCacheTick first would turn the commit into a NOOP.
                  markPerfOnce("ws.kline.firstTick", { symbol, marketType, exchange, interval: currentIntv });
                  commitPatchedChartData(symbol, currentIntv, [tick], { source: "kline-ws" });
                  if (fresh && effect.updatesQuote) updateLastPrice(tick, currentIntv);
                } else {
                  patchCacheTick(symbol, msgInterval, tick, { marketType, exchange });
                }
              };
              // Admission is ordered and independent of visibility or RAF. The
              // display subscriber coalesces only after the owner has committed.
              commitTick();
              if (effect.requiresReadback || amended) recoverConsumer();
            },
            onParseError: (parseErr) => {
              console.error("WS parse failed:", parseErr);
            },
            onError: () => {
              if (!active) return;
              startPolling();
            },
            onClose: (_event, controller) => {
              if (!active) return;
              needsReconnectHistory = true;
              for (const interval of trackedIntervalsRef.current) {
                const series = { ...streamSeries, interval };
                consumerRecovery.capture(seriesDataFeed, series, getCacheRows(series),
                  { rightTruncated: isRightTruncated(interval) });
              }
              nextConsumerRecoveryAt = 0;
              acknowledgementState = createKlineStreamAcknowledgementState();
              stopPing();
              startPolling();
              if (controller.reconnects) setTransportStatus("reconnecting");
              else scheduleReconnect();
            },
          },
        );
        subscriptionRef.current = subscription;
      } catch (connectErr) {
        console.warn("WS initialization failed:", connectErr);
        startPolling();
        scheduleReconnect();
      }
    };

    if (webSocketEnabled) {
      connect();
    } else {
      startPolling();
      setTransportStatus("fallback");
    }

    const stopPendingRepairPolling = startPendingRepairPolling(recoverConsumer, () => {
      // A feed can go silent just after a heartbeat. Expire its live label on
      // the existing local maintenance tick, even if a history repair is slow.
      // The shared stream and minute-cadence freshness rules still apply.
      if (!active || !webSocketEnabled || !windowVisible || upstreamOffline
        || pingTimer === null || pollInterval !== null) return;
      if (currentStatus(intervalRef.current) === "loading") applyAcknowledgedStatus();
    });

    heldWindowGapScanInterval = setInterval(() => {
      if (!active) return;
      const currentIntv = intervalRef.current;
      const series = { ...streamSeries, interval: currentIntv };
      const heldRows = getCacheRows(series);
      if (heldRows.length < 2) return;
      void seriesDataFeed.repairVisibleGaps(series, heldRows, null, {
        source: "ws-held-window-gap-scan",
      });
    }, HELD_WINDOW_GAP_SCAN_INTERVAL_MS);

    const stopObservingVisibility = observeMarketWindowVisibility((visible) => {
      if (!active || windowVisible === visible) return;
      windowVisible = visible;
      if (!visible) {
        suspendedAt = Date.now();
        for (const interval of trackedIntervalsRef.current) {
          const series = { ...streamSeries, interval };
          if (!isRightTruncated(interval)) suspendedTails.set(interval, getCacheRows(series).slice(-1));
        }
        setTransportStatus("reconnecting");
        return;
      }
      // Retain the pre-suspension row even if closed ticks advanced the Store.
      // Restore must catch up without requiring another WS tick or a 15s hide.
      for (const interval of trackedIntervalsRef.current) {
        const series = { ...streamSeries, interval };
        consumerRecovery.capture(seriesDataFeed, series,
          suspendedTails.get(interval) ?? getCacheRows(series).slice(-1),
          { discoverTail: true, rightTruncated: isRightTruncated(interval) });
      }
      recordPerfEvent("ws.kline.visibilityRecovery", {
        symbol, marketType, exchange, hiddenMs: suspendedAt === null ? 0 : Date.now() - suspendedAt,
      });
      suspendedAt = null;
      suspendedTails.clear();
      applyAcknowledgedStatus();
      nextConsumerRecoveryAt = 0;
      recoverConsumer();
    });

    const initialFallbackTimer = webSocketEnabled ? setTimeout(() => {
      if (
        active
        && !pollInterval
        && currentStatus(intervalRef.current) !== "live"
      ) {
        startPolling();
      }
    }, WS_INITIAL_FALLBACK_DELAY) : null;

    return () => {
      active = false;
      stopObservingVisibility();
      consumerRecovery.close();
      if (initialFallbackTimer) clearTimeout(initialFallbackTimer);
      clearReconnectTimer();
      stopPing();
      stopPolling();
      stopPendingRepairPolling();
      if (heldWindowGapScanInterval) clearInterval(heldWindowGapScanInterval);
      if (subscription) {
        subscription.close();
      }
      if (subscriptionRef.current === subscription) {
        subscriptionRef.current = null;
      }
      if (reconcileTrackedIntervalsRef.current === reconcileTrackedIntervals) {
        reconcileTrackedIntervalsRef.current = null;
      }
    };
  }, [
    commitPatchedChartData,
    enabled,
    exchange,
    getCacheRows,
    handleBackfillCompleted,
    hasCurrentSharedStream,
    historyReady,
    intervalRef,
    isRightTruncated,
    klineFreshnessMs,
    marketType,
    nativeIntervalValues,
    tradeCandlesAvailable,
    patchCacheTick,
    seriesDataFeed,
    seriesIdentity,
    setWsStatus,
    symbol,
    updateLastPrice,
    updateRealtimePrice,
    webSocketEnabled,
  ]);

  useEffect(() => {
    reconcileTrackedIntervalsRef.current?.(trackedIntervals);
    subscriptionRef.current?.updateIntervals(trackedIntervals);
  }, [trackedIntervals]);
}
