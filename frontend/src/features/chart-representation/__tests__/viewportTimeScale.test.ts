import assert from "node:assert/strict";
import test from "node:test";
import { createViewportTimeScale, linkedTimeAnchorIndex, linkedTimeRangeOverlap } from "../viewportTimeScale.js";
import { findDisplayIndexForAxisAnchor, mapSourceTimeRangeToDisplayLogicalRange } from "../axisTime.js";
import type { DisplayRow } from "../chartRepresentationTypes.js";
import { mustBeDefined } from "../../../test/testHelpers.js";

const ordinal = (times: number[]) => times.map((sourceTime, order) => ({ time: { order, sourceTime, sourceOrdinal: order } }));

test("linked lookups match inclusive lineage and predecessor rules across gaps, reloads and carriers", () => {
  const points = (times: number[]) => times.map(time => ({ time }));
  const initial = points([60, 120, 300, 360]);
  const future = points([420, 480, 540]);
  const cases: [DisplayRow[], DisplayRow[]][] = [
    [[], []], [initial, []], [initial, future],
    [[...initial, { time: 420 }], future],
    [initial, points([180, 360, 420])],
    [initial, points([60, 120, 300, 360])],
    [initial.map(row => ({ ...row, sourceFromTime: row.time - 120, sourceToTime: row.time })), future],
    [initial.map(row => ({ ...row, customValues: { chartProjection: {
      projectorId: "bucket", synthetic: false, sourceFromTime: row.time - 50, sourceToTime: row.time, sourceOrdinal: 0,
    } } })), []],
    [ordinal([120, 120, 300, 300, 360]), []],
    [ordinal([360, 60, 120]), []],
  ];
  for (const [rows, carriers] of cases) {
    for (const from of [-30, 0, 60, 60.001, 119.999, 120, 121, 180, 300, 359, 360, 390, 420, 510, 540, 600]) {
      assert.equal(linkedTimeAnchorIndex(rows, from), findDisplayIndexForAxisAnchor(rows, from));
      for (const width of [-1, 0, 0.5, 30, 59, 60, 100, 180, 360]) {
        const range = { from, to: from + width };
        assert.deepEqual(linkedTimeRangeOverlap(rows, range, carriers),
          mapSourceTimeRangeToDisplayLogicalRange(rows, range, carriers));
      }
    }
  }
});

test("warm linked gestures do not rescan an immutable display window", () => {
  let reads = 0;
  const rows = new Proxy(Array.from({ length: 10_000 }, (_, index) => ({ time: index * 60 })), {
    get(target, key, receiver) {
      if (typeof key === "string" && /^\d+$/.test(key)) reads++;
      return Reflect.get(target, key, receiver) as unknown;
    },
  });
  const carriers = [{ time: 599_940 }, { time: 600_000 }];
  assert.deepEqual(linkedTimeRangeOverlap(rows, { from: 599_940, to: 600_000 }, carriers), { from: 9999, to: 10000 });
  reads = 0;
  for (let i = 0; i < 120; i++) {
    const from = i * 60 + 0.5;
    assert.deepEqual(linkedTimeRangeOverlap(rows, { from, to: from + 600 }, carriers), { from: i + 1, to: i + 10 });
    assert.equal(linkedTimeAnchorIndex(rows, from), i);
  }
  assert.ok(reads <= 120 * 15, `expected logarithmic reads per gesture, got ${reads}`);
});

test("ordinal visible time uses axis identity rather than a long leg lineage", () => {
  const rows = ordinal([600, 1200, 1800]).map(row => ({ ...row, sourceFromTime: 0, sourceToTime: row.time.sourceTime + 360 }));
  const scale = mustBeDefined(createViewportTimeScale(rows, "7m"));
  assert.deepEqual(scale.sourceRange({ from: 0.5, to: 1.5 }), { from: 900, to: 1500 });
  assert.deepEqual(scale.logicalRange({ from: 900, to: 1500 }), { from: 0.5, to: 1.5 });
});

test("multiple bricks at one time are retained at linked viewport edges", () => {
  const scale = mustBeDefined(createViewportTimeScale(ordinal([60, 60, 60, 120, 180, 180]), "1m"));
  assert.deepEqual(scale.logicalRange({ from: 60, to: 180 }), { from: 0, to: 5 });
  assert.deepEqual(scale.logicalRange({ from: 90, to: 150 }), { from: 2.5, to: 3.5 });
  assert.deepEqual(scale.sourceRange({ from: 0.5, to: 1.5 }), { from: 60, to: 60 });
});

test("future ordinal whitespace starts at the revealed horizon, not the last emitted brick", () => {
  const rows = ordinal([0, 60]);
  // No brick emitted for many source periods. Render-only carriers resume
  // after the source horizon; they occupy real logical positions after rows.
  const carriers = ordinal([660, 720, 780]);
  const scale = mustBeDefined(createViewportTimeScale(rows, "1m", carriers));
  assert.deepEqual(scale.sourceRange({ from: 1.5, to: 3.5 }), { from: 360, to: 750 });
  assert.deepEqual(scale.logicalRange({ from: 360, to: 750 }), { from: 1.5, to: 3.5 });
  assert.deepEqual(scale.sourceRange({ from: 3.5, to: 5.5 }), { from: 750, to: 870 });
});

test("calendar axis edges preserve actual months across leap February", () => {
  const jan = Date.UTC(2024, 0, 1) / 1000, feb = Date.UTC(2024, 1, 1) / 1000;
  const scale = mustBeDefined(createViewportTimeScale(ordinal([jan, feb]), "1M"));
  const range = { from: -1, to: 3.5 };
  const time = mustBeDefined(scale.sourceRange(range));
  assert.equal(time.from, Date.UTC(2023, 11, 1) / 1000);
  assert.equal(time.to, Date.UTC(2024, 3, 16) / 1000);
  assert.deepEqual(scale.logicalRange(time), range);
});

test("non-monotonic projection identity is rejected instead of inventing elapsed view time", () => {
  assert.equal(createViewportTimeScale(ordinal([60, 180, 120]), "1m"), null);
  assert.equal(createViewportTimeScale(ordinal([60, 120]), "1m", ordinal([90, 180])), null);
});

test("one loaded synthetic output can retain a range while history is pending", () => {
  const scale = mustBeDefined(createViewportTimeScale(ordinal([1200]), "1m"));
  const range = { from: 900, to: 1290 };
  const logical = mustBeDefined(scale.logicalRange(range));
  assert.deepEqual(scale.sourceRange(logical), range);
});

test("reused numeric carriers share logical slots with the newly arrived bars", () => {
  const carriers = [120, 180, 240, 300].map(time => ({ time }));
  const rows = [0, 60, 120, 180].map(time => ({ time }));
  assert.equal(createViewportTimeScale(rows, "1m", [{ time: 90 }]), null);
  const scale = mustBeDefined(createViewportTimeScale(rows, "1m", carriers));
  assert.deepEqual(scale.sourceRange({ from: 2.5, to: 4.5 }), { from: 150, to: 270 });
  assert.deepEqual(scale.logicalRange({ from: 150, to: 270 }), { from: 2.5, to: 4.5 });
  const one = mustBeDefined(createViewportTimeScale(rows.slice(0, 3), "1m", carriers));
  assert.deepEqual(one.sourceRange({ from: 2, to: 3 }), { from: 120, to: 180 });
});
