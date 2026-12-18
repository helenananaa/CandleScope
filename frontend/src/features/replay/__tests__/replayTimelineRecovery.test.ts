import assert from "node:assert/strict";
import test, { type TestContext } from "node:test";
import { act, createElement, useLayoutEffect } from "react";
import { createRoot } from "react-dom/client";

import { partialMock } from "../../../test/testHelpers.js";
import { SeriesWindowStore } from "../../market-data/window/seriesWindowStore.js";
import { ReplayChartProjection } from "../replayChartProjection.js";
import type { ReplayDisplayProjectionResponse } from "../replayDisplayProjection.js";
import { ReplayReviewHistory } from "../replayReviewHistory.js";
import type { ReplayHistorySource } from "../replayHistoryProvider.js";
import { ReplayTrainingRunStream } from "../replayTrainingRunStream.js";
import { defaultReplayV2Api as api } from "../replayV2Api.js";
import { useReplayHistoryRuntime } from "../useReplayHistoryRuntime.js";
import { useReplayIntegrityRuntime } from "../useReplayIntegrityRuntime.js";
import type { ReplayRuntime, ReplayRuntimeLifecycle } from "../useReplayRuntime.js";
import { useReplayViewerRuntime, type ReplayViewerRuntime } from "../useReplayViewerRuntime.js";

const epoch = `sha256:${"a".repeat(64)}` as const;
const identity = { exchange: "binance", market_type: "spot", source_kind: "BAR" as const,
  base_interval: "1m", display_interval: "5m", symbol: "BTCUSDT" };
const view = { run_id: "run", selected_track_id: "first", display_interval: "5m", semantic_view_revision: 1 };
const wait = (ms = 15) => new Promise<void>(resolve => setTimeout(resolve, ms));
function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (cause: Error) => void;
  const promise = new Promise<T>((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
}

function timeline() {
  const source = new SeriesWindowStore({ seriesKey: "replay-test", intervalSeconds: 60 });
  const target = new SeriesWindowStore({ seriesKey: "replay-display", intervalSeconds: 300 });
  const store = partialMock<ReplayRuntime["store"]>({
    state: "PAUSED", sessionId: "adapter", virtualTimeMs: 659999, replayStartMs: 600000,
    revision: 1, sourceSequence: 1, generation: 1, hasAuthoritativeSnapshot: true, dataEpoch: epoch,
    connectionState: "connected", sessionConfig: partialMock<NonNullable<ReplayRuntime["store"]["sessionConfig"]>>({
      ...identity, source_kind: "bar",
    }),
  });
  const runtime: ReplayRuntime = partialMock<ReplayRuntime>({ store, pendingCommand: null,
    replayStore: partialMock<ReplayRuntime["replayStore"]>({ seriesStore: source, getAuthoritySnapshot: () => runtime.store }),
  });
  const viewer = partialMock<ReplayViewerRuntime>({ seriesStore: target, controlPending: null,
    actions: partialMock<ReplayViewerRuntime["actions"]>({}),
    viewerState: partialMock<NonNullable<ReplayViewerRuntime["viewerState"]>>(view),
  });
  return { runtime, viewer, source, target, advance() {
    Object.assign(runtime, { store: { ...runtime.store, virtualTimeMs: 719999, revision: 2, sourceSequence: 2 } });
  } };
}

function projection(boundary: number): ReplayDisplayProjectionResponse {
  return { protocol: "replay.v3", schema_version: "replay.display-projection.v1",
    session_id: "adapter", track_id: "first", run_id: "run", display_interval: "5m",
    identity, data_epoch: epoch, projection_epoch: epoch, revealed_boundary_ms: boundary,
    history_before_ms: 600000, has_more: true, bars: [{
      open_time_ms: 600000, close_time_ms: 899999, open: "10", high: "14", low: "9",
      close: boundary === 659999 ? "11" : "12", volume: "1", quote_volume: null, trades: null,
      taker_buy_base: null, taker_buy_quote: null, first_base_open_ms: 600000,
      last_base_open_ms: boundary - 59999, component_count: (boundary + 1 - 600000) / 60000,
      expected_components: 5, is_closed: false, synthetic: false,
    }] };
}

async function mount<T>(context: TestContext, useProbe: () => T) {
  const globals = globalThis as Record<string, unknown>;
  const saved = new Map<string, unknown>();
  for (const [key, value] of Object.entries({ window: globalThis, HTMLIFrameElement: class {},
    IS_REACT_ACT_ENVIRONMENT: true })) {
    saved.set(key, globals[key]);
    globals[key] = value;
  }
  const noop = () => {};
  const document: Record<string, unknown> = { nodeType: 9, nodeName: "#document", activeElement: null,
    addEventListener: noop, removeEventListener: noop };
  const container = { nodeType: 1, nodeName: "DIV", tagName: "DIV", namespaceURI: "http://www.w3.org/1999/xhtml",
    ownerDocument: document, addEventListener: noop, removeEventListener: noop };
  document.documentElement = document.body = container;
  const root = createRoot(container as unknown as Element);
  let current!: T;
  function Probe() {
    const value = useProbe();
    useLayoutEffect(() => { current = value; });
    return null;
  }
  context.after(async () => {
    await act(async () => { root.unmount(); });
    for (const [key, value] of saved) {
      if (value === undefined) delete globals[key];
      else globals[key] = value;
    }
  });
  const render = () => act(async () => { root.render(createElement(Probe)); });
  await render();
  return { get current() { return current; }, render };
}

test("selecting a track survives one failed post-commit refresh", async context => {
  const { runtime } = timeline();
  const selected = { ...view, semantic_view_revision: 2, selected_track_id: "second" };
  const tracks = [{ track_id: "second", adapter_session_id: "adapter-b", cursor: null }];
  const switched: string[] = [];
  let reads = 0;
  context.mock.method(ReplayTrainingRunStream.prototype, "start", () => {});
  context.mock.method(api, "viewerBySession", async () => ({ viewer_state: view }));
  context.mock.method(api, "tracksBySession", async () => ({ run_id: "run", viewer_state: view, tracks }));
  context.mock.method(api, "periodSummaryStatusRun", async () => ({}));
  context.mock.method(api, "commandRun", async () => ({ run_id: "run", viewer_state: selected, session_id: "adapter-b" }));
  context.mock.method(api, "tracksRun", async () => {
    if (++reads === 1) throw new Error("lost track refresh");
    return { run_id: "run", viewer_state: selected, tracks };
  });
  const host = await mount(context, () => useReplayViewerRuntime(runtime, { controllerOnly: true, runId: "run",
    onSelectedSessionChange: id => switched.push(id) }));
  await act(async () => { await host.current.actions.selectTrack("second"); });
  assert.deepEqual(switched, ["adapter-b"]);
  assert.equal(host.current.viewerPending, false);
  assert.equal(host.current.error, null);
});

test("review reads the closed prefix before the server's partially revealed bucket", async () => {
  const { target } = timeline();
  const provider = partialMock<ReplayHistorySource>({ identity, sessionId: "adapter", trackId: "first",
    cancel() {}, async loadBefore({ beforeMs, revealedBoundaryMs }) {
      assert.equal(beforeMs, 600000);
      assert.equal(revealedBoundaryMs, 659999);
      return partialMock<Awaited<ReturnType<ReplayHistorySource["loadBefore"]>>>({
        bars: [], excluded_ranges: [], next_before_ms: beforeMs, has_more: false, identity, session_id: "adapter",
        track_id: "first", data_epoch: epoch, revealed_boundary_ms: revealedBoundaryMs,
      });
    } });
  const history = new ReplayReviewHistory(target, provider, epoch, 659999, () => {},
    async () => projection(659999));
  try {
    await history.initialize("review");
    assert.equal(target.last()?.close, 11);
  } finally { history.cancel(); }
});

test("a paused step catches up without waiting for the older coarse request", async () => {
  const { runtime, source, advance } = timeline();
  const listeners = new Set<() => void>();
  const lifecycle = { store: { seriesStore: source }, getSnapshot: () => runtime,
    subscribe: (listener: () => void) => { listeners.add(listener); return () => listeners.delete(listener); },
  } as unknown as ReplayRuntimeLifecycle;
  const base = new ReplayChartProjection(lifecycle, "first", "1m");
  const releaseBase = base.retain();
  const slow = deferred<ReplayDisplayProjectionResponse>();
  const cell = new ReplayChartProjection(lifecycle, "first", "5m", {
    displayProjectionBySession: async (_, request) => request.revealedBoundaryMs === 659999
      ? slow.promise : projection(request.revealedBoundaryMs),
  });
  const release = cell.retain();
  try {
    advance();
    listeners.forEach(notify => notify());
    await wait(50);
    assert.equal(base.getSnapshot().boundaryMs, 719999);
    assert.equal(cell.getSnapshot().boundaryMs, base.getSnapshot().boundaryMs);
    slow.reject(new Error("older read failed"));
    await wait();
    assert.equal(cell.getSnapshot().boundaryMs, 719999);
    assert.equal(cell.seriesStore.last()?.close, 12);
  } finally { release(); releaseBase(); }
});

test("restore latest re-reads when the clock steps during a coarse fetch", async context => {
  const { runtime, viewer, target, advance } = timeline();
  target.replace([{ time: 0, open: 1, high: 1, low: 1, close: 1, volume: 1 }], {}, { rightEdgeCurrent: false });
  const slow = deferred<ReplayDisplayProjectionResponse>();
  context.mock.method(api, "displayProjectionBySession", async (_id: string, request: { revealedBoundaryMs: number }) =>
    request.revealedBoundaryMs === 659999 ? slow.promise : projection(request.revealedBoundaryMs));
  const host = await mount(context, () => useReplayHistoryRuntime(runtime, viewer));
  let pending!: Promise<boolean>;
  await act(async () => { pending = host.current.restoreLatestWindow(); });
  advance();
  await host.render();
  await act(async () => { slow.resolve(projection(659999)); assert.equal(await pending, true); });
  assert.equal(target.last()?.close, 12);
});

function mockEvidence(context: TestContext) {
  let label = "initial";
  context.mock.method(api, "integrityRun", async () => ({ run_id: "run", public_time: { label } }));
  context.mock.method(api, "rulesRun", async () => ({ current: true }));
  context.mock.method(api, "equityRun", async () => ({}));
  context.mock.method(api, "currentDrawingRun", async () => ({ run_id: "run", budget: {} }));
  return () => { label = "after step"; };
}

test("a transient final report failure cannot discard integrity, rules and drawings", async context => {
  const { runtime, viewer } = timeline();
  Object.assign(runtime, { store: { ...runtime.store, state: "ENDED" } });
  mockEvidence(context);
  let reads = 0;
  context.mock.method(api, "reportRun", async () => {
    if (++reads === 1) throw new Error("report not committed");
    return { run_id: "run" };
  });
  const host = await mount(context, () => useReplayIntegrityRuntime(runtime, viewer, false));
  await act(async () => { await wait(1050); });
  assert.ok(host.current.report);
  assert.ok(host.current.integrity && host.current.rules && host.current.drawingLoaded);
});

test("opening the paused drawer refreshes the committed replay clock", async context => {
  const { runtime, viewer, advance } = timeline();
  const update = mockEvidence(context);
  let visible = false;
  const host = await mount(context, () => useReplayIntegrityRuntime(runtime, viewer, visible));
  advance(); update();
  await host.render();
  visible = true;
  await host.render();
  await act(async () => { await wait(90); });
  assert.equal(host.current.integrity?.public_time.label, "after step");
});

test("closing review fences late playback controls", async context => {
  const { runtime, viewer } = timeline();
  mockEvidence(context);
  const session = { review_id: "review", original_state_hash: epoch, cursor_revision: 1,
    playback_state: "PLAYING", playback_rate: "8", projection: { rules: {} }, budget: {} };
  const slow = deferred<typeof session>();
  context.mock.method(api, "reviewRun", async () => session);
  const controls = context.mock.method(api, "controlReviewRun", () => slow.promise);
  const host = await mount(context, () => useReplayIntegrityRuntime(runtime, viewer, false));
  await act(async () => { await host.current.actions.startReview(); });
  await act(async () => { await wait(160); });
  assert.equal(controls.mock.callCount(), 1);
  await act(async () => { host.current.actions.closeReview(); });
  await act(async () => { slow.resolve(session); await slow.promise; });
  assert.equal(host.current.review, null);
  assert.equal(host.current.operation, null);
});

test("a paused coarse chart retries a step ahead of the durable projection", async () => {
  const { runtime, source } = timeline();
  const lifecycle = { store: { seriesStore: source }, getSnapshot: () => runtime,
    subscribe: () => () => {} } as unknown as ReplayRuntimeLifecycle;
  let reads = 0;
  const cell = new ReplayChartProjection(lifecycle, "first", "5m", {
    displayProjectionBySession: async (_, request) => {
      if (++reads === 1) throw Object.assign(new Error("commit pending"), { code: "HISTORY_BOUNDARY_AHEAD" });
      return projection(request.revealedBoundaryMs);
    },
  });
  const release = cell.retain();
  try {
    await wait(160);
    assert.equal(cell.getSnapshot().boundaryMs, 659999);
    assert.equal(reads, 2);
    assert.equal(cell.getSnapshot().error, null);
  } finally { release(); }
});
