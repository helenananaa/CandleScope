import { t } from "../../i18n/index.js";
import {
  canResolveIntervalFromNativeValues,
  canonicalizeIntervalValue,
} from "../../utils/intervals.js";
import type { IntervalString } from "../../utils/intervals.js";
import { parseSymbolKey } from "../../utils/symbolKey.js";
import {
  isLegacyKlineSeriesIdentity,
  klineSeriesIdentityFromWire,
  klineSeriesIdentityKey,
  klineSeriesIdentityQuery,
  type KlineSeriesIdentityInput,
  type KlineSeriesIdentityWire,
} from "../market-data/klineSeriesIdentity.js";
import type { SubscriptionPayload } from "../../services/apiPayloadParsers.js";
import type {
  FullSubscriptionOptions,
  IntervalCandidate,
  SubscriptionTierRequestOptions,
  WatchlistFullSeries,
} from "./watchlistTypes.js";

function intervalValue(item: IntervalCandidate): unknown {
  return typeof item === "string" ? item : item?.value;
}

export function getFullSubscriptionIntervals({
  nativeIntervals = [],
  customIntervalRecords = [],
  tradeCandlesAvailable = false,
}: FullSubscriptionOptions = {}): IntervalString[] {
  const nativeValues = normalizedUniqueValues(nativeIntervals);
  const nativeSet = new Set(nativeValues);
  const customValues = normalizedUniqueValues(customIntervalRecords)
    .filter((value) => (
      !nativeSet.has(value)
      && canResolveIntervalFromNativeValues(value, nativeValues, tradeCandlesAvailable)
    ));
  return [...nativeValues, ...customValues];
}

function normalizedUniqueValues(items: IntervalCandidate[] = []): IntervalString[] {
  const seen = new Set<IntervalString>();
  const values: IntervalString[] = [];
  for (const item of items || []) {
    const value = canonicalizeIntervalValue(intervalValue(item));
    if (!value || seen.has(value)) continue;
    seen.add(value);
    values.push(value);
  }
  return values;
}

/**
 * What a Full subscription requests: its intervals and, for a series other
 * than the exchange's own, that series. The exchange's own series keeps the
 * plain interval signature.
 */
export function buildFullSubscriptionIntervalSignature(
  intervals: IntervalCandidate[] = [],
  seriesKey = "",
): string {
  const signature = normalizedUniqueValues(intervals).sort().join("|");
  return seriesKey ? `${signature}#${seriesKey}` : signature;
}

/** A backend series this client cannot read never equals a saved one, so it is sent again. */
const UNREADABLE_SERIES_KEY = "unreadable";

/** The series a watchlist row was saved with, as a key; empty for the exchange's own. */
export function watchlistSeriesKey(
  symbol: string,
  identity: KlineSeriesIdentityInput | null | undefined,
): string {
  const { exchange } = parseSymbolKey(symbol);
  return identity && !isLegacyKlineSeriesIdentity(exchange, identity)
    ? klineSeriesIdentityKey(exchange, identity)
    : "";
}

/** The series a backend subscription follows, as a key; empty for the exchange's own. */
export function subscriptionSeriesKey(subscription: SubscriptionPayload): string {
  if (subscription.identity_unreadable) return UNREADABLE_SERIES_KEY;
  if (subscription.identity === undefined) return "";
  const { exchange } = parseSymbolKey(subscription.symbol);
  const identity = klineSeriesIdentityFromWire(exchange, subscription.identity);
  return identity ? watchlistSeriesKey(subscription.symbol, identity) : UNREADABLE_SERIES_KEY;
}

/**
 * The series a Full subscription follows and the intervals the backend
 * follows it at; null for the exchange's own series, whose intervals the
 * watchlist derives from the exchange catalog.
 */
export function subscriptionFullSeries(subscription: SubscriptionPayload): WatchlistFullSeries | null {
  if (subscription.tier !== "full") return null;
  if (subscriptionSeriesKey(subscription) === UNREADABLE_SERIES_KEY) {
    return { seriesKey: UNREADABLE_SERIES_KEY, identity: {}, intervals: [], unreadable: true };
  }
  if (subscription.identity === undefined) return null;
  const { exchange } = parseSymbolKey(subscription.symbol);
  const identity = klineSeriesIdentityFromWire(exchange, subscription.identity);
  if (!identity || isLegacyKlineSeriesIdentity(exchange, identity)) return null;
  return {
    seriesKey: klineSeriesIdentityKey(exchange, identity),
    identity,
    intervals: normalizedUniqueValues(subscription.series_intervals ?? []),
  };
}

export function shouldResyncFullSubscriptionIntervals({
  tier,
  desiredIntervals = [],
  desiredSeriesKey = "",
  observedSignature,
  inFlightSignature,
}: {
  tier: string;
  desiredIntervals?: IntervalCandidate[];
  desiredSeriesKey?: string;
  observedSignature?: string | undefined;
  inFlightSignature?: string | undefined;
}): boolean {
  if (tier !== "full") return false;
  const desiredSignature = buildFullSubscriptionIntervalSignature(desiredIntervals, desiredSeriesKey);
  return observedSignature !== desiredSignature && inFlightSignature === undefined;
}

export interface FullSubscriptionResourceSummary {
  nativeCount: number;
  customCount: number;
  totalIntervals: number;
  shortText: string;
  tooltip: string;
}

function intervalCountSummary(nativeCount: number, customCount: number): FullSubscriptionResourceSummary {
  const totalIntervals = nativeCount + customCount;
  return {
    nativeCount,
    customCount,
    totalIntervals,
    shortText: totalIntervals > 0 ? t("watchlist.fullSummary", { n: totalIntervals }) : t("watchlist.tier.price.label"),
    tooltip: t("watchlist.fullTooltip", { native: nativeCount, custom: customCount }),
  };
}

export function getFullSubscriptionResourceSummary({
  nativeIntervals = [],
  customIntervalRecords = [],
  tradeCandlesAvailable = false,
}: FullSubscriptionOptions = {}): FullSubscriptionResourceSummary {
  const nativeValues = normalizedUniqueValues(nativeIntervals);
  const nativeSet = new Set(nativeValues);
  const customValues = normalizedUniqueValues(customIntervalRecords)
    .filter((value) => (
      !nativeSet.has(value)
      && canResolveIntervalFromNativeValues(value, nativeValues, tradeCandlesAvailable)
    ));
  return intervalCountSummary(nativeValues.length, customValues.length);
}

/**
 * The intervals the backend follows another series at, counted as the
 * exchange's native ones and the rest; they are fewer than a request names.
 */
export function getFollowedSeriesResourceSummary(
  nativeIntervals: IntervalCandidate[],
  followedIntervals: IntervalCandidate[],
): FullSubscriptionResourceSummary {
  const native = new Set(normalizedUniqueValues(nativeIntervals));
  const followed = normalizedUniqueValues(followedIntervals);
  const nativeCount = followed.filter((value) => native.has(value)).length;
  return intervalCountSummary(nativeCount, followed.length - nativeCount);
}

export function buildWatchlistConsumerId(symbol: unknown): string {
  return `watchlist:global:${symbol}`;
}

export function getSubscriptionTierRequestOptions({
  symbol,
  tier,
  nativeIntervals = [],
  customIntervalRecords = [],
  tradeCandlesAvailable = false,
  seriesIdentity,
}: SubscriptionTierRequestOptions = {}): {
  consumerId: string;
  intervals?: IntervalString[];
  identity?: KlineSeriesIdentityWire;
} {
  const options: { consumerId: string; intervals?: IntervalString[]; identity?: KlineSeriesIdentityWire } = {
    consumerId: buildWatchlistConsumerId(symbol),
  };

  if (tier === "full") {
    options.intervals = getFullSubscriptionIntervals({
      nativeIntervals,
      customIntervalRecords,
      tradeCandlesAvailable,
    });
    // The backend narrows these to the intervals the saved series is served at.
    const identity = klineSeriesIdentityQuery(parseSymbolKey(symbol).exchange, seriesIdentity);
    if (Object.keys(identity).length > 0) options.identity = identity;
  }

  return options;
}
