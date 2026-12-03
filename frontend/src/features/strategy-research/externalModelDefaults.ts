import type { StrategyRevisionRecord } from "../backtest/backtestApi.js";
import type { LocalDatasetManifest } from "../local-data/localDataTypes.js";
import { aShareRulesApply } from "../local-data/localTradingCalendars.js";

/** The example's own quantity is a fraction of a coin; A-shares trade from 100 shares. */
export function defaultExternalParameters(revision: Pick<StrategyRevisionRecord, "external_provider"> | undefined, dataset: Pick<LocalDatasetManifest, "calendar_id" | "instrument" | "symbol">): string {
  return revision?.external_provider?.provider_id === "example.rolling_mean"
    && aShareRulesApply(dataset.calendar_id, dataset.instrument?.quote_asset, dataset.symbol) ? '{"quantity": "100"}' : "{}";
}
