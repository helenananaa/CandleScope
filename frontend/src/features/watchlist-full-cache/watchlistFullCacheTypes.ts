import type {
  ExchangeCatalog,
  ExchangeCatalogStatus,
} from "../chart-session/chartSessionTypes.js";
import type {
  IntervalCandidate,
  SubscriptionTier,
  WatchlistFullSeries,
  WatchlistGroup,
} from "../watchlist/watchlistTypes.js";
import type { KlineSeriesIdentityInput } from "../market-data/klineSeriesIdentity.js";

/** The active chart's symbol, interval and series. */
export interface WatchlistSession extends KlineSeriesIdentityInput {
  exchange?: string | null;
  marketType?: string | null;
  symbol?: string | null;
  symbolKey?: string | null;
  interval?: string | null;
}

export interface FullCacheTargetOptions {
  watchlists?: WatchlistGroup[];
  subscriptionTiers?: Record<string, SubscriptionTier>;
  exchangeCatalog?: ExchangeCatalog | null;
  exchangeCatalogStatus?: ExchangeCatalogStatus;
  customIntervalRecords?: IntervalCandidate[];
  currentSession?: WatchlistSession;
  /** The series each row was saved with; a row without one is the exchange's own. */
  seriesIdentities?: Readonly<Record<string, KlineSeriesIdentityInput>>;
  /** Full subscriptions of another series, with the intervals the backend follows them at. */
  subscriptionSeries?: Readonly<Record<string, WatchlistFullSeries>>;
}

/** A target names its series only when it is not the exchange's own. */
export interface FullCacheTarget extends KlineSeriesIdentityInput {
  symbolKey: string;
  symbol: string;
  exchange: string;
  marketType: string;
  intervals: string[];
  preloadIntervals: string[];
  nativeIntervals?: string[];
}

export type FullCacheSocketTarget = Omit<FullCacheTarget, "preloadIntervals">;

export interface FullCachePreloadJob extends FullCacheTarget {
  interval: string;
}
