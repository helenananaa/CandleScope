import assert from "node:assert/strict";
import test from "node:test";
import { setLocale } from "../../../../i18n/index.js";
import { chartStrategyPricePrecision, formatChartStrategyNumber } from "../chartStrategyResultModel.js";

test("result formatting uses ratio units and preserves missing metrics", () => {
  setLocale("zh-CN");
  assert.equal(formatChartStrategyNumber("0.02857142857142857142857142857", "percent"), "2.86%");
  assert.equal(formatChartStrategyNumber("1", "percent"), "100.00%");
  assert.equal(formatChartStrategyNumber("0", "percent"), "0.00%");
  assert.equal(formatChartStrategyNumber("-959.863449776"), "-959.86");
  assert.equal(formatChartStrategyNumber("0.0000000123456789", "price"), "0.000000012345679");
  assert.equal(formatChartStrategyNumber(null), "—");
  assert.equal(formatChartStrategyNumber({ value: null, reason: "NO_TRADES" }, "percent"), "—");
  assert.equal(formatChartStrategyNumber({ value: "0.5" }, "percent"), "50.00%");
});

test("prices can follow the chart's precision; fills keep slippage digits otherwise", () => {
  setLocale("zh-CN");
  assert.equal(formatChartStrategyNumber("9.230923", "price", 2), "9.23");
  assert.equal(formatChartStrategyNumber("9.230923", "price"), "9.230923");
  assert.equal(formatChartStrategyNumber("11", "price", 2), "11.00");
  assert.equal(formatChartStrategyNumber("9.230923", "price", 9), "9.230923");
  assert.equal(formatChartStrategyNumber("0", "price", 2), "0.00");
  assert.equal(formatChartStrategyNumber("0.0000000011", "price", 8), "0.0000000011");
  assert.equal(chartStrategyPricePrecision({ bars: [{ time: 1, open: 12.22, high: 12.25, low: 11.91, close: 12.2, volume: 1 }], truncated: false }), 2);
  assert.equal(chartStrategyPricePrecision({ bars: [], truncated: false }), undefined);
  const chart = { bars: [{ time: 1, open: 0.953, high: 0.96, low: 0.95, close: 0.951, volume: 1 }], truncated: false };
  assert.equal(chartStrategyPricePrecision(chart), 3);
  assert.equal(chartStrategyPricePrecision(chart), 3);
  // Only the newest bars came back: older fills may carry digits those bars lack.
  assert.equal(chartStrategyPricePrecision({ ...chart, truncated: true }), undefined);
  assert.equal(chartStrategyPricePrecision(undefined), undefined);
});
