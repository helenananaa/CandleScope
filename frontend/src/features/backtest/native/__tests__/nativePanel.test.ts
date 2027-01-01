import assert from "node:assert/strict";
import test from "node:test";
import { defaultSma, manualBounds, pineTitle, readSma, recentDates, seedExecutionMode, smaSource } from "../nativeQuickSettings.js";
import { performanceSeries, plotPaths } from "../performancePlot.js";
import { manualHistoryItem } from "../nativeRunHistory.js";
import type { NativeRun } from "../nativeBacktestApi.js";
import { reportAnalytics } from "../nativeReportAnalytics.js";

test("only the unmodified built-in Pine template round trips through quick edits", () => {
  const source = smaSource(defaultSma);
  assert.equal(pineTitle(source), "Native SMA");
  assert.ok(source.includes("initial_capital=10000, default_qty_type=strategy.percent_of_equity, default_qty_value=10)"));
  assert.equal(source.includes("commission_value"), false);
  assert.deepEqual(readSma(source), defaultSma);
  const edited = { fast: 11, slow: 40, size: 2.5, capital: 3200, fee: 0.013 };
  assert.deepEqual(readSma(smaSource(edited)), edited);
  assert.match(smaSource(edited), /strategy\.commission\.percent, commission_value=0\.013/);
  for (const user of [source + "// custom", source.replace("strategy.long", "strategy.short"),
    source.replace("10000", "input.int(10000)"), source.replace("plot(slow)", ""), ""]) {
    assert.equal(readSma(user), null);
  }
  assert.equal(pineTitle("// strategy('ignore')\nstrategy(title = 'My signal', overlay = false)"), "My signal");
});

test("date presets use whole UTC days and pass the inclusive final millisecond to the chart", () => {
  const week = recentDates(7, Date.parse("2024-03-04T17:10:00Z"));
  assert.deepEqual(week, { mode: "manual", start: "2024-02-26", end: "2024-03-04" });
  assert.deepEqual(manualBounds(week), { start_time_ms: Date.UTC(2024, 1, 26), end_time_ms: Date.UTC(2024, 2, 4) - 1 });
  for (const start of ["", "2024-03-04", "2024-03-05", "2024-02-31"]) {
    assert.equal(manualBounds({ ...week, start }), null);
  }
});

test("new matching drafts carry SMA costs exactly once, without altering manual scripts or saved accounts", () => {
  const source = smaSource({ ...defaultSma, fee: 0.05, capital: 20000, fast: 12, slow: 24, size: 15 });
  const raw = JSON.stringify({ source, rangeMode: "manual", historyStart: "2026-12-24", historyEnd: "2026-12-31" });
  const host = seedExecutionMode(raw, "CANDLESCOPE");
  assert.equal(host.account?.hostSettings.taker_fee_bps, 5);
  assert.equal(host.account?.hostSettings.initial_balance, 20000);
  assert.doesNotMatch(host.raw, /commission/);
  assert.match(host.raw, /2026-12-24/);
  assert.equal(seedExecutionMode(host.raw, "NATIVE", JSON.stringify(host.account)).raw, raw);
  const saved = JSON.stringify({ hostSettings: { initial_balance: 4200, taker_fee_bps: 0 } });
  const seeded = seedExecutionMode(raw, "CANDLESCOPE", saved);
  assert.equal(seeded.account, undefined);
  assert.match(seeded.raw, /initial_capital=4200/);
  assert.doesNotMatch(seeded.raw, /commission/);
  const edited = JSON.stringify({ source: source + "// keep my edit" });
  assert.deepEqual(seedExecutionMode(edited, "CANDLESCOPE"), { raw: edited });
});

test("overview reduces 200k samples to screen resolution without dropping intrapixel extrema or gaps", () => {
  const points = Array.from({ length: 200000 }, (_, time) => ({ time,
    value: time === 9073 ? 999 : time === 9074 ? -654 : time === 111110 ? null : 2 }));
  const path = plotPaths(points, time => time / 200, value => value, 100);
  assert.match(path.line, /,999\.00L[0-9.]+,-654\.00/);
  assert.equal(path.line.match(/M/g)?.length, 2);
  assert.equal(path.area.match(/Z/g)?.length, 2);
  assert.ok(path.line.length < 90000);
  assert.match(path.line, /1000\.00,2\.00$/);
});

function sample(): NativeRun {
  return { run_id: "manual-1", state: "COMPLETED", created_at_ms: 100, execution_mode: "NATIVE",
    runtime_identity: { engine: { package: "test", version: "1", code_sha256: "test" } },
    config: { source: smaSource(defaultSma), language: "pine", parameters: {}, interval: "1h", context: { symbol: "X:B", timeframe: "60" } },
    result: { account_authority: "pine-compat-runtime", fill_model: "test", report_hash: "test",
      equity: [{ time: 10, value: 10000 }, { time: 20, value: 12500 }, { time: 30, value: 11250 }],
      bars: [100, 104, 90].map((close, i) => ({ time: (i + 1) * 10, open: close, high: close, low: close, close })),
      trades: [{ entryTime: 1, exitTime: 2, profit: 5 }, { entryTime: 3 }],
      orders: [], graphics: [], diagnostics: [], raw_output: {} } };
}

test("performance uses the first equity sample as the benchmark basis and negative drawdown", () => {
  const data = reportAnalytics(sample().result!);
  assert.deepEqual(performanceSeries(data, "equity", true).reference.map(p => p.value), [10000, 10400, 9000]);
  assert.ok(Math.abs(performanceSeries(data, "return", true).reference[1]!.value - 4) < 1e-8);
  const dd = performanceSeries(data, "drawdown", true);
  assert.equal(dd.points.at(-1)?.value, -10);
  assert.equal(dd.high, 0);
  assert.deepEqual(dd.reference, []);
  assert.deepEqual(performanceSeries(data, "return", false).reference, []);
});

test("history keeps a small view of the frozen manual report, excluding editor text and live positions", () => {
  const run = sample();
  const row = manualHistoryItem(run);
  assert.deepEqual(row, { run_id: "manual-1", state: "COMPLETED", created_at_ms: 100, symbol: "X:B", interval: "1h",
    fast: 3, slow: 5, size: 10, capital: 10000, change: 12.5, drawdown: 10, trades: 1 });
  const host = manualHistoryItem({ ...run, execution_mode: "CANDLESCOPE",
    config: { ...run.config!, host_settings: { initial_balance: 9000 } } });
  assert.equal(host.capital, 9000);
  assert.equal(host.trades, 0);
});
