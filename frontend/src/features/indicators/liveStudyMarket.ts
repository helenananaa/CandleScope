import { API_BASE } from "../../services/apiConfig.js";
import { request } from "../../services/api.js";
import { parseIntervalSeconds } from "../../utils/intervals.js";
import { fetchAdvancedMarketHistory } from "../advanced-market-data/advancedMarketDataApi.js";
import { resolveOpenInterestPeriod } from "../advanced-market-data/metricPaneProjection.js";
import type { MarketSample } from "./useStudyMarket.js";

async function fetchMarketPage(
  code: string,
  identity: { exchange: string; marketType: string; symbol: string },
  period: string,
  startMs: number,
  endMs: number,
  signal: AbortSignal,
) {
  if (code === "LSR") {
    const stepMs = (parseIntervalSeconds(period) ?? 300) * 1000;
    const limit = Math.min(500, 1 + Math.floor((endMs - startMs) / stepMs));
    const query = new URLSearchParams({
      symbol: identity.symbol,
      period,
      end_ms: String(endMs),
      limit: String(limit),
    });
    const payload = (await request(API_BASE + "/market/long-short-ratio?" + query.toString(), { signal })) as {
      data: MarketSample[];
    };
    return {
      samples: payload.data.filter((sample) => sample.time >= startMs),
      before: payload.data.length === 500 ? payload.data[0]!.time - 1 : null,
    };
  }
  const funding = code === "FUNDING_HEAT";
  const history = await fetchAdvancedMarketHistory(identity, funding ? "funding_rate" : "open_interest", {
    period: funding ? null : period,
    signal,
    limit: 1000,
    startMs,
    endMs,
  });
  if (history.retryable && !history.data.length) throw new Error("Metric history temporarily unavailable");
  const samples = history.data.flatMap((row) => {
    if (funding && row.data.is_final !== true && row.data.sample_kind !== "settlement") return [];
    if (!funding && (row.data.is_final === false || row.data.sample_kind === "provisional")) return [];
    const time = Number(funding ? (row.data.funding_time_ms ?? row.event_time_ms) : row.event_time_ms);
    const value = row.data[funding ? "funding_rate" : "open_interest"];
    return time >= startMs && time <= endMs && typeof value === "number" && Number.isFinite(value)
      ? [{ time, value }]
      : [];
  });
  return { samples, before: history.has_more ? (history.next_end_ms ?? history.next_before_ms ?? null) : null };
}

export async function readMarket(
  code: string,
  identity: { exchange: string; marketType: string; symbol: string },
  period: string,
  startMs: number,
  endMs: number,
  signal: AbortSignal,
  publish?: (page: MarketSample[]) => void,
) {
  const samples: MarketSample[] = [];
  // Bound the work per viewport request, including sparse or overlapping pages.
  let end = endMs;
  // The OI service returns at most one UTC day per request.
  const maxPages = code === "OI_DELTA" ? 32 : 4;
  for (let page = 0; page < maxPages && end >= startMs; page++) {
    signal.throwIfAborted();
    const response = await fetchMarketPage(code, identity, period, startMs, end, signal);
    signal.throwIfAborted();
    samples.push(...response.samples);
    if (response.before === null || response.before >= end) break;
    if (response.samples.length) publish?.(response.samples);
    end = response.before;
  }
  return samples;
}

export const liveStudyMarket = { readMarket, resolveOpenInterestPeriod };
