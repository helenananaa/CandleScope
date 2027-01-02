import assert from "node:assert/strict";
import test from "node:test";
import manifest from "../../../../../examples/unified-plugins/range-channel/manifest.json" with { type: "json" };
import { parseExtensions, type IndicatorEntry } from "../../plugins/extensionCatalog.js";
import { checkedOutputs } from "../../plugins/indicatorLayers.js";
import { extensionPreset, projectLayers, resolveExtension } from "../extensionIndicators.js";
import { chartFields, currentPoints, watchStudies } from "../useExtensionStudies.js";
import { buildIndicatorPaneData } from "../indicatorPaneProjection.js";
import { buildFillRenderEntries } from "../../../chart-adapter/chartSeriesData.js";

const raw = { ...manifest.contributions[0]!, pluginId: manifest.id, instanceId: "instance", credentialRevision: "", modes: ["live"] };
const entry = parseExtensions({ contributions: [raw] })[0] as IndicatorEntry;
const item = extensionPreset(entry);
const input = entry.configuration.input;
const layers = entry.configuration.layers!;
const rows = [1, 2, 3, 4, 5].map(time => ({ time, open: 1, high: 2, low: 0, close: 1, volume: 2, closed: true }));
const market = { exchange: "binance", marketType: "spot", symbol: "BTCUSDT" };

test("bar inputs are projected by scope and duplicate output ids cannot shadow a band", () => {
  assert.ok(input.type === "bars");
  assert.deepEqual(chartFields(rows.slice(0, 1), input), [{ high: 2, low: 0, close: 1, volume: 2, closed: true }]);
  assert.deepEqual(chartFields(rows.slice(0, 1), { ...input, fields: ["timeMs", "volume"] }),
    [{ timeMs: 1000, volume: 2 }]);
  for (const change of [{ input: { ...input, fields: ["open", "open"] } }, { layers: { ...layers, pane: "sub" } },
    { input: { ...input, warmup: "other" } }, { layers: { ...layers, plots: [layers.plots![0], layers.plots![0]] } }])
    assert.throws(() => parseExtensions({ contributions: [{ ...raw, configuration: { ...raw.configuration, ...change } }] }));
  const samples = [null, null, 0, 1, 2];
  const outputs = Object.fromEntries(item.outputs.map(k => [k, samples]));
  assert.equal(checkedOutputs(layers, outputs, rows.length, 2), outputs);
  assert.throws(() => checkedOutputs(layers, outputs, rows.length, 3));
  assert.throws(() => checkedOutputs(layers, { ...outputs, extra: samples }, rows.length, 2));
  for (const key of ["high", "volume", "closed"]) {
    const replaced = rows.map(r => r.time === 4 ? { ...r, [key]: key === "closed" ? false : 9 } : r);
    const points = currentPoints(replaced, { rows, outputs, values: samples }, input);
    assert.deepEqual(points.upper, [{ time: 3, value: 0 }]);
  }
});

test("line and fill stop at a gap, marker zero is valid, hiding one edge removes only its band", () => {
  const data = rows.map(r => ({ time: r.time, value: 2 }));
  const points = { value: data, upper: data.filter(p => p.time !== 3), lower: data, breakdown: [{ time: 3, value: 0 }] };
  const output = projectLayers(item, entry, points, null, rows);
  const pane = buildIndicatorPaneData([output.projected]);
  assert.equal(pane.mainOverlayLines.length, 3);
  assert.equal(output.markers[0]?.data[0]?.time, 3);
  assert.equal(output.fills[0]?.colorData?.find(p => p.time === 4)?.color, "transparent");
  const paints = buildFillRenderEntries(output.fills, pane.mainOverlayLines, "#000000");
  assert.equal(paints.entries.length, 1);
  assert.equal(paints.entries[0]!.upperData[1]!.topColor, "transparent");
  const edited = projectLayers({ ...item, params: { show_upper: false, color_lower: "#ba928f" } }, entry, points, null, rows);
  assert.equal(edited.fills.length, 0);
  assert.equal(edited.projected.lines?.at(-1)?.color, "#ba928f");
  assert.equal(edited.markers.length, 1);
});

test("local editing keeps an in-flight calculation, numerical edits abort it, disable fences late arrivals", async () => {
  const calls: AbortSignal[] = [];
  const owner = watchStudies(market, undefined, undefined, async (_, bars, params, signal) => {
    calls.push(signal);
    assert.deepEqual(Object.keys(params), ["period"]);
    return Object.fromEntries(item.outputs.map(id => [id, bars.map(() => null)]));
  });
  const binding = resolveExtension(item, [entry]);
  const update = (period: number, visible: boolean, show_band: boolean) => {
    owner.update([{ item: { ...item, visible, params: { period, show_band } }, binding }], rows);
  };
  update(2, true, true);
  update(2, true, false);
  assert.equal(calls.length, 1);
  update(3, true, false);
  assert.equal(calls.length, 2);
  assert.ok(calls[0]?.aborted);
  update(3, false, false);
  assert.ok(calls[1]?.aborted);
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(owner.snapshot().size, 0);
  owner.dispose();
});

test("missing approved fields restart warmup on a clean suffix and invalidate previous markers", async () => {
  const calls: number[] = [];
  const owner = watchStudies(market, undefined, undefined, async (_, bars) => {
    calls.push(bars.length);
    return Object.fromEntries(item.outputs.map(id => [id, bars.map(() => null)]));
  });
  const slot = { item, binding: resolveExtension(item, [entry]) };
  const sparse = rows.map(bar => bar.time === 3 ? { ...bar, missingFields: ["volume"] } : bar);
  owner.update([slot], sparse);
  await new Promise(resolve => setImmediate(resolve));
  owner.update([slot], [{ ...rows.at(-1)!, missingFields: ["closed"] }]);
  assert.equal([...owner.snapshot().values()][0]?.error, "INVALID_DATA");
  owner.update([slot], rows);
  assert.deepEqual(calls, [2, 5]);
  const previous = { rows, values: [1, 1, 1, 1, 1] };
  assert.equal(currentPoints(sparse, previous, input).value!.length, 2);
  owner.dispose();
});
