import type { StrategyRevisionRecord } from "../backtest/backtestApi.js";
import type { LocalDatasetManifest } from "../local-data/localDataTypes.js";
import { aShareRulesApply } from "../local-data/localTradingCalendars.js";

/**
 * The example's own quantity is a fraction of a coin, so on A-shares it starts with 200 shares: whole lots
 * on every board, and the least STAR Market takes. Its first revision accepts at most 1.
 */
export function defaultExternalParameters(
  revision: Pick<StrategyRevisionRecord, "external_provider"> | undefined,
  dataset: Pick<LocalDatasetManifest, "calendar_id" | "instrument" | "symbol">,
): string {
  const provider = revision?.external_provider;
  return provider?.provider_id === "example.rolling_mean" && provider.provider_revision !== "1"
    && aShareRulesApply(dataset.calendar_id, dataset.instrument?.quote_asset, dataset.symbol) ? '{"quantity": "200"}' : "{}";
}
