import assert from "node:assert/strict";
import test from "node:test";
import { tradeTimeFormatter } from "../../chart-tester/chartStrategyResultModel.js";
import { priceComparison } from "../../native/performancePlot.js";
import { reportAnalytics } from "../../native/nativeReportAnalytics.js";
import { accountSamples, compareSides, drawdownAnalysis, monthKey, monthlyPerformance, profitDistribution, realizedSamples } from "../performanceModel.js";
import type { RunResultTrade } from "../runResult.js";

function closed(exit: number, net: string | null, side: RunResultTrade["side"] = "LONG", fees: string | null = "0.2"): RunResultTrade {
  return { id: String(exit), side, qty: "1", fees, net_pnl: net, entry_price: "10", exit_price: "15",
    entry_time_ms: exit - 1000, exit_time_ms: exit, entry_bar_time_ms: exit - 2000, exit_bar_time_ms: exit - 1000,
    entry_explanation: null, exit_explanation: null };
}

const points = (...values: number[]) => values.map((value, i) => ({ time: i * 1000, value }));

test("closed trades compare sides by exit chronology without renumbering, double fees or floating point residue", () => {
  const trades = [closed(5000, "-0.3"), closed(3000, "0.1"), closed(4000, "0.2", "SHORT", null), closed(6000, "-3"), closed(7000, "0")];
  const { all, LONG, SHORT } = compareSides(trades);
  assert.deepEqual(all.rows.map(r => r.number), [2, 3, 1, 4, 5]);
  assert.equal(all.total, -3);
  assert.equal(all.fees, null);
  assert.equal(all.gain, .3);
  assert.equal(all.loss, -3.3);
  assert.equal(all.longest, 2);
  assert.equal(all.duration, 1000);
  assert.equal(all.winRate, 40);
  assert.equal(all.best?.number, 3);
  assert.equal(all.worst?.number, 4);
  assert.equal(LONG.total, -3.2);
  assert.equal(LONG.fees, .8);
  assert.equal(LONG.avgWin, .1);
  assert.equal(LONG.avgLoss, -1.65);
  assert.equal(SHORT.factor, Infinity);
  assert.equal(SHORT.worst, null);
  assert.equal(SHORT.avgLoss, null);
  assert.equal(compareSides(trades.slice(0, 3)).all.total, 0);
});

test("empty sides and incomplete engine rows never imply zero returns or a known winner", () => {
  const { all, SHORT } = compareSides([closed(2000, "5"), closed(4000, null)]);
  assert.equal(all.count, 2);
  assert.equal(all.winRate, null);
  assert.equal(all.fees, .4);
  assert.equal(all.total, null);
  assert.equal(all.best, null);
  assert.equal(all.longest, null);
  assert.deepEqual(profitDistribution(all), []);
  assert.deepEqual(realizedSamples([], all, 1000), []);
  assert.equal(SHORT.count, 0);
  assert.equal(SHORT.fees, null);
  assert.equal(SHORT.total, null);
  assert.equal(SHORT.duration, null);
  assert.equal(SHORT.winRate, null);
  assert.equal(compareSides([closed(0, "0")]).all.factor, null);
});

test("UTC month boundaries use exit events, not the bar start, and carry prior month-end account equity", () => {
  const jan = Date.UTC(2027, 0, 1);
  const utc = tradeTimeFormatter("zh-CN", "1h", false, "UTC");
  assert.match(utc(jan - 1), /2026.12.31/);
  assert.match(utc(jan), /2027.01.01/);
  const samples = accountSamples({ equity: [
    { equity: "120", time_ms: jan, bar_time_ms: jan - 1 }, { equity: "109", time_ms: jan - 1, bar_time_ms: null },
    { equity: "104", time_ms: jan - 1000, bar_time_ms: null }, { equity: null, time_ms: jan + 1, bar_time_ms: null },
  ] });
  const { all, SHORT } = compareSides([closed(jan, "-5", "SHORT"), closed(jan - 1, "3")]);
  const months = monthlyPerformance(samples, all.rows, 100, false);
  const dec = months.get(monthKey(jan - 1))!, next = months.get(monthKey(jan))!;
  assert.equal(months.size, 2);
  assert.deepEqual([dec.start, dec.end, next.start, next.end], [100, 109, 109, 120]);
  assert.deepEqual(next.trades.map(r => r.number), [1]);
  assert.equal(monthlyPerformance(samples, all.rows, null, false).get(dec.key)?.start, 104);
  assert.equal(realizedSamples(samples, SHORT, 100).at(-1)?.value, 95);
});

test("only realized side balances stay flat between exits, missing account months remain empty", () => {
  const jan = Date.UTC(2026, 0, 2), mar = Date.UTC(2026, 2, 25);
  const account = [{ time: jan, value: 100 }, { time: mar, value: 126 }];
  const { LONG } = compareSides([closed(jan + 1500, "2"), closed(mar - 2000, "5")]);
  const months = monthlyPerformance(realizedSamples(account, LONG, 100), LONG.rows, 100, true);
  const feb = monthKey(jan) + 1;
  assert.equal(months.get(feb)?.start, 102);
  assert.equal(months.get(feb)?.end, 102);
  assert.equal(months.get(feb)?.trades.length, 0);
  assert.equal(months.get(feb + 1)?.end, 107);
  assert.equal(monthlyPerformance(account, LONG.rows, 100, false).has(feb), false);
  assert.equal(monthlyPerformance(account, LONG.rows, 100, false).get(feb + 1)?.start, null);
  const missing = monthlyPerformance(account, compareSides([closed(Date.UTC(2026, 1, 20), "4")]).all.rows, 100, false).get(feb);
  assert.equal(missing?.end, null);
  assert.equal(missing?.trades[0]?.net, 4);
  assert.equal(realizedSamples(account, LONG, null).length, 0);
});

test("deepest drawdown keeps the last equal high, first recovery and exits at both boundaries", () => {
  const { all } = compareSides([999, 1000, 3000, 5000, 5001].map(ms => closed(ms, "1")));
  const risk = drawdownAnalysis(points(120, 120, 110, 90, 115, 120, 122, 106), all.rows, 100);
  assert.deepEqual(risk.deepest, { peak: 120, peakTime: 1000, trough: 3000, recovery: 5000, percent: -25 });
  assert.deepEqual(risk.trades.map(row => row.number), [2, 3, 4]);
  const pending = drawdownAnalysis(points(100, 90, 101, 60, 99), all.rows, 100);
  assert.equal(pending.deepest?.recovery, null);
  assert.equal(pending.deepest?.peakTime, 2000);
  assert.equal(pending.end, 4000);
  assert.equal(drawdownAnalysis(points(0, 0, -5), [], null).series[2]?.value, null);
  assert.equal(drawdownAnalysis(points(10, 10, 11), [], null).deepest, null);
});

test("distribution assigns both extremes, exact boundaries and zero to distinct bins exactly once", () => {
  const values = ["-0.7", "-0.2", "-0.1", "0", "0.1", "0.2", "0.7"];
  const { all } = compareSides(values.map((v, i) => closed(i, v)));
  const bins = profitDistribution(all);
  assert.deepEqual(bins.flatMap(b => b.rows.map(r => r.trade.net_pnl)), values);
  assert.deepEqual(bins.map((b, i) => b.rows.length ? i : -1).filter(i => i >= 0), [0, 5, 6, 7, 8, 9, 14]);
  assert.equal(profitDistribution(compareSides([closed(1, "0")]).all)[7]?.rows.length, 1);
});

test("price comparison keeps the original close on an independent axis inside the actual report window", () => {
  const bars = [0,1,2,3].map(time => ({ time, open: 0, high: 0, close: 45000, low: 0 }));
  const data = reportAnalytics({ equity: [{ time: 1, value: 100 }, { time: 2, value: 105 }], bars, trades: [] });
  const chart = priceComparison(data.closes)!;
  assert.deepEqual(chart.points, [{ time: 1, value: 45000 }, { time: 2, value: 45000 }]);
  assert.ok(chart.low < 45000 && chart.high > 45000);
  assert.equal(priceComparison([]), null);
});
