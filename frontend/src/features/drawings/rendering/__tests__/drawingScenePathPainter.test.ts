import assert from "node:assert/strict";
import test from "node:test";
import { structuralMock } from "../../../../test/testHelpers.js";
import type { DrawingDisplayEntity, DrawingScreenDisplayList } from "../drawingDisplayList.js";
import { drawPathSceneEntity } from "../drawingScenePathPainter.js";

function paintPath(points: number[], arrowEnd = true, lineWidthCssPx = 2) {
  const polygons: number[][] = [];
  const strokes: number[][] = [];
  let current: number[] = [];
  const lineTo = (x: number, y: number) => current.push(x, y);
  const ctx = structuralMock<CanvasRenderingContext2D>({
    save() {}, restore() {}, scale() {}, closePath() {},
    stroke() { strokes.push([...current]); },
    beginPath() { current = []; }, moveTo: lineTo, lineTo,
    fill() { polygons.push([...current]); },
  });
  const entity = structuralMock<DrawingDisplayEntity>({
    pointOffset: 1, pointCount: points.length / 2,
    renderSpec: { op: "path", arrowEnd, selected: false, lineWidthCssPx, strokeColor: "#ccc" },
  });
  const list = structuralMock<DrawingScreenDisplayList>({ points: new Float32Array([99, 99, ...points]) });
  drawPathSceneEntity(ctx, entity, list, 2, 2);
  return { polygons, strokes };
}

test("one terminal arrow follows the last nonzero projected segment even after a reverse turn", () => {
  const { polygons: [head, ...additional], strokes } = paintPath([10, 10, 35, 15, 5, 15, 5, 15]);
  assert.deepEqual(strokes, [[10, 10, 35, 15, 11, 15]]);
  assert.ok(head);
  assert.deepEqual(additional, []);
  assert.deepEqual(head.slice(0, 2), [5, 15]);
  assert.ok(head[2]! > 5 && head[4]! > 5);
  assert.equal((head[3]! + head[5]!) / 2, 15);
});

test("a thick arrow path keeps its round cap inside the head as the last leg grows", () => {
  for (const length of [8, 50, 200]) {
    const { strokes, polygons } = paintPath([0, 0, 20, 40, 20 + length, 40], true, 10);
    assert.deepEqual(polygons[0]?.slice(0, 2), [20 + length, 40]);
    const shaftX = strokes[0]![4]!;
    assert.ok(shaftX >= 20 && shaftX + 5 < 20 + length);
  }
});

test("coincident projections and the plain path variant paint no head", () => {
  assert.deepEqual(paintPath([12, 12, 12, 12, 12, 12]).polygons, []);
  assert.deepEqual(paintPath([12, 12, 20, 42], false), { polygons: [], strokes: [[12, 12, 20, 42]] });
});
