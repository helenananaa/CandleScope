import assert from "node:assert/strict";
import test from "node:test";
import { act, createElement, useLayoutEffect } from "react";
import { createRoot } from "react-dom/client";
import { useDrawingToolbarController } from "../../../components/drawing/useDrawingToolbarController.js";
import { importSavedDrawings } from "../core/drawingCodec.js";
import { useDrawingPointerEvents } from "../drawingPointerController.js";
import { useDrawingToolState } from "../drawingToolState.js";
import type { DrawingToolId, SavedDrawing } from "../drawingTypes.js";
import { useDrawingMultiSelection, type DrawingMultiSelectionDeps } from "../interaction/useDrawingMultiSelection.js";

// Node's EventTarget only matches a capturing listener on removal when
// capture is supplied in an options object. Browsers also match a boolean.
class DomTarget extends EventTarget {
  override removeEventListener(type: string, listener: EventListenerOrEventListenerObject | null, options?: boolean | EventListenerOptions) {
    super.removeEventListener(type, listener, typeof options === "boolean" ? { capture: options } : options);
  }
}

// Mount the real event subscriptions with an isolated document for each test.
function mount() {
  const document = Object.assign(new DomTarget(), {
    nodeType: 9, nodeName: "#document", activeElement: null,
  });
  const container = Object.assign(new DomTarget(), {
    nodeType: 1, nodeName: "DIV", tagName: "DIV", namespaceURI: "http://www.w3.org/1999/xhtml", ownerDocument: document,
  });
  const window = Object.assign(new EventTarget(), { PointerEvent: Event, HTMLIFrameElement: class {}, document });
  Object.assign(globalThis, { window, document, IS_REACT_ACT_ENVIRONMENT: true });
  const root = createRoot(container as unknown as Element);
  return {
    document, window, chartContainerRef: { current: container as unknown as HTMLElement },
    render: (component: () => null) => act(async () => root.render(createElement(component))),
    unmount: () => act(async () => root.unmount()),
  };
}

function touch(target: EventTarget, type: string, pointerId: number) {
  target.dispatchEvent(Object.assign(new Event(type, { cancelable: true }), {
    pointerType: "touch", pointerId, clientX: 10 * pointerId, clientY: 20,
  }));
}

test("switching to the highlighter uses an independent wide marker and restores the pen", async () => {
  const host = mount();
  let tools!: ReturnType<typeof useDrawingToolState>;
  function Tools() {
    const state = useDrawingToolState();
    useLayoutEffect(() => { tools = state; }, [state]);
    return null;
  }
  await host.render(Tools);
  try {
    await act(async () => tools.actions.setDrawingTool("pen"));
    await act(async () => { tools.actions.setPenColor("#123456"); tools.actions.setPenSize(4); });
    await act(async () => tools.actions.setDrawingTool("highlighter"));
    assert.deepEqual([tools.view.penColor, tools.view.penSize], ["#ffda38", 20]);
    await act(async () => { tools.actions.setPenColor("#ff00aa"); tools.actions.setPenSize(32); });
    await act(async () => tools.actions.setDrawingTool("pen"));
    assert.deepEqual([tools.view.penColor, tools.view.penSize], ["#123456", 4]);
    await act(async () => tools.actions.setDrawingTool("highlighter"));
    assert.deepEqual([tools.view.penColor, tools.view.penSize], ["#ff00aa", 32]);
  } finally { await host.unmount(); }
});

test("a pen stroke keeps its pointer through a rerender and unrelated document touches", async () => {
  const host = mount();
  const calls: string[] = [];
  function Pen() {
    useDrawingPointerEvents({
      chartContainerRef: host.chartContainerRef,
      handleMouseDown: event => { event.preventDefault(); calls.push("start"); },
      handleMouseMove: () => calls.push("move"),
      handleMouseUp: () => calls.push("end"),
      handlePointerCancel: () => calls.push("cancel"),
      handleMouseLeave: () => calls.push("leave"),
      handleWindowBlur: () => calls.push("blur"),
      handleDblClick() {}, handleContextMenu() {},
    });
    return null;
  }
  await host.render(Pen);
  try {
    touch(host.chartContainerRef.current, "pointerdown", 1);
    await host.render(Pen);
    touch(host.document, "pointermove", 2);
    touch(host.document, "pointerup", 2);
    touch(host.chartContainerRef.current, "pointerdown", 3);
    touch(host.document, "pointercancel", 3);
    touch(host.chartContainerRef.current, "pointerleave", 3);
    touch(host.document, "pointermove", 1);
    touch(host.document, "pointerup", 1);
    assert.deepEqual(calls, ["start", "move", "end"]);
    touch(host.chartContainerRef.current, "pointerdown", 4);
    host.window.dispatchEvent(new Event("blur"));
    touch(host.chartContainerRef.current, "pointerdown", 5);
    touch(host.document, "pointercancel", 5);
    assert.deepEqual(calls.slice(3), ["start", "blur", "start", "cancel"]);
  } finally { await host.unmount(); }
});

async function mountGroup() {
  const host = mount();
  const drawings: SavedDrawing[] = ["visible", "hidden", "filtered"].map(id => ({
    id, groupId: "grp_three", type: "line", lineType: "line-segment",
    dataPoints: [{ time: 100, price: 50 }, { time: 200, price: 70 }],
    ...(id === "hidden" ? { hidden: true } : {}),
    ...(id === "filtered" ? { visibleIntervals: ["1d"] } : {}),
  }));
  const document = importSavedDrawings("test", drawings);
  assert.ok(document);
  const drawn: string[] = [];
  const commits: string[][] = [];
  const frames: FrameRequestCallback[] = [];
  globalThis.requestAnimationFrame = callback => frames.push(callback);
  const deps: DrawingMultiSelectionDeps = {
    enabled: true, interval: "1h",
    getDocument: () => document,
    getSavedDrawing: id => drawings.find(item => item.id === id) ?? null,
    selectPrimitive() {}, deselectAll() {}, invalidateScene() {}, requestRender() {},
    getScreenBox: () => null, snapEnabled: () => false, isTextEditing: () => false,
    selectionColor: "#000", prepareMutation: () => true,
    moveContext: () => ({
      dataToScreen: point => ({ x: Number(point.time), y: point.price }),
      screenToData: (x, y) => ({ time: x, price: y }),
      screenToDrawingData: (x, y) => ({ time: x, price: y }),
    }),
    draftDecorations: saved => { drawn.push(saved.id!); return []; },
    persist: commands => {
      commits.push(commands.flatMap(c => c.type === "move" ? [c.id] : []));
      return { committed: true };
    },
  };
  const ref = { current: deps };
  let actions!: ReturnType<typeof useDrawingMultiSelection>["actions"];
  function Group() {
    const group = useDrawingMultiSelection(ref, false).actions;
    useLayoutEffect(() => { actions = group; }, [group]);
    useDrawingPointerEvents({
      chartContainerRef: host.chartContainerRef,
      handleMouseDown: event => {
        if (actions.pointerDown("visible", { x: 0, y: 0 }, false, true)) event.preventDefault();
      },
      handleMouseMove: () => actions.pointerMove({ x: 20, y: 30 }, true),
      handleMouseUp: () => actions.pointerUp(),
      handlePointerCancel: () => actions.cancelDrag(),
      handleMouseLeave() {}, handleDblClick() {}, handleContextMenu() {},
    });
    return null;
  }
  await host.render(Group);
  await act(async () => touch(host.chartContainerRef.current, "pointerdown", 7));
  touch(host.document, "pointermove", 7);
  return { host, actions, drawn, commits, frames };
}

test("a second finger outside the chart cannot commit or cancel a group drag", async () => {
  const { host, actions, commits } = await mountGroup();
  try {
    touch(host.document, "pointerup", 8);
    touch(host.document, "pointercancel", 9);
    assert.equal(actions.isDragging(), true);
    assert.deepEqual(commits, []);
    touch(host.document, "pointerup", 7);
    assert.deepEqual(commits, [["visible", "hidden", "filtered"]]);
  } finally { await host.unmount(); }
});

test("group drag and paint handoff move hidden members without revealing them", async () => {
  const { host, actions, drawn, commits, frames } = await mountGroup();
  try {
    actions.decorations();
    touch(host.document, "pointerup", 7);
    actions.decorations();
    assert.deepEqual(drawn, ["visible", "visible"]);
    assert.deepEqual(commits, [["visible", "hidden", "filtered"]]);
    while (frames.length) frames.shift()!(0);
    actions.decorations();
    assert.equal(drawn.length, 2);
  } finally { await host.unmount(); }
});

test("a pending toolbar click cannot disarm the next tool or fire after unmount", async t => {
  const host = mount();
  const changes: (DrawingToolId | null)[] = [];
  let tool: DrawingToolId = "line-segment";
  let toolbar!: ReturnType<typeof useDrawingToolbarController>;
  function Toolbar() {
    const controller = useDrawingToolbarController({ activeTool: tool, onToolChange: next => changes.push(next) });
    useLayoutEffect(() => { toolbar = controller; }, [controller]);
    return null;
  }
  const click = { detail: 1 } as React.MouseEvent<HTMLButtonElement>;
  t.mock.timers.enable({ apis: ["setTimeout"] });
  await host.render(Toolbar);
  try {
    toolbar.handleLineClick(click);
    await act(async () => toolbar.handleFreehandClick(click));
    tool = "pen";
    await host.render(Toolbar);
    await act(async () => t.mock.timers.tick(201));
    assert.deepEqual(changes, ["pen"]);
    toolbar.handleFreehandClick(click);
    await act(async () => t.mock.timers.tick(201));
    assert.deepEqual(changes, ["pen", null]);
    tool = "anchored-vwap";
    await host.render(Toolbar);
    toolbar.calculatedGroup.onClick(click);
    tool = "fib-extension";
    await host.render(Toolbar);
    await act(async () => t.mock.timers.tick(201));
    assert.deepEqual(changes, ["pen", null]);
    tool = "pen";
    await host.render(Toolbar);
    toolbar.handleFreehandClick(click);
  } finally { await host.unmount(); }
  t.mock.timers.tick(201);
  assert.deepEqual(changes, ["pen", null]);
});
