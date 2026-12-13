import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import test from "node:test";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";

import type { ChartStrategyResultBundle } from "../../backtest/chart-tester/chartStrategyResultCache.js";
import { qualitySummaryFromImportedManifest } from "../../backtest/chart-tester/chartStrategyRunRequest.js";
import StrategyResearchApp from "../StrategyResearchApp.js";
import { StrategyResearchScriptPanel } from "../StrategyResearchScriptPanel.js";
import { StrategyResearchResultPanel } from "../StrategyResearchResultPanel.js";
import { parseStrategyResearchLaunch } from "../strategyResearchLaunch.js";
import { researchNativeOverlayRun, researchResultMatchesSource, sessionFromResearchSource } from "../useStrategyResearchRun.js";


const here = path.dirname(fileURLToPath(import.meta.url));

test("unified first paint still does not load Monaco and does not ask for a dataset ID", () => {
  const html = renderToStaticMarkup(
    React.createElement(StrategyResearchApp, {
      intent: parseStrategyResearchLaunch({ pathname: "/strategy.html", search: "" }),
    }),
  );
  assert.match(html, /strategy-research-shell/);
  assert.doesNotMatch(html, /monaco/i);
  assert.doesNotMatch(html.toLowerCase(), /dataset id|data epoch|snapshot hash/);
  const appSource = readFileSync(path.resolve(here, "../StrategyResearchApp.tsx"), "utf8");
  assert.match(appSource, /StrategyResearchScriptPanel/);
  assert.match(appSource, /StrategyResearchResultPanel/);
  assert.match(appSource, /useStrategyResearchRun/);
});

test("imported session is local/spot and never requires the user to type dataset identity", () => {
  const session = sessionFromResearchSource({
    schemaVersion: "candlescope.research-source/1",
    kind: "IMPORTED_DATASET",
    datasetId: "local-0123456789abcdef0123456789abcdef",
    dataEpoch: `sha256:${"a".repeat(64)}`,
    interval: "15m",
  }, {
    schema_version: 1,
    dataset_id: "local-0123456789abcdef0123456789abcdef",
    data_epoch: `sha256:${"a".repeat(64)}`,
    name: "BTC sample",
    source: "local_dataset",
    symbol: "BTC-USDT",
    interval: "15m",
    volume_available: true,
    timezone: "UTC",
    timestamp_semantics: "bar_open",
    rows: 96,
    first_open_ms: 1,
    last_open_ms: 2,
    all_rows_final: true,
    excluded_range_count: 0,
    sqlite_sha256: "b".repeat(64),
    imported_at: "2026-08-25T00:00:00+00:00",
  }, "30m");
  assert.equal(session?.exchange, "local");
  assert.equal(session?.marketType, "spot");
  assert.equal(session?.interval, "30m");
  assert.deepEqual(sessionFromResearchSource({
    schemaVersion: "candlescope.research-source/1",
    kind: "CURRENT_CHART",
    workspaceId: "current",
    cellId: "current",
    exchange: "binance",
    marketType: "spot",
    symbol: "BTCUSDT",
    interval: "1m",
  }, null, "1m"), { exchange: "binance", marketType: "spot", symbol: "BTCUSDT", interval: "1m" });
  assert.equal(sessionFromResearchSource({
    schemaVersion: "candlescope.research-source/1",
    kind: "IMPORTED_DATASET",
    datasetId: "local-0123456789abcdef0123456789abcdef",
    dataEpoch: `sha256:${"a".repeat(64)}`,
    interval: "15m",
  }, null, "15m"), null);
  const html = renderToStaticMarkup(
    React.createElement(StrategyResearchScriptPanel, {
      cellScope: "strategy-research",
      session,
      sourceKind: "IMPORTED_DATASET",
      draftId: null,
      barOnly: true,
      runStatus: "READY",
      needsData: false,
      onDraftId() {},
      onDraftRevision() {},
      onRun() {},
      onConfirmNeedsData() {},
      onOpenAdvanced() {},
    }),
  );
  assert.match(html, /strategy-research-bar-only/);
  assert.match(html, /strategy-research-templates/);
  assert.doesNotMatch(html.toLowerCase(), /dataset id|data epoch|snapshot hash/);
  assert.equal(qualitySummaryFromImportedManifest({
    rows: 96,
    excludedRangeCount: 2,
    volumeAvailable: false,
  }).status, "gap");
});

test("BAR_ONLY result panel does not advertise trade-sequence precision", () => {
  const html = renderToStaticMarkup(
    React.createElement(StrategyResearchResultPanel, {
      result: null,
      stale: false,
      staleReasons: [],
      barOnly: true,
      error: null,
      runStatus: "READY",
      network: null,
    }),
  );
  assert.match(html, /strategy-research-bar-only-result/);
  assert.doesNotMatch(html, /成交序列精算|Trade-sequence calculation/);
});


test("a frozen research result remains bound to its market or imported data version", () => {
  const source = {
    schemaVersion: "candlescope.research-source/1",
    kind: "CURRENT_CHART",
    workspaceId: "workspace",
    cellId: "cell-1",
    exchange: "binance",
    marketType: "spot",
    symbol: "BTCUSDT",
    interval: "1m",
  } as const;
  const session = sessionFromResearchSource(source, null, null)!;
  const result = {
    chart: { symbol: "BTCUSDT", interval: "1m" },
    config: { exchange: "binance", market_type: "spot" },
    run: {},
  } as ChartStrategyResultBundle;
  assert.equal(researchResultMatchesSource(result, source, session), true);
  for (const change of [{ exchange: "bybit" }, { marketType: "futures" }, { interval: "5m" }, { symbol: "ETHUSDT" }]) {
    const next = { ...source, ...change };
    assert.equal(researchResultMatchesSource(result, next, sessionFromResearchSource(next, null, null)), false);
  }
  assert.equal(researchResultMatchesSource(result, source, null), false);
  assert.equal(researchResultMatchesSource({ ...result, config: { start_time_ms: 0, end_time_ms: 60000, market_type: "spot" } }, source, session), false);

  const imported = { schemaVersion: source.schemaVersion, kind: "IMPORTED_DATASET", datasetId: "local-1", dataEpoch: "old", interval: "1m" } as const;
  const importedSession = { ...session, exchange: "local" };
  const localResult = { ...result, run: { ...result.run, dataset_id: imported.datasetId, data_epoch: imported.dataEpoch } };
  assert.equal(researchResultMatchesSource(localResult, imported, importedSession), true);
  assert.equal(researchResultMatchesSource(localResult, { ...imported, dataEpoch: "new" }, importedSession), false);
  assert.equal(researchResultMatchesSource(localResult, { ...imported, datasetId: "local-2" }, importedSession), false);
});

test("native trades never cross imports with the same symbol and interval", () => {
  const source = { schemaVersion: "candlescope.research-source/1", kind: "IMPORTED_DATASET",
    datasetId: "local-a", dataEpoch: "v1", interval: "1m" } as const;
  const session = { exchange: "local", marketType: "spot", symbol: "BTC", interval: "1m" };
  for (const execution_mode of ["NATIVE", "CANDLESCOPE"] as const) {
    const run = { run_id: "pine", state: "COMPLETED", execution_mode, result: {},
      config: { dataset_id: "local-a", data_epoch: "v1", interval: "1m", exchange: "local" },
    } as import("../../backtest/native/nativeBacktestApi.js").NativeRun;
    assert.equal(researchNativeOverlayRun(run, source, session)?.runId, "pine");
    assert.equal(researchNativeOverlayRun(run, { ...source, datasetId: "local-b" }, session), null);
    assert.equal(researchNativeOverlayRun(run, { ...source, dataEpoch: "v2" }, session), null);
    assert.equal(researchNativeOverlayRun(run, source, null), null);
  }
});
