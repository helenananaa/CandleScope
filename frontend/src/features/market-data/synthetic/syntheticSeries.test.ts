import assert from "node:assert/strict";
import test from "node:test";
import { adoptSynthetic, EMPTY_SYNTHETIC, syntheticRequest, type SyntheticRequest } from "./syntheticSeries.js";
import { SyntheticSeriesManager, type SyntheticSocket } from "./syntheticSeriesManager.js";
import { SyntheticChartBinding } from "./syntheticChartBinding.js";
import { BackendProjectionStore } from "../../chart-representation/backendProjectionStore.js";
import { SeriesWindowStore } from "../window/seriesWindowStore.js";
import { buildSeriesWindowKey } from "../window/seriesWindowKey.js";
import { backendSyntheticSourceFor } from "../../market-chart-platform/marketChartSurfaceModel.js";
import { createFrozenSnapshotSource, createRunResultSource } from "../../market-chart-platform/marketChartSourceRuntime.js";
import { replaySyntheticSource } from "../../replay/replaySyntheticSource.js";
import { capturedSyntheticSource } from "./capturedSyntheticSource.js";

const source = { exchange: "binance", marketType: "spot", symbol: "BTCUSDT", interval: "1m" };
const request = syntheticRequest(source, "renko", { mode: "traditional", boxSize: 2 }, 60, 120);
function row(ordinal: number, generation = "generation", close = 102 + ordinal * 2) {
  return { id: `series:${generation}:${ordinal}`, ordinal,
    time: { order: ordinal, sourceTime: 120, sourceOrdinal: ordinal },
    open: close - 2, high: close, low: close - 2, close,
    customValues: { renko: { direction: "up", boxSize: 2, source: "close", wickPolicy: "none" },
      chartProjection: { projectorId: "renko", sourceFromTime: 60, sourceToTime: 120, sourceOrdinal: ordinal, synthetic: true } } };
}
function snapshot(revision = 1, generation = "generation") {
  return { protocol: "candlescope.synthetic/1", type: "snapshot", series_id: "series",
    definition: { source: request.source, config: { ...request.config, algorithm: "close-source/2" }, anchor: 60, through: 120 },
    generation, revision, status: "ready", reason: null, from_index: 0, total: 3,
    rows: [row(0, generation), row(1, generation), row(2, generation)] };
}
class Socket implements SyntheticSocket {
  onopen: (() => void) | null = null;
  onmessage: ((event: { data: string }) => void) | null = null;
  onclose: (() => void) | null = null;
  onerror: (() => void) | null = null;
  sent: string[] = [];
  closed = false;
  send(value: string) { this.sent.push(value); }
  close() { this.closed = true; this.onclose?.(); }
  receive(value: unknown) { this.onmessage?.({ data: JSON.stringify(value) }); }
}

test("same-time bricks survive immutable admission and ordinal tail replacement", () => {
  const first = adoptSynthetic(EMPTY_SYNTHETIC, snapshot(), request);
  assert.equal(first.rows.length, 3);
  assert.equal(new Set(first.rows.map(item => item.time && typeof item.time === "object" ? item.time.sourceTime : item.time)).size, 1);
  const changed = { ...snapshot(2), type: "patch", from_index: 1, delete_count: 2, total: 2, rows: [row(1)] };
  const second = adoptSynthetic(first, changed, request);
  assert.deepEqual(second.rows.map(item => item.ordinal), [0, 1]);
  assert.equal(first.rows.length, 3);
  assert.ok(Object.isFrozen(second.rows[1]?.time));
  assert.throws(() => { (second.rows[0] as { close: number }).close = 0; }, TypeError);
});

test("rejects wrong identity, missing revisions and old-generation patches", () => {
  const first = adoptSynthetic(EMPTY_SYNTHETIC, snapshot(), request);
  const patch = { ...snapshot(2), type: "patch", from_index: 0, delete_count: 3 };
  assert.throws(() => adoptSynthetic(first, { ...patch, generation: "old" }, request), /snapshot/);
  assert.throws(() => adoptSynthetic(first, { ...patch, revision: 3 }, request), /snapshot/);
  assert.throws(() => adoptSynthetic(first, snapshot(2), { ...request, anchor: 0 }), /identity/);
  assert.throws(() => adoptSynthetic(first, { ...snapshot(2), rows: [row(2), row(1), row(0)] }, request), /order/);
  assert.equal(adoptSynthetic(first, snapshot(1), request), first);
});

test("shared transport, independent leases and late-frame fencing", () => {
  const sockets: Socket[] = [];
  const manager = new SyntheticSeriesManager(() => { const socket = new Socket(); sockets.push(socket); return socket; });
  const left = manager.acquire(request), right = manager.acquire(request);
  assert.equal(sockets.length, 1);
  sockets[0]!.onopen?.();
  assert.deepEqual(JSON.parse(sockets[0]!.sent[0]!), request);
  sockets[0]!.receive(snapshot());
  assert.equal(left.getSnapshot(), right.getSnapshot());
  left.release();
  assert.equal(sockets[0]!.closed, false);
  sockets[0]!.receive({ ...snapshot(2), type: "patch", from_index: 2, delete_count: 1, rows: [row(2, "generation", 110)] });
  assert.equal(right.getSnapshot().rows.at(-1)?.close, 110);
  right.release();
  assert.equal(sockets[0]!.closed, true);
  sockets[0]!.receive(snapshot(3));
  assert.equal(manager.diagnostics().sharedSeries, 0);
  manager.closeAll();
});

function page(from: number, to: number, total: number, revision = 1, generation = "generation") {
  return { ...snapshot(revision, generation), from_index: from, total,
    rows: Array.from({ length: to - from }, (_, index) => row(from + index, generation)),
    before: from || null };
}
/** Answers POST /synthetic/query from `pages` (keyed by `before`) and records each body. */
function pager(pages: (body: { before: number; generation: string }) => unknown) {
  const bodies: Array<{ before: number; generation: string; limit: number; complete_window: boolean }> = [];
  const fetcher: typeof fetch = async (url, options) => {
    assert.match(String(url), /\/synthetic\/query$/);
    const body = JSON.parse(String(options?.body)) as typeof bodies[number];
    bodies.push(body);
    const answer = pages(body);
    return answer instanceof Response ? answer : new Response(JSON.stringify(answer));
  };
  return { bodies, fetcher };
}
const settle = () => new Promise(resolve => setTimeout(resolve, 0));

test("the stream carries the newest page and older outputs join by ordinal cursor", async () => {
  assert.equal(request.limit, 2000);
  assert.equal(request.complete_window, false);
  const { bodies, fetcher } = pager(body => page(Math.max(0, body.before - 2), body.before, 6));
  const socket = new Socket(), manager = new SyntheticSeriesManager(() => socket, fetcher);
  const view = manager.acquire(request);
  socket.receive(page(3, 6, 6));
  assert.deepEqual(view.getSnapshot().rows.map(item => item.ordinal), [3, 4, 5]);
  view.loadOlder(); view.loadOlder();
  await settle();
  assert.equal(bodies.length, 1, "one page at a time");
  assert.equal(bodies[0]!.before, 3); assert.equal(bodies[0]!.generation, "generation");
  // Every brick shares source time 120: the seam is the ordinal, so none is lost or repeated.
  assert.deepEqual(view.getSnapshot().rows.map(item => item.ordinal), [1, 2, 3, 4, 5]);
  assert.equal(view.getSnapshot().from, 1);
  socket.receive({ ...snapshot(2), type: "patch", from_index: 5, delete_count: 1, total: 7, rows: [row(5), row(6)] });
  assert.deepEqual(view.getSnapshot().rows.map(item => item.ordinal), [1, 2, 3, 4, 5, 6]);
  view.loadOlder(); await settle();
  assert.equal(bodies.at(-1)!.before, 1);
  assert.equal(view.getSnapshot().from, 1, "a page cut at revision 1 never joins revision 2");
  assert.equal(manager.diagnostics().pagedSeries, 1);
  view.release(); manager.closeAll();
});

test("a page from a newer revision waits for the stream; a new generation restarts at its newest page", async () => {
  let revision = 2;
  const { bodies, fetcher } = pager(body => page(body.before - 1, body.before, 4, revision, body.generation));
  const socket = new Socket(), manager = new SyntheticSeriesManager(() => socket, fetcher);
  const view = manager.acquire(request);
  socket.receive(page(2, 4, 4));
  view.loadOlder(); await settle();
  assert.equal(view.getSnapshot().from, 2, "the backend is ahead of this stream");
  socket.receive({ ...snapshot(2), type: "patch", from_index: 3, delete_count: 1, total: 4, rows: [row(3)] });
  await settle();
  assert.equal(bodies.length, 2, "the page is fetched again once the patch lands");
  assert.deepEqual(view.getSnapshot().rows.map(item => item.ordinal), [1, 2, 3]);
  revision = 3;
  socket.receive(page(3, 4, 4, 3, "next"));
  assert.equal(view.getSnapshot().generation, "generation");
  assert.deepEqual(view.getSnapshot().rows.map(item => item.ordinal), [1, 2, 3],
    "a resync keeps showing the loaded range until the new generation covers it");
  for (let index = 0; index < 4; index++) await settle();
  assert.equal(view.getSnapshot().generation, "next");
  assert.equal(bodies.at(-1)!.generation, "next");
  // Equal-time bricks: the whole group at the shown source time comes back.
  assert.deepEqual(view.getSnapshot().rows.map(item => item.ordinal), [0, 1, 2, 3]);
  view.release(); manager.closeAll();
});

test("a new definition pages back to the chart's source time before it paints", async () => {
  const rowAt = (ordinal: number, sourceTime: number) => {
    const value = row(ordinal);
    return { ...value, time: { ...value.time, sourceTime } };
  };
  const timed = (from: number, to: number) => ({ ...snapshot(), from_index: from, total: 6,
    rows: Array.from({ length: to - from }, (_, index) => rowAt(from + index, 60 + from + index)) });
  const { bodies, fetcher } = pager(body => timed(Math.max(0, body.before - 2), body.before));
  const socket = new Socket(), manager = new SyntheticSeriesManager(() => socket, fetcher);
  const view = manager.acquire(request, { cover: 61 });
  socket.receive(timed(4, 6));
  assert.equal(view.getSnapshot().status, "preparing", "the newest page alone would move the chart");
  await settle(); await settle();
  assert.deepEqual(bodies.map(body => body.before), [4, 2]);
  assert.deepEqual(view.getSnapshot().rows.map(item => item.ordinal), [0, 1, 2, 3, 4, 5]);
  view.release(); manager.closeAll();
});

test("a refused page stops paging with its reason instead of retrying", async () => {
  const { bodies, fetcher } = pager(() => new Response(JSON.stringify({ detail: "synthetic consumer budget exceeded" }), { status: 409 }));
  const socket = new Socket(), manager = new SyntheticSeriesManager(() => socket, fetcher);
  const view = manager.acquire(request);
  socket.receive(page(2, 4, 4));
  view.loadOlder(); await settle(); await settle();
  view.loadOlder(); await settle();
  assert.equal(bodies.length, 1);
  assert.equal(view.getSnapshot().pageLimit, "synthetic consumer budget exceeded");
  assert.equal(view.getSnapshot().status, "ready");
  socket.receive(page(2, 4, 4, 2));
  await settle(); await settle();
  assert.equal(bodies.length, 2, "a new snapshot may page again");
  assert.equal(view.getSnapshot().revision, 2, "and publishes what it has when the page is refused again");
  assert.equal(view.getSnapshot().pageLimit, "synthetic consumer budget exceeded");
  view.release(); manager.closeAll();
});

function pfSnapshot(anchor: number, through: number, generation: string, close = 112) {
  const definition = syntheticRequest(source, "point-and-figure", { boxSize: 2 }, anchor, through);
  const column = row(0, generation, close);
  return { ...snapshot(1, generation), total: 1,
    definition: { ...snapshot().definition, config: { ...definition.config, algorithm: "close-source/2" }, anchor, through },
    rows: [{ ...column, time: { ...column.time, sourceTime: through }, customValues: {
      chartProjection: { ...column.customValues.chartProjection, sourceFromTime: anchor, sourceToTime: through,
        projectorId: "point-and-figure" },
      pointAndFigure: { direction: "x", source: "close", boxSize: 2, reversalAmount: 3 },
    } }],
  };
}

const bar = (time: number) => ({ time, open: 110, high: 112, low: 110, close: 112 });

test("P&F holds the last painted generation across overlapping prepends and discards late responses", () => {
  const sockets: Socket[] = [];
  const manager = new SyntheticSeriesManager(() => { const socket = new Socket(); sockets.push(socket); return socket; });
  const reader = new SeriesWindowStore({ seriesKey: buildSeriesWindowKey(source) });
  reader.replace([bar(180), bar(240)]);
  const binding = new SyntheticChartBinding(manager, source, reader, "point-and-figure", { boxSize: 2 });
  binding.start();
  const projection = new BackendProjectionStore(binding);
  sockets[0]!.receive(pfSnapshot(180, 240, "old"));
  projection.reset(reader.snapshot());
  const oldKey = projection.configurationKey;
  const display = () => {
    projection.applySourceDelta({ type: "replace" }, reader.snapshot());
    return projection.displaySnapshot().map(r => r.close);
  };
  assert.deepEqual(display(), [112]);
  reader.applyRange([bar(120)]);
  assert.equal(sockets[0]!.closed, true);
  assert.deepEqual(display(), [112]);
  assert.equal(projection.configurationKey, oldKey);
  assert.equal(binding.request()?.anchor, 120);
  assert.equal(binding.snapshot().rows.length, 0, "the new backend request owns no old outputs");
  assert.equal(binding.status(), "loading-older");
  reader.applyRange([bar(60)]);
  sockets[1]!.receive(pfSnapshot(120, 240, "obsolete", 114));
  assert.deepEqual(display(), [112]);
  assert.equal(manager.diagnostics().sharedSeries, 1);
  sockets[2]!.receive(pfSnapshot(60, 240, "new", 116));
  assert.deepEqual(display(), [116]);
  assert.notEqual(projection.configurationKey, oldKey);
  assert.equal(binding.status(), "ready");
  reader.applyRange([bar(0)]);
  assert.deepEqual(display(), [116]);
  sockets[3]!.receive({ ...pfSnapshot(0, 240, "empty"), rows: [], total: 0 });
  assert.deepEqual(display(), [], "a ready empty result replaces the prior columns");
  binding.close();
  assert.equal(manager.diagnostics().sharedSeries, 0);
});

test("P&F history survives right trimming and transient resync without hiding a broken connection", async () => {
  const sockets: Socket[] = [];
  const manager = new SyntheticSeriesManager(() => { const socket = new Socket(); sockets.push(socket); return socket; });
  const reader = new SeriesWindowStore({ seriesKey: buildSeriesWindowKey(source), maxBars: 3 });
  reader.replace([bar(120), bar(180), bar(240)]);
  const binding = new SyntheticChartBinding(manager, source, reader, "point-and-figure", { boxSize: 2 });
  binding.start();
  try {
    sockets[0]!.receive(pfSnapshot(120, 240, "old"));
    reader.applyRange([bar(60)]);
    assert.ok(reader.rightTruncated);
    sockets[1]!.receive({ ...pfSnapshot(60, 180, "retry"), status: "stale",
      reason: "source snapshot changed", rows: [], total: 0 });
    assert.equal(binding.status(), "loading-older");
    assert.equal(binding.snapshot().status, "stale");
    assert.equal(binding.rows().length, 1);
    await new Promise(resolve => setTimeout(resolve, 550));
    sockets[2]!.close();
    assert.equal(binding.status(), "stale");
    assert.equal(binding.rows().length, 1);
    reader.clear();
    assert.deepEqual(binding.rows(), []);
    assert.equal(binding.status(), "preparing");
  } finally { binding.close(); manager.closeAll(); }
});

test("a shared ready tail cannot replace a P&F viewport still waiting for its older page", async () => {
  const sockets: Socket[] = [];
  const full = pfSnapshot(60, 240, "full", 118);
  const head = full.rows[0]!;
  const older = { ...head, time: { ...head.time, sourceTime: 120 } };
  const tail = { ...head, ordinal: 1, id: "series:full:1", time: { ...head.time, order: 1 } };
  const { fetcher } = pager(() => ({ ...full, total: 2, rows: [older] }));
  const manager = new SyntheticSeriesManager(() => { const socket = new Socket(); sockets.push(socket); return socket; }, fetcher);
  const other = manager.acquire(syntheticRequest(source, "point-and-figure", { boxSize: 2 }, 60, 240));
  sockets[0]!.receive({ ...full, total: 2, from_index: 1, rows: [tail] });
  const reader = new SeriesWindowStore({ seriesKey: buildSeriesWindowKey(source) });
  reader.replace([bar(180), bar(240)]);
  const binding = new SyntheticChartBinding(manager, source, reader, "point-and-figure", { boxSize: 2 });
  binding.start();
  try {
    sockets[1]!.receive(pfSnapshot(180, 240, "old"));
    binding.noteVisibleSourceTime(180);
    reader.applyRange([bar(60), bar(120)]);
    assert.equal(binding.snapshot(), other.getSnapshot());
    assert.equal(binding.status(), "loading-older");
    assert.deepEqual(binding.rows().map(r => r.close), [112]);
    await settle();
    assert.equal(binding.status(), "ready");
    assert.deepEqual(binding.rows().map(r => r.close), [118, 118]);
    assert.equal(sockets.length, 2);
  } finally { binding.close(); other.release(); manager.closeAll(); }
});

test("a stale live P&F resync cannot erase previously admitted columns", () => {
  const socket = new Socket();
  const manager = new SyntheticSeriesManager(() => socket);
  const view = manager.acquire(syntheticRequest(source, "point-and-figure", { boxSize: 2 }, 60, 240));
  try {
    socket.receive(pfSnapshot(60, 240, "painted"));
    socket.receive({ ...pfSnapshot(60, 240, "incomplete"), revision: 2, status: "stale",
      rows: [], total: 0, reason: "source history incomplete" });
    assert.equal(view.getSnapshot().status, "stale");
    assert.equal(view.getSnapshot().generation, "painted");
    assert.equal(view.getSnapshot().reason, "source history incomplete");
    assert.equal(view.getSnapshot().rows.length, 1);
    assert.equal(socket.closed, true);
  } finally { view.release(); manager.closeAll(); }
});

test("backend renderer adapter consumes supplied prices without a local transform", () => {
  const sockets: Socket[] = [];
  const manager = new SyntheticSeriesManager(() => { const socket = new Socket(); sockets.push(socket); return socket; });
  const sourceRows = [{ time: 60, open: 100, high: 100, low: 100, close: 100 },
    { time: 120, open: 100, high: 106, low: 100, close: 106 }];
  const reader = new SeriesWindowStore({ seriesKey: buildSeriesWindowKey(source) });
  reader.replace(sourceRows);
  const binding = new SyntheticChartBinding(manager, source, reader, "renko", { mode: "traditional", boxSize: 2 });
  binding.start();
  const store = new BackendProjectionStore(binding);
  store.reset(sourceRows);
  assert.equal(store.displaySnapshot().length, 0);
  // Intentionally differs from the local fixed-box result (102/104/106).
  sockets[0]!.receive({ ...snapshot(), rows: [row(0, "generation", 202), row(1, "generation", 204), row(2, "generation", 206)] });
  store.applySourceDelta({ type: "replace" }, sourceRows);
  assert.deepEqual(store.displaySnapshot().map(item => item.close), [202, 204, 206]);
  const other = new SyntheticChartBinding(manager, source, reader, "renko", { mode: "traditional", boxSize: 2 });
  other.start();
  assert.equal(sockets.length, 1);
  assert.notEqual(other.configurationKey, binding.configurationKey,
    "renderer mappings must not reuse a closed binding after a same-series reader replacement");
  other.close();
  reader.applyRange([{ time: 0, open: 100, high: 100, low: 100, close: 100 }]);
  assert.equal(sockets[0]!.closed, true);
  sockets[0]!.receive(snapshot(99));
  assert.equal(binding.rows().length, 0);
  binding.close(); manager.closeAll();
});

test("frozen and saved-result charts select backend references without sending browser prices", () => {
  const bars = [{ time: 60, open: 100, high: 100, low: 100, close: 100 },
    { time: 120, open: 106, high: 106, low: 106, close: 106 }];
  const frozen = createFrozenSnapshotSource({ session: source, datasetId: "dataset", dataEpoch: "epoch",
    snapshotHash: "snapshot", runId: "run", chartHash: "chart", bars });
  const result = createRunResultSource({ session: source, runId: "run", configHash: "config",
    reportHash: "report", chartHash: "chart", bars });
  const sockets: Socket[] = [], manager = new SyntheticSeriesManager(() => {
    const socket = new Socket(); sockets.push(socket); return socket;
  });
  const bindings = [frozen, result].map(chart => {
    const backend = backendSyntheticSourceFor(chart);
    assert.ok(backend);
    const binding = new SyntheticChartBinding(manager, backend, chart.marketData.view.seriesStore!, "renko", { boxSize: 2 });
    binding.start(); return binding;
  });
  assert.equal(sockets.length, 2, "different frozen/result contracts cannot share a live-series identity");
  for (const socket of sockets) socket.onopen?.();
  const requests = sockets.map(socket => JSON.parse(socket.sent[0]!) as SyntheticRequest & { bars?: unknown; rows?: unknown; ohlcv?: unknown });
  assert.deepEqual(requests.map(request => request.origin?.kind), ["FROZEN_SNAPSHOT", "RUN_RESULT"]);
  assert.deepEqual(requests[0]!.origin, frozen.syntheticOrigin);
  assert.deepEqual(requests[1]!.origin, result.syntheticOrigin);
  assert.ok(requests.every(request => !request.bars && !request.rows && !request.ohlcv));
  assert.throws(() => adoptSynthetic(EMPTY_SYNTHETIC, snapshot(), requests[0]!), /origin/);
  const message = { ...snapshot(), definition: { ...snapshot().definition, origin: requests[0]!.origin } };
  assert.equal(adoptSynthetic(EMPTY_SYNTHETIC, message, requests[0]!).rows.length, 3);
  assert.throws(() => adoptSynthetic(EMPTY_SYNTHETIC, message, requests[1]!), /origin/);
  bindings.forEach(binding => binding.close()); frozen.dispose(); result.dispose(); manager.closeAll();
});

test("replay cursor changes invalidate same-window series and unavailable prefixes never select local math", () => {
  const input = { market: source, seriesKey: "replay-window", sessionId: "session", trackId: "track",
    dataEpoch: "revision", revealedBoundaryMs: 120_000, sourceSequence: 1 };
  const first = replaySyntheticSource(input);
  const later = replaySyntheticSource({ ...input, sourceSequence: 2 });
  const earlier = replaySyntheticSource({ ...input, revealedBoundaryMs: 119_999, sourceSequence: 0 });
  const definitions = [first, later, earlier].map(source => syntheticRequest(source, "renko", {}, 60, 120));
  assert.equal(new Set(definitions.map(request => JSON.stringify(request))).size, 3);
  assert.deepEqual(definitions.map(request => request.origin?.kind), ["REPLAY", "REPLAY", "REPLAY"]);
  const unavailable = replaySyntheticSource({ ...input, revealedBoundaryMs: null });
  assert.ok(unavailable, "loading replay must still choose the backend renderer path");
  const reader = new SeriesWindowStore({ seriesKey: input.seriesKey });
  reader.replace([{ time: 60, open: 100, high: 100, low: 100, close: 100 }]);
  let opened = 0;
  const manager = new SyntheticSeriesManager(() => { opened++; return new Socket(); });
  const binding = new SyntheticChartBinding(manager, unavailable, reader, "renko", {});
  binding.start();
  assert.equal(opened, 0); assert.equal(binding.status(), "preparing");
  binding.close(); manager.closeAll();
});

test("browser-owned historical prefixes register once, re-register on reconnect and fence rewinds", async () => {
  const requests: Array<{ rows: unknown[]; cutoff_ms: number }> = [];
  const sockets: Socket[] = [];
  const fetcher: typeof fetch = async (_url, options) => {
    const body = JSON.parse(String(options?.body)) as { rows: unknown[]; cutoff_ms: number };
    requests.push(body);
    return new Response(JSON.stringify({ kind: "CAPTURED_WINDOW", capture_id: String(body.rows.length).repeat(64), cutoff_ms: body.cutoff_ms }));
  };
  const manager = new SyntheticSeriesManager(() => { const socket = new Socket(); sockets.push(socket); return socket; }, fetcher);
  const reader = new SeriesWindowStore({ seriesKey: "study" });
  const rows = [{ time: 60, open: 100, high: 100, low: 100, close: 100 }, { time: 120, open: 106, high: 106, low: 106, close: 106 }];
  reader.replace(rows);
  const binding = new SyntheticChartBinding(manager, capturedSyntheticSource(source, "study", "study:input", 120_000), reader, "renko", {});
  const settle = () => new Promise(resolve => setTimeout(resolve, 10));
  binding.start(); await settle();
  assert.equal(requests.length, 1); assert.equal(requests[0]?.rows.length, 2);
  sockets[0]!.onopen?.();
  const wire = JSON.parse(sockets[0]!.sent[0]!) as SyntheticRequest;
  assert.equal(wire.origin?.kind, "CAPTURED_WINDOW"); assert.equal(Object.hasOwn(wire, "rows"), false);
  sockets[0]!.close(); await new Promise(resolve => setTimeout(resolve, 550));
  assert.equal(requests.length, 2, "reconnect restores an evicted or restarted backend capture");
  assert.equal(sockets.length, 2);
  reader.replace(rows.slice(0, 1)); await settle();
  assert.equal(requests.at(-1)?.rows.length, 1, "rewind cannot register hidden future rows");
  assert.equal(sockets[1]!.closed, true);
  sockets[1]!.receive(snapshot()); assert.equal(binding.rows().length, 0);
  binding.close(); manager.closeAll(); assert.equal(manager.diagnostics().sharedSeries, 0);
});

test("disposal during captured-prefix registration cannot acquire a late transport", async () => {
  let resolve!: (response: Response) => void;
  const fetcher: typeof fetch = () => new Promise<Response>(done => { resolve = done; });
  let sockets = 0;
  const manager = new SyntheticSeriesManager(() => { sockets++; return new Socket(); }, fetcher);
  const reader = new SeriesWindowStore({ seriesKey: "study" });
  reader.replace([{ time: 60, open: 100, high: 100, low: 100, close: 100 }]);
  const binding = new SyntheticChartBinding(manager, capturedSyntheticSource(source, "study", "study:input", 60_000), reader, "renko", {});
  binding.start(); binding.close(); manager.closeAll();
  resolve(new Response(JSON.stringify({ kind: "CAPTURED_WINDOW", capture_id: "a".repeat(64), cutoff_ms: 60_000 })));
  await new Promise(done => setTimeout(done, 10));
  assert.equal(sockets, 0); assert.equal(manager.diagnostics().sharedSeries, 0);
});
