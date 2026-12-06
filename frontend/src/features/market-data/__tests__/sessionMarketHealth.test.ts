import assert from "node:assert/strict";
import test from "node:test";
import { SharedMarketCache } from "../manager/sharedMarketCache.js";
import type { KlineFetchResult } from "../klineContracts.js";
import type { EpochSeconds, KlineBar, MarketSeries } from "../marketDataTypes.js";
import {
  createKlineStreamAcknowledgementState,
  getKlineStreamIntervalStatus,
  klineFreshnessMsFor,
  reduceKlineStreamControlMessage,
  sharedKlineFreshnessMsFor,
  WS_MINUTE_CADENCE_KLINE_FRESHNESS_MS,
} from "../useKlineStreamRuntime.js";

// An Alpaca stock: XNYS sessions, IEX minute bars live, SIP bars final 16 minutes later.
const stock: MarketSeries = { exchange: "alpaca", marketType: "stock", symbol: "AAPL", interval: "1m",
  providerId: "alpaca", venue: "xnas", assetClass: "stock", seriesVariant: "ohlcv", priceAdjustment: "raw",
  sessionVariant: "regular", volumeSemantics: "shares" };
const crypto: MarketSeries = { exchange: "binance", marketType: "spot", symbol: "ETHUSDT", interval: "1m" };
const now = Date.parse("2026-12-08T14:46:00Z");
const at = (text: string) => Date.parse(`${text}Z`) / 1000;
const row = (time: number, closed = true): KlineBar => ({ time: time as EpochSeconds, open: 10, high: 11, low: 9,
  close: 10, volume: 1, is_closed: closed });
const scope = (series: MarketSeries) => series === stock
  ? { exchange: "alpaca", market_type: "stock", symbol: "AAPL", interval: "1m", provider_id: "alpaca", venue: "xnas",
    asset_class: "stock", series_variant: "ohlcv", price_adjustment: "raw", session_variant: "regular", volume_semantics: "shares" }
  : { exchange: "binance", market_type: "spot", symbol: "ETHUSDT", interval: "1m", provider_id: "binance", venue: "binance",
    asset_class: "crypto", series_variant: "native", price_adjustment: "raw", session_variant: "continuous", volume_semantics: "base_asset" };
const wire = (series: MarketSeries, sequence: number, barrier: number, observedAt = now) => ({
  protocol: 1, epoch: "server-a", generation: 1, sequence, barrier, observed_at_ms: observedAt, stable: true, series: scope(series),
});
function history(cache: SharedMarketCache, series: MarketSeries, rows: KlineBar[]) {
  const response: KlineFetchResult = { data: rows, stream_version: wire(series, 0, 0), all_rows_final: true, complete: true,
    retryable: false, history_state: "ready", verified_contiguous: true, missing_ranges: [], has_tail_gap: false, truncated: false };
  const token = cache.beginRead(series);
  try { cache.admitResponse(token, response); } finally { token.release(); }
}

test("a session series' first bar after an overnight closure needs no further verification", () => {
  const monday = [row(at("2026-12-07T20:58")), row(at("2026-12-07T20:59"))];
  const opening = row(at("2026-12-08T14:30"), false);
  // The backend names the calendar's predecessor across the closure.
  const cache = new SharedMarketCache({ now: () => now });
  cache.connect(stock);
  history(cache, stock, monday);
  cache.admitRealtime(stock, opening, "bar.created", wire(stock, 1, 1), Date.parse("2026-12-07T20:59:00Z"));
  assert.equal(cache.verificationDemand(stock), 0);
  assert.equal(cache.planHistory(stock, 2).action, "reuse");
  // Without one, every live event asked for another full-window read.
  const unproven = new SharedMarketCache({ now: () => now });
  unproven.connect(stock);
  history(unproven, stock, monday);
  unproven.admitRealtime(stock, opening, "bar.created", wire(stock, 1, 1));
  assert.equal(unproven.verificationDemand(stock), 2);
  assert.notEqual(unproven.planHistory(stock, 2).action, "reuse");
});

test("a delayed source's closes behind the forming tail keep the history proof current", () => {
  const cache = new SharedMarketCache({ now: () => now });
  cache.connect(stock);
  history(cache, stock, [row(at("2026-12-08T14:29")), row(at("2026-12-08T14:30"))]);
  // IEX forming bars: their predecessors are not final yet, so the backend names none.
  cache.admitRealtime(stock, row(at("2026-12-08T14:45"), false), "bar.created", wire(stock, 1, 1));
  assert.ok(cache.verificationDemand(stock), "nothing proves the stream current yet");
  // The SIP bar for 14:31 replaces its IEX bar and extends the proof.
  cache.admitRealtime(stock, row(at("2026-12-08T14:31")), "bar.closed", wire(stock, 2, 2), Date.parse("2026-12-08T14:30:00Z"));
  assert.equal(cache.verificationDemand(stock), 0);
  assert.equal(cache.planHistory(stock, 2).action, "reuse");
  cache.admitRealtime(stock, row(at("2026-12-08T14:45"), false), "bar.updated", wire(stock, 3, 2));
  assert.equal(cache.verificationDemand(stock), 0);
  // A close after a bar the client never received is not proven by its predecessor.
  cache.admitRealtime(stock, row(at("2026-12-08T14:33")), "bar.closed", wire(stock, 4, 3), Date.parse("2026-12-08T14:32:00Z"));
  assert.equal(cache.verificationDemand(stock), 2);
  assert.notEqual(cache.planHistory(stock, 2).action, "reuse");
});

test("a minute-cadence exchange keeps the shared stream fresh between its minute bars", () => {
  let clock = now;
  const cache = new SharedMarketCache({ now: () => clock });
  for (const series of [stock, crypto]) {
    cache.connect(series);
    history(cache, series, [row(at("2026-12-08T14:29")), row(at("2026-12-08T14:30"))]);
    cache.admitRealtime(series, row(at("2026-12-08T14:31"), false), "bar.created", wire(series, 1, 1),
      Date.parse("2026-12-08T14:30:00Z"));
  }
  cache.setStreamFreshness(" Alpaca ", sharedKlineFreshnessMsFor(new Set(["ws.kline.minute_cadence"])));
  clock += 70_000;
  // A chart joining now, between IEX bars, sees the owner's stream as live.
  assert.equal(cache.hasCurrentStream(stock), true);
  assert.equal(cache.planHistory(stock, 2).action, "reuse");
  const joined = reduceKlineStreamControlMessage(createKlineStreamAcknowledgementState(),
    { type: "subscribed", intervals: ["1m"], active_intervals: ["1m"] });
  assert.equal(getKlineStreamIntervalStatus(joined, "1m", clock, cache.hasCurrentStream(stock),
    klineFreshnessMsFor(new Set(["ws.kline.minute_cadence"]))), "live");
  // Other exchanges keep the default window.
  assert.equal(cache.hasCurrentStream(crypto), false);
  clock = now + WS_MINUTE_CADENCE_KLINE_FRESHNESS_MS + 1;
  assert.equal(cache.hasCurrentStream(stock), false);
  assert.equal(cache.planHistory(stock, 2).health.reason, "stale-tail");
  clock = now + 70_000;
  cache.setStreamFreshness("alpaca", sharedKlineFreshnessMsFor(new Set()));
  assert.equal(cache.hasCurrentStream(stock), false);
});
