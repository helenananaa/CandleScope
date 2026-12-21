import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import test from "node:test";

import { SeriesWindowStore } from "../../../market-data/window/seriesWindowStore.js";
import type { BacktestChartData, TradeExplanationV1 } from "../../backtestTypes.js";
import {
  CHART_STRATEGY_TEXT_MARKER_LIMIT,
  CHART_STRATEGY_VISIBLE_MARKER_LIMIT,
  boundVisibleBacktestMarkers,
  declutterMarkerText,
  layoutStrategyMarkers,
  createChartStrategyResultMarkerSource,
} from "../chartStrategyResultMarkerSource.js";

const labels = { actions: { OPEN_LONG: "open" }, rejection: "rejected" };

test("a dense run leaves room for candles and prioritizes the selected trade", () => {
  const markers = Array.from({ length: 500 }, (_, index) => ({
    id: `fill:${index}`, time: 600 + index * 60, position: "belowBar" as const,
    color: "green", shape: "arrowUp" as const, text: "Buy 101",
  }));
  const range = { from: 600, to: 600 + 499 * 60, barSpacing: 1.5 };
  const entry = { ...markers[60]!, id: "review:entry", text: "Entry 101" };
  const small = layoutStrategyMarkers(markers, [entry], range, 60);
  assert.ok(small.length > 1 && small.length < 40);
  assert.equal(small.at(-1), entry);
  assert.equal(small.filter(marker => marker.text).length, 1);
  assert.equal(small.filter(marker => marker.time === entry.time).length, 1);
  assert.equal(markers.length, 500);
  assert.equal(markers[0]?.text, "Buy 101");
  const near = layoutStrategyMarkers(markers, [], { from: 600, to: 900, barSpacing: 45 }, 60);
  assert.equal(near[0]?.text, "Buy 101");
  assert.equal(near[1]?.text, undefined);
});

test("marker spacing follows logical bar indices, not weekends or missing buckets", () => {
  const fill = { id: "a", time: 60, position: "belowBar" as const, shape: "arrowUp" as const, color: "green" };
  const second = { ...fill, id: "b", time: 86400 };
  const above = { ...second, id: "c", position: "aboveBar" as const };
  const range = { from: 0, to: 86400, barSpacing: 6 };
  const series = { indexOfTime: (time: unknown) => time === 60 ? 0 : 1 };
  const result = layoutStrategyMarkers([fill, second, above], [], range, 60, series);
  assert.deepEqual(result.map(marker => marker.id), ["a", "c"]);
});

function explanation(): TradeExplanationV1 {
  const fixture = JSON.parse(readFileSync(resolve(
    process.cwd(),
    "../backend/tests/fixtures/backtest/trade_explanation_v1_jcs.json",
  ), "utf8")) as { payload: TradeExplanationV1 };
  return fixture.payload;
}

test("marker source publishes only visible range plus overscan and clears synchronously", () => {
  const seriesStore = new SeriesWindowStore({ maxBars: 10_000, intervalSeconds: 60 });
  seriesStore.replace(Array.from({ length: 500 }, (_value, index) => ({
    time: index * 60,
    open: 100,
    high: 101,
    low: 99,
    close: 100,
    volume: 1,
  })));
  const chart: BacktestChartData = {
    run_id: "bt_markers_12345678",
    chart_hash: "sha256:markers",
    symbol: "BTCUSDT",
    interval: "1m",
    bars: [],
    fills: Array.from({ length: 500 }, (_value, index) => ({
      order_id: `order-${index}`,
      event_time_ms: String(index * 60_000),
      side: "BUY",
      action: "OPEN_LONG",
      price: "100",
    })),
    equity_curve: [],
    truncated: false,
  };
  const source = createChartStrategyResultMarkerSource({ seriesStore, labels });
  source.setResult(chart);
  source.setVisibleRange({ time: { from: 12_000, to: 12_600 } });
  const snapshot = source.getSnapshot();
  assert.strictEqual(source.getSnapshot(), snapshot);
  assert.strictEqual(source.getSnapshot().markers, snapshot.markers);
  assert.ok(snapshot.markers.length > 10);
  assert.ok(snapshot.markers.length < chart.fills.length);
  assert.ok(snapshot.markers.every((marker) => Number(marker.time) >= 10_800 && Number(marker.time) <= 13_800));
  source.clear();
  const cleared = source.getSnapshot();
  assert.notStrictEqual(cleared, snapshot);
  assert.equal(cleared.markers.length, 0);
  assert.strictEqual(source.getSnapshot(), cleared);
  source.dispose();
});

test("visible marker budgeting is deterministic under dense results", () => {
  const markers = Array.from({ length: 100_000 }, (_value, index) => ({
    id: String(index),
    time: index,
    position: "aboveBar" as const,
    color: "#fff",
    shape: "square" as const,
  }));
  const first = boundVisibleBacktestMarkers(markers, null, 1);
  const second = boundVisibleBacktestMarkers(markers, null, 1);
  assert.equal(first.length, CHART_STRATEGY_VISIBLE_MARKER_LIMIT);
  assert.deepEqual(first.map((item) => item.id), second.map((item) => item.id));
  assert.equal(first.at(0)?.id, "0");
  assert.equal(first.at(-1)?.id, "99999");
});

test("fill and rejection marker activation returns only their bound explanation", () => {
  const seriesStore = new SeriesWindowStore({ maxBars: 100, intervalSeconds: 60 });
  seriesStore.replace([{ time: 0, open: 100, high: 101, low: 99, close: 100, volume: 1 }]);
  const evidence = explanation();
  const activated: Array<{ kind: string; markerId: string; evidenceHash: string }> = [];
  const source = createChartStrategyResultMarkerSource({
    seriesStore,
    labels,
    onActivate: (item) => activated.push({
      kind: item.kind,
      markerId: item.markerId,
      evidenceHash: item.explanation.evidenceHash,
    }),
  });
  source.setResult({
    run_id: "bt_evidence",
    chart_hash: "sha256:evidence",
    symbol: "BTCUSDT",
    interval: "1m",
    bars: [],
    fills: [{ order_id: "order-1", event_time_ms: "0", side: "BUY", price: "100", explanation: evidence }],
    rejected_orders: [{ sequence: "2", event_time_ms: "0", explanation: { ...evidence, action: "REJECT" } }],
    equity_curve: [],
    truncated: false,
  });
  const markers = source.getSnapshot().markers;
  assert.deepEqual(markers.map((marker) => marker.id), [
    "backtest:order-1:0",
    "backtest:rejected:2:0",
  ]);
  assert.equal(source.activate?.("backtest:order-1:0"), true);
  assert.equal(source.activate?.("backtest:rejected:2:0"), true);
  assert.equal(source.activate?.("backtest:missing:8"), false);
  assert.deepEqual(activated, [
    { kind: "FILL", markerId: "backtest:order-1:0", evidenceHash: evidence.evidenceHash },
    { kind: "REJECTION", markerId: "backtest:rejected:2:0", evidenceHash: evidence.evidenceHash },
  ]);
  source.dispose();
});

test("unused renders create no subscriptions and last observer releases the series listener", () => {
  const seriesStore = new SeriesWindowStore({ maxBars: 100, intervalSeconds: 60 });
  const original = seriesStore.subscribe.bind(seriesStore);
  let live = 0;
  seriesStore.subscribe = (listener) => { live++; const off = original(listener); return () => { live--; return off(); }; };
  for (let index = 0; index < 100; index++) createChartStrategyResultMarkerSource({ seriesStore, labels });
  assert.equal(live, 0);
  const source = createChartStrategyResultMarkerSource({ seriesStore, labels });
  const off1 = source.subscribe(() => {});
  const off2 = source.subscribe(() => {});
  assert.equal(live, 1);
  off1(); assert.equal(live, 1);
  off2(); assert.equal(live, 0);
  const off3 = source.subscribe(() => {});
  assert.equal(live, 1);
  source.dispose(); assert.equal(live, 0);
  off3(); assert.equal(live, 0);
});

test("a selected continuous run owns its chart until the historical mode is restored", () => {
  const seriesStore = new SeriesWindowStore({ maxBars: 100, intervalSeconds: 60 });
  seriesStore.replace([0, 60].map((time) => ({ time, open: 100, high: 101, low: 99, close: 100, volume: 1, is_closed: true })));
  const source = createChartStrategyResultMarkerSource({ seriesStore, labels });
  const history: BacktestChartData = {
    run_id: "history", chart_hash: "history-1", symbol: "BTCUSDT", interval: "1m",
    bars: [], fills: [{ order_id: "historical", event_time_ms: 0, side: "BUY" }], equity_curve: [], truncated: false,
  };
  const continuous = { run_id: "continuous", chart_hash: "continuous-1", interval: "1m",
    fills: [{ order_id: "confirmed", event_time_ms: 119_999, side: "SELL" }] };

  source.setResult(history);
  assert.equal(source.getSnapshot().markers[0]?.id, "backtest:historical:0");
  source.setContinuousResult(null);
  assert.deepEqual(source.getSnapshot().markers, []);
  source.setContinuousResult(continuous);
  assert.equal(source.getSnapshot().markers[0]?.time, 60, "a close-time fill belongs to its own BAR");
  assert.equal(source.getSnapshot().markers[0]?.id, "backtest:confirmed:0");

  source.clear();
  source.setResult({ ...history, chart_hash: "history-2" });
  assert.equal(source.diagnostics().runId, "continuous");
  assert.equal(source.getSnapshot().markers[0]?.id, "backtest:confirmed:0");

  source.setContinuousResult(null);
  assert.deepEqual(source.getSnapshot().markers, [], "waiting or stale continuous results do not reveal historical markers");
  source.setContinuousResult(undefined);
  assert.equal(source.getSnapshot().markers[0]?.id, "backtest:historical:0");
  source.dispose();
});

test("continuous fills wait for chart finality on the same axis without repainting intrabar ticks", () => {
  const seriesStore = new SeriesWindowStore({ intervalSeconds: 60 });
  const bar = { time: 60, open: 100, high: 101, low: 99, close: 100, volume: 1, is_closed: false };
  seriesStore.replace([bar]);
  const source = createChartStrategyResultMarkerSource({ seriesStore, labels });
  let updates = 0;
  const unsubscribe = source.subscribe(() => { updates += 1; });
  source.setContinuousResult({ run_id: "live", chart_hash: "commit", interval: "1m",
    fills: [{ order_id: "fill", event_time_ms: 119_999, side: "BUY" }] });
  const preview = source.getSnapshot();
  assert.deepEqual(preview.markers, []);
  assert.equal(updates, 1);

  const axis = seriesStore.axisRevision;
  seriesStore.applyTick({ ...bar, close: 101 });
  assert.equal(seriesStore.axisRevision, axis);
  assert.strictEqual(source.getSnapshot(), preview);
  assert.equal(updates, 1);

  seriesStore.applyTick({ ...bar, close: 101, is_closed: true });
  assert.equal(seriesStore.axisRevision, axis);
  const closed = source.getSnapshot();
  assert.equal(closed.markers[0]?.time, 60);
  assert.equal(updates, 2);
  assert.ok(closed.revision > preview.revision);
  assert.strictEqual(source.getSnapshot(), closed);
  unsubscribe();
  source.dispose();
});

test("fill labels are dropped while too many markers are in view and return when zoomed in", () => {
  const markers = Array.from({ length: 40 }, (_, index) => ({
    id: `m${index}`, time: (1_000 + index * 60) as never, position: "belowBar" as const, color: "#0a0",
    shape: "arrowUp" as const, text: `Open long ${index}`,
  }));
  // Whole run in view: arrows only.
  const wide = declutterMarkerText(markers, { from: 1_000, to: 1_000 + 39 * 60 });
  assert.equal(wide.length, 40);
  assert.ok(wide.every((marker) => marker.text === undefined && marker.shape === "arrowUp"));
  // Zoomed to ten of them: text is back, and the same objects are returned.
  const near = declutterMarkerText(markers, { from: 1_000, to: 1_000 + 9 * 60 });
  assert.equal(near, markers);
  // Before the chart reports a range, the whole list counts.
  assert.ok(declutterMarkerText(markers, null).every((marker) => marker.text === undefined));
  assert.equal(declutterMarkerText(markers.slice(0, CHART_STRATEGY_TEXT_MARKER_LIMIT), null).length, CHART_STRATEGY_TEXT_MARKER_LIMIT);
  assert.equal(declutterMarkerText(markers.slice(0, CHART_STRATEGY_TEXT_MARKER_LIMIT), null)[0]!.text, "Open long 0");
});
