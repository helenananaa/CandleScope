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

test("linked legends preserve the price threshold, grouping and rounding on repeated moves", () => {
  for (const price of [1000, 1000.005, 63101.125, 999999.999, 1000, 12345678]) {
    assert.equal(formatPrice(price), price.toLocaleString("en-US", {
      minimumFractionDigits: 2, maximumFractionDigits: 2,
    }));
  }
  assert.equal(formatPrice(999.98765), (999.98765).toFixed(4));
  assert.equal(formatPrice(null), "--");
});

test("the main legend retains small prices and changes", () => {
  assert.equal(Number(formatPrice(1.25e-9)), 1.25e-9);
  assert.equal(Number(formatPriceDiff(-2e-12)), 2e-12);
  assert.equal(formatPrice(0), "0.00000000");
});
