import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import type { BacktestReport } from "../backtest/backtestTypes.js";
import type { ChartStrategyResultBundle } from "../backtest/chart-tester/chartStrategyResultCache.js";
import { AppCommandRegistry } from "./commandRegistry.js";
import type { ControlRequest } from "./controlModel.js";
import { hostStrategyResultCommands, hostStrategyResultSummary, type HostStrategyResultRuntime, type HostStrategyResultTab } from "./hostStrategyResultCommands.js";

const metric = (value: string | null, reason: string | null = null) => ({ value, reason });

function bundle(report: Partial<BacktestReport> = {}): ChartStrategyResultBundle {
  const trades = Array.from({ length: 7 }, (_, index) => ({ trade_id: `t${index}`, net_pnl: String(index - 3) }));
  return {
    cacheKey: "key",
    run: { run_id: "bt_imported", state: "COMPLETED", fidelity_mode: "BAR_APPROX", source_event_kind: "BARS", config_hash: "cfg" },
    report: {
      schemaVersion: "backtest.report/2", runId: "bt_imported", fidelity_mode: "BAR_APPROX", source_event_kind: "BARS", report_label: "APPROXIMATE",
      hashes: { report: "sha256:report" },
      metrics: { fill_count: 14, ambiguity_count: 0, rejected_order_count: 1, trade_count: 7, winning_trade_count: 3, win_rate: "0.4285714", realized_net_pnl: "-172.09" },
      data_quality: { quote_asset: "USDT" },
      unmodeled: [], suitable_for: [], not_suitable_for: [],
      fills: [{ fill_id: "f0" }, { fill_id: "f1" }],
      trades,
      orders: [{ order_id: "o0" }],
      rejected_orders: [{ order_id: "r0", reason: "INSUFFICIENT_MARGIN" }],
      performance: {
        metrics_version: "2", metrics_hash: "sha256:metrics",
        returns: { total_return: metric("-0.0172"), net_pnl: metric("-172.09") },
        risk: { max_drawdown: metric("0.0394") },
        trading: { trade_count: 7, win_rate: metric("0.4285714"), profit_factor: metric("0.81"), expectancy: metric(null, "NO_TRADES"), average_mae: metric(null), average_mfe: metric(null) },
        execution: { fees: metric("8.4"), funding: metric("0"), slippage: metric("0"), turnover: metric("0"), exposure_time: metric("0"), rejected_order_count: 1, partial_order_count: 0, unfilled_order_count: 0 },
        quality: {}, reconciliation: { passed: true, checks: {} },
        equity_daily: [{ day: "2026-01-01", equity: "10000" }, { day: "2026-01-02", equity: "9827.91" }],
        drawdown_daily: [], monthly_returns: [],
      },
      credibility: { level: "APPROXIMATE", sample_role: "IN_SAMPLE", profit_guarantee: false, open_positions_excluded_from_trade_metrics: true },
      ...report,
    },
    chart: { run_id: "bt_imported", chart_hash: "sha256:chart", symbol: "BTC-USDT", interval: "15m", bars: [], fills: [], equity_curve: [], truncated: false },
    config: {} as ChartStrategyResultBundle["config"],
    reportHash: "sha256:report",
    chartHash: "sha256:chart",
  };
}

function panel(overrides: Partial<HostStrategyResultRuntime> = {}) {
  const registry = new AppCommandRegistry();
  const runtime: HostStrategyResultRuntime = { scope: "strategy-research", result: bundle(), runStatus: "COMPLETED", error: null, stale: false,
    staleReasons: [], tab: "overview", tabs: ["overview", "trades", "details"], selectTab: (tab: HostStrategyResultTab) => { runtime.tab = tab; }, ...overrides };
  registry.register(hostStrategyResultCommands(runtime));
  const group = () => registry.list().find((row) => row.id === "host-strategy-result:strategy-research")!;
  const query = (command: string, args: Record<string, unknown> = {}) => registry.execute({ id: "q", method: "app.query",
    params: { windowId: "w", groupId: "host-strategy-result:strategy-research", command, args } }, "w");
  const execute = (command: string, args: Record<string, unknown>, expectedContext = group().contextToken) =>
    registry.execute({ id: command, method: "app.execute", params: { windowId: "w", groupId: "host-strategy-result:strategy-research", command, args,
      requestId: command, expectedContext } } satisfies ControlRequest, "w");
  return { runtime, group, query, execute };
}

test("a completed research run publishes its summary in the snapshot, as the report states it", async () => {
  const f = panel();
  const commands = f.group().commands.map((row) => [row.name, row.readOnly, row.available]);
  assert.deepEqual(commands, [["inspect", true, true], ["tab", false, true], ["report", true, true]]);
  const inspected = await f.query("inspect");
  assert.equal(inspected.state, "ready");
  const snapshot = inspected.snapshot as { tab: string; tabs: string[]; runStatus: string; summary: ReturnType<typeof hostStrategyResultSummary> };
  assert.equal(snapshot.runStatus, "COMPLETED");
  assert.equal(snapshot.tab, "overview");
  assert.deepEqual(snapshot.tabs, ["overview", "trades", "details"]);
  assert.deepEqual(snapshot.summary, {
    runId: "bt_imported", state: "COMPLETED", fidelityMode: "BAR_APPROX", reportLabel: "APPROXIMATE", reportHash: "sha256:report", quoteAsset: "USDT",
    totalReturn: metric("-0.0172"), netPnl: metric("-172.09"), realizedNetPnl: "-172.09", maxDrawdown: metric("0.0394"),
    tradeCount: 7, winningTradeCount: 3, winRate: "0.4285714", profitFactor: metric("0.81"), fees: metric("8.4"),
    fillCount: 14, rejectedOrderCount: 1, ambiguityCount: 0, credibility: "APPROXIMATE",
  });
});

test("older reports without the v2 performance block keep the overview's sampled drawdown and say what is missing", () => {
  const legacy = bundle({ account: { initial_balance: "100" },
    equity_curve: [{ event_time_ms: 1, equity: "100" }, { event_time_ms: 2, equity: "80" }, { event_time_ms: 3, equity: "90" }] });
  delete legacy.report.performance;
  const summary = hostStrategyResultSummary(legacy);
  assert.equal(summary.totalReturn, null);
  assert.equal(summary.netPnl, null);
  assert.deepEqual(summary.maxDrawdown, metric("0.2"));
  assert.equal(summary.realizedNetPnl, "-172.09");
  const unknown = hostStrategyResultSummary(bundle({ performance: { ...bundle().report.performance!, risk: { max_drawdown: metric(null, "INSUFFICIENT_EQUITY_SAMPLES") } } }));
  assert.deepEqual(unknown.maxDrawdown, metric(null, "INSUFFICIENT_EQUITY_SAMPLES"));
});

test("the result tab is switched through the panel's own action and needs the current context", async () => {
  const f = panel();
  const stale = f.group().contextToken;
  const result = await f.execute("tab", { tab: "trades" });
  assert.equal(result.state, "applied");
  assert.equal(f.runtime.tab, "trades");
  assert.equal((result.snapshot as { tab: string }).tab, "trades");
  f.runtime.result = bundle({ runId: "bt_next" });
  f.runtime.result.run.run_id = "bt_next";
  f.runtime.result.reportHash = "sha256:next";
  assert.equal((await f.execute("tab", { tab: "overview" }, stale)).message, "CONTEXT_CONFLICT");
  assert.equal((await f.execute("tab", { tab: "summary" })).readiness, "not-applied");
  assert.equal(f.runtime.tab, "trades");
});

test("details is refused where the panel has no run manager, and nothing is offered before a result or after a failure", async () => {
  const withoutDetails = panel({ tabs: ["overview", "trades"] });
  assert.deepEqual(withoutDetails.group().commands.find((row) => row.name === "tab")!.inputSchema.properties, { tab: { enum: ["overview", "trades"] } });
  const refused = await withoutDetails.execute("tab", { tab: "details" });
  assert.equal(refused.code, "COMMAND_REJECTED"); assert.equal(refused.readiness, "not-applied");
  assert.equal(withoutDetails.runtime.tab, "overview");
  for (const overrides of [{ result: null, runStatus: "RUNNING" }, { error: "Strategy failed" }]) {
    const f = panel(overrides);
    assert.deepEqual(f.group().commands.map((row) => row.available), [true, false, false]);
    const snapshot = (await f.query("inspect")).snapshot as { summary: unknown; tab: unknown; tabs: unknown[] };
    assert.equal(snapshot.summary, null); assert.equal(snapshot.tab, null); assert.deepEqual(snapshot.tabs, []);
    assert.equal((await f.query("report", { section: "trades" })).message, "COMMAND_DISABLED");
    assert.equal((await f.execute("tab", { tab: "trades" })).message, "COMMAND_DISABLED");
  }
});

test("report reads bounded JSON pages of each section and cannot be executed as a write", async () => {
  const f = panel({ stale: true, staleReasons: ["SOURCE_CHANGED"] });
  const page = await f.query("report", { section: "trades", offset: 2, limit: 3 });
  assert.equal(page.state, "ready");
  assert.deepEqual(page.output, { runId: "bt_imported", stale: true, reportHash: "sha256:report", total: 7,
    items: [{ trade_id: "t2", net_pnl: "-1" }, { trade_id: "t3", net_pnl: "0" }, { trade_id: "t4", net_pnl: "1" }] });
  const totals = await Promise.all((["fills", "orders", "rejectedOrders", "equity"] as const).map(async (section) =>
    ((await f.query("report", { section })).output as { total: number }).total));
  assert.deepEqual(totals, [2, 1, 1, 2]);
  for (const args of [{ section: "bars" }, { section: "trades", limit: 501 }, { section: "trades", offset: -1 }, { section: "trades", extra: true }]) {
    assert.equal((await f.query("report", args)).readiness, "not-applied");
  }
  assert.equal((await f.execute("report", { section: "trades" })).message, "READ_ONLY_COMMAND");
});

test("the research result panel registers this group with its own tab state", () => {
  const source = readFileSync(new URL("../strategy-research/StrategyResearchResultPanel.tsx", import.meta.url), "utf8");
  assert.match(source, /useControlCommands\(\(\) => hostStrategyResultCommands\(\{ scope: controlScope, result, runStatus, error, stale, staleReasons,\s+tab: activeTab, tabs, selectTab: setActiveTab \}\)\)/);
  // Registered before the failure return, so a failed run stays observable.
  assert.ok(source.indexOf("hostStrategyResultCommands({") < source.indexOf("if (error !== null)"));
});
