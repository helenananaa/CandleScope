import assert from "node:assert/strict";
import test from "node:test";
import { canMergeCandleBorders, drawCandleBorder } from "../candlestickBorder.js";

const baseState = {
  globalAlpha: 1,
  globalCompositeOperation: "source-over",
  shadowBlur: 0,
  shadowOffsetX: 0,
  shadowOffsetY: 0,
  filter: "none",
  getTransform: () => ({ isIdentity: true }),
};

test("border batching requires the unmodified bitmap drawing state", () => {
  const ready = (override: object) =>
    canMergeCandleBorders({ ...baseState, ...override } as CanvasRenderingContext2D);
  assert.equal(ready({}), true);
  for (const variant of [
    { globalAlpha: 0.99 }, { globalCompositeOperation: "multiply" }, { filter: "blur(1px)" },
    { shadowBlur: 1 }, { shadowOffsetX: 1 }, { shadowOffsetY: -1 },
    { getTransform: () => ({ isIdentity: false }) }, { getTransform: undefined },
  ]) assert.equal(ready(variant), false);
});

test("only identical opaque hex colors use the one-fill path", () => {
  const color = "#1Aab34";
  const edges: number[][] = [];
  const fills: number[][] = [];
  const ctx = { fillRect: (...args: number[]) => fills.push(args) } as unknown as CanvasRenderingContext2D;
  const fallback = (target: CanvasRenderingContext2D, ...coords: number[]) => {
    assert.equal(target, ctx);
    edges.push(coords);
  };
  const draw = (body: string, border: string, enabled = true) =>
    drawCandleBorder(ctx, -3, 4, 7, 11, 2, enabled, body, border, fallback);
  draw(color, color);
  draw(color, "#ff0000");
  draw("transparent", color);
  draw(color, color, false);
  for (const value of ["#12f", "#11223370", "rgba(10,20,30,.8)", "#12345g", ""]) draw(value, value);
  assert.deepEqual(fills, [[-3, 4, 7, 11]]);
  assert.equal(edges.length, 8);
  for (const coords of edges) assert.deepEqual(coords, [-3, 4, 7, 11, 2]);
});

// Integer bitmap coordinates, including negative extents from very narrow
// borders. Count the final set of pixels after the library's inset body pass.
function pixels(width: number, height: number, inset: number, clipped: number, merge: boolean) {
  const bitmap = new Set<number>();
  const ctx = {
    fillRect(x: number, y: number, w: number, h: number) {
      for (let i = Math.min(x, x + w); i < Math.max(x, x + w); i++) {
        for (let j = Math.min(y, y + h); j < Math.max(y, y + h); j++) bitmap.add(64 * j + i);
      }
    },
  } as unknown as CanvasRenderingContext2D;
  let original = false;
  drawCandleBorder(ctx, clipped, 0, width - clipped, height, inset, merge, "#1122ff", "#1122ff",
    (target, x, y, w, h, b) => {
      original = true;
      for (const top of [y, y + h - b]) target.fillRect(x + b, top, w - 2 * b, b);
      for (const left of [x, x + w - b]) target.fillRect(left, y, b, h);
    });
  // Adjacent-bar clipping affects the border only.
  if (width > 2 * inset && height > 2 * inset) {
    ctx.fillRect(inset, inset, width - 2 * inset, height - 2 * inset);
  }
  return { bitmap, original };
}

test("clipped edges and short candles preserve the exact bitmap, including thick dojis", () => {
  for (const b of [1, 2, 3]) {
    for (let width = 1; width <= 12; width++) {
      for (let h = 1; h <= 12; h++) {
        for (let clip = 0; clip < width; clip++) {
          const candidate = pixels(width, h, b, clip, true);
          assert.equal(candidate.original, width - clip < 2 * b || h < b);
          assert.deepEqual(candidate.bitmap, pixels(width, h, b, clip, false).bitmap);
        }
      }
    }
  }
});
