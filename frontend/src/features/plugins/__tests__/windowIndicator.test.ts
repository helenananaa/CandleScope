import assert from "node:assert/strict";
import test from "node:test";
import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";
import { marketSignals, parseExtensions, type FieldInput, type IndicatorEntry } from "../extensionCatalog.js";
import { candleWindows, evaluateWindow, validWindow, type CandleInput } from "../windowIndicator.js";
import { alignObservations } from "../../indicators/extensionIndicators.js";

const input = { type: "candles", field: "close", window: { version: 1, operation: "mean", length: 3 } } satisfies CandleInput;
const market = { exchange: "local", marketType: "spot", symbol: "BTCUSDT" };
const plot: IndicatorEntry = {
  kind: "indicator/1", id: "average", pluginId: "example.rolling-channel", instanceId: "a".repeat(32),
  credentialRevision: "", modes: ["live", "alert", "replay", "backtest"],
  signalId: "b".repeat(64), candleSnapshot: "sha256:" + "c".repeat(64),
  configuration: { title: "Average", plot: "line", color: "#0d9488", input },
};
function bars(closes: number[]) {
  return closes.map((close, time) => ({ time, open: close, high: close, low: close, close, volume: 1, closed: true }));
}

test("bounded host plans validate identity, inputs and alert support", () => {
  const entries = parseExtensions({ contributions: [plot] });
  assert.deepEqual(marketSignals(entries, market), [plot]);
  assert.deepEqual(marketSignals(entries, market, "backtest"), [plot]);
  assert.throws(() => parseExtensions({ contributions: [{ ...plot, candleSnapshot: null }] }));
  assert.ok(!validWindow({ ...input.window, length: 0 }));
  assert.ok(!validWindow({ ...input.window, operation: "unsupported" }));
  assert.ok(!validWindow({ ...input.window, amount: 7 }));
  assert.equal(evaluateWindow({ ...input.window, operation: "upperBand" }, [2, 4, 6]), 4 + 2 * Math.sqrt(8 / 3));
});

test("incremental close windows match a clean pass after edits, rewind, warm-up and missing fields", () => {
  const project = candleWindows();
  const rows = bars([2, 4, 6, 0, 1, 3]);
  for (let i = 0; i <= rows.length; i++) {
    const prefix = rows.slice(0, i);
    assert.deepEqual(project(input, prefix), candleWindows()(input, prefix));
  }
  assert.deepEqual(project(input, rows, 2000), [{ time: 2, value: 4 }]);
  rows[2]!.close = 3;
  assert.deepEqual(project(input, rows), candleWindows()(input, rows));
  assert.deepEqual(project(input, rows.slice(0, 3)), [{ time: 2, value: 3 }]);
  rows[5]!.closed = false;
  assert.deepEqual(project(input, rows).map(p => p.time), [2, 3, 4]);
  assert.deepEqual(project(input, rows.map((r, i) => i === 2 ? { ...r, missingFields: ["close"] } : r)), []);
  assert.deepEqual(project(input, bars([0, 0, 0])), [{ time: 2, value: 0 }]);
});

test("published window corrects a previous period without future leakage", () => {
  const field: FieldInput = { type: "series", source: "published", field: "score", maxAgeMs: 10000,
    window: { version: 1, operation: "mean", length: 2 } };
  const point = (event: number, release: number, revision: number, score: number | null) =>
    ({ eventTimeMs: event * 1000, availableAtMs: release * 1000, revision, values: { score } });
  const points = [point(10, 11, 1, 2), point(20, 21, 1, 6), point(10, 23, 2, 4),
    point(20, 27, 2, null), point(30, 31, 1, 10), point(40, 41, 1, 14)];
  assert.deepEqual(alignObservations([12, 21, 22, 23, 27, 31, 41, 50].map(time => ({ time })), points, field),
    [{ time: 21, value: 4 }, { time: 22, value: 4 }, { time: 23, value: 5 }, { time: 41, value: 12 }]);
});

test("every close average matches the same 176 bars checked in the reference BAR strategy", () => {
  const csv = readFileSync(new URL("../../../../../examples/Release-demo-BTCUSDT-1h.csv", import.meta.url), "utf8");
  const values = csv.trim().split(/\r?\n/).slice(1).map(line => Number(line.split(",")[4]));
  const points = candleWindows()(input, bars(values));
  assert.equal(points.length, 174);
  const bytes = Buffer.alloc(points.length * 8);
  points.forEach((point, i) => bytes.writeDoubleBE(point.value, i * 8));
  assert.equal(createHash("sha256").update(bytes).digest("hex"),
    "0787f3fac62aeaef6e54d486051d81ed005d6c8140ae3e4627dc60568998d05e");
});
