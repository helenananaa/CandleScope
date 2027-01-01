import assert from "node:assert/strict";
import test from "node:test";
import { nativeForwardPlan } from "../nativeForwardPlan.js";
import { defaultSma, readSma, smaSource } from "../nativeQuickSettings.js";
import type { NativeRun } from "../nativeBacktestApi.js";
import { bpsToPercent } from "../../conditions/costUnits.js";

test("5/10 SMA forwards the same strategy with one account fee and an unchanged draft", () => {
  const params = { ...defaultSma, fast: 5, slow: 10, capital: 10_000_000, fee: 0.02 };
  const source = smaSource(params);
  const plan = nativeForwardPlan(source, null);
  assert.equal(plan.source, smaSource({ ...params, fee: 0 }));
  assert.doesNotMatch(plan.source, /commission/);
  assert.deepEqual(readSma(source), params);
  assert.equal(plan.execution.initialBalance, "10000000");
  assert.equal(plan.execution.feeBps, "2");
  assert.equal(plan.execution.slippageBps, "0");
  assert.equal(nativeForwardPlan(smaSource(defaultSma), null).execution.feeBps, "0");
  assert.equal(nativeForwardPlan(smaSource({ ...params, fee: .035 }), null).execution.feeBps, "3.5");
});

test("CandleScope matching uses host amounts as bps, including zero", () => {
  const source = smaSource({ ...defaultSma, fee: 0.02 });
  const host = { initial_balance: 5025.25, taker_fee_bps: 0, slippage_bps: 2.5 };
  const plan = nativeForwardPlan(source, host);
  assert.equal(plan.execution.initialBalance, "5025.25");
  assert.equal(plan.execution.feeBps, "0");
  assert.equal(bpsToPercent(plan.execution.slippageBps), "0.025");
  assert.equal(nativeForwardPlan(source, { ...host, taker_fee_bps: 3.5 }).execution.feeBps, "3.5");
});

test("custom scripts are passed through, including comments and cost declarations", () => {
  const custom = smaSource({ ...defaultSma, fee: .035 }) + "// my strategy\n";
  assert.equal(nativeForwardPlan(custom, null).source, custom);
  const run = { execution_mode: "NATIVE", config: { source: custom },
    result: { raw_output: { strategy: { equity: [{ equity: 4701, netProfit: 1 }] } } } } as unknown as NativeRun;
  assert.equal(nativeForwardPlan(custom, null, run).execution.initialBalance, "4700");
  assert.equal(nativeForwardPlan(custom + " ", null, run).execution.initialBalance, "");
  assert.equal(nativeForwardPlan(custom, null, { ...run, execution_mode: "CANDLESCOPE" }).execution.initialBalance, "");
});
