import assert from "node:assert/strict";
import test from "node:test";

import { handleDrawingEscape, subscribeDrawingKeyboard } from "../drawingKeyboardController.js";
import { trackDrawingKeyboardOwner } from "../drawingKeyboardOwnership.js";
import { partialMock, structuralMock } from "../../../test/testHelpers.js";

function chartSurface(ownerDocument: Document) {
  const container = partialMock<HTMLElement>({ ownerDocument });
  const surface = structuralMock<HTMLElement>(new EventTarget());
  const cleanup = trackDrawingKeyboardOwner(container, surface);
  return {
    container,
    press() { surface.dispatchEvent(Object.assign(new Event("pointerdown"), { button: 0 })); },
    focus() { surface.dispatchEvent(new Event("focusin")); },
    cleanup,
  };
}

function drawingHost(container: HTMLElement) {
  const selectedIdRef = { current: "finished-note" as string | null };
  const drawings = new Set(["finished-note"]);
  const cleanup = subscribeDrawingKeyboard({
    active: true,
    chartContainerRef: { current: container },
    anchorDataRef: { current: null },
    beforeTerminalMutation: () => true,
    selectedIdRef,
    editingTextIdRef: { current: null },
    primitivesRef: { current: [] },
    removePreview: () => false,
    deselectAll: () => { selectedIdRef.current = null; },
    detachPrim: () => {},
    persistDrawings: () => {},
    setSelectedPrimId: () => {},
    setSelectedTextUi: () => {},
    deleteSelected: () => { if (selectedIdRef.current) drawings.delete(selectedIdRef.current); },
  });
  return { drawings, cleanup };
}

function pressKey(document: Document, key: string) {
  document.dispatchEvent(Object.assign(new Event("keydown", { cancelable: true }), { key }));
}

test("Delete and Backspace only remove the note in the last pressed chart", () => {
  for (const key of ["Delete", "Backspace"]) {
    const document = structuralMock<Document>(new EventTarget());
    const chartA = chartSurface(document);
    const chartB = chartSurface(document);
    const a = drawingHost(chartA.container);
    chartB.press();
    pressKey(document, key);
    assert.ok(a.drawings.has("finished-note"));

    chartA.press();
    pressKey(document, key);
    assert.equal(a.drawings.size, 0);
    a.cleanup?.();
    chartA.cleanup();
    chartB.cleanup();
  }
});

test("moving the focus to another chart moves the drawing keys with it", () => {
  const document = structuralMock<Document>(new EventTarget());
  const chartA = chartSurface(document);
  const chartB = chartSurface(document);
  const a = drawingHost(chartA.container);
  chartB.press();
  chartA.focus();
  pressKey(document, "Delete");
  assert.equal(a.drawings.size, 0);
  a.cleanup?.();
  chartA.cleanup();
  chartB.cleanup();
});

test("a standalone chart can delete without a prior press, including in a detached document", () => {
  const main = structuralMock<Document>(new EventTarget());
  const detached = structuralMock<Document>(new EventTarget());
  const chartA = chartSurface(main);
  const chartB = chartSurface(detached);
  const a = drawingHost(chartA.container);
  const b = drawingHost(chartB.container);
  chartA.press();
  pressKey(detached, "Delete");
  assert.equal(b.drawings.size, 0);
  assert.ok(a.drawings.has("finished-note"));
  a.cleanup?.();
  b.cleanup?.();
  chartA.cleanup();
  chartB.cleanup();
});

test("pane hosts in one chart share keyboard ownership", () => {
  const document = structuralMock<Document>(new EventTarget());
  const chart = chartSurface(document);
  const subpane = drawingHost(chart.container);
  chart.press();
  pressKey(document, "Delete");
  assert.equal(subpane.drawings.size, 0);
  subpane.cleanup?.();
  chart.cleanup();
});

test("Escape without active freehand reaches preview and selection cancellation", () => {
  const calls: string[] = [];
  const base = {
    hasActiveFreehandStroke: false,
    cancelActiveFreehandStroke: () => { calls.push("freehand"); return true; },
    deselectAll: () => calls.push("deselect"),
    preventDefault: () => calls.push("prevent"),
    removePreview: () => calls.push("preview"),
  };

  handleDrawingEscape({ ...base, hasAnchor: true, hasSelection: true });
  assert.deepEqual(calls, ["preview"]);

  handleDrawingEscape({ ...base, hasAnchor: false, hasSelection: true });
  assert.deepEqual(calls, ["preview", "deselect"]);
});

test("Escape consumes only a genuinely active freehand stroke", () => {
  const calls: string[] = [];
  handleDrawingEscape({
    hasActiveFreehandStroke: true,
    cancelActiveFreehandStroke: () => { calls.push("freehand"); return false; },
    hasAnchor: true,
    hasSelection: true,
    removePreview: () => calls.push("preview"),
    deselectAll: () => calls.push("deselect"),
    preventDefault: () => calls.push("prevent"),
  });
  assert.deepEqual(calls, ["freehand", "prevent"]);
});

test("Escape exits automatic object editing before generic hover/selection cleanup", () => {
  const calls: string[] = [];
  handleDrawingEscape({
    hasActiveFreehandStroke: false,
    cancelActiveFreehandStroke: () => true,
    hasAnchor: false,
    hasSelection: true,
    hasActiveInteractionGesture: true,
    cancelActiveInteractionGesture: () => { calls.push("gesture"); return true; },
    removePreview: () => calls.push("preview"),
    deselectAll: () => calls.push("deselect"),
    exitObjectEditing: () => { calls.push("exit-auto"); return true; },
    preventDefault: () => calls.push("prevent"),
  });
  assert.deepEqual(calls, ["exit-auto", "prevent"]);
});

test("manual drawing placement keeps its existing Escape cancellation", () => {
  const calls: string[] = [];
  handleDrawingEscape({
    hasActiveFreehandStroke: false,
    cancelActiveFreehandStroke: () => true,
    hasAnchor: true,
    hasSelection: false,
    removePreview: () => calls.push("preview"),
    deselectAll: () => calls.push("deselect"),
    exitObjectEditing: () => false,
    preventDefault: () => calls.push("prevent"),
  });
  assert.deepEqual(calls, ["preview"]);
});
