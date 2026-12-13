import assert from "node:assert/strict";
import test from "node:test";

import { buildChartDisplayState, formatPrice, formatPriceDiff } from "../marketDataView.js";

test("polling fallback does not claim the interval is live", () => {
  const state = buildChartDisplayState({
    wsStatus: "fallback",
    exchange: "binance",
    exchangeConfig: {
      label: "Binance",
      markets: [{ market_type: "futures", label: "USDT-M Perpetual" }],
    },
    marketType: "futures",
  });

  assert.equal(state.wsStatusLabel, "Polling fallback");
});

test("the main legend retains small prices and changes", () => {
  assert.equal(Number(formatPrice(1.25e-9)), 1.25e-9);
  assert.equal(Number(formatPriceDiff(-2e-12)), 2e-12);
  assert.equal(formatPrice(0), "0.00000000");
});
