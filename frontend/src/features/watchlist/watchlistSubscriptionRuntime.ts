import { hasTradeCandleSource } from "../chart-session/intervalPolicy.js";
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import type { Dispatch, SetStateAction } from "react";
import {
  fetchSubscriptions,
  getPriceStreamUrl,
  syncWatchlistSymbols,
  updateSubscriptionTier,
} from "../../services/api.js";
import type { SubscriptionListPayload, SubscriptionPayload } from "../../services/apiPayloadParsers.js";
import type {
  CustomIntervalRecord,
  ExchangeCatalog,
  ExchangeCatalogStatus,
  NativeInterval,
} from "../chart-session/chartSessionTypes.js";
import { parseSymbolKey } from "../../utils/symbolKey.js";
import { resolveWatchlistNativeIntervals } from "./watchlistIntervalCapabilityPolicy.js";
import {
  buildFullSubscriptionIntervalSignature,
  getFollowedSeriesResourceSummary,
  getFullSubscriptionResourceSummary,
  getSubscriptionTierRequestOptions,
  shouldResyncFullSubscriptionIntervals,
  subscriptionFullSeries,
  subscriptionSeriesKey,
  watchlistSeriesKey,
} from "./watchlistSubscriptionPolicy.js";
import { createWatchlistPriceStore } from "./watchlistPriceStore.js";
import type {
  WatchlistPriceStore,
  WatchlistPriceTick,
} from "./watchlistPriceStore.js";
import type { SubscriptionTier, WatchlistFullSeries, WatchlistGroup } from "./watchlistTypes.js";
import type { KlineSeriesIdentityInput } from "../market-data/klineSeriesIdentity.js";
import { createWatchlistPriceSocketSession } from "./watchlistPriceSocketSession.js";
import {
  WatchlistTierMutationCoordinator,
  type WatchlistTierMap,
} from "./watchlistTierMutationCoordinator.js";

export type { WatchlistPriceTick } from "./watchlistPriceStore.js";

const WATCHLIST_SYNC_DEBOUNCE_MS = 500;
const PRICE_WS_RECONNECT_MS = 3_000;

export interface WatchlistSubscriptionContext {
  exchangeCatalog?: ExchangeCatalog | null;
  exchangeCatalogStatus?: ExchangeCatalogStatus;
  customIntervalRecords?: CustomIntervalRecord[];
}

export interface UseWatchlistSubscriptionRuntimeOptions {
  watchlists: WatchlistGroup[];
  /** The series each row was saved with, by symbol key; a row without one is the exchange's own. */
  seriesIdentities?: Readonly<Record<string, KlineSeriesIdentityInput>>;
  subscriptionContext?: WatchlistSubscriptionContext;
}

export interface WatchlistSubscriptionRuntime {
  subscriptionTiers: Record<string, SubscriptionTier>;
  /** Full subscriptions of another series than the exchange's own, as the backend follows them. */
  subscriptionSeries: Record<string, WatchlistFullSeries>;
  subscriptionResourceSummaries: Record<string, ReturnType<typeof getFullSubscriptionResourceSummary>>;
  setSubscriptionTiers: Dispatch<SetStateAction<Record<string, SubscriptionTier>>>;
  priceStore: WatchlistPriceStore;
  refreshSubscriptions(): Promise<SubscriptionListPayload>;
  handleTierChange(symbol: string, tier: SubscriptionTier): void;
}

function buildTierMap(subscriptions: SubscriptionPayload[] | null | undefined): Record<string, SubscriptionTier> {
  const tiers: Record<string, SubscriptionTier> = {};
  for (const subscription of subscriptions || []) {
    tiers[subscription.symbol] = subscription.tier;
  }
  return tiers;
}

function optionalFiniteNumber(value: unknown): number | undefined {
  return typeof value === "number" && Number.isFinite(value) ? value : undefined;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

export function parseWatchlistPriceTick(value: unknown): WatchlistPriceTick | null {
  if (!isRecord(value)) return null;
  const record = value;
  if (typeof record.symbol !== "string") return null;
  const price = optionalFiniteNumber(record.price);
  const open = optionalFiniteNumber(record.open);
  const dailyChange = optionalFiniteNumber(record.daily_change);
  const dailyChangePercent = optionalFiniteNumber(record.daily_change_pct);
  const changePercent = optionalFiniteNumber(record.change_pct);
  const parsed: WatchlistPriceTick = {
    ...record,
    symbol: record.symbol,
  };
  delete parsed.price;
  delete parsed.open;
  delete parsed.daily_change;
  delete parsed.daily_change_pct;
  delete parsed.change_pct;
  delete parsed.stale;
  if (record.stale === true) parsed.stale = true;
  if (price !== undefined) parsed.price = price;
  if (open !== undefined) parsed.open = open;
  if (dailyChange !== undefined) parsed.daily_change = dailyChange;
  if (dailyChangePercent !== undefined) parsed.daily_change_pct = dailyChangePercent;
  if (changePercent !== undefined) parsed.change_pct = changePercent;
  return parsed;
}

export function resolveWatchlistFullSubscriptionInputs(
  symbol: string,
  exchangeCatalog: ExchangeCatalog | null,
  customIntervalRecords: CustomIntervalRecord[] = [],
  exchangeCatalogStatus: ExchangeCatalogStatus = "loading",
): { nativeIntervals: NativeInterval[]; customIntervalRecords: CustomIntervalRecord[]; tradeCandlesAvailable?: boolean } {
  const parsed = parseSymbolKey(symbol);
  const resolvedNativeIntervals = resolveWatchlistNativeIntervals({
    exchange: parsed.exchange,
    marketType: parsed.marketType,
    purpose: "realtime",
    exchangeCatalog,
    exchangeCatalogStatus,
  });
  return {
    ...(exchangeCatalogStatus === "ready" && hasTradeCandleSource(exchangeCatalog, parsed.exchange, parsed.marketType) ? { tradeCandlesAvailable: true } : {}),
    nativeIntervals: resolvedNativeIntervals,
    customIntervalRecords: resolvedNativeIntervals.length > 0 ? customIntervalRecords : [],
  };
}

export function canIssueWatchlistFullSubscriptionRequest({
  nativeIntervals,
}: {
  nativeIntervals: readonly NativeInterval[];
}): boolean {
  return nativeIntervals.length > 0;
}

const NO_SERIES_IDENTITIES: Readonly<Record<string, KlineSeriesIdentityInput>> = Object.freeze({});

export function useWatchlistSubscriptionRuntime({
  watchlists,
  seriesIdentities = NO_SERIES_IDENTITIES,
  subscriptionContext = {},
}: UseWatchlistSubscriptionRuntimeOptions): WatchlistSubscriptionRuntime {
  const [subscriptionTiers, setSubscriptionTiers] = useState<Record<string, SubscriptionTier>>({});
  const [subscriptionIntervalSignatures, setSubscriptionIntervalSignatures] = useState<Record<string, string>>({});
  const [subscriptionSeries, setSubscriptionSeries] = useState<Record<string, WatchlistFullSeries>>({});
  const [priceStoreController] = useState(createWatchlistPriceStore);
  const [tierCoordinator] = useState(() => new WatchlistTierMutationCoordinator());
  const syncQueue = useRef<Promise<void> | null>(null);
  const subscriptionTiersRef = useRef(subscriptionTiers);
  const lifecycleGenerationRef = useRef(0);
  const tierMutationInFlightRef = useRef(new Set<string>());
  const fullIntervalSyncInFlightRef = useRef(new Map<string, string>());
  // When each symbol's subscription was last confirmed by a tier response, so
  // a list read that started earlier cannot replace it with an older snapshot.
  const confirmationClockRef = useRef(0);
  const confirmedAtRef = useRef(new Map<string, number>());
  // The latest resync each symbol wants, so a request that settles after the
  // row changed (another saved series, say) has the effect look again.
  const desiredResyncRef = useRef(new Map<string, string>());
  const [resyncPass, setResyncPass] = useState(0);
  const {
    exchangeCatalog = null,
    exchangeCatalogStatus = "loading",
    customIntervalRecords = [],
  } = subscriptionContext;

  useLayoutEffect(() => {
    subscriptionTiersRef.current = subscriptionTiers;
  }, [subscriptionTiers]);

  useLayoutEffect(() => {
    lifecycleGenerationRef.current += 1;
    const generation = lifecycleGenerationRef.current;
    return () => {
      if (lifecycleGenerationRef.current === generation) {
        lifecycleGenerationRef.current += 1;
      }
      tierCoordinator.cancelPending();
    };
  }, [tierCoordinator]);

  const publishSubscriptionTiers = useCallback((next: WatchlistTierMap) => {
    if (subscriptionTiersRef.current === next) return;
    subscriptionTiersRef.current = next as Record<string, SubscriptionTier>;
    setSubscriptionTiers(next as Record<string, SubscriptionTier>);
  }, []);

  const publishSubscriptionIntervalSignature = useCallback((
    symbol: string,
    signature: string | null,
  ) => {
    setSubscriptionIntervalSignatures((current) => {
      if (signature === null) {
        if (!Object.prototype.hasOwnProperty.call(current, symbol)) return current;
        const next = { ...current };
        delete next[symbol];
        return next;
      }
      if (current[symbol] === signature) return current;
      return { ...current, [symbol]: signature };
    });
  }, []);

  const publishSubscriptionSeries = useCallback((
    symbol: string,
    series: WatchlistFullSeries | null,
  ) => {
    setSubscriptionSeries((current) => {
      if (series === null) {
        if (!Object.prototype.hasOwnProperty.call(current, symbol)) return current;
        const next = { ...current };
        delete next[symbol];
        return next;
      }
      const known = current[symbol];
      if (known?.seriesKey === series.seriesKey
        && known.intervals.join("|") === series.intervals.join("|")) return current;
      return { ...current, [symbol]: series };
    });
  }, []);

  const refreshSubscriptions = useCallback(async () => {
    const lifecycleGeneration = lifecycleGenerationRef.current;
    const refresh = tierCoordinator.beginRefresh();
    const confirmedBefore = confirmationClockRef.current;
    const response = await fetchSubscriptions();
    // A refresh that started later answers for every symbol; this one's snapshot is older.
    if (lifecycleGenerationRef.current === lifecycleGeneration && tierCoordinator.isLatestRefresh(refresh)) {
      // A symbol the backend confirmed after this read started (an automatic
      // Full resync included) keeps what it confirmed, its tier too.
      const confirmedSince = (symbol: string) => (confirmedAtRef.current.get(symbol) ?? 0) > confirmedBefore;
      const current = subscriptionTiersRef.current;
      const server: Record<string, SubscriptionTier> = {};
      for (const [symbol, tier] of Object.entries(buildTierMap(response.subscriptions))) {
        if (!confirmedSince(symbol)) server[symbol] = tier;
      }
      for (const symbol of Object.keys(current)) {
        if (confirmedSince(symbol)) server[symbol] = current[symbol] as SubscriptionTier;
      }
      publishSubscriptionTiers(tierCoordinator.mergeRefresh(refresh, current, server));
      for (const subscription of response.subscriptions) {
        if (
          tierMutationInFlightRef.current.has(subscription.symbol)
          || fullIntervalSyncInFlightRef.current.has(subscription.symbol)
          || confirmedSince(subscription.symbol)
        ) continue;
        publishSubscriptionIntervalSignature(
          subscription.symbol,
          subscription.tier === "full"
            ? buildFullSubscriptionIntervalSignature(subscription.intervals || [], subscriptionSeriesKey(subscription))
            : null,
        );
        publishSubscriptionSeries(subscription.symbol, subscriptionFullSeries(subscription));
      }
    }
    return response;
  }, [publishSubscriptionIntervalSignature, publishSubscriptionSeries, publishSubscriptionTiers, tierCoordinator]);

  const resolveFullSubscriptionInputs = useCallback((symbol: string) => {
    return resolveWatchlistFullSubscriptionInputs(
      symbol,
      exchangeCatalog,
      customIntervalRecords,
      exchangeCatalogStatus,
    );
  }, [customIntervalRecords, exchangeCatalog, exchangeCatalogStatus]);

  const subscriptionResourceSummaries = useMemo(() => {
    const summaries: Record<string, ReturnType<typeof getFullSubscriptionResourceSummary>> = {};
    const symbols = new Set(watchlists.flatMap((watchlist) => watchlist.symbols || []));
    for (const symbol of symbols) {
      const inputs = resolveFullSubscriptionInputs(symbol);
      const followed = subscriptionSeries[symbol];
      // Once the backend follows the row's series, count what it follows, not what
      // was asked for; a series it keeps unread follows nothing.
      summaries[symbol] = followed && (followed.unreadable
        || followed.seriesKey === watchlistSeriesKey(symbol, seriesIdentities[symbol]))
        ? getFollowedSeriesResourceSummary(inputs.nativeIntervals, followed.intervals)
        : getFullSubscriptionResourceSummary(inputs);
    }
    return summaries;
  }, [resolveFullSubscriptionInputs, seriesIdentities, subscriptionSeries, watchlists]);

  const handleTierChange = useCallback((symbol: string, tier: SubscriptionTier) => {
    const prevTier = subscriptionTiersRef.current[symbol] || "none";
    const fullSubscriptionInputs = resolveFullSubscriptionInputs(symbol);
    if (
      tier === "full"
      && !canIssueWatchlistFullSubscriptionRequest(fullSubscriptionInputs)
    ) return;
    const lifecycleGeneration = lifecycleGenerationRef.current;
    const mutation = tierCoordinator.beginMutation(symbol, prevTier, tier);
    const options = getSubscriptionTierRequestOptions({
      symbol,
      tier,
      ...fullSubscriptionInputs,
      seriesIdentity: seriesIdentities[symbol],
    });
    tierMutationInFlightRef.current.add(symbol);
    publishSubscriptionTiers({ ...subscriptionTiersRef.current, [symbol]: tier });
    updateSubscriptionTier(symbol, tier, options)
      .then((response) => {
        if (lifecycleGenerationRef.current !== lifecycleGeneration) return;
        const resolution = tierCoordinator.resolveSuccess(mutation, response.tier);
        if (!resolution) return;
        publishSubscriptionTiers({
          ...subscriptionTiersRef.current,
          [resolution.symbol]: resolution.tier,
        });
        publishSubscriptionIntervalSignature(
          resolution.symbol,
          response.tier === "full"
            ? buildFullSubscriptionIntervalSignature(
              response.intervals || options.intervals || [],
              subscriptionSeriesKey(response),
            )
            : null,
        );
        publishSubscriptionSeries(resolution.symbol, subscriptionFullSeries(response));
        confirmedAtRef.current.set(resolution.symbol, ++confirmationClockRef.current);
      })
      .catch((err) => {
        if (lifecycleGenerationRef.current !== lifecycleGeneration) return;
        const resolution = tierCoordinator.resolveFailure(mutation);
        if (!resolution) return;
        console.warn("Failed to update tier:", err);
        publishSubscriptionTiers({
          ...subscriptionTiersRef.current,
          [resolution.symbol]: resolution.tier,
        });
      })
      .finally(() => {
        tierMutationInFlightRef.current.delete(symbol);
      });
  }, [
    publishSubscriptionIntervalSignature,
    publishSubscriptionSeries,
    publishSubscriptionTiers,
    resolveFullSubscriptionInputs,
    seriesIdentities,
    tierCoordinator,
  ]);

  useEffect(() => {
    refreshSubscriptions().catch(() => {});
  }, [refreshSubscriptions]);

  useEffect(() => {
    const allSymbols = [...new Set(watchlists.flatMap((watchlist) => watchlist.symbols))];
    // A previous registration may not have published its streams yet. Apply
    // the latest membership (including empty) after that write has settled.
    let superseded = false;
    const timer = setTimeout(() => {
      syncQueue.current = (syncQueue.current ?? Promise.resolve()).then(async () => {
        if (superseded) return;
        const response = await syncWatchlistSymbols(allSymbols);
        if (!superseded && (response.auto_registered > 0 || allSymbols.length === 0)) {
          void refreshSubscriptions().catch(() => {});
        }
      }).catch(() => {});
    }, WATCHLIST_SYNC_DEBOUNCE_MS);

    return () => {
      superseded = true;
      clearTimeout(timer);
    };
  }, [refreshSubscriptions, watchlists]);

  useEffect(() => {
    const lifecycleGeneration = lifecycleGenerationRef.current;
    const symbols = new Set(watchlists.flatMap((watchlist) => watchlist.symbols || []));
    for (const symbol of symbols) {
      const tier = subscriptionTiers[symbol] || "none";
      if (tier !== "full" || tierMutationInFlightRef.current.has(symbol)) continue;
      // A series the backend keeps but this client cannot read is replaced
      // only by the user's own tier choice, never by an automatic resync.
      if (subscriptionSeries[symbol]?.unreadable) continue;
      const fullSubscriptionInputs = resolveFullSubscriptionInputs(symbol);
      if (!canIssueWatchlistFullSubscriptionRequest(fullSubscriptionInputs)) continue;
      const seriesIdentity = seriesIdentities[symbol];
      const options = getSubscriptionTierRequestOptions({
        symbol,
        tier,
        ...fullSubscriptionInputs,
        seriesIdentity,
      });
      const desiredIntervals = options.intervals || [];
      // A row saved with another series moves its subscription to that series.
      const desiredSeriesKey = watchlistSeriesKey(symbol, seriesIdentity);
      const desiredSignature = buildFullSubscriptionIntervalSignature(desiredIntervals, desiredSeriesKey);
      desiredResyncRef.current.set(symbol, desiredSignature);
      if (!shouldResyncFullSubscriptionIntervals({
        tier,
        desiredIntervals,
        desiredSeriesKey,
        observedSignature: subscriptionIntervalSignatures[symbol],
        inFlightSignature: fullIntervalSyncInFlightRef.current.get(symbol),
      })) continue;

      fullIntervalSyncInFlightRef.current.set(symbol, desiredSignature);
      updateSubscriptionTier(symbol, "full", options)
        .then((response) => {
          if (lifecycleGenerationRef.current !== lifecycleGeneration) return;
          confirmedAtRef.current.set(symbol, ++confirmationClockRef.current);
          if (response.tier !== "full") {
            publishSubscriptionTiers({
              ...subscriptionTiersRef.current,
              [symbol]: response.tier,
            });
            publishSubscriptionIntervalSignature(symbol, null);
            publishSubscriptionSeries(symbol, null);
            return;
          }
          publishSubscriptionIntervalSignature(symbol, desiredSignature);
          publishSubscriptionSeries(symbol, subscriptionFullSeries(response));
        })
        .catch((error) => {
          if (lifecycleGenerationRef.current === lifecycleGeneration) {
            console.warn("Failed to resync full subscription intervals:", error);
          }
        })
        .finally(() => {
          if (fullIntervalSyncInFlightRef.current.get(symbol) === desiredSignature) {
            fullIntervalSyncInFlightRef.current.delete(symbol);
          }
          // An unchanged request that failed is not retried here.
          if (lifecycleGenerationRef.current === lifecycleGeneration
            && desiredResyncRef.current.get(symbol) !== desiredSignature) {
            setResyncPass((pass) => pass + 1);
          }
        });
    }
  }, [
    publishSubscriptionIntervalSignature,
    publishSubscriptionSeries,
    publishSubscriptionTiers,
    resolveFullSubscriptionInputs,
    resyncPass,
    seriesIdentities,
    subscriptionIntervalSignatures,
    subscriptionSeries,
    subscriptionTiers,
    watchlists,
  ]);

  useEffect(() => {
    const url = getPriceStreamUrl();
    let reconnectTimer: ReturnType<typeof setTimeout> | null = null;
    const socketSession = createWatchlistPriceSocketSession<WebSocket>();

    function connect(): void {
      if (socketSession.isStopped()) return;
      const socket = new WebSocket(url);
      if (!socketSession.activate(socket)) {
        socket.close();
        return;
      }

      socket.onmessage = (event) => {
        if (!socketSession.accepts(socket)) return;
        try {
          const message: unknown = JSON.parse(String(event.data));
          if (
            message
            && typeof message === "object"
            && !Array.isArray(message)
            && (message as Record<string, unknown>).type === "prices"
            && Array.isArray((message as Record<string, unknown>).data)
          ) {
            const ticks = (message as Record<string, unknown>).data as unknown[];
            const parsedTicks: WatchlistPriceTick[] = [];
            for (const tick of ticks) {
              const parsed = parseWatchlistPriceTick(tick);
              if (parsed) parsedTicks.push(parsed);
            }
            priceStoreController.enqueue(parsedTicks);
          }
        } catch {
          // Price ticks are best effort; ignore malformed packets.
        }
      };

      socket.onclose = () => {
        if (!socketSession.release(socket) || socketSession.isStopped()) return;
        reconnectTimer = setTimeout(connect, PRICE_WS_RECONNECT_MS);
      };

      socket.onerror = () => {
        if (socketSession.accepts(socket)) socket.close();
      };
    }

    connect();

    return () => {
      if (reconnectTimer) clearTimeout(reconnectTimer);
      const socket = socketSession.stop();
      if (socket) {
        socket.onmessage = null;
        socket.onclose = null;
        socket.onerror = null;
        socket.close();
      }
      priceStoreController.cancelPending();
    };
  }, [priceStoreController]);

  return {
    subscriptionTiers,
    subscriptionSeries,
    subscriptionResourceSummaries,
    setSubscriptionTiers,
    priceStore: priceStoreController.store,
    refreshSubscriptions,
    handleTierChange,
  };
}
