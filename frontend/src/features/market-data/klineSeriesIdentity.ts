export const DEFAULT_KLINE_SERIES_SEMANTICS = {
  assetClass: "crypto",
  seriesVariant: "native",
  priceAdjustment: "raw",
  sessionVariant: "continuous",
  volumeSemantics: "base_asset",
} as const;

export interface KlineSeriesIdentityInput {
  providerId?: string;
  venue?: string;
  assetClass?: string;
  seriesVariant?: string;
  priceAdjustment?: string;
  sessionVariant?: string;
  volumeSemantics?: string;
}

const SESSION_BASED_MARKETS = new Set(["stock", "etf", "forex", "commodity", "index"]);

export function hasScheduledMarketClosures({ assetClass, marketType }: {
  assetClass?: string;
  marketType: string;
}): boolean {
  return SESSION_BASED_MARKETS.has(marketType) || (assetClass !== undefined && SESSION_BASED_MARKETS.has(assetClass));
}

export interface ResolvedKlineSeriesIdentity {
  providerId: string;
  venue: string;
  assetClass: string;
  seriesVariant: string;
  priceAdjustment: string;
  sessionVariant: string;
  volumeSemantics: string;
}

function normalized(value: unknown, fallback: string): string {
  return String(value || fallback).trim().toLowerCase() || fallback;
}

export function resolveKlineSeriesIdentity(
  exchange: unknown,
  identity: KlineSeriesIdentityInput | null | undefined = undefined,
): ResolvedKlineSeriesIdentity {
  const route = normalized(exchange, "unknown");
  return {
    providerId: normalized(identity?.providerId, route),
    venue: normalized(identity?.venue, route),
    assetClass: normalized(identity?.assetClass, DEFAULT_KLINE_SERIES_SEMANTICS.assetClass),
    seriesVariant: normalized(identity?.seriesVariant, DEFAULT_KLINE_SERIES_SEMANTICS.seriesVariant),
    priceAdjustment: normalized(identity?.priceAdjustment, DEFAULT_KLINE_SERIES_SEMANTICS.priceAdjustment),
    sessionVariant: normalized(identity?.sessionVariant, DEFAULT_KLINE_SERIES_SEMANTICS.sessionVariant),
    volumeSemantics: normalized(identity?.volumeSemantics, DEFAULT_KLINE_SERIES_SEMANTICS.volumeSemantics),
  };
}

export function isLegacyKlineSeriesIdentity(
  exchange: unknown,
  identity: KlineSeriesIdentityInput | null | undefined,
): boolean {
  const resolved = resolveKlineSeriesIdentity(exchange, identity);
  const route = normalized(exchange, "unknown");
  return resolved.providerId === route
    && resolved.venue === route
    && resolved.assetClass === DEFAULT_KLINE_SERIES_SEMANTICS.assetClass
    && resolved.seriesVariant === DEFAULT_KLINE_SERIES_SEMANTICS.seriesVariant
    && resolved.priceAdjustment === DEFAULT_KLINE_SERIES_SEMANTICS.priceAdjustment
    && resolved.sessionVariant === DEFAULT_KLINE_SERIES_SEMANTICS.sessionVariant
    && resolved.volumeSemantics === DEFAULT_KLINE_SERIES_SEMANTICS.volumeSemantics;
}

export function klineSeriesIdentityKey(
  exchange: unknown,
  identity: KlineSeriesIdentityInput | null | undefined,
): string {
  const resolved = resolveKlineSeriesIdentity(exchange, identity);
  return [
    resolved.providerId,
    resolved.venue,
    resolved.assetClass,
    resolved.seriesVariant,
    resolved.priceAdjustment,
    resolved.sessionVariant,
    resolved.volumeSemantics,
  ].join(":");
}

/** Snake-case series identity, as chart-context, preparation and FOLLOW requests send it. */
export type KlineSeriesIdentityWire = Record<string, string>;

/**
 * The optional `identity` field of a chart-context or preparation request
 * (ADR-DATA-002 D1): absent for the exchange's own series, so those requests
 * and their hashes stay as they were.
 */
export function klineSeriesIdentityField(
  exchange: unknown,
  identity: KlineSeriesIdentityInput | null | undefined,
): { identity?: KlineSeriesIdentityWire } {
  const wire = klineSeriesIdentityQuery(exchange, identity);
  return Object.keys(wire).length ? { identity: wire } : {};
}

const WIRE_FIELDS = {
  provider_id: "providerId",
  venue: "venue",
  asset_class: "assetClass",
  series_variant: "seriesVariant",
  price_adjustment: "priceAdjustment",
  session_variant: "sessionVariant",
  volume_semantics: "volumeSemantics",
} as const satisfies Record<string, keyof KlineSeriesIdentityInput>;

/**
 * Read a snake-case identity back from a saved reference or a response.
 * Returns null for anything that is not one (not an object, an unknown
 * field, a value that is not a string), so a caller can refuse it instead of
 * opening the exchange's own series.
 */
export function klineSeriesIdentityFromWire(
  exchange: unknown,
  wire: unknown,
): ResolvedKlineSeriesIdentity | null {
  if (!wire || typeof wire !== "object" || Array.isArray(wire)) return null;
  const input: KlineSeriesIdentityInput = {};
  for (const [field, value] of Object.entries(wire)) {
    const key = WIRE_FIELDS[field as keyof typeof WIRE_FIELDS];
    if (key === undefined || (value !== null && typeof value !== "string")) return null;
    if (typeof value === "string") input[key] = value;
  }
  return resolveKlineSeriesIdentity(exchange, input);
}

export function klineSeriesIdentityQuery(
  exchange: unknown,
  identity: KlineSeriesIdentityInput | null | undefined,
): Record<string, string> {
  if (isLegacyKlineSeriesIdentity(exchange, identity)) return {};
  const resolved = resolveKlineSeriesIdentity(exchange, identity);
  return {
    provider_id: resolved.providerId,
    venue: resolved.venue,
    asset_class: resolved.assetClass,
    series_variant: resolved.seriesVariant,
    price_adjustment: resolved.priceAdjustment,
    session_variant: resolved.sessionVariant,
    volume_semantics: resolved.volumeSemantics,
  };
}
