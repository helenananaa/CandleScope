import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { createTrainingRunDraft } from "../trainingHubModel.js";
import { applyTrainingPreset } from "../trainingPresets.js";
import { replayChartEventBarTime, replayHeaderPrice } from "../replayChartAnnotations.js";
import { replayWorkspaceDrawingCharts } from "../useReplayWorkspaceDrawings.js";

const source = (name: string) => readFileSync(new URL("../" + name, import.meta.url), "utf8");
const shell = source("ReplayTrainingPageShell.tsx");

test("review price waits for the requested prefix even if a previous series is still mounted", () => {
  const future = { close: 420 };
  const earlier = { close: 100 };
  assert.equal(replayHeaderPrice(null, future, "early", null), null);
  assert.equal(replayHeaderPrice(future, future, "early", "late"), null);
  assert.equal(replayHeaderPrice(null, future, "early", "early"), null);
  assert.equal(replayHeaderPrice(earlier, future, "early", "early"), earlier);
  assert.equal(replayHeaderPrice(null, future, null, null), future);
});

test("space uses the same selected basis and rate as the playback button", () => {
  const bar = source("components/ReplayControlBar.tsx");
  const shortcut = shell.slice(shell.indexOf('action === "toggle-play" && effectiveState === "PAUSED"'),
    shell.indexOf('action === "step"'));
  assert.match(shortcut, /playbackRef.current/);
  assert.match(shortcut, /playback_bases.includes\(playback.basis\)/);
  assert.match(shortcut, /submitControl\("play", \{ \.\.\.playback \}\)/);
  assert.match(bar, /useImperativeHandle\(playbackRef, canonicalPlaybackPayload/);
  assert.match(bar, /type === "play" \? canonicalPlaybackPayload\(\)/);
});

test("practice and challenge leave hedge-only simulation when switching to one-way", () => {
  const draft = { ...createTrainingRunDraft(), positionMode: "HEDGE" as const,
    accountDataMode: "DETERMINISTIC_SIMULATION" as const };
  for (const mode of ["practice", "challenge"] as const) {
    const next = applyTrainingPreset(draft, mode);
    assert.equal(next.positionMode, "ONE_WAY");
    assert.equal(next.accountDataMode, "APPROX_PROXY");
    assert.equal(next.fundingMode, "OFF");
  }
});

test("BAR fills triggered by a new candle use its open, unlike revealed-price commands and notes", () => {
  const at = Date.UTC(2026, 1, 1, 12, 5);
  for (const interval of ["1m", "5m"]) {
    for (const reason of ["MARKET_NEXT_OPEN", "LIMIT_TOUCH", "LIMIT_GAP", "STOP_TRIGGER", "TAKE_PROFIT_TRIGGER"]) {
      assert.equal(replayChartEventBarTime(at, interval, true, reason), at / 1000);
    }
    for (const reason of ["MARKET_REVEALED_REFERENCE", "LIMIT_MARKETABLE_REVEALED", "SESSION_END_MARK_CLOSE"]) {
      assert.equal(replayChartEventBarTime(at, interval, true, reason), replayChartEventBarTime(at, interval, true));
    }
    assert.equal(replayChartEventBarTime(at, interval, false), at / 1000);
    assert.equal(replayChartEventBarTime(at - 1, interval, true, "STOP_TRIGGER"), replayChartEventBarTime(at, interval, true));
  }
  assert.equal(replayChartEventBarTime(at, "15m", true, "LIMIT_TOUCH", at), null);
  assert.equal(replayChartEventBarTime(at, "15m", true, "LIMIT_TOUCH", at + 60_000), at / 1000 - 300);
  assert.match(shell, /replayChartEventBarTime\(fill.event_time_ms, displayedInterval, closedBarClock, fill.reason,/);
});

test("playing indicator samples are invalidated synchronously on series and interval changes", () => {
  const adapter = source("useReplaySharedIndicatorRuntime.ts");
  const sample = adapter.slice(adapter.indexOf("const usePlaybackSample"), adapter.indexOf("const indicatorRevision"));
  assert.match(sample, /sampledIndicatorBoundary.sourceScopeKey === sourceScopeKey/);
  assert.match(sample, /sampledIndicatorBoundary.seriesStore === seriesStore/);
  assert.match(adapter, /current.sourceScopeKey !== sourceScopeKey/);
});

test("forked linked drawings change only the encoded workspace run, including subpanes", () => {
  const parent = "run-a";
  const child = "run-b";
  const suffix = ":group-a:layer-2:binance:futures:BTCUSDT__rsi";
  const scope = "workspace-link:" + encodeURIComponent("replay:" + parent + ":space a") + suffix;
  const dest = "workspace-link:" + encodeURIComponent("replay:" + child + ":space a") + suffix;
  const original = { documentSchemaVersion: 2, scopeKey: "replay-run:" + parent,
    charts: { [scope]: { documentRevision: 9, scopeKey: "replay-run:" + parent } } };
  const charts = replayWorkspaceDrawingCharts(original, child);
  assert.deepEqual(Object.keys(charts), [dest]);
  assert.equal(charts[dest]?.documentRevision, 9);
  assert.equal(charts[dest]?.scopeKey, "replay-run:" + child);
  assert.equal(original.charts[scope]?.scopeKey, "replay-run:" + parent);
});
