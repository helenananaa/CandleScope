import assert from "node:assert/strict";
import test from "node:test";
import { drawingLayerOrder, drawingLayerRows, drawingObjectOrder } from "../drawingObjectApi.js";
import { createDrawingDocumentStore } from "../core/drawingDocumentStore.js";
import { exportDrawingDocument, importSavedDrawings } from "../core/drawingCodec.js";

test("the pane boundary is not an entity and can cross a drawing in a single reversible edit", () => {
  const store = createDrawingDocumentStore("pane");
  const add = (id: string) => store.dispatch({ type: "create", entity: {
    id, kind: "line", geometry: { kind: "line", dataPoints: [{ time: 100, price: 10 }, { time: 200, price: 20 }] },
    style: { kind: "line", color: "#fff", hidden: id === "a", locked: id === "chart" },
  } });
  const stack = () => {
    const doc = store.getSnapshot();
    return drawingLayerRows(doc.zOrder, doc.chartIndex);
  };
  add("a"); add("chart"); add("c");
  assert.deepEqual(stack(), ["c", "chart", "a", null]);
  const original = store.getSnapshot();
  const moveChart = drawingLayerOrder(original, null, 1)!;
  assert.equal(store.dispatch(moveChart).changed, true);
  assert.deepEqual(stack(), ["c", null, "chart", "a"]);
  const moved = store.getSnapshot();
  assert.deepEqual(moved.zOrder, original.zOrder);
  assert.equal(moved.documentRevision, original.documentRevision + 1);
  for (const id of original.zOrder) assert.equal(moved.entities.get(id), original.entities.get(id));
  assert.equal(store.replayHistory("undo", commands => store.dispatchMany(commands).ok), true);
  assert.deepEqual(stack(), ["c", "chart", "a", null]);
  assert.equal(store.replayHistory("redo", commands => store.dispatchMany(commands).ok), true);
  assert.deepEqual(stack(), ["c", null, "chart", "a"]);
  assert.equal(store.dispatch(drawingLayerOrder(store.getSnapshot(), "a", "above-chart")!).ok, true);
  assert.deepEqual(stack(), ["c", "a", null, "chart"]);
  store.dispatch(drawingLayerOrder(store.getSnapshot(), "c", "below-chart")!);
  assert.deepEqual(stack(), ["a", null, "c", "chart"]);
  store.dispatch(drawingLayerOrder(store.getSnapshot(), "a", "back")!);
  assert.deepEqual(stack(), [null, "c", "chart", "a"]);
  add("new");
  assert.deepEqual(stack(), ["new", null, "c", "chart", "a"]);
  store.dispatch({ type: "delete", id: "chart" });
  assert.deepEqual(stack(), ["new", null, "c", "a"]);
  store.dispatch(drawingLayerOrder(store.getSnapshot(), "a", "front")!);
  assert.deepEqual(stack(), ["a", "new", null, "c"]);
  const before = store.getSnapshot();
  for (const chartIndex of [-1, 4, 0.5, NaN]) {
    assert.equal(store.dispatch({ type: "reorder", order: before.zOrder, chartIndex }).ok, false);
    assert.equal(store.getSnapshot(), before);
  }
  store.dispatch({ type: "clear" });
  assert.deepEqual(stack(), [null]);
  assert.equal(store.replayHistory("undo", commands => store.dispatchMany(commands).ok), true);
  assert.deepEqual(stack(), ["a", "new", null, "c"]);
});

test("object layering preserves hidden/locked peers, round-trips storage and replays as one history step", () => {
  const store = createDrawingDocumentStore("main");
  for (const id of ["back", "middle", "front"]) store.dispatch({ type: "create", entity: {
    id, kind: "line", geometry: { kind: "line", lineType: "line-segment", dataPoints: [{ time: 100, price: 10 }, { time: 200, price: 20 }] },
    style: { kind: "line", color: "#fff", lineWidth: 2, hidden: id === "front", locked: id === "middle" },
  } });
  const before = store.getSnapshot();
  assert.equal(drawingObjectOrder(before, "unknown", "front"), null);
  assert.equal(drawingObjectOrder(before, "front", "front"), before.zOrder);
  const order = drawingObjectOrder(before, "middle", "front");
  assert.ok(order);
  assert.equal(store.dispatch({ type: "reorder", order }).changed, true);
  const after = store.getSnapshot();
  assert.deepEqual(after.zOrder, ["back", "front", "middle"]);
  for (const id of before.zOrder) assert.equal(after.entities.get(id), before.entities.get(id));
  assert.deepEqual(importSavedDrawings("main", exportDrawingDocument(after))?.zOrder, after.zOrder);
  assert.equal(store.replayHistory("undo", commands => store.dispatchMany(commands).ok), true);
  assert.deepEqual(store.getSnapshot().zOrder, before.zOrder);
  assert.equal(store.replayHistory("redo", commands => store.dispatchMany(commands).ok), true);
  assert.deepEqual(store.getSnapshot().zOrder, after.zOrder);
  assert.deepEqual(drawingObjectOrder(after, "middle", "back"), ["middle", "back", "front"]);
  assert.equal(createDrawingDocumentStore("other-pane").getSnapshot().zOrder.length, 0);
});
