import assert from "node:assert/strict";
import test, { type TestContext } from "node:test";
import { act, Children, createElement, isValidElement, type ReactNode } from "react";
import { createRoot } from "react-dom/client";
import { ManualHistoryDownloadPanel } from "../data-workbench/ManualHistoryDownloadPanel.js";
import LocalAnalysisCsvImport from "./LocalAnalysisCsvImport.js";
import { LocalAnalysisEventStore } from "./localAnalysisStore.js";
import { localChartMarketData } from "./localChartMarketData.js";
import { buildLocalChartDataMeta, useLocalChartRuntime } from "./useLocalChartRuntime.js";
import type { LocalDatasetManifest } from "./localDataTypes.js";

const scope = globalThis as Record<string, unknown>;
scope.window = globalThis;
scope.IS_REACT_ACT_ENVIRONMENT = true;
scope.HTMLIFrameElement ??= class {};

// Mount the React state and effects without a browser. The probe retains the
// panel's element tree so a test can invoke two handlers before a re-render.
async function mount<T>(context: TestContext, render: () => T) {
  const noop = () => {};
  const document: Record<string, unknown> = { nodeType: 9, nodeName: "#document", activeElement: null,
    addEventListener: noop, removeEventListener: noop };
  const container = { nodeType: 1, nodeName: "DIV", tagName: "DIV", namespaceURI: "http://www.w3.org/1999/xhtml",
    ownerDocument: document, addEventListener: noop, removeEventListener: noop };
  document.documentElement = container;
  document.body = container;
  const root = createRoot(container as unknown as Element);
  let current: T;
  function Probe() { current = render(); return null; }
  const update = () => act(async () => { root.render(createElement(Probe)); });
  context.after(async () => { await act(async () => root.unmount()); });
  await update();
  return { read: () => current, update };
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>(done => { resolve = done; });
  return { promise, resolve };
}

function find(node: ReactNode, name: string) {
  let target: Record<string, unknown> | undefined;
  function visit(child: ReactNode) {
    if (!isValidElement<Record<string, unknown>>(child)) return;
    const props = child.props;
    if (props["data-testid"] === name || props.className === name || typeof props[name] === "function") target = props;
    else Children.forEach(props.children as ReactNode, visit);
  }
  visit(node);
  assert.ok(target, name);
  return target as { disabled?: boolean; onClick(): void; onFiles(files: File[]): void;
    onChange(event: { target: { value: string } }): void };
}

const manifest = { dataset_id: "local-" + "a".repeat(32), data_epoch: "sha256:" + "b".repeat(64),
  symbol: "BTCUSDT", interval: "1m", first_open_ms: 1704067200000, alignment_offset_ms: 0 } as LocalDatasetManifest;

test("manual history starts a reviewed plan once even before React disables the button", async context => {
  const requests: string[] = [];
  let create = deferred<Response>();
  context.mock.method(globalThis, "fetch", async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    if (url.endsWith("/exchanges/")) return Response.json({ exchanges: [
      { exchange: "binance", name: "Binance", native_intervals: ["1m"], protocol_features: [], limits: {}, known_limitations: [],
        markets: [{ market_type: "spot", product_type: "spot", label: "Spot" }],
        channels: [{ channel: "kline", market_types: ["spot"], realtime: true, history: true, params: {} }] },
    ] });
    if (url.endsWith("/capabilities")) return Response.json({ enabled: true, market_types: ["spot"] });
    if (url.endsWith("/plan")) return Response.json({ can_start: true, plan_hash: "a".repeat(64) });
    if (init?.method === "POST") {
      const body = JSON.parse(String(init.body)) as { idempotency_key: string };
      requests.push(body.idempotency_key);
      return create.promise;
    }
    return Response.json({ jobs: [], collections: [] });
  });
  const panel = await mount(context, () => ManualHistoryDownloadPanel({ enabled: true, symbols: ["BTCUSDT"], intervals: ["1m"] }));
  const control = (id: string) => find(panel.read(), "manual-history-" + id);
  await act(async () => control("start").onChange({ target: { value: "2025-01-01T00:00" } }));
  await act(async () => control("plan").onClick());
  const start = control("start-download");
  assert.equal(start.disabled, false);
  await act(async () => { start.onClick(); start.onClick(); });
  assert.equal(requests.length, 1);
  assert.equal(control("start-download").disabled, true);
  await act(async () => create.resolve(Response.json({ detail: "response lost" }, { status: 503 })));
  assert.equal(control("start-download").disabled, false);
  create = deferred<Response>();
  await act(async () => control("start-download").onClick());
  assert.equal(requests.length, 2);
  assert.ok(requests[0]);
  assert.equal(requests[0], requests[1], "retry must reuse the same idempotency key");
  await act(async () => create.resolve(Response.json({ job: { state: "SUCCEEDED", job_id: "one" } })));
  assert.equal(control("start-download").disabled, true);
  await act(async () => control("plan").onClick());
  assert.equal(control("start-download").disabled, false);
});

test("a late CSV resolution cannot replace a note saved after switching away and back", async context => {
  const values = new Map<string, string>();
  const storage = { getItem: (k: string) => values.get(k) ?? null, setItem: (k: string, v: string) => values.set(k, v),
    removeItem: (k: string) => values.delete(k) };
  const open = () => new LocalAnalysisEventStore({ datasetId: manifest.dataset_id, dataEpoch: manifest.data_epoch }, { storage });
  const waiting = deferred<Response>();
  const started = deferred<void>();
  context.mock.method(globalThis, "fetch", async () => { started.resolve(); return waiting.promise; });
  let eventStore = open();
  const panel = await mount(context, () => LocalAnalysisCsvImport({ manifest, eventStore, storageError: null, onError: assert.fail }));
  context.mock.method(crypto.subtle, "digest", async () => new ArrayBuffer(32));
  const file = new File(["time,title\n1704067200,old"], "events.csv");
  await act(async () => {
    find(panel.read(), "onFiles").onFiles([file]);
  });
  await act(async () => {
    find(panel.read(), "local-analysis-csv-submit").onClick();
    await started.promise;
  });
  eventStore = open();
  await panel.update();
  eventStore.create({ time: 1704067200, kind: "note", label: "new", note: "preserve", price: null, color: "#22c55e" });
  await act(async () => waiting.resolve(Response.json({ dataset_id: manifest.dataset_id, data_epoch: manifest.data_epoch,
    mode: "containing", matched: 1, rejected: 0, results: [{ input_index: 0, input_time_ms: 1704067200000,
      matched: true, bar_open_ms: 1704067200000, bar_close_ms: 1704067259999, delta_ms: 0 }] })));
  assert.deepEqual(open().getSnapshot().events.map(event => event.note), ["preserve"]);
});

test("local history can restore the latest window after a left page evicts the tail", async context => {
  let failRestore = false;
  const rows = Array.from({ length: 11000 }, (_, i) => ({ time: 1704067200 + 60 * i,
    open: 1, high: 2, low: 1, close: 2, volume: 1, is_closed: true }));
  context.mock.method(globalThis, "fetch", async (raw: RequestInfo | URL) => {
    const url = new URL(String(raw), "http://localhost");
    assert.equal(url.searchParams.get("data_epoch"), manifest.data_epoch);
    if (failRestore) return Response.json({ detail: "temporary" }, { status: 503 });
    const before = Number(url.searchParams.get("before"));
    const source = before ? rows.filter(row => row.time < before) : rows;
    const count = Number(url.searchParams.get("bars") ?? url.searchParams.get("count_back"));
    return Response.json({ ...manifest, source: "local_dataset", data: source.slice(-count), has_more: source.length > count });
  });
  const chart = await mount(context, () => useLocalChartRuntime(manifest));
  const store = chart.read().seriesStore;
  for (let i = 0; i < 9; i++) await act(async () => chart.read().loadMoreLeft());
  assert.equal(store.barCount, 10000);
  assert.equal(store.rightTruncated, true);
  assert.equal(chart.read().hasMoreLeft, false);
  const market = localChartMarketData(chart.read(), {
    session: { exchange: "local", marketType: "local_dataset", symbol: manifest.symbol, interval: "1m" },
    bars: store.snapshot(), dataMeta: buildLocalChartDataMeta(store, "ready"),
  });
  assert.equal(market.status.canRestoreLatestWindow, true);
  failRestore = true;
  const historical = store.snapshot();
  await act(async () => { assert.equal(await market.actions.restoreLatestWindow?.(), false); });
  assert.equal(store.snapshot(), historical);
  assert.equal(store.rightTruncated, true);
  failRestore = false;
  await act(async () => { assert.equal(await market.actions.restoreLatestWindow?.(), true); });
  assert.equal(store.rightTruncated, false);
  assert.equal(store.last()?.time, rows.at(-1)?.time);
  assert.equal(chart.read().hasMoreLeft, true);
});


test("an offset 2h note loads and centres the exact bar outside the current window", async context => {
  const shifted = { ...manifest, interval: "2h", alignment_offset_ms: 3600000 };
  const time = 1704067200 + 3600;
  let ranges = 0;
  context.mock.method(globalThis, "fetch", async (input: RequestInfo | URL) => {
    const range = String(input).includes("/klines/range");
    if (range) ranges++;
    return Response.json({ ...shifted, source: "local_dataset", has_more: false, data: [
      { time: range ? time : time + 7200, open: 1, high: 2, low: 1, close: 2, volume: 1, is_closed: true },
    ] });
  });
  const chart = await mount(context, () => useLocalChartRuntime(shifted));
  await act(async () => { assert.equal(await chart.read().focusTime(time), time); });
  await act(async () => { assert.equal(await chart.read().focusTime(time), time); });
  assert.equal(ranges, 1);
});
