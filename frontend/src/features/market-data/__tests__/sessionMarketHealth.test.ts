import assert from "node:assert/strict";
import test from "node:test";
import { SharedMarketCache } from "../manager/sharedMarketCache.js";
import { MarketDataManager } from "../manager/marketDataManager.js";
import type { KlineApi, KlineFetchResult, KlineStreamController, KlineStreamOptions } from "../klineContracts.js";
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

test("a delayed source's forming bars expect only the SIP closes already due", () => {
  const cache = new SharedMarketCache({ now: () => now });
  cache.connect(stock);
  history(cache, stock, [row(at("2026-12-08T14:50")), row(at("2026-12-08T14:51"))]);
  // An IEX bar at 15:10 names 14:51: the newest SIP bar readable two minutes ago.
  cache.admitRealtime(stock, row(at("2026-12-08T15:10"), false), "bar.created", wire(stock, 1, 1),
    Date.parse("2026-12-08T14:51:00Z"));
  assert.equal(cache.verificationDemand(stock), 0);
  assert.equal(cache.planHistory(stock, 2).action, "reuse");
  // The SIP bar for 14:52 replaces its IEX bar and extends the proof.
  cache.admitRealtime(stock, row(at("2026-12-08T14:52")), "bar.closed", wire(stock, 2, 2), Date.parse("2026-12-08T14:51:00Z"));
  cache.admitRealtime(stock, row(at("2026-12-08T15:11"), false), "bar.created", wire(stock, 3, 3),
    Date.parse("2026-12-08T14:52:00Z"));
  assert.equal(cache.verificationDemand(stock), 0);
  // SIP closes stall while IEX streams on: once 14:58 is due, the missing closes are a gap.
  cache.admitRealtime(stock, row(at("2026-12-08T15:17"), false), "bar.created", wire(stock, 4, 4),
    Date.parse("2026-12-08T14:58:00Z"));
  assert.equal(cache.verificationDemand(stock), 2);
  assert.notEqual(cache.planHistory(stock, 2).action, "reuse");
});

test("a SIP close after a no-trade minute asks for verification at once", () => {
  const cache = new SharedMarketCache({ now: () => now });
  cache.connect(stock);
  history(cache, stock, [row(at("2026-12-08T14:50")), row(at("2026-12-08T14:51"))]);
  cache.admitRealtime(stock, row(at("2026-12-08T15:10"), false), "bar.created", wire(stock, 1, 1),
    Date.parse("2026-12-08T14:51:00Z"));
  assert.equal(cache.verificationDemand(stock), 0);
  // No SIP bar for 14:52: the 14:53 close cannot extend the proof, behind the IEX preview.
  cache.admitRealtime(stock, row(at("2026-12-08T14:53")), "bar.closed", wire(stock, 2, 2), Date.parse("2026-12-08T14:52:00Z"));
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

test("an exchange outage ends the shared stream's freshness until a new bar arrives", async t => {
  let clock = now;
  let options!: KlineStreamOptions, controller!: KlineStreamController;
  const unexpected = async (): Promise<never> => { throw new Error("unexpected read"); };
  const manager = new MarketDataManager({ cache: { now: () => clock },
    api: { getMultiStreamUrl: () => "ws://test", fetchKlinesHistory: unexpected, fetchKlinesRange: unexpected,
      fetchKlinesBefore: unexpected, fetchLatestKlines: unexpected } satisfies KlineApi,
    streams: { subscribe: (_series, opts = {}) => {
      options = opts;
      controller = { readyState: () => 1, isOpen: () => true, send: () => true, sendPing: () => true,
        updateIntervals() {}, close() {} };
      queueMicrotask(() => opts.onOpen?.(controller)); return controller;
    }, closeAll() {}, diagnostics: () => ({}) },
  });
  t.after(() => manager.closeAll());
  const cache = manager.cache;
  cache.setStreamFreshness("alpaca", WS_MINUTE_CADENCE_KLINE_FRESHNESS_MS);
  manager.subscribe(stock, { intervals: ["1m"] });
  await new Promise<void>(resolve => setImmediate(resolve));
  history(cache, stock, [row(at("2026-12-08T14:29")), row(at("2026-12-08T14:30"))]);
  const bar = (time: number, sequence: number, observedAt = clock) => options.onKline?.({ interval: "1m", tick: row(time, false),
    message: { type: "kline", interval: "1m", data: row(time, false), event_type: sequence === 1 ? "bar.created" : "bar.updated",
      stream_version: wire(stock, sequence, 1, observedAt), previous_open_ms: Date.parse("2026-12-08T14:30:00Z") } }, controller);
  bar(at("2026-12-08T14:31"), 1);
  assert.equal(cache.hasCurrentStream(stock), true);
  const beforeOutage = clock;
  clock += 20_000;
  const upstream = (status: "offline" | "online") => options.onStreamStatus?.({ type: "stream_status", source: "upstream", status }, controller);
  upstream("offline");
  assert.equal(cache.hasCurrentStream(stock), false);
  const health = cache.planHistory(stock, 2).health;
  assert.equal(health.subscribed, true, "the subscription stays");
  assert.equal(health.reason, "stale-tail");
  // A bar observed before the outage but delivered late is kept, yet proves nothing current.
  bar(at("2026-12-08T14:31"), 2, beforeOutage + 1);
  assert.equal(cache.read(stock).rows.length, 3);
  assert.equal(cache.hasCurrentStream(stock), false);
  assert.notEqual(cache.planHistory(stock, 2).action, "reuse");
  upstream("online");
  assert.equal(cache.hasCurrentStream(stock), false, "recovery alone proves nothing");
  clock += 1_000;
  bar(at("2026-12-08T14:31"), 3);
  assert.equal(cache.hasCurrentStream(stock), true);
  // A suspended window handles an outage, the recovery and the next bar together: the bar counts.
  clock += 60_000;
  upstream("offline");
  upstream("online");
  bar(at("2026-12-08T14:32"), 4, clock - 30_000);
  assert.equal(cache.hasCurrentStream(stock), true);
});
