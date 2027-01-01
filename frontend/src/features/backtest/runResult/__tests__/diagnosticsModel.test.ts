import assert from "node:assert/strict";
import test from "node:test";
import type { ChartStrategyResultBundle } from "../../chart-tester/chartStrategyResultCache.js";
import type { NativeRun } from "../../native/nativeBacktestApi.js";
import { defaultSma, smaSource } from "../../native/nativeQuickSettings.js";
import { diagnosticFlags, hostDiagnostics, nativeDiagnostics, refusalKind } from "../diagnosticsModel.js";
import type { RunResult } from "../runResult.js";

function sample(): NativeRun {
  return { run_id: "example", execution_mode: "NATIVE", state: "COMPLETED", created_at_ms: 0,
    runtime_identity: { engine: { package: "pine", version: "test", code_sha256: "sample" } },
    config: { language: "pine", source: smaSource(defaultSma), interval: "1h", parameters: {} },
    result: { account_authority: "script", fill_model: "test", report_hash: "abc",
      equity: [], graphics: [], orders: [{ time: 10 }], trades: [], diagnostics: [],
      bars: [{ time: 10, open: 100, close: 102, low: 99, high: 103 }], raw_output: {} } };
}

test("zero commissions require evidence, open orders with fills do not require a closed trade", () => {
  const run = sample();
  const first = nativeDiagnostics(run)!;
  assert.equal(first.start, 10000);
  assert.equal(first.feeBps, 0);
  assert.deepEqual(diagnosticFlags(first), { bars: false, orders: false, execution: false, fees: true, slippage: false });
  run.config!.source = smaSource({ ...defaultSma, fee: .035 });
  assert.equal(diagnosticFlags(nativeDiagnostics(run)!).fees, false);
  run.config!.source += "// custom";
  assert.equal(nativeDiagnostics(run)!.feeBps, null);
  assert.equal(diagnosticFlags(nativeDiagnostics(run)!).fees, false);
});

test("costs distinguish fees on all fills from fees on completed trades, without exporting the fill arrays", () => {
  const run = sample();
  run.config!.source += "// custom";
  run.commission = { basis: "strategy.commission.percent", rate: "0.035", total: "0.35000000000000001",
    closed_total: "0", fills: ["0.35000000000000001"], trades: [] };
  const info = nativeDiagnostics(run)!;
  assert.equal(info.fees, "0.35000000000000001");
  assert.equal(Number(info.feeBps?.toFixed(6)), 3.5);
  assert.equal(info.commission?.closed_total, "0");
  assert.ok(!("fills" in info.commission!));
  assert.equal(diagnosticFlags(info).fees, false);
  run.commission.basis = "strategy.commission.cash_per_order";
  assert.equal(nativeDiagnostics(run)!.feeBps, null);
});

test("missing timestamps are grouped by reason and never guessed from a bar number", () => {
  const run = sample();
  run.result!.orders = [];
  run.result!.diagnostics = [{ code: "E_STRATEGY_MARGIN", barIndex: 0 }, { code: "E_STRATEGY_MARGIN" }, { code: "OTHER" }];
  const info = nativeDiagnostics(run)!;
  assert.equal(info.rejected, 2);
  assert.equal(info.messages, 1);
  assert.equal(info.refusals.length, 1);
  assert.equal(info.refusals[0]?.count, 2);
  assert.equal(info.refusals[0]?.anchor, null);
  assert.ok(diagnosticFlags(info).orders);
  assert.ok(diagnosticFlags(info).execution);
});

test("legacy uncharged limits warn without rewriting mixed fees or guessing from missing amounts", () => {
  const run = sample();
  run.execution_mode = "CANDLESCOPE";
  run.config!.host_settings = { taker_fee_bps: 4 };
  const limit = { price: "10", qty: "2", reason: "LIMIT_TOUCH", fee: "0E-15" };
  run.result!.trades = [limit, { reason: "NEXT_BAR_OPEN", fee: "0.04" }];
  const report = nativeDiagnostics(run)!;
  assert.ok(report.unchargedLimits);
  assert.ok(diagnosticFlags(report).fees);
  assert.equal(limit.fee, "0E-15");
  for (const change of [{ price: 0 }, { fee: undefined }, { fee: "0.008" }, { reason: "NEXT_PRINT" }]) {
    run.result!.trades = [{ ...limit, ...change }];
    assert.equal(diagnosticFlags(nativeDiagnostics(run)!).fees, false);
  }
  run.result!.trades = [limit];
  run.config!.host_settings.maker_fee_bps = 0;
  assert.equal(diagnosticFlags(nativeDiagnostics(run)!).fees, false);
});

test("matched reports use their frozen costs, actual rejections and recorded event times", () => {
  const run = sample();
  run.execution_mode = "CANDLESCOPE";
  run.config!.host_settings = { initial_balance: 5000, taker_fee_bps: 3, slippage_bps: 0 };
  run.result!.fidelity = "BAR_APPROX";
  run.result!.raw_output = { kernel: { equity_curve: [{ sequence: 3, event_time_ms: 3720050 }], ledger: { fee_total: "3.75" } } };
  run.result!.diagnostics = [{ sequence: 3, reason: "SPOT_INSUFFICIENT_CASH", intent: { side: "buy", qty: "12" } },
    { reason: "SPOT_INSUFFICIENT_BASE", sequence: 4 }, { reason: "MIN_QTY", sequence: 4, event_time_ms: 3860022 }];
  const info = nativeDiagnostics(run)!;
  assert.equal(info.fees, 3.75);
  assert.equal(info.initial, 5000);
  assert.equal(info.feeBps, 3);
  assert.ok(diagnosticFlags(info).slippage);
  assert.deepEqual(info.refusals.map(r => r.anchor), [3860022, 3720050, null]);
  assert.deepEqual(info.refusals.map(r => refusalKind(r.reason)), ["lot", "cash", "balance"]);
  assert.equal(info.refusals[1]?.side, "BUY");
  assert.equal(info.refusals[1]?.quantity, "12");
  run.result!.fidelity = "TRADE_TAPE";
  assert.deepEqual(nativeDiagnostics(run)!.refusals.map(r => r.anchor), [3860022, null, null]);
});

test("host rejections never borrow timestamps from a follow result or a different reason", () => {
  const bundle = { config: { maker_fee_bps: "1", taker_fee_bps: "0", slippage_bps: "2" },
    report: { metrics: { rejected_order_count: 2, fill_count: 1, trade_count: 0 },
      rejected_orders: [{ reason: "MIN_QTY" }, { reason: "other" }] },
    run: { run_id: "host", fidelity_mode: "BAR_APPROX" }, chart: { bars: [], interval: "1h", symbol: "BTCUSDT" } } as unknown as ChartStrategyResultBundle;
  const fixed = { clock_policy: "FIXED", rejections: [
    { reason: "MIN_QTY", time_ms: 3600999, bar_time_ms: 3600000 }, { reason: "MIN_QTY", time_ms: 999 },
  ] } as RunResult;
  const report = hostDiagnostics(bundle, fixed);
  assert.equal(diagnosticFlags(report).fees, false);
  assert.deepEqual(report.refusals.map(r => r.anchor), [3600000, null]);
  assert.deepEqual(hostDiagnostics(bundle, { ...fixed, clock_policy: "FOLLOW" }).refusals.map(r => r.anchor), [null, null]);
});
