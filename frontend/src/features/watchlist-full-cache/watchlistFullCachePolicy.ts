import { getFullSubscriptionIntervals, watchlistSeriesKey } from "../watchlist/watchlistSubscriptionPolicy.js";
import { isLegacyKlineSeriesIdentity, klineSeriesIdentityKey } from "../market-data/klineSeriesIdentity.js";
import { resolveWatchlistNativeIntervals } from "../watchlist/watchlistIntervalCapabilityPolicy.js";
import { parseSymbolKey } from "../../utils/symbolKey.js";
import type { IntervalCandidate, WatchlistGroup } from "../watchlist/watchlistTypes.js";
import type { NativeIntervalPurpose } from "../chart-session/chartSessionTypes.js";
import type {
  FullCachePreloadJob,
  FullCacheSocketTarget,
  FullCacheTarget,
  FullCacheTargetOptions,
} from "./watchlistFullCacheTypes.js";

const COMMON_PRELOAD_INTERVALS = ["1m", "5m", "15m", "1h", "4h", "1d"];
const DEFAULT_PRELOAD_PER_SYMBOL = 8;
const DEFAULT_MAX_PRELOAD_JOBS = 16;

function uniqueWatchlistSymbols(watchlists: WatchlistGroup[] = []): string[] {
  return Array.from(new Set(watchlists.flatMap((watchlist) => watchlist.symbols || [])));
}

function getTargetNativeIntervals(
  exchange: string,
  marketType: string,
  purpose: NativeIntervalPurpose,
  exchangeCatalog: FullCacheTargetOptions["exchangeCatalog"],
  exchangeCatalogStatus: NonNullable<FullCacheTargetOptions["exchangeCatalogStatus"]>,
): IntervalCandidate[] {
  return resolveWatchlistNativeIntervals({
    exchange,
    marketType,
    purpose,
    exchangeCatalog: exchangeCatalog || null,
    exchangeCatalogStatus,
  });
}

export function prioritizeFullCacheIntervals(
  intervals: string[],
  currentInterval: string | null | undefined,
  limit = DEFAULT_PRELOAD_PER_SYMBOL,
): string[] {
  const available = new Set<string>(intervals);
  const ordered: string[] = [];
  const push = (interval: string | null | undefined): void => {
    if (!interval || !available.has(interval) || ordered.includes(interval)) return;
    ordered.push(interval);
  };

  push(currentInterval);
  COMMON_PRELOAD_INTERVALS.forEach(push);
  intervals.forEach(push);
  return ordered.slice(0, limit);
}

function buildWatchlistFullTargets({
  watchlists = [],
  subscriptionTiers = {},
  exchangeCatalog = null,
  exchangeCatalogStatus = "loading",
  customIntervalRecords = [],
  currentSession = {},
  seriesIdentities = {},
  subscriptionSeries = {},
}: FullCacheTargetOptions, purpose: NativeIntervalPurpose): FullCacheTarget[] {
  return uniqueWatchlistSymbols(watchlists)
    .filter((symbolKey) => subscriptionTiers?.[symbolKey] === "full")
    .map((symbolKey) => {
      const parsed = parseSymbolKey(symbolKey);
      const targetNativeIntervals = getTargetNativeIntervals(
        parsed.exchange,
        parsed.marketType,
        purpose,
        exchangeCatalog,
        exchangeCatalogStatus,
      );
      // Another series is served at fewer intervals, and the host refuses the
      // rest rather than serving the exchange's own series. Warm what the
      // backend follows for it. Until the subscription follows the row's
      // series (in either direction), warm nothing: the other one may be refused.
      const seriesKey = watchlistSeriesKey(symbolKey, seriesIdentities[symbolKey]);
      const followed = subscriptionSeries[symbolKey];
      const intervals = (followed?.seriesKey ?? "") !== seriesKey
        ? []
        : followed
          ? targetNativeIntervals.length > 0 ? followed.intervals : []
          : getFullSubscriptionIntervals({
            nativeIntervals: targetNativeIntervals,
            customIntervalRecords: targetNativeIntervals.length > 0 ? customIntervalRecords : [],
          });
      return {
        symbolKey,
        symbol: parsed.symbol,
        exchange: parsed.exchange,
        marketType: parsed.marketType,
        ...(followed ? followed.identity : {}),
        nativeIntervals: targetNativeIntervals.flatMap(item => typeof item === "string" ? [item]
          : typeof item.value === "string" ? [item.value] : []),
        intervals,
        preloadIntervals: prioritizeFullCacheIntervals(
          intervals,
          symbolKey === currentSession.symbolKey ? currentSession.interval : null,
        ),
      };
    })
    .filter((target) => target.intervals.length > 0);
}

export function buildWatchlistFullCacheTargets(
  options: FullCacheTargetOptions = {},
): FullCacheTarget[] {
  return buildWatchlistFullTargets(options, "history");
}

export function buildWatchlistFullSocketTargets(
  options: FullCacheTargetOptions = {},
): FullCacheSocketTarget[] {
  const currentSession = options.currentSession || {};
  return buildWatchlistFullTargets({
    ...options,
    currentSession: {
      ...(currentSession.exchange === undefined ? {} : { exchange: currentSession.exchange }),
      interval: null,
      ...(currentSession.marketType === undefined ? {} : { marketType: currentSession.marketType }),
      symbol: null,
      symbolKey: null,
    },
  }, "realtime").map((target) => {
    const socketTarget: FullCacheSocketTarget & Partial<FullCacheTarget> = { ...target };
    delete socketTarget.preloadIntervals;
    delete socketTarget.nativeIntervals;
    return socketTarget;
  });
}

/** A target's series as a key; empty for the exchange's own. */
function targetSeriesKey(target: FullCacheTarget): string {
  return isLegacyKlineSeriesIdentity(target.exchange, target) ? "" : klineSeriesIdentityKey(target.exchange, target);
}

export function buildFullCachePreloadJobs(targets: FullCacheTarget[], {
  currentSymbolKey = null,
  excludeSeries = null,
  maxJobs = DEFAULT_MAX_PRELOAD_JOBS,
}: {
  currentSymbolKey?: string | null;
  /** The active chart's series, which the chart loads itself; ``seriesKey`` is empty for the exchange's own. */
  excludeSeries?: { symbolKey?: string | null; interval?: string | null; seriesKey?: string } | null;
  maxJobs?: number;
} = {}): FullCachePreloadJob[] {
  const sortedTargets = [...targets].sort((left, right) => {
    if (left.symbolKey === currentSymbolKey) return -1;
    if (right.symbolKey === currentSymbolKey) return 1;
    return left.symbolKey.localeCompare(right.symbolKey);
  });
  const jobs: FullCachePreloadJob[] = [];
  for (const target of sortedTargets) {
    for (const interval of target.preloadIntervals) {
      if (
        excludeSeries?.symbolKey === target.symbolKey
        && excludeSeries.interval === interval
        && (excludeSeries.seriesKey ?? "") === targetSeriesKey(target)
      ) continue;
      jobs.push({ ...target, interval });
      if (jobs.length >= maxJobs) return jobs;
    }
  }
  return jobs;
}
