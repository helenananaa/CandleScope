import test from "node:test";
import assert from "node:assert/strict";
import { calculateStudy, studyInputs, type StudyBar } from "../studyCalculation.js";
import { STUDIES, studyPresets, studyOptions, studySpec } from "../studyCatalog.js";
import { bucketStart, extreme, mean, smooth, wma } from "../studyMath.js";
import { projectStudy } from "../studyProjection.js";
import { runStudies } from "../studyWorker.js";

function bar(close: number, i: number, volume = 1): StudyBar {
  return { open: close, close, low: close - 1, high: close + 1, time: i * 3600, closed: true, volume };
}
function calculate(code: string, rows: StudyBar[], params: Record<string, unknown> = {}) {
  return calculateStudy(STUDIES.find((s) => s.code === code)!, params, studyInputs(rows), 3600);
}
function closeTo(value: number, expected: number) {
  assert.ok(Math.abs(value - expected) < 1e-8, String(value) + " != " + String(expected));
}
const window = Array.from({ length: 535 }, (_, i) => bar(110 + Math.cos(i / 4) * 15 + i / 20, i, 1 + (i % 7)));

test("the catalog offers 37 opt-in studies and every local study produces aligned, independent plots", () => {
  assert.equal(STUDIES.length, 37);
  const presets = studyPresets(true);
  assert.deepEqual(
    presets.map((p) => p.id),
    studyPresets(false).map((p) => p.id),
  );
  assert.equal(new Set(presets.map((p) => p.id)).size, 37);
  assert.ok(presets.every((p) => p.defaultEnabled === false && studySpec(p)));
  assert.equal(studySpec({ engineName: "EMA" }), undefined);
  assert.equal(studySpec({ engineName: "KDJ", kind: "script" }), undefined);
  const tasks = STUDIES.filter((s) => s.display !== "overlay" && s.category !== "contract-data").map((s) => ({
    code: s.code,
    id: s.code,
    params: {},
  }));
  assert.equal(tasks.length, 31);
  const results = runStudies({ rows: window, interval: 3600, tasks });
  for (const result of results) {
    const spec = STUDIES.find((s) => s.code === result.id)!;
    assert.equal(result.error, undefined, spec.code);
    assert.equal(result.plots.length, spec.outputs.length, spec.code);
    assert.ok(
      result.plots.every(
        (p) => p.length === window.length && p.every((v) => Number.isFinite(v) || Number.isNaN(v)),
      ),
      spec.code,
    );
    if (!["DIVERGENCE"].includes(spec.code))
      assert.ok(
        result.plots.some((v) => v.some(Number.isFinite)),
        spec.code,
      );
    const preset = presets.find((p) => p.engineName === spec.code)!;
    const { indicator } = projectStudy(preset, result, window, true);
    assert.equal(indicator.lines.length, spec.outputs.length);
    assert.ok(indicator.lines.every((l) => l.data.every((point) => Number.isFinite(point.value))));
    const empty = calculate(spec.code, []);
    assert.ok(
      empty.every((v) => !v.length),
      spec.code,
    );
  }
});

test("batch failures stay local and two WMA instances have distinct colors, periods and output keys", () => {
  const items = runStudies({
    rows: window,
    interval: 3600,
    tasks: [
      { code: "WMA", id: "one", params: { period: 5 } },
      { code: "unknown", id: "bad", params: {} },
      { code: "WMA", id: "two", params: { period: 25 } },
    ],
  });
  assert.equal(items[1]!.error, "Unknown chart study");
  const preset = studyPresets(false).find((p) => p.engineName === "WMA")!;
  const one = projectStudy(
    { ...preset, id: "one", params: { plotColor0: "#fedcba", period: 5 } },
    items[0],
    window,
    false,
  ).indicator.lines[0]!;
  const two = projectStudy({ ...preset, id: "two", params: { period: 25 } }, items[2], window, false).indicator
    .lines[0]!;
  assert.equal(one.color, "#fedcba");
  assert.notEqual(one.id, two.id);
  assert.notEqual(one.color, two.color);
  assert.equal(one.data[0]!.time, 4 * 3600);
  assert.equal(two.data[0]!.time, 24 * 3600);
  assert.equal(studyOptions(studySpec(preset)!, { period: -4 }).period, 2);
});

test("rolling windows warm up after gaps without leaking across a missing observation", () => {
  const data = Float64Array.from([1, 2, 3, NaN, 8, 2, 5]);
  assert.deepEqual([...mean(data, 3)], [NaN, NaN, 2, NaN, NaN, NaN, 5]);
  assert.deepEqual([...smooth(data, 3, true)], [NaN, NaN, 2, NaN, NaN, NaN, 5]);
  assert.deepEqual([...extreme(data, 3, true)], [NaN, NaN, 3, NaN, NaN, NaN, 8]);
  assert.deepEqual([...extreme(data, 3, false)], [NaN, NaN, 1, NaN, NaN, NaN, 2]);
  assert.deepEqual([...wma(data, 3)], [NaN, NaN, 14 / 6, NaN, NaN, NaN, 27 / 6]);
});

test("VWAP uses actual weights, resets in UTC and ignores empty trades; pivots only read previous period", () => {
  const rows = [bar(1, 22, 1), bar(3, 23, 3), bar(10, 24, 0), bar(11, 25, 1)];
  const [avg, hi, lo] = calculate("VWAP", rows);
  assert.deepEqual([...avg!], [1, 2.5, NaN, 11]);
  closeTo(hi![1]!, 2.5 + Math.sqrt(0.75));
  closeTo(lo![1]!, 2.5 - Math.sqrt(0.75));
  assert.ok(calculate("VWAP", rows, { bands: false })[1]!.every(Number.isNaN));
  assert.equal(bucketStart(Date.UTC(2024, 0, 7, 22) / 1000, "week"), Date.UTC(2024, 0, 1) / 1000);
  assert.equal(bucketStart(Date.UTC(2024, 1, 29) / 1000, "month"), Date.UTC(2024, 1, 1) / 1000);
  const prior = Array.from({ length: 24 }, (_, i) => bar(i % 2 ? 3 : 1, i));
  const pivots = calculate("PIVOTS", [...prior, bar(400, 24), bar(5, 25)]);
  assert.ok(pivots[0]!.slice(0, 24).every(Number.isNaN));
  closeTo(pivots[0]![24]!, 7 / 3);
  closeTo(pivots[1]![25]!, 14 / 3);
});

test("reference values for momentum, channels, money flows and trend strength", () => {
  const rows = [bar(10, 0, 2), bar(12, 1, 3), bar(14, 2, 4), bar(11, 3, 7)];
  const at = (name: string, idx = 0, i = 2) =>
    calculate(name, rows, { period: 2, adxPeriod: 1, smoothK: 1, smoothD: 1 })[idx]![i]!;
  closeTo(at("WMA"), 40 / 3);
  closeTo(at("VWMA"), 92 / 7);
  closeTo(at("MOM"), 4);
  closeTo(at("ROC"), 40);
  closeTo(at("STOCH"), 75);
  closeTo(at("WILLR"), -25);
  closeTo(at("KDJ", 2), 75);
  closeTo(at("DONCHIAN"), 15);
  closeTo(at("DONCHIAN", 1), 13);
  closeTo(at("CCI"), 1 / 0.015);
  closeTo(at("DMI", 0), 200 / 3);
  closeTo(at("DMI", 1), 0);
  closeTo(at("DMI", 2), 100);
  closeTo(at("MFI"), 100);
  closeTo(at("BBW"), 400 / 13);
  closeTo(at("BBP"), 0.75);
  closeTo(at("OBV", 0, 3), 0);
  closeTo(at("RVOL"), 4 / 2.5);
  closeTo(at("ADL"), 0);
  closeTo(at("CMF"), 0);
  closeTo(at("HV"), (Math.abs(Math.log(1.2) - Math.log(14 / 12)) / Math.sqrt(2)) * Math.sqrt(365 * 24) * 100);
});

test("confirmed swings do not appear during open or missing right-hand candles", () => {
  const rows = [10, 13, 11, 15, 10].map((v, i) => ({ ...bar(v, i), delta: [1, 2, -1, -1, 1][i]! }));
  const opts = { left: 1, right: 1, oscillator: "CVD" };
  assert.deepEqual([...calculate("FRACTALS", rows, opts)[0]!], [NaN, NaN, 14, NaN, 16]);
  assert.deepEqual([...calculate("DIVERGENCE", rows, opts)[1]!], [NaN, NaN, NaN, NaN, 11]);
  assert.ok(calculate("DIVERGENCE", rows.slice(0, 4), opts)[1]!.every(Number.isNaN));
  rows[4]!.closed = false;
  assert.ok(calculate("DIVERGENCE", rows, opts)[1]!.every(Number.isNaN));
  rows[4]!.closed = true;
  rows[2]!.delta = NaN;
  assert.ok(calculate("DIVERGENCE", rows, opts)[1]!.every(Number.isNaN));
});

test("causal studies retain all computed prefix values as more candles arrive", () => {
  for (const s of STUDIES) {
    if (s.display === "overlay" || s.category === "contract-data" || s.code === "ZIGZAG") continue;
    const prefix = calculate(s.code, window.slice(0, 212));
    const complete = calculate(s.code, window);
    prefix.forEach((plot, i) => {
      if (s.code === "ICHIMOKU" && i === 4) {
        assert.ok(plot.slice(-26).every(Number.isNaN));
        assert.equal(plot[0], window[26]!.close);
      } else assert.deepEqual(plot, complete[i]!.slice(0, 212), s.code);
    });
  }
  const zigzag = [10, 12, 13, 10, 9, 12].map((v, i) => bar(v, i));
  assert.ok(Number.isNaN(calculate("ZIGZAG", zigzag.slice(0, 3))[0]![2]));
  assert.deepEqual([...calculate("ZIGZAG", zigzag)[0]!], [10, 11.5, 13, 11, 9, NaN]);
});
