import assert from "node:assert/strict";
import test from "node:test";
import { buildIndicatorComputeParams, buildIndicatorMutationSignature } from "../indicatorComputeRuntime.js";
import { buildHostedSubscriptionSignature, buildIndicatorWsSignature } from "../indicatorWsRuntime.js";
import { buildIndicatorResultCacheKey } from "../indicatorResultCacheStore.js";
import { buildLocalIndicatorPlanSignature } from "../indicatorComputeController.js";
import { applyIndicatorAppearance, createIndicatorColorPreview } from "../indicatorAppearance.js";
import { indicatorWarmPlanKey } from "../../market-data/manager/chartDataFlowManager.js";
import { previewIndicatorSeriesColor } from "../../../components/singleChartIndicatorPanes.js";
import { resolveRealtimeHistogramColor } from "../indicatorRealtimeColor.js";
import type { IndicatorDefinition } from "../indicatorTypes.js";
import { epochSeconds } from "../../../test/testHelpers.js";

const up = "#118822", down = "#cc3322";
const context = { candleUpColor: up, candleDownColor: down, exchange: "binance", marketType: "spot", symbol: "BTCUSDT", interval: "15m" };
const rsi = { id: "rsi", engineName: "RSI", params: { period: 14, color: "#a855f7" } };

function identities(indicator: IndicatorDefinition) {
  return {
    cache: buildIndicatorResultCacheKey(indicator, context),
    mutation: buildIndicatorMutationSignature([indicator]),
    wire: buildIndicatorWsSignature([indicator]),
    subscription: buildHostedSubscriptionSignature(indicator, context),
    warm: indicatorWarmPlanKey({ ...context, indicators: [indicator] }),
    local: buildLocalIndicatorPlanSignature([{ ...indicator, executionTarget: "local" }], up, down),
  };
}

test("builtin styling is outside calculation, warmup, cache and subscription identity", () => {
  for (const [engineName, key] of [
    ["RSI", "color"], ["MA", "color"], ["EMA", "color"], ["ATR", "color"],
    ["BOLL", "color_middle"], ["BOLL", "color_upper"], ["BOLL", "color_lower"],
    ["MACD", "hist_up_color"], ["MACD", "hist_down_color"], ["VOL", "up_color"], ["VOL", "down_color"],
  ] as const) {
    const definition = { id: "example", engineName, params: { period: 18 } };
    const styled = { ...definition, params: { ...definition.params, [key]: "#001122" } };
    assert.deepEqual(identities(styled), identities(definition), engineName);
    assert.deepEqual(buildIndicatorComputeParams(styled, context), buildIndicatorComputeParams(definition, context));
  }
  const changed: Record<string, string> = identities({ ...rsi, params: { ...rsi.params, period: 15 } });
  for (const [key, value] of Object.entries(identities(rsi))) assert.notEqual(value, changed[key], key);
});

test("a custom script owns all inputs, even with a builtin id or a color field", () => {
  const script = { id: "rsi", language: "pine", script: "plot(close)", params: { color: "#112233" } };
  const other = { ...script, params: { color: "#ff0000" } };
  assert.deepEqual(buildIndicatorComputeParams(script, context), script.params);
  const volumeScript = { ...script, id: "vol", params: { up_color: "#445566" } };
  assert.deepEqual(buildIndicatorComputeParams(volumeScript, context), volumeScript.params);
  assert.notEqual(identities(script).subscription, identities(other).subscription);
  assert.notEqual(identities(script).cache, identities(other).cache);
  assert.notEqual(identities(script).local, identities(other).local);
});

test("RSI and Bollinger colors project onto the intended outputs without changing the source samples", () => {
  const line = { color: "#333333", data: [{ time: 10, value: 23 }] };
  const styled = applyIndicatorAppearance({ ...rsi, lines: [line] }, up, down);
  assert.equal(styled.lines![0]!.data, line.data);
  assert.equal(styled.lines![0]!.color, rsi.params.color);
  const boll = { id: "boll", engineName: "BOLL", params: { color_upper: "#ffaa00" },
    lines: ["middle", "upper", "lower"].map(outputName => ({ ...line, outputName })) };
  assert.deepEqual(applyIndicatorAppearance(boll, up, down).lines!.map(item => item.color), [
    "#333333", "#ffaa00", "#333333",
  ]);
  assert.equal(boll.lines[1]!.color, "#333333");
});

test("MACD styles positive, zero and negative bars by sign, leaving other outputs and shared data intact", () => {
  const dif = { data: [{ time: 1, value: 0.5 }] };
  const hist = { type: "histogram" as const, data: [
    { time: 1, value: 1 }, { time: 2, value: 0 }, { time: 3, value: -2, color: "stale" },
  ], colorData: [{ time: 1, color: "old" }], renderUpdate: "tail" as const };
  const macd = { id: "macd", engineName: "MACD", params: { hist_up_color: up, hist_down_color: down }, lines: [dif, hist] };
  const styled = applyIndicatorAppearance(macd, up, down).lines!;
  assert.equal(styled[0], dif);
  assert.deepEqual(styled[1]!.data.map(item => item.color), [up, up, down]);
  assert.equal(styled[1]!.renderUpdate, "tail");
  assert.equal(styled[1]!.histogramPalette, up + "|" + down);
  const restored = applyIndicatorAppearance({ ...macd, params: {} }, up, down).lines!;
  assert.equal(restored[1]!.histogramPalette, undefined);
  assert.equal(hist.data[2]!.color, "stale");
  assert.equal(hist.colorData[0]!.color, "old");
});

test("volume applies display overrides to historical colors and the forming point", () => {
  const vol = { id: "vol", engineName: "VOL", params: { up_color: "#ff9900", down_color: "#0000ff" },
    lines: [{ type: "histogram" as const, color: up, data: [{ time: 1, value: 10 }, { time: 2, value: 4, color: down }],
      colorData: [{ time: 1, color: up }] }] };
  const projected = applyIndicatorAppearance(vol, up, down).lines![0]!;
  assert.equal(projected.colorData![0]!.color, "#ff9900");
  assert.equal(projected.data[1]!.color, "#0000ff");
  assert.equal(vol.lines[0]!.data[1]!.color, down);
});

test("a preview stays on its chart, survives a realtime refresh and restores on release", () => {
  const channel = createIndicatorColorPreview();
  const other = createIndicatorColorPreview();
  const updates: string[] = [];
  const listen = () => channel.subscribe((edit, restore) => updates.push(restore ? "restore" : edit.color));
  const release = listen();
  other.subscribe(() => assert.fail("preview escaped the chart"));
  channel.publish({ id: "rsi", key: "color", color: up });
  release();
  const releaseRefresh = listen();
  channel.publish({ id: "rsi", key: "color", color: down });
  channel.publish(null);
  channel.publish({ id: "rsi", key: "color", color: up });
  channel.publish(null, true);
  releaseRefresh();
  assert.deepEqual(updates, [up, up, down, "restore", up], "saving must not flash the old color");
});

test("a histogram preview only changes the requested sign and restores the latest committed data", () => {
  const lineConfig = { indicatorId: "macd", type: "histogram", color: up };
  const data = [{ time: 1, value: -1, color: down }, { time: 2, value: 1, color: up }];
  let drawn: typeof data | undefined;
  const series = { setData(points: typeof data) { drawn = points; }, applyOptions() { assert.fail(); } };
  const entries = [{ lineConfig, data, series }, {
    lineConfig: { ...lineConfig, indicatorId: "vol" }, data, series: { ...series, setData() { assert.fail(); } },
  }];
  const sample = { id: "macd", key: "hist_down_color", color: "#0000dd" };
  previewIndicatorSeriesColor(entries, sample, false);
  assert.deepEqual(drawn?.map(point => point.color), [sample.color, up]);
  assert.equal(data[0]!.color, down);
  previewIndicatorSeriesColor(entries, sample, true);
  assert.equal(drawn, data);
});

test("per-chart colors do not leak into shared MACD or volume realtime points", () => {
  const options = { shared: true, bar: { time: epochSeconds(100), open: 100, close: 98 }, upColor: up, downColor: down,
    line: { type: "histogram" as const, data: [] }, value: -5 };
  assert.equal(resolveRealtimeHistogramColor({ ...options,
    indicator: { id: "macd", engineName: "MACD", params: { hist_down_color: "#000000" } },
  }), "#ef4444");
  assert.equal(resolveRealtimeHistogramColor({ ...options,
    indicator: { id: "vol", engineName: "VOL", params: { down_color: "#111111" } },
  }), down);
});
