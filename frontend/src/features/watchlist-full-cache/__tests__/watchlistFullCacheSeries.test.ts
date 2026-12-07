import assert from "node:assert/strict";
import test from "node:test";

import {
  buildFullCachePreloadJobs,
  buildWatchlistFullCacheTargets,
  buildWatchlistFullSocketTargets,
} from "../watchlistFullCachePolicy.js";
import { createWatchlistMarketDataConsumer } from "../watchlistMarketDataConsumer.js";
import type { FullCacheTargetOptions } from "../watchlistFullCacheTypes.js";
import { buildExchangeCatalog } from "../../chart-session/exchangeCatalogRuntime.js";
import { resolveKlineSeriesIdentity } from "../../market-data/klineSeriesIdentity.js";
import { MarketDataManager } from "../../market-data/manager/marketDataManager.js";
import type { KlineApi, KlineStreamController, KlineStreamSeries } from "../../market-data/klineContracts.js";
import { watchlistSeriesKey } from "../../watchlist/watchlistSubscriptionPolicy.js";

const GATE_INVERSE = "gate:swap.inverse:BTC_USD";
const GATE_SPOT = "gate:spot:BTC_USDT";
const CONTRACTS = resolveKlineSeriesIdentity("gate", { volumeSemantics: "contract_count" });

const exchangeCatalog = buildExchangeCatalog([{
  exchange: "gate",
  name: "Gate",
  capability_schema_version: 3,
  markets: [
    { market_type: "spot", product_type: "spot", label: "Spot" },
    { market_type: "swap.inverse", product_type: "perpetual", label: "Inverse" },
  ],
  native_intervals: ["1m", "5m"],
  channels: [{
    channel: "kline",
    market_types: ["spot", "swap.inverse"],
    history: true,
    realtime: true,
    params: { interval: ["1m", "5m"] },
  }],
  protocol_features: [],
  limits: {},
  known_limitations: [],
}]);

function options(subscriptionSeries: FullCacheTargetOptions["subscriptionSeries"] = {}): FullCacheTargetOptions {
  return {
    watchlists: [{ id: "main", name: "Main", color: "#3b82f6", symbols: [GATE_INVERSE, GATE_SPOT] }],
    subscriptionTiers: { [GATE_INVERSE]: "full", [GATE_SPOT]: "full" },
    exchangeCatalog,
    exchangeCatalogStatus: "ready",
    customIntervalRecords: [{ value: "10m" }],
    seriesIdentities: { [GATE_INVERSE]: CONTRACTS },
    subscriptionSeries,
  };
}

const followed = { [GATE_INVERSE]: { seriesKey: watchlistSeriesKey(GATE_INVERSE, CONTRACTS), identity: CONTRACTS,
  intervals: ["5m"] } };

test("a row saved with another series warms nothing until the backend follows that series", () => {
  for (const subscriptionSeries of [{}, {
    [GATE_INVERSE]: { ...followed[GATE_INVERSE], seriesKey: "gate:gate:crypto:native:raw:continuous:base_asset" },
  }]) {
    for (const targets of [buildWatchlistFullCacheTargets(options(subscriptionSeries)),
      buildWatchlistFullSocketTargets(options(subscriptionSeries))]) {
      // Never the exchange's own series in its place; the default row is unchanged.
      assert.deepEqual(targets.map((target) => target.symbolKey), [GATE_SPOT]);
      assert.deepEqual(targets[0]?.intervals, ["1m", "5m", "10m"]);
      assert.equal(targets[0]?.volumeSemantics, undefined);
    }
  }
});

test("a row saved with another series warms and streams it at the intervals the backend follows", () => {
  const [history] = buildWatchlistFullCacheTargets(options(followed));
  const [live] = buildWatchlistFullSocketTargets(options(followed));

  assert.equal(history?.symbolKey, GATE_INVERSE);
  assert.deepEqual(history?.intervals, ["5m"]);
  assert.deepEqual(history?.preloadIntervals, ["5m"]);
  assert.equal(history?.volumeSemantics, "contract_count");
  assert.deepEqual(live, { symbolKey: GATE_INVERSE, symbol: "BTC_USD", exchange: "gate", marketType: "swap.inverse",
    ...CONTRACTS, intervals: ["5m"] });
  assert.deepEqual(buildFullCachePreloadJobs([history!]).map((job) => [job.interval, job.volumeSemantics]),
    [["5m", "contract_count"]]);
});

test("the watchlist stream and warm-up name the saved series, and a new series is a new stream", async () => {
  const subscribed: KlineStreamSeries[] = [];
  const closed: KlineStreamSeries[] = [];
  const data = new MarketDataManager({ api: {} as KlineApi, streams: {
    subscribe: (series) => {
      subscribed.push(series);
      const controller: KlineStreamController = { readyState: () => 1, isOpen: () => true, send: () => true,
        sendPing: () => true, updateIntervals: () => undefined, close: () => { closed.push(series); } };
      return controller;
    }, closeAll: () => undefined, diagnostics: () => ({}),
  } });
  const consumer = createWatchlistMarketDataConsumer({ data, schedule: () => 0 as unknown as ReturnType<typeof setTimeout>,
    cancel: () => undefined });
  const [live] = buildWatchlistFullSocketTargets(options(followed));

  consumer.syncTargets([live!]);
  assert.equal(subscribed.length, 1);
  assert.equal(subscribed[0]?.volumeSemantics, "contract_count");

  // The same symbol on the exchange's own series replaces the stream rather than reusing it.
  const own = { ...live!, ...resolveKlineSeriesIdentity("gate") };
  consumer.syncTargets([own]);
  assert.equal(closed.length, 1);
  assert.equal(closed[0]?.volumeSemantics, "contract_count");
  assert.equal(subscribed.length, 2);
  assert.equal(subscribed[1]?.volumeSemantics, "base_asset");

  consumer.dispose();
  data.closeAll();
});

test("a row of the exchange's own series warms nothing while the backend still follows another series", () => {
  const own = { ...options(followed), seriesIdentities: {} };
  assert.deepEqual(buildWatchlistFullCacheTargets(own).map((target) => target.symbolKey), [GATE_SPOT]);
  assert.deepEqual(buildWatchlistFullSocketTargets(own).map((target) => target.symbolKey), [GATE_SPOT]);
});

test("the active chart's series is left out of preloading only when it is the same series", () => {
  const [history] = buildWatchlistFullCacheTargets(options(followed));
  const chartOn = (seriesKey: string) => buildFullCachePreloadJobs([history!], {
    excludeSeries: { symbolKey: GATE_INVERSE, interval: "5m", seriesKey },
  }).length;

  assert.equal(chartOn(""), 1, "a chart on the exchange's own series does not load the contract-count series");
  assert.equal(chartOn(watchlistSeriesKey(GATE_INVERSE, CONTRACTS)), 0);
});

test("a backend series this client cannot read is warmed for no row", () => {
  const unreadable = { [GATE_INVERSE]: { seriesKey: "unreadable", identity: {}, intervals: [], unreadable: true as const } };
  for (const seriesIdentities of [{}, { [GATE_INVERSE]: CONTRACTS }]) {
    const keep = { ...options(unreadable), seriesIdentities };
    assert.deepEqual(buildWatchlistFullCacheTargets(keep).map((target) => target.symbolKey), [GATE_SPOT]);
    assert.deepEqual(buildWatchlistFullSocketTargets(keep).map((target) => target.symbolKey), [GATE_SPOT]);
  }
});
