import assert from "node:assert/strict";
import test from "node:test";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { mountMarketRuntime } from "../../../test/marketRuntimeProbe.js";
import { useTradeFlowQuoteAsset } from "../useTradeFlowRuntime.js";
import { partialMock } from "../../../test/testHelpers.js";
import TradeFlowDock from "../TradeFlowDock.js";
import { DEFAULT_TRADE_FLOW_PREFERENCES } from "../tradeFlowPreferencesStore.js";
import type { TradeFlowRuntime, TradeFlowExternalStore } from "../tradeFlowTypes.js";

function panel(mode: "profile" | "tape", quoteAsset?: string) {
  const identity = { exchange: "binance", marketType: "spot", symbol: "ETHBTC" };
  const store = partialMock<TradeFlowExternalStore>({
    getServerSnapshot: () => ({ records: [{ ...identity, aggTradeId: 1, tradeTimeMs: 1700000000000,
      eventTimeMs: 1700000000000, receivedAtMs: 1700000000000, aggressorSide: "buy", isBuyerMaker: false,
      source: "fixture", continuityMode: "strict_repairable", price: 0.025, quantity: 0.5, quoteQuantity: 0.0125,
      firstTradeId: null, lastTradeId: null, tradeId: null }],
      stats: { buyQuote: 0.0125, sellQuote: 0, buyBase: 0.5, sellBase: 0, buyCount: 1, sellCount: 0, maxTradeNotional: 0.0125 },
      continuityMode: "strict_repairable", error: null, version: 1, message: null, status: "idle", continuity: true }),
  });
  const runtime = partialMock<TradeFlowRuntime>({ view: { identity, ...(quoteAsset ? { quoteAsset } : {}),
    store, supported: true, interval: "1m", supportMessage: null, markerSource: null,
    continuityMode: "strict_repairable", deliveryMode: null, preferences: DEFAULT_TRADE_FLOW_PREFERENCES } });
  return renderToStaticMarkup(<TradeFlowDock runtime={runtime} height={420} mode={mode} />);
}

test("tape, profile and thresholds use the pair's quote currency and keep fractional notionals", () => {
  for (const mode of ["tape", "profile"] as const) {
    const html = panel(mode, "BTC");
    assert.doesNotMatch(html, /\$[0-9]/);
    assert.match(html, /0\.0125 BTC/);
    assert.match(html, /≥ 0\.01 BTC/);
    assert.doesNotMatch(panel(mode), /\$[0-9]/);
  }
});

test("quote lookup uses the exact catalog row and drops the previous market on a switch", async t => {
  let identity = { exchange: "binance", marketType: "spot", symbol: "ETHBTC" };
  t.mock.method(globalThis, "fetch", async () => Response.json({ symbols: [
    { exchange: "other", marketType: "spot", symbol: "ETHBTC", quoteAsset: "USD" },
    { exchange: "binance", marketType: "spot", symbol: "ETHBTC", quoteAsset: "BTC" },
  ] }));
  const runtime = await mountMarketRuntime(t, () => useTradeFlowQuoteAsset(identity, true));
  assert.equal(runtime.read(), "BTC");
  identity = { ...identity, symbol: "UNKNOWN" };
  await runtime.render();
  assert.equal(runtime.read(), "");
});
