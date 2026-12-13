import assert from "node:assert/strict";
import test from "node:test";

import type { BacktestChartData, BacktestReport, BacktestRunRecord } from "../../backtestTypes.js";
import {
  ChartStrategyResultCache,
  ChartStrategyResultError,
} from "../chartStrategyResultCache.js";

function run(configHash = "sha256:config-1"): BacktestRunRecord {
  return {
    run_id: "bt_result_12345678",
    state: "COMPLETED",
    fidelity_mode: "BAR_APPROX",
    source_event_kind: "BAR",
    dataset_id: "local-0123456789abcdef0123456789abcdef",
    data_epoch: "sha256:epoch",
    snapshot_hash: "sha256:snapshot",
    config_hash: configHash,
    config_json: JSON.stringify({
      start_time_ms: 1_700_000_000_000,
      end_time_ms: 1_700_003_600_000,
      chart_range_mode: "ALL_AVAILABLE",
      fee_source: "BINANCE_SPOT_V1",
      taker_fee_bps: "10",
      maker_fee_bps: "10",
      slippage_bps: "2",
    }),
  };
}

function report(runId = "bt_result_12345678"): BacktestReport {
  return {
    schemaVersion: "1",
    runId,
    fidelity_mode: "BAR_APPROX",
    source_event_kind: "BAR",
    report_label: "BAR_APPROX",
    hashes: { report: "sha256:report-1" },
    metrics: {
      fill_count: 0,
      ambiguity_count: 0,
      rejected_order_count: 0,
      trade_count: 0,
      winning_trade_count: 0,
      win_rate: "0",
      realized_net_pnl: "0",
    },
    unmodeled: [],
    suitable_for: [],
    not_suitable_for: [],
    fills: [],
    trades: [],
  };
}

function chart(runId = "bt_result_12345678"): BacktestChartData {
  return {
    run_id: runId,
    chart_hash: "sha256:chart-1",
    symbol: "BTCUSDT",
    interval: "1m",
    bars: [],
    fills: [],
    equity_curve: [],
    truncated: false,
  };
}

test("result cache binds Run, report, and chart hashes and reuses immutable entries", async () => {
  const cache = new ChartStrategyResultCache();
  const calls = { run: 0, report: 0, chart: 0 };
  const api = {
    async getRun() { calls.run += 1; return run(); },
    async getReport() { calls.report += 1; return report(); },
    async getChart() { calls.chart += 1; return chart(); },
  };
  const first = await cache.load(api, "bt_result_12345678");
  const second = await cache.load(api, "bt_result_12345678");
  assert.strictEqual(second, first);
  assert.equal(
    first.cacheKey,
    "bt_result_12345678|local-0123456789abcdef0123456789abcdef|sha256:epoch|sha256:snapshot|sha256:report-1|sha256:chart-1",
  );
  assert.deepEqual(calls, { run: 2, report: 1, chart: 1 });
  assert.deepEqual(cache.diagnostics().keys, [first.cacheKey]);
});

test("result cache fails closed on cross-Run payloads and invalid completed config", async () => {
  const cache = new ChartStrategyResultCache();
  await assert.rejects(
    cache.load({
      async getRun() { return run(); },
      async getReport() { return report("bt_other_12345678"); },
      async getChart() { return chart(); },
    }, "bt_result_12345678"),
    (reason: unknown) => reason instanceof ChartStrategyResultError
      && reason.code === "RESULT_IDENTITY_MISMATCH",
  );
  await assert.rejects(
    cache.load({
      async getRun() { return { ...run("sha256:config-2"), config_json: "{}" }; },
      async getReport() { return report(); },
      async getChart() { return chart(); },
    }, "bt_result_12345678"),
    (reason: unknown) => reason instanceof ChartStrategyResultError
      && reason.code === "RESULT_RANGE_INVALID",
  );
});


test("large result rows without explanations stay detached and keep their original order", async () => {
  const cache = new ChartStrategyResultCache();
  const source = report();
  const data = chart();
  source.fills = Array.from({ length: 1025 }, (_, i) => ({ order_id: String(i), qty: "0.0100" }));
  source.trades = source.fills.map((_, i) => ({ trade_id: String(i) }));
  source.rejected_orders = [{ reason: "budget" }];
  data.fills = source.fills;
  const result = await cache.load({
    async getRun() { return run(); },
    async getReport() { return source; },
    async getChart() { return data; },
  }, source.runId);
  assert.deepEqual(result.report.fills, source.fills);
  assert.deepEqual(result.report.trades, source.trades);
  assert.deepEqual(result.chart.fills, data.fills);
  assert.notEqual(result.report.fills[512], source.fills[512]);
  assert.notEqual(result.chart.fills[512], result.report.fills[512]);
  assert.notEqual(result.report.trades[512], source.trades[512]);
  assert.notEqual(result.report.rejected_orders?.[0], source.rejected_orders[0]);
  assert.equal("rejected_orders" in result.chart, false);
  source.fills[512]!.qty = "2";
  assert.equal(result.report.fills[512]!.qty, "0.0100");
  assert.equal(result.chart.fills[512]!.qty, "0.0100");
});

test("a late explanation still goes through validation in a mixed chart and report", async () => {
  const source = report();
  const data = chart();
  source.trades = [{ trade_id: "first" }, { trade_id: "last", exit_explanation: null }];
  data.rejected_orders = [{}, { explanation: { reasonLabel: "unverified" } }];
  source.rejected_orders = [{}, { explanation: undefined }];
  const result = await new ChartStrategyResultCache().load({
    async getRun() { return run(); },
    async getReport() { return source; },
    async getChart() { return data; },
  }, source.runId);
  assert.equal("exit_explanation" in result.report.trades[0]!, false);
  assert.equal(result.report.trades[1]?.exit_explanation?.completeness, "UNAVAILABLE");
  for (const list of [result.report.rejected_orders, result.chart.rejected_orders]) {
    assert.ok(list);
    assert.equal("explanation" in list[0]!, false);
    assert.equal((list[1]?.explanation as { completeness: string }).completeness, "UNAVAILABLE");
  }
  assert.equal(source.trades[1]?.exit_explanation, null);
});
