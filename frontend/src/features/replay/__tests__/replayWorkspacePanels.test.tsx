import assert from "node:assert/strict";
import test, { type TestContext } from "node:test";
import React, { act, Children, isValidElement, type ReactNode } from "react";
import { createRoot } from "react-dom/client";
import { createDefaultChartWorkspaceRecord } from "../../chart-workspace/chartWorkspaceLibrary.js";
import { chartCellDrawingScopeBase } from "../../chart-workspace/chartWorkspaceDrawingLink.js";
import { drawingDocumentSessionRegistry as registry } from "../../drawings/core/drawingDocumentStore.js";
import { importSavedDrawings } from "../../drawings/core/drawingCodec.js";
import { createDrawingDocument } from "../../drawings/core/drawingDocument.js";
import { replayReviewDrawingRecord } from "../replayReviewDrawing.js";
import { useReplayWorkspaceDrawings } from "../useReplayWorkspaceDrawings.js";
import { defaultReplayV2Api } from "../replayV2Api.js";
import { useReplayIndicatorSample } from "../useReplaySharedIndicatorRuntime.js";
import { useReplayTradeFlow } from "../useReplayTradeFlow.js";
import type { ReplayTradeFlowPage } from "../replayTradeFlow.js";
import ReplayControlBar, { type ReplayPlayback } from "../components/ReplayControlBar.js";
import { ReplayMarketDataDock, ReplayPaperTradingDock } from "../components/ReplayRightRail.js";
import ReplayIntegrityReviewPanel from "../components/ReplayIntegrityReviewPanel.js";
import type { ReplayIntegrityRuntime } from "../useReplayIntegrityRuntime.js";
import type { ReplayRuntime } from "../useReplayRuntime.js";
import type { ReplayViewerRuntime } from "../useReplayViewerRuntime.js";

// Let React own state, effects and cleanup. The probe returns no host nodes.
function probe<T>(context: TestContext, render: () => T) {
  const globals = globalThis as Record<string, unknown>;
  const cleanup: (() => void)[] = [];
  for (const [name, value] of Object.entries({ React, window: globalThis, HTMLIFrameElement: class {}, IS_REACT_ACT_ENVIRONMENT: true })) {
    const saved = globals[name];
    globals[name] = value;
    cleanup.push(() => { if (saved === undefined) delete globals[name]; else globals[name] = saved; });
  }
  const noop = () => {};
  const doc: Record<string, unknown> = { nodeType: 9, nodeName: "#document", activeElement: null,
    addEventListener: noop, removeEventListener: noop };
  const container = { nodeType: 1, nodeName: "DIV", tagName: "DIV", namespaceURI: "http://www.w3.org/1999/xhtml",
    ownerDocument: doc, addEventListener: noop, removeEventListener: noop };
  doc.documentElement = doc.body = container;
  const root = createRoot(container as unknown as Element);
  let value: T;
  function Probe() { value = render(); return null; }
  context.after(async () => { await act(async () => root.unmount()); cleanup.forEach(restore => restore()); });
  return { render: () => act(async () => root.render(<Probe />)), read: () => value };
}

interface ElementProps {
  children?: ReactNode;
  value?: string;
  maxLength?: number;
  onClick?: () => void;
  onSubmit?: (event: { preventDefault(): void }) => void;
  onChange?: (event: { target: { value: string } }) => void;
  "data-replay-field"?: string;
  "data-side"?: string;
  "data-replay-action"?: string;
}
function elements(node: ReactNode): ElementProps[] {
  return Children.toArray(node).flatMap(child => isValidElement<ElementProps>(child)
    ? [child.props, ...elements(child.props.children)] : []);
}

const runtime = { clientInstanceId: "owner", pendingCommand: null, store: {
  state: "PAUSED", connectionState: "connected", controllerClientId: "owner",
  sessionConfig: { base_interval: "1m", market_type: "futures", symbol: "BTCUSDT", max_leverage: "1" }, revision: 1, virtualTimeMs: 1000, sourceSequence: 1,
} } as unknown as ReplayRuntime;

test("a fresh capacity check cannot enlarge the quantity shown at click time", async context => {
  let maximum = "10";
  let mark = "100";
  let submitted: string | undefined;
  let capacityRead = false;
  const actions = {
    orderCapacity: async () => {
      capacityRead = true;
      return { max_quantity: maximum, reference_price: mark };
    },
    previewOrder: async (order: unknown) => ({ order, trade_plan: null, cursor: {
      revision: 1, virtual_time_ms: 1000, source_sequence: 1,
    } }),
    submitTrade: async (_type: string, payload: { quantity: string }) => { submitted = payload.quantity; },
  };
  const panel = probe(context, () => ReplayPaperTradingDock({ runtime, viewer: {
    viewerState: { selected_track_id: "btc" }, viewerPending: false, controlPending: null, actions,
    marketTracks: { portfolio: { positions: [], available_equity: "1000" }, tracks: [{ track_id: "btc", symbol: "BTCUSDT", public_price: mark }] },
  } as unknown as ReplayViewerRuntime }));
  await panel.render();
  await act(async () => {
    for (let i = 0; i < 100 && !capacityRead; i++) await new Promise(resolve => setTimeout(resolve, 20));
  });
  const controls = () => elements(panel.read());
  await act(async () => controls().find(p => Array.isArray(p.children) && p.children[0] === 50)?.onClick?.());
  mark = "200";
  maximum = "8";
  await panel.render();
  const shown = controls().find(p => p["data-replay-field"] === "order-quantity")?.value;
  assert.equal(Number(shown), 2.5);
  await act(async () => controls().find(p => p["data-replay-action"] === "place-order" && p["data-side"] === "BUY")!.onClick!());
  assert.equal(submitted, shown);
  submitted = undefined;
  maximum = "1";
  await act(async () => controls().find(p => p["data-replay-action"] === "place-order" && p["data-side"] === "BUY")!.onClick!());
  assert.equal(submitted, undefined, "a smaller fresh capacity must reject the displayed quantity");
});

test("a marker save acknowledges only its submitted edit", async context => {
  let resolve!: () => void;
  const pending = new Promise<void>(done => { resolve = done; });
  const integrityRuntime = { integrity: { public_time: { label: "now" }, integrity_mode: "PRACTICE", allowed_mutations: [], mutations: [] },
    operation: null, budget: null, forked: null, rules: null, report: null, review: null, error: null,
    actions: { addMarker: () => pending } } as unknown as ReplayIntegrityRuntime;
  const panel = probe(context, () => ReplayIntegrityReviewPanel({ runtime, integrityRuntime }));
  await panel.render();
  const controls = () => elements(panel.read());
  const field = () => controls().find(p => p.maxLength === 500)!;
  await act(async () => field().onChange!({ target: { value: "first" } }));
  const form = controls().find(p => p.onSubmit && elements(p.children).some(c => c.maxLength === 500))!;
  await act(async () => form.onSubmit!({ preventDefault() {} }));
  await act(async () => field().onChange!({ target: { value: "next" } }));
  await act(async () => resolve());
  assert.equal(field().value, "next");
  await act(async () => controls().find(p => p.onSubmit && elements(p.children).some(c => c.maxLength === 500))!
    .onSubmit!({ preventDefault() {} }));
  assert.equal(field().value, "");
});

test("a server page ahead of the chart cannot reveal future prints or delta", async context => {
  const page = { continuity: { data_epoch: "epoch", after_sequence: 0 }, next_cursor: { source_sequence: 2, data_epoch: "epoch" },
    tape: [{ source_sequence: 1, cvd_delta: "0.25" }, { source_sequence: 2, cvd_delta: "-4" }],
    page_flow: { delta: "-3.75" }, fidelity: "AGGREGATE_TRADE_NOT_RAW_TRADE" } as unknown as ReplayTradeFlowPage;
  context.mock.method(defaultReplayV2Api, "tradeFlowRun", async () => page);
  let revealedSequence = 1;
  const panel = probe(context, () => useReplayTradeFlow({ runId: "run", trackId: "btc", sourceKind: "agg_trade", revealedSequence }));
  await panel.render();
  assert.deepEqual(panel.read().tape.map(item => item.source_sequence), [1]);
  assert.equal(panel.read().cvd, "0.25");
  assert.equal(panel.read().pageDelta, "0.25");
  revealedSequence = 0;
  await panel.render();
  assert.deepEqual(panel.read().tape, []);
  assert.equal(panel.read().cvd, "0");
});

for (const filtered of [false, true]) {
  test("local drawings survive reopening " + (filtered ? "a filtered run revision" : "older evidence"), async context => {
    const run = filtered ? "local-filtered" : "local-newer";
    const workspace = createDefaultChartWorkspaceRecord();
    const cell = Object.keys(workspace.document.cells)[0]!;
    const scope = chartCellDrawingScopeBase("replay:" + run + ":" + workspace.id, workspace.document, cell) + "__main";
    const store = registry.getStore(scope);
    const local = importSavedDrawings(scope, [{ type: "line", id: "local", lineType: "line-segment",
      dataPoints: [{ time: 100, price: 10 }, { time: 200, price: 20 }], color: "#f59e0b", lineWidth: 2 }])!;
    store.loadDocument(createDrawingDocument({ scopeKey: scope, documentRevision: 8, entities: local.entities }));
    registry.markLoaded(scope, store);
    const previous = replayReviewDrawingRecord(createDrawingDocument({ scopeKey: scope, documentRevision: filtered ? 8 : 6 }), run);
    let saved: unknown;
    const integrity = { drawingLoaded: true, currentDrawing: { document: { documentSchemaVersion: 2,
      scopeKey: "replay-run:" + run, charts: { [scope]: previous } } }, actions: { recordDrawing: async (doc: unknown) => { saved = doc; } } } as unknown as ReplayIntegrityRuntime;
    const panel = probe(context, () => useReplayWorkspaceDrawings(run, workspace.id, workspace.document, integrity));
    await panel.render();
    assert.equal(store.getSnapshot().documentRevision, 8);
    assert.ok(store.getSnapshot().entities.has("local"));
    await act(async () => {
      for (let i = 0; i < 100 && !saved; i++) await new Promise(resolve => setTimeout(resolve, 20));
    });
    assert.equal((saved as { charts: Record<string, { documentRevision: number }> }).charts[scope]?.documentRevision, 8);
  });
}

test("keyboard playback reads the toolbar's unsent choice including a manual-only basis", async context => {
  const playbackRef: { current: ReplayPlayback | null } = { current: null };
  const commands: unknown[] = [];
  const viewer = {
    viewerState: { run_id: "run", display_interval: "5m" },
    marketTracks: { portfolio: {}, tracks: [], global_clock: { basis: "BASE_BAR", rate: 2, state: "PAUSED",
      supported_bases: ["BASE_BAR", "DISPLAY_BAR", "SOURCE_EVENT"], playback_bases: ["BASE_BAR", "DISPLAY_BAR"] } },
    viewerPending: false, controlPending: null, actions: {
      submitControl: async (_type: string, payload: unknown) => { commands.push(payload); },
    },
  } as unknown as ReplayViewerRuntime;
  const panel = probe(context, () => ReplayControlBar({ runtime, viewer, playbackRef }));
  await panel.render();
  const control = (name: string) => elements(panel.read()).find(item => item["data-replay-action"] === name)!;
  await act(async () => control("advance-basis").onChange!({ target: { value: "DISPLAY_BAR" } }));
  assert.deepEqual(playbackRef.current, { basis: "DISPLAY_BAR", rate: 2 });
  await act(async () => control("play").onClick!());
  assert.deepEqual(commands, [playbackRef.current]);
  await act(async () => control("advance-basis").onChange!({ target: { value: "SOURCE_EVENT" } }));
  assert.deepEqual(playbackRef.current, { basis: "SOURCE_EVENT", rate: 2 });
});


test("a 5-minute projection cannot inherit the previous 1-minute Delta input while playing", async context => {
  const playing = { store: { state: "PLAYING", virtualTimeMs: 900000, sourceSequence: 10 } } as unknown as ReplayRuntime;
  function projection(close: number, openTime: number) {
    return { seriesStore: { version: 1, subscribe: () => () => {}, snapshot: () => [{
      time: openTime, open: 10, high: 20, low: 5, close, volume: 10,
      replayCloseTimeMs: 899999, replayLastBaseOpenMs: 840000, replayClosed: true,
    }] } } as unknown as ReplayViewerRuntime;
  }
  let viewer = projection(12, 840);
  let scope = "run|btc|1m";
  const seen: number[] = [];
  const panel = probe(context, () => {
    const sample = useReplayIndicatorSample(playing, viewer, scope);
    seen.push(Number(sample.indicatorBars[0]?.close));
    return sample;
  });
  await panel.render();
  assert.equal(seen.at(-1), 12);
  seen.length = 0;
  viewer = projection(18, 600);
  scope = "run|btc|5m";
  await panel.render();
  assert.ok(seen.length > 0 && seen.every(close => close === 18), JSON.stringify(seen));
});


test("the market dock requests only the chart's displayed sequence, including a rewind", async context => {
  const queries: unknown[] = [];
  context.mock.method(defaultReplayV2Api, "tradeFlowRun", async (_run: string, query: unknown) => {
    queries.push(query);
    return { continuity: { after_sequence: (query as { afterSequence: number }).afterSequence },
      next_cursor: { data_epoch: "a" }, tape: [] };
  });
  let observed: number | null = null;
  const panel = probe(context, () => ReplayMarketDataDock({
    runtime: { store: { sessionConfig: { source_kind: "agg_trade" }, sourceSequence: 900 } } as unknown as ReplayRuntime,
    viewer: { viewerState: { run_id: "run", selected_track_id: "btc" },
      tapeObservation: observed === null ? null : { sourceSequence: observed } } as unknown as ReplayViewerRuntime,
    indicatorStatus: { mode: "local", sourceBarCount: 0, disabledCapabilities: [] },
  }));
  await panel.render();
  assert.deepEqual(queries, []);
  observed = 250;
  await panel.render();
  assert.deepEqual(queries.at(-1), { trackId: "btc", afterSequence: 50, limit: 200 });
  observed = 10;
  await panel.render();
  assert.deepEqual(queries.at(-1), { trackId: "btc", afterSequence: 0, limit: 10 });
});
