import assert from "node:assert/strict";
import test from "node:test";
import { act } from "react";
import { mountMarketRuntime } from "../../../test/marketRuntimeProbe.js";
import { useCacheDiagnosticsRuntime } from "../cacheDiagnosticsSettingsRuntime.js";
import { useExchangeSettingsRuntime } from "../exchangeSettingsRuntime.js";
import { useSettingsMaintenanceRuntime } from "../maintenanceSettingsRuntime.js";

test("storage cleanup requires the same limits as the dry run, including delayed callbacks", async t => {
  const runs: unknown[] = [];
  t.mock.method(globalThis, "fetch", async (input: unknown, init: RequestInit) => {
    if (String(input).endsWith("/storage/dry-run")) return Response.json({ plan_id: "mock", series: [{ symbol: "A" }] });
    if (String(input).endsWith("/storage/run")) runs.push(JSON.parse(String(init.body)));
    return Response.json({});
  });
  let settings = { cacheLimits: { seconds: 100, minutes: 200, hours: 300, daily: 400 }, storageRowLimitsEnabled: true };
  const runtime = await mountMarketRuntime(t, () => useCacheDiagnosticsRuntime({ isOpen: false,
    chartDataCacheDiagnostics: null, settings }));
  await act(async () => { await runtime.read().onPlanStorageGc(); });
  const old = runtime.read();
  assert.equal(old.storageGcPlan?.plan_id, "mock");
  settings = { ...settings, cacheLimits: { ...settings.cacheLimits, seconds: 1 } };
  await runtime.render();
  assert.equal(runtime.read().storageGcPlan, null);
  await act(async () => { await old.onRunStorageGc(); await runtime.read().onRunStorageGc(); });
  assert.equal(runs.length, 0);
  await act(async () => { await runtime.read().onPlanStorageGc(); });
  await act(async () => { await runtime.read().onRunStorageGc(); });
  assert.equal(runs.length, 1);
  assert.deepEqual((runs[0] as { db_limits: unknown }).db_limits, settings.cacheLimits);
});

test("a stale market catalog is not proof of a successful connection", async t => {
  let stale = true;
  const key = "binance:spot";
  t.mock.method(globalThis, "fetch", async () => Response.json({
    counts: { [key]: 123 }, markets: { [key]: { stale, last_error: stale ? "offline" : null, count: 123 } },
  }));
  const runtime = await mountMarketRuntime(t, () => useExchangeSettingsRuntime({ isOpen: false }));
  await act(async () => runtime.read().testExchangeMarket("binance", "spot"));
  assert.equal(runtime.read().exchangeConnectionChecks[key]?.status, "error");
  stale = false;
  await act(async () => runtime.read().testExchangeMarket("binance", "spot"));
  assert.equal(runtime.read().exchangeConnectionChecks[key]?.status, "success");
});

test("a chart scan and a watchlist repair keep separate scopes", async t => {
  t.mock.method(globalThis, "fetch", async (_input: unknown, init: RequestInit) =>
    Response.json({ status: "ok", symbols_filter: (JSON.parse(String(init.body)) as { symbols: string[] }).symbols }));
  const runtime = await mountMarketRuntime(t, () => useSettingsMaintenanceRuntime({
    isOpen: false, currentExchange: "binance", currentMarketType: "spot", currentSymbol: "BTCUSDT",
    watchlists: [{ id: "one", name: "One", color: "#333333", symbols: ["ETHUSDT"] }],
  }));
  await act(async () => runtime.read().handleGapScan("current"));
  await act(async () => runtime.read().handleStorageRepair("watchlist"));
  const { gapScanResult, storageRepairResult } = runtime.read();
  assert.deepEqual(gapScanResult?.symbols_filter, ["BTCUSDT"]);
  assert.deepEqual(storageRepairResult?.symbols_filter, ["BTCUSDT", "ETHUSDT"]);
  assert.equal(gapScanResult?.scope, "current");
  assert.equal(storageRepairResult?.scope, "watchlist");
});

test("an in-flight cleanup preview is discarded even if the settings change back", async t => {
  let release!: () => void;
  const pending = new Promise<void>(resolve => { release = resolve; });
  t.mock.method(globalThis, "fetch", async () => {
    await pending;
    return Response.json({ plan_id: "obsolete" });
  });
  let budget = 1000;
  const runtime = await mountMarketRuntime(t, () => useCacheDiagnosticsRuntime({ isOpen: false,
    chartDataCacheDiagnostics: null, settings: { sqliteStorageBudgetBytes: budget } }));
  let request!: ReturnType<ReturnType<typeof runtime.read>["onPlanStorageGc"]>;
  await act(async () => { request = runtime.read().onPlanStorageGc(); });
  budget = 500;
  await runtime.render();
  budget = 1000;
  await runtime.render();
  await act(async () => { release(); await request; });
  assert.equal(runtime.read().storageGcPlan, null);
  assert.equal(runtime.read().loading, false);
});
