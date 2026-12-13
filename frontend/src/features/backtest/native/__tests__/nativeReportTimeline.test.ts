import assert from "node:assert/strict";
import test from "node:test";
import { atOrBefore, fillBarLookup, nearestPoint } from "../nativeReportTimeline.js";

test("fill markers and benchmark pick the last matching source point, even for repeated times", () => {
  for (const times of [[], [3], [1, 1, 4, 4, 9], [5, 2, 9, 4], [1, NaN, 3]]) {
    const rows = times.map(time => ({ time }));
    const lookup = fillBarLookup(rows);
    for (const target of [-Infinity, 0, 1, 2, 2.5, 3, 4, 7, 9, 11, NaN, Infinity]) {
      const expected = [...rows].reverse().find(row => row.time <= target);
      assert.equal(lookup(target), expected);
      if (times.every((t, i) => Number.isFinite(t) && (!i || times[i - 1]! <= t))) {
        assert.equal(atOrBefore(rows, target), expected);
      }
    }
  }
});

test("hover keeps the first match on ties and duplicate timestamps", () => {
  const rows = [2, 2, 5, 5, 8, 11, 11].map(time => ({ time }));
  for (let target = -5; target <= 20; target += 0.25) {
    const distances = rows.map(row => Math.abs(row.time - target));
    assert.equal(nearestPoint(rows, target), distances.indexOf(Math.min(...distances)));
  }
});

test("sorted fill and cursor lookups do not scan the report on each query", () => {
  let reads = 0;
  const bars = Array.from({ length: 10000 }, (_, i) => ({ get time() { reads++; return i; } }));
  const lookup = fillBarLookup(bars);
  reads = 0;
  for (const time of [1.2, 5000.5, 9999.4]) {
    assert.equal(lookup(time), bars[Math.floor(time)]);
    assert.equal(nearestPoint(bars, time), Math.floor(time));
  }
  assert.ok(reads < 150);
});
