import type { IntervalString } from "../../utils/intervals.js";
import type {
  KlineSeriesIdentityInput,
  KlineSeriesIdentityWire,
} from "../market-data/klineSeriesIdentity.js";

export type SubscriptionTier = "none" | "price" | "full";

export interface WatchlistItem {
  symbolKey: string;
  tier?: SubscriptionTier;
}

export interface WatchlistGroup {
  id: string;
  name: string;
  symbols: string[];
  color: string;
}

export type IntervalCandidate = IntervalString | { value?: unknown };

export interface FullSubscriptionOptions {
  tradeCandlesAvailable?: boolean;
  nativeIntervals?: IntervalCandidate[];
  customIntervalRecords?: IntervalCandidate[];
}

export interface SubscriptionTierRequestOptions extends FullSubscriptionOptions {
  symbol?: unknown;
  tier?: SubscriptionTier;
  /** The series the row was saved with; absent for the exchange's own. */
  seriesIdentity?: KlineSeriesIdentityInput | null | undefined;
}

export interface SubscriptionRequestOptions {
  consumerId?: string;
  intervals?: IntervalString[];
  identity?: KlineSeriesIdentityWire;
}

export interface SubscriptionTierRequestBody {
  tier: SubscriptionTier;
  consumer_id?: string;
  intervals?: IntervalString[];
  identity?: KlineSeriesIdentityWire;
}

/**
 * The series a Full subscription follows when it is not the exchange's own,
 * and the intervals the backend follows it at (ADR-DATA-002).
 */
export interface WatchlistFullSeries {
  seriesKey: string;
  identity: KlineSeriesIdentityInput;
  intervals: IntervalString[];
  /**
   * The backend keeps a series this client cannot read and follows nothing
   * for it. It is neither the row's series nor the exchange's own, so nothing
   * is warmed and only the user's next tier choice replaces it.
   */
  unreadable?: true;
}
