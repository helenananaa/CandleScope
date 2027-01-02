import test from "node:test";
import assert from "node:assert/strict";
import { candleWindows, validWindow, type CandleInput } from "../windowIndicator.js";
import { alignObservations } from "../../indicators/extensionIndicators.js";
import type { Program } from "../publicProtocol.js";

const program: Program = {
  version: 2, warmup: 2, length: 3,
  steps: [
    { op: "sample" }, { op: "prior", args: [4, 0] }, { op: "constant", value: 2 },
    { op: "add", args: [0, 1] }, { op: "divide", args: [3, 2] },
  ],
};
const bars = (values: number[]) => values.map((close, n) => ({
  time: 100 + n, high: close + 1, low: close - 1, volume: 42, open: close, close, closed: true,
}));

test("program validation rejects lookahead, unrequested access and expensive revisions", () => {
  assert.ok(validWindow(program));
  assert.ok(!validWindow({ ...program, length: 5000 }, true));
  assert.ok(!validWindow({ ...program, length: 205 }));
  assert.ok(!validWindow({ ...program, anchorMs: 0 }));
  assert.ok(!validWindow({ ...program, steps: [{ op: "sample" }, { op: "add", args: [0, 1] }] }));
  assert.ok(!validWindow({ ...program, steps: [{ op: "sample", source: "other" }] }));
  assert.ok(!validWindow({ ...program, steps: [...program.steps, { op: "sample" }] }));
  assert.ok(!validWindow({ ...program, steps: [{ op: "field", field: "close" }] }));
});

test("bounded and seeded programs reset on different boundaries and drop a retracted tail", () => {
  const compute = candleWindows();
  const spec: CandleInput = { type: "candles", field: "close", window: program };
  const seeded = { ...spec, window: { ...program, anchorMs: 100000 } };
  const rows = bars([32, 0, 0, 0, 0]);
  assert.deepEqual(compute(seeded, rows, 101000).map(r => r.value), [16]);
  assert.deepEqual(compute(seeded, rows).map(r => r.value), [16, 8, 4, 2]);
  assert.deepEqual(compute(spec, rows).map(r => r.value), [16, 8, 0, 0]);
  assert.deepEqual(compute(seeded, rows, 102000).map(r => r.value), [16, 8]);
  assert.deepEqual(compute(seeded, bars([16, 0, 0, 0])).map(r => r.value), [8, 4, 2]);
  assert.deepEqual(compute(seeded, rows.slice(1)), []);
  rows[1]!.closed = false;
  assert.deepEqual(compute(seeded, rows).map(r => r.time), [103, 104]);
});

test("a release correction only changes the available suffix of an authored recurrence", () => {
  const rows = [4, 5, 6, 7, 8, 9].map(time => ({ time }));
  const observations = [[1, 1, 1, 2], [2, 5, 1, 8], [1, 7, 2, 4], [2, 9, 2, null]]
    .map(([event, known, revision, value]) => ({
      eventTimeMs: event! * 1000, availableAtMs: known! * 1000, revision: revision!, values: { field: value! },
    }));
  assert.deepEqual(alignObservations(rows, observations, {
    type: "series", source: "test", field: "field", maxAgeMs: 10000, window: program,
  }), [{ time: 5, value: 5 }, { time: 6, value: 5 }, { time: 7, value: 6 }, { time: 8, value: 6 }]);
});
