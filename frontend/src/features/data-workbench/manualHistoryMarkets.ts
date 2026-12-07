import type { ExchangeCatalog } from "../chart-session/chartSessionTypes.js";

/**
 * Markets the download picker offers: a historical kline channel, and a market
 * type the planner serves (capabilities `market_types`). Until that list
 * loads, nothing is offered, so the picker never shows a market whose plan is
 * always refused (stocks, ETFs, forex, indices and commodities, for now).
 */
export function manualHistoryMarkets(
  catalog: ExchangeCatalog,
  exchange: string,
  servedMarketTypes: ReadonlySet<string>,
) {
  const entry = catalog[exchange];
  return entry?.markets.filter((market) => servedMarketTypes.has(market.market_type)
    && entry.raw?.channels?.some((channel) => (
      channel.channel === "kline" && channel.history && channel.market_types.includes(market.market_type)
    ))) || [];
}

export function manualHistoryExchanges(catalog: ExchangeCatalog, servedMarketTypes: ReadonlySet<string>) {
  return Object.values(catalog).filter((entry) => (
    manualHistoryMarkets(catalog, entry.id, servedMarketTypes).length > 0
  ));
}

/** The served market types from a capabilities payload; empty when absent or malformed. */
export function servedManualHistoryMarketTypes(capabilities: Record<string, unknown>): ReadonlySet<string> {
  const values = capabilities.market_types;
  return new Set(Array.isArray(values) ? values.filter((value): value is string => typeof value === "string") : []);
}
