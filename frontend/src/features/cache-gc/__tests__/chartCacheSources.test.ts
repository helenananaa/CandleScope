import assert from "node:assert/strict";
import test from "node:test";

import { runAutoFrontendGc } from "../autoGcPolicy.js";
import { collectFrontendCacheDiagnostics } from "../cacheDiagnostics.js";
import { createChartCacheSourceSet } from "../chartCacheSources.js";
import type { ChartCacheSource } from "../chartCacheSources.js";
import type { CacheDiagnosticsEntry, GcVictim } from "../cacheGcTypes.js";

const BAR_BYTES = 200;

/** A pane's window cache as useChartDataRuntime reports it; trims only its own keys. */
function pane(windowId: string, entries: CacheDiagnosticsEntry[]) {
  const trimmed: GcVictim[][] = [];
  let live = entries.map(entry => ({ ...entry, key: `${windowId}:${String(entry.key)}` }));
  const source: ChartCacheSource = {
    cacheDiagnostics: () => {
      const totalBars = live.reduce((total, entry) => total + Number(entry.bars), 0);
      return { owner: "chart-data-cache", seriesCount: live.length, totalBars, estimatedBytes: totalBars * BAR_BYTES, entries: live };
    },
    trimCacheEntries: (victims) => {
      trimmed.push(victims);
      const own = victims.filter(victim => victim.key.startsWith(`${windowId}:`));
      const removed = live.filter(entry => own.some(victim => victim.key === entry.key));
      live = live.filter(entry => !removed.includes(entry));
      const removedBars = removed.reduce((total, entry) => total + Number(entry.bars), 0);
      return {
        owner: "chart-data-cache",
        removedCount: removed.length,
        removedBars,
        removedEstimatedBytes: removedBars * BAR_BYTES,
        removed: removed.map(entry => ({ key: entry.key, bars: entry.bars })),
        skipped: [],
      };
    },
  };
  return { source, trimmed };
}

function series(key: string, bars: number, tier: string, lastAccessMs: number): CacheDiagnosticsEntry {
  return { owner: "chart-data-cache", key, tier, bars, estimatedBytes: bars * BAR_BYTES, lastAccessMs };
}

test("auto-GC counts and trims K-line windows held by unfocused panes", () => {
  const nowMs = Date.now();
  const idle = nowMs - 30 * 60_000;
  // The focused pane alone stays within budget; together with an unfocused pane it does not.
  const focused = pane("w-focused", [series("binance:spot:BTCUSDT:1m", 1_000, "active", nowMs)]);
  const unfocused = pane("w-other", [
    series("binance:spot:ETHUSDT:1h", 1_500, "active", nowMs),
    series("binance:spot:ETHUSDT:1m", 4_000, "warm", idle),
  ]);
  const sources = createChartCacheSourceSet();
  sources.register(focused.source);
  sources.register(unfocused.source);

  const diagnostics = collectFrontendCacheDiagnostics({ chartDataCache: sources.snapshot });
  assert.equal(diagnostics.owners?.chart?.totalBars, 6_500);
  assert.equal(diagnostics.owners?.chart?.entries?.length, 3);

  const run = runAutoFrontendGc(diagnostics, {
    policy: { nowMs, maxEstimatedBytes: 1_000 * BAR_BYTES * 2, minFinalEvictScore: 0 },
    trimChartDataCacheEntries: sources.trim,
  });
  assert.deepEqual(run.plan.victims.map(victim => victim.key), ["w-other:binance:spot:ETHUSDT:1m"]);
  // Each pane trims only its own window; the focused pane is not asked to.
  assert.deepEqual(focused.trimmed, []);
  assert.deepEqual(unfocused.trimmed.map(group => group.map(victim => victim.key)), [["w-other:binance:spot:ETHUSDT:1m"]]);
  assert.equal(run.result.removedBars, 4_000);
  assert.equal(run.result.accountingMatchesPlan, true);
  assert.equal(sources.snapshot().totalBars, 2_500);
});

test("a pane closed after planning is skipped, never trimmed by another pane", () => {
  const nowMs = Date.now();
  const first = pane("w-1", [series("okx:spot:BTC-USDT:5m", 10, "warm", nowMs)]);
  const second = pane("w-2", [series("okx:spot:ETH-USDT:5m", 20, "warm", nowMs)]);
  const sources = createChartCacheSourceSet();
  sources.register(first.source);
  const unregisterSecond = sources.register(second.source);
  assert.equal(sources.snapshot().totalBars, 30);
  const victim = { owner: "chart-data-cache", key: "w-2:okx:spot:ETH-USDT:5m" } as GcVictim;

  unregisterSecond();
  const result = sources.trim([victim, { owner: "chart-data-cache", key: "w-9:unknown" } as GcVictim]);
  assert.deepEqual(first.trimmed, []);
  assert.deepEqual(second.trimmed, []);
  assert.equal(result.removedCount, 0);
  assert.deepEqual(result.skipped, [
    { key: "w-2:okx:spot:ETH-USDT:5m", reason: "chart-trim-unavailable" },
    { key: "w-9:unknown", reason: "chart-trim-unavailable" },
  ]);
  assert.equal(sources.snapshot().totalBars, 10);
});
