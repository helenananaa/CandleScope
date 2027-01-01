import assert from "node:assert/strict";
import test from "node:test";
import { reportAnalytics, reportInitialCapital, reportNumber, reportTrade } from "../nativeReportAnalytics.js";
import type { NativeResult, NativeRun } from "../nativeBacktestApi.js";

const result = (patch: Partial<NativeResult> = {}): NativeResult => ({ account_authority: "native", fill_model: "test", report_hash: "test", equity: [], bars: [], trades: [], orders: [], graphics: [], raw_output: {}, diagnostics: [], ...patch });
const trade = (profit: unknown) => ({ entryTime: 1, exitTime: 2, entryPrice: 100, exitPrice: 110, profit });

test("initial capital is supported by the native ledger or frozen host values, never inferred from the first chart sample", () => {
  const run: NativeRun = { run_id: "init", execution_mode: "NATIVE", state: "COMPLETED", created_at_ms: 0,
    runtime_identity: { engine: { package: "fixture", version: "test", code_sha256: "fixture" } },
    result: result({ equity: [{ time: 1, value: 104 }] }) };
  assert.equal(reportInitialCapital(run), null);
  const equity = [{ equity: 104, netProfit: 4 }, { equity: 81, netProfit: -19 }];
  run.result = result({ raw_output: { strategy: { equity } } });
  assert.equal(reportInitialCapital(run), 100);
  assert.equal(reportInitialCapital({ ...run, execution_mode: "CANDLESCOPE" }), null);
  equity[1]!.netProfit = 1;
  assert.equal(reportInitialCapital(run), null);
});

test("report distinguishes sampled equity change from closed-trade profit", () => {
  const data = reportAnalytics(result({ equity: [{ time: 3, value: 90 }, { time: 1, value: 100 }, { time: 2, value: 120 }], trades: [trade(20), trade(-5), trade(0), { entryTime: 2, profit: 999 }] }));
  assert.equal(data.equityChange, -10);
  assert.equal(data.netProfit, 15);
  assert.equal(data.maxDrawdown, 30);
  assert.equal(data.maxDrawdownPercent, 25);
  assert.equal(data.closedCount, 3);
  assert.ok(Math.abs(data.winRate! - 100 / 3) < 1e-10);
  assert.equal(data.profitFactor, 4);
});
test("missing profits and external fill rows do not become zero or closed-trade statistics", () => {
  const incomplete = reportAnalytics(result({ trades: [trade(5), trade(null)] }));
  assert.equal(incomplete.netProfit, null);
  assert.equal(incomplete.winRate, null);
  assert.equal(incomplete.profitFactor, null);
  assert.equal(reportAnalytics(result({ trades: [trade(5)] }), true).closedCount, 0);
  assert.equal(reportAnalytics(result()).maxDrawdown, null);
  assert.equal(reportNumber(false), null);
  assert.equal(reportNumber(""), null);
  assert.equal(reportNumber(0), 0);
});
test("profit factor handles no losses and all-zero trades explicitly", () => {
  assert.equal(reportAnalytics(result({ trades: [trade(5)] })).profitFactor, Infinity);
  assert.equal(reportAnalytics(result({ trades: [trade(0)] })).profitFactor, null);
  assert.equal(reportAnalytics(result({ trades: [trade(-5)] })).profitFactor, 0);
});
test("benchmark excludes future bars and normalizes only available report window", () => {
  const data = reportAnalytics(result({ equity: [{ time: 2, value: 0 }, { time: 3, value: 10 }], bars: [1, 2, 3, 4].map(time => ({ time, open: 1, high: 1, low: 1, close: time * 100 })) }));
  assert.deepEqual(data.benchmark, [{ time: 2, value: 0 }, { time: 3, value: 50 }]);
  assert.equal(data.series[1]!.returnPercent, null);
});
test("matched equity is sampled at the end of each bar and keeps the same first close as Pine", () => {
  const bars = [49341.94, 49554.56, 49382.95].map((close, i) => ({ time: 3600 * i, open: close, high: close, low: close, close }));
  const series = (offset: number) => bars.map(b => ({ time: b.time + offset, value: 100 }));
  const pine = reportAnalytics(result({ bars, equity: series(0) }));
  const matched = reportAnalytics(result({ bars, equity: series(3599.999) }), true);
  assert.deepEqual(matched.benchmark.map(p => p.value), pine.benchmark.map(p => p.value));
  assert.equal(matched.benchmark.length, 3);
  assert.equal(matched.benchmark.at(-1)?.value.toFixed(2), "0.08");
  assert.deepEqual(matched.benchmark.map(p => p.time), series(3599.999).map(p => p.time));
  const partial = reportAnalytics(result({ bars, equity: [{ time: 3710, value: 100 }, { time: 7089, value: 101 }] }), true);
  assert.deepEqual(partial.benchmark, [{ time: 7089, value: 0 }]);
  assert.equal(partial.closes[0]?.close, 49554.56);
  assert.equal(bars[0]?.time, 0);
});
test("trade view does not infer direction from IDs or manufacture percentage returns", () => {
  const data = reportTrade({ ...trade(5), id: "L" });
  assert.equal(data.side, null);
  assert.equal(data.returnPercent, null);
  assert.equal(data.duration, 1000);
  assert.equal(reportTrade({ ...trade(5), direction: "strategy.short" }).side, "short");
});

test("Pine entry metadata requires a unique exact matching fill", () => {
  const row = { id: "not-a-side", entryTime: 1, exitTime: 2, entryPrice: 100, exitPrice: 110, qty: 2, profit: 19 };
  const fill = { id: "not-a-side", time: 1, price: 100, qty: 2, direction: "strategy.long" };
  const resolved = reportTrade(row, [fill]);
  assert.equal(resolved.side, "long");
  assert.equal(resolved.returnPercent, 9.5);
  assert.equal(resolved.derivedReturn, true);
  assert.equal(reportTrade(row, [fill, fill]).side, null);
  assert.equal(reportTrade(row, [{ ...fill, time: 3 }]).returnPercent, null);
  assert.equal(reportTrade({ ...row, profit_percent: 4 }, [fill]).returnPercent, 4);
});

test("host complete position episodes supply statistics without counting fill rows", () => {
  const data = reportAnalytics(result({ trades: [{ price: 63.436343 }, { price: 63.443655 }],
    closed_trades: [{ entryTime: 1, exitTime: 2, entryPrice: "63.436343", exitPrice: "63.443655", qty: "1", side: "long", profit: "0.007312" }] }), true);
  assert.equal(data.closedCount, 1);
  assert.equal(data.wins, 1);
  assert.equal(data.winRate, 100);
  assert.equal(data.netProfit, 0.007312);
});

test("aggregate statistics do not scan order metadata for each trade", () => {
  const data = result({ trades: [trade(10), trade(-5), trade(0)] });
  Object.defineProperty(data, "orders", { get() { throw new Error("unexpected order access"); } });
  const report = reportAnalytics(data);
  assert.equal(report.netProfit, 5);
  assert.equal(report.closedCount, 3);
  assert.equal(report.wins, 1);
  assert.equal(report.profitFactor, 2);
});
