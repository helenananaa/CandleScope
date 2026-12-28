import assert from "node:assert/strict";
import test from "node:test";
import { resizePanePair } from "../paneResize.js";

const ids = ["main", "vol", "rsi"];
const start = { heights: [184, 80, 80], index: 0, height: 375, overflow: 25, scrollTop: 25 };

test("downward resize reveals clipped content before transferring the remaining space", () => {
  assert.deepEqual(resizePanePair(start, ids, 20), {
    heights: [184, 60, 80], height: 355, scrollTop: 5,
  });
  assert.deepEqual(resizePanePair(start, ids, 100), {
    heights: [190, 50, 80], height: 350, scrollTop: 0,
  });
  assert.deepEqual(resizePanePair(start, ids, 0).heights, start.heights);
});

test("the top edge stays fixed when there is no scroll offset to consume", () => {
  const top = { ...start, scrollTop: 0 };
  assert.deepEqual(resizePanePair(top, ids, 40), {
    heights: [214, 50, 80], height: 375, scrollTop: 0,
  });
  assert.deepEqual(resizePanePair(top, ids, -100), {
    heights: [120, 120, 80], height: 350, scrollTop: 0,
  });
});

test("manual limits follow pane identity and leave the other pane untouched", () => {
  const reordered = { ...start, index: 1, heights: [80, 80, 184], overflow: 0, scrollTop: 0 };
  const order = ["vol", "rsi", "main"];
  assert.deepEqual(resizePanePair(reordered, order, 500).heights, [80, 144, 120]);
  assert.deepEqual(resizePanePair(reordered, order, -500).heights, [80, 50, 214]);
});

test("partial scrolling and chart pixel rounding keep separator motion monotonic", () => {
  for (const height of [374, 375]) {
    for (const scrollTop of [0, 11, 25]) {
      const initial = { ...start, height, scrollTop };
      let previous = -Infinity;
      for (let delta = -80; delta <= 45; delta++) {
        const next = resizePanePair(initial, ids, delta);
        const [main, vol, rsi] = next.heights;
        assert.ok(main! >= 120 && vol! >= 50);
        assert.equal(rsi, 80);
        assert.ok(next.scrollTop >= 0 && next.scrollTop <= next.height - (height - initial.overflow));
        assert.equal(next.heights.reduce((a, b) => a + b, 0),
          344 + 2 * (Math.floor(next.height / 2) - Math.floor(height / 2)));
        const position = main! - next.scrollTop;
        assert.ok(position >= previous);
        previous = position;
      }
    }
  }
});
