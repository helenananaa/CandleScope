import assert from "node:assert/strict";
import test from "node:test";
import { buildExchangeCatalog } from "../chart-session/exchangeCatalogRuntime.js";
import { manualHistoryExchanges, manualHistoryMarkets, servedManualHistoryMarketTypes } from "./manualHistoryMarkets.js";

const SERVED = servedManualHistoryMarketTypes({
  market_types: ["futures", "option", "spot", "swap", "swap.inverse", "swap.linear"],
});

test("download choices follow historical kline capabilities including generic derivatives", () => {
  const catalog = buildExchangeCatalog([
    { exchange: "bitget", name: "Bitget", native_intervals: ["1m"], protocol_features: [], limits: {}, known_limitations: [],
      markets: ["spot", "swap.linear", "swap.inverse", "option"].map((market_type) => ({ market_type, product_type: market_type, label: market_type })),
      channels: [{ channel: "kline", market_types: ["spot", "swap.linear", "swap.inverse"], realtime: true, history: true, params: {} }] },
    { exchange: "ticker-only", name: "Ticker", native_intervals: [], protocol_features: [], limits: {}, known_limitations: [],
      markets: [{ market_type: "spot", product_type: "spot", label: "Spot" }],
      channels: [{ channel: "ticker", market_types: ["spot"], realtime: true, history: false, params: {} }] },
  ]);
  assert.deepEqual(manualHistoryExchanges(catalog, SERVED).map((entry) => entry.id), ["bitget"]);
  assert.deepEqual(manualHistoryMarkets(catalog, "bitget", SERVED).map((market) => market.market_type), ["spot", "swap.linear", "swap.inverse"]);
  assert.deepEqual(manualHistoryMarkets(catalog, "unknown", SERVED), []);
  assert.deepEqual(manualHistoryExchanges({}, SERVED), []);
});

test("markets the planner refuses are not offered", () => {
  const catalog = buildExchangeCatalog([
    { exchange: "twelvedata", name: "Twelve Data", native_intervals: ["1d"], protocol_features: [], limits: {}, known_limitations: [],
      markets: ["stock", "etf", "forex", "index", "commodity"].map((market_type) => ({ market_type, product_type: market_type, label: market_type })),
      channels: [{ channel: "kline", market_types: ["stock", "etf", "forex", "index", "commodity"], realtime: true, history: true, params: {} }] },
  ]);
  assert.deepEqual(manualHistoryMarkets(catalog, "twelvedata", SERVED), []);
  assert.deepEqual(manualHistoryExchanges(catalog, SERVED), []);
});

test("nothing is offered until the served market types load", () => {
  const catalog = buildExchangeCatalog([
    { exchange: "binance", name: "Binance", native_intervals: ["1m"], protocol_features: [], limits: {}, known_limitations: [],
      markets: [{ market_type: "spot", product_type: "spot", label: "Spot" }],
      channels: [{ channel: "kline", market_types: ["spot"], realtime: true, history: true, params: {} }] },
  ]);
  const unloaded = servedManualHistoryMarketTypes({});
  assert.deepEqual(manualHistoryMarkets(catalog, "binance", unloaded), []);
  assert.deepEqual(servedManualHistoryMarketTypes({ market_types: "spot" }).size, 0);
  assert.deepEqual(manualHistoryMarkets(catalog, "binance", SERVED).map((market) => market.market_type), ["spot"]);
});
