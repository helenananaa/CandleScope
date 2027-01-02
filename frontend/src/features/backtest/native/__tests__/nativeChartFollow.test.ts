import assert from "node:assert/strict";
import test from "node:test";
import { partialMock } from "../../../../test/testHelpers.js";
import { FOLLOW_OF_HEADER, type NativeRun } from "../nativeBacktestApi.js";
import { followBindings, nativeChartFollow } from "../nativeChartFollow.js";

const session = { exchange: "gate", marketType: "swap.inverse", symbol: "BTC_USD", interval: "1m",
  volumeSemantics: "contract_count" };
const config = {
  exchange: session.exchange, market_type: session.marketType, interval: session.interval,
  context: { symbol: "GATE:BTC_USD", timeframe: "1" }, language: "pine" as const,
  source: 'strategy("saved")', parameters: { size: 3 }, start_time_ms: 60000, end_time_ms: 119999,
  execution_fidelity: "BAR_APPROX", fill_recalculation: true,
};
const shown = partialMock<NativeRun>({ run_id: "shown", config, state: "COMPLETED", execution_mode: "CANDLESCOPE" });
const manager = {
  async createNativeRun(): Promise<never> { throw new Error("unexpected direct run"); },
  async followNativeRun(): Promise<never> { throw new Error("unexpected follow"); },
};

test("restoring a manual date range never subscribes to chart changes", () => {
  for (const rangeMode of ["manual", "loaded"] as const) {
    const raw = followBindings(session, "original", { route: "prepare", rangeMode, contexts: [], executionKeys: [] });
    const base = nativeChartFollow(shown, "original", session, "CANDLESCOPE", manager, raw);
    if (rangeMode === "manual") assert.equal(base, null);
    else assert.equal(base?.loadedRange, true);
  }
});

test("a restored prepared FOLLOW preserves the user's base, context, source, and execution settings", async (t) => {
  const contexts = [{ exchange: "binance", market_type: "spot", symbol: "BTCUSDT",
    interval: "5m", binding_symbol: "BINANCE:BTCUSDT", warmup_bars: 8 }];
  const bindings = followBindings(session, "original", { route: "prepare", contexts,
    executionKeys: ["execution_fidelity", "fill_recalculation"] });
  assert.ok(!bindings.includes(config.source));
  const base = nativeChartFollow(shown, "original", session, "CANDLESCOPE", manager, bindings);
  assert.ok(base);
  assert.equal(base.startMs, 60000);
  assert.equal(base.coveredEndMs, 119999);
  const before = globalThis.fetch;
  t.after(() => { globalThis.fetch = before; });
  const range = { start_time_ms: 60000, end_time_ms: 179999 };
  globalThis.fetch = async (url, init) => {
    assert.ok(String(url).endsWith("/data-preparations/native-strategy"));
    assert.equal(new Headers(init?.headers).get(FOLLOW_OF_HEADER), "original");
    const body = JSON.parse(String(init?.body)) as Record<string, unknown>;
    assert.equal(body.source, config.source);
    assert.deepEqual(body.parameters, config.parameters);
    assert.deepEqual(body.contexts, contexts);
    assert.deepEqual(body.execution, { execution_fidelity: "BAR_APPROX", fill_recalculation: true });
    assert.equal((body.context as typeof range).end_time_ms, range.end_time_ms);
    assert.equal((body.context as { identity: { volume_semantics: string } }).identity.volume_semantics, "contract_count");
    return Response.json({ state: "READY", result: { native_run: { ...shown, run_id: "next" } } });
  };
  assert.equal((await base.rebuild(range, new AbortController().signal))?.run_id, "next");
});

test("a FOLLOW never substitutes a different base, series or execution mode for a saved reference", () => {
  const raw = followBindings(session, "original", { route: "chart", advanced: { contexts: [], magnifier: null } });
  assert.ok(nativeChartFollow(shown, "original", session, "CANDLESCOPE", manager, raw));
  assert.equal(nativeChartFollow(shown, "other", session, "CANDLESCOPE", manager, raw), null);
  assert.equal(nativeChartFollow(shown, "original", session, "NATIVE", manager, raw), null);
  assert.equal(nativeChartFollow(shown, "original", { ...session, volumeSemantics: "base" }, "CANDLESCOPE", manager, raw), null);
  assert.equal(nativeChartFollow(shown, "original", session, "CANDLESCOPE", manager), null);
  assert.equal(nativeChartFollow(shown, "original", session, "CANDLESCOPE", manager, "bad json"), null);
});
