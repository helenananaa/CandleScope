import type { MarketSeries } from "../marketDataTypes.js";
import type { BackendSyntheticSource } from "./syntheticSeries.js";

/** Browser-owned history registers only its displayed prefix, never hidden rows. */
export function capturedSyntheticSource(market: MarketSeries, seriesKey: string | null, scope: string, cutoff_ms: number): BackendSyntheticSource {
  return { ...market, syntheticSeriesKey: seriesKey ?? "captured-prefix-unavailable",
    syntheticCapture: { scope, cutoff_ms } };
}
