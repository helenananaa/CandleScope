import assert from "node:assert/strict";
import test from "node:test";
import { act, createElement, useEffect } from "react";
import { createRoot } from "react-dom/client";

import { buildExchangeCatalog } from "../../chart-session/exchangeCatalogRuntime.js";
import { resolveKlineSeriesIdentity } from "../../market-data/klineSeriesIdentity.js";
import {
  useWatchlistSubscriptionRuntime,
  type UseWatchlistSubscriptionRuntimeOptions,
  type WatchlistSubscriptionRuntime,
} from "../watchlistSubscriptionRuntime.js";

const scope = globalThis as Record<string, unknown>;
scope.window ??= globalThis;
scope.IS_REACT_ACT_ENVIRONMENT = true;
scope.HTMLIFrameElement ??= class {};
scope.location ??= { protocol: "http:", host: "localhost" };

const GATE_INVERSE = "gate:swap.inverse:BTC_USD";
const CONTRACTS = resolveKlineSeriesIdentity("gate", { volumeSemantics: "contract_count" });
const CONTRACTS_WIRE = {
  provider_id: "gate", venue: "gate", asset_class: "crypto", series_variant: "native",
  price_adjustment: "raw", session_variant: "continuous", volume_semantics: "contract_count",
};

const exchangeCatalog = buildExchangeCatalog([{
  exchange: "gate",
  name: "Gate",
  capability_schema_version: 3,
  markets: [{ market_type: "swap.inverse", product_type: "perpetual", label: "Inverse" }],
  native_intervals: ["5m"],
  channels: [{ channel: "kline", market_types: ["swap.inverse"], history: true, realtime: true,
    params: { interval: ["5m"] } }],
  protocol_features: [],
  limits: {},
  known_limitations: [],
}]);

interface Call { method: string; url: string; body: Record<string, unknown> | null }

/** The backend as the watchlist sees it: a stored subscription list and a tier endpoint. */
function backend(
  stored: Array<Record<string, unknown>>,
  holdList: Array<Promise<void>> = [],
  holdPut: Array<Promise<Response | null>> = [],
  holdSync: Array<Promise<void>> = [],
) {
  const calls: Call[] = [];
  const json = (value: unknown) => new Response(JSON.stringify(value), { status: 200,
    headers: { "Content-Type": "application/json" } });
  scope.fetch = async (input: unknown, init: RequestInit = {}) => {
    const url = String(input);
    const method = init.method ?? "GET";
    const body = typeof init.body === "string" ? JSON.parse(init.body) as Record<string, unknown> : null;
    calls.push({ method, url, body });
    if (method === "GET" && url.endsWith("/subscriptions/")) {
      // Snapshot when the server reads the list, answered when the test lets it.
      const snapshot = structuredClone(stored);
      await holdList.shift();
      return json({ subscriptions: snapshot });
    }
    if (method === "POST" && url.endsWith("/subscriptions/sync")) {
      await holdSync.shift();
      return json({ synced: 1, auto_registered: 0 });
    }
    if (method === "PUT") {
      const held = await holdPut.shift();
      if (held) return held;
      const identity = body?.identity as Record<string, string> | undefined;
      return json({ symbol: GATE_INVERSE, tier: body?.tier, changed: true,
        ...(identity ? { identity, series_intervals: ["5m"] } : {}) });
    }
    throw new Error(`unexpected ${method} ${url}`);
  };
  scope.WebSocket = class { close() {} };
  return calls;
}

function mount(options: UseWatchlistSubscriptionRuntimeOptions) {
  const noop = () => {};
  const document: Record<string, unknown> = { nodeType: 9, nodeName: "#document", activeElement: null,
    addEventListener: noop, removeEventListener: noop };
  const container = { nodeType: 1, nodeName: "DIV", tagName: "DIV", namespaceURI: "http://www.w3.org/1999/xhtml",
    ownerDocument: document, addEventListener: noop, removeEventListener: noop };
  document.documentElement = container; document.body = container;
  const root = createRoot(container as unknown as Element);
  const runtimeRef: { current: WatchlistSubscriptionRuntime | null } = { current: null };
  const onRuntime = (runtime: WatchlistSubscriptionRuntime) => { runtimeRef.current = runtime; };
  const render = (next = options) => act(async () => { root.render(createElement(Probe, { options: next, onRuntime })); });
  return { root, runtimeRef, render };
}

function Probe({ options, onRuntime }: {
  options: UseWatchlistSubscriptionRuntimeOptions;
  onRuntime: (runtime: WatchlistSubscriptionRuntime) => void;
}) {
  const runtime = useWatchlistSubscriptionRuntime(options);
  useEffect(() => { onRuntime(runtime); });
  return null;
}

const settle = () => act(async () => { for (let turn = 0; turn < 10; turn += 1) await new Promise(setImmediate); });

const options: UseWatchlistSubscriptionRuntimeOptions = {
  watchlists: [{ id: "main", name: "Main", color: "#3b82f6", symbols: [GATE_INVERSE] }],
  seriesIdentities: { [GATE_INVERSE]: CONTRACTS },
  subscriptionContext: { exchangeCatalog, exchangeCatalogStatus: "ready", customIntervalRecords: [] },
};

test("choosing Full on a Gate inverse row subscribes the contract-count series it was saved with", async () => {
  const calls = backend([{ symbol: GATE_INVERSE, tier: "price", intervals: [] }]);
  const { root, runtimeRef, render } = mount(options);
  await render();
  await settle();

  await act(async () => { runtimeRef.current!.handleTierChange(GATE_INVERSE, "full"); });
  await settle();

  const puts = calls.filter((call) => call.method === "PUT");
  assert.deepEqual(puts.map((call) => call.body), [{
    tier: "full", consumer_id: `watchlist:global:${GATE_INVERSE}`, intervals: ["5m"], identity: CONTRACTS_WIRE,
  }], "one request, and no resync once the backend follows the series");
  assert.deepEqual(runtimeRef.current!.subscriptionSeries[GATE_INVERSE]?.intervals, ["5m"]);
  assert.equal(runtimeRef.current!.subscriptionSeries[GATE_INVERSE]?.identity.volumeSemantics, "contract_count");
  await act(async () => { root.unmount(); });
});

test("a Full subscription left on the exchange's own series moves to the row's saved series", async () => {
  const calls = backend([{ symbol: GATE_INVERSE, tier: "full", intervals: ["5m"] }]);
  const { root, runtimeRef, render } = mount(options);
  await render();
  await settle();

  const puts = calls.filter((call) => call.method === "PUT");
  assert.equal(puts.length, 1);
  assert.deepEqual(puts[0]!.body?.identity, CONTRACTS_WIRE);
  assert.equal(runtimeRef.current!.subscriptionSeries[GATE_INVERSE]?.identity.volumeSemantics, "contract_count");
  await act(async () => { root.unmount(); });
});

test("a Full subscription of the exchange's own series is left as it was", async () => {
  const calls = backend([{ symbol: GATE_INVERSE, tier: "full", intervals: ["5m"] }]);
  const { root, runtimeRef, render } = mount({ ...options, seriesIdentities: {} });
  await render();
  await settle();

  assert.deepEqual(calls.filter((call) => call.method === "PUT"), []);
  assert.deepEqual(runtimeRef.current!.subscriptionSeries, {});
  await act(async () => { root.unmount(); });
});

test("a list read that started before Full was confirmed keeps the confirmed series", async () => {
  let answerList = () => {};
  const held = new Promise<void>((resolve) => { answerList = resolve; });
  const calls = backend([{ symbol: GATE_INVERSE, tier: "price", intervals: [] }], [Promise.resolve(), held]);
  const { root, runtimeRef, render } = mount(options);
  await render();
  await settle();

  let refreshed: Promise<unknown> = Promise.resolve();
  await act(async () => { refreshed = runtimeRef.current!.refreshSubscriptions(); });
  await act(async () => { runtimeRef.current!.handleTierChange(GATE_INVERSE, "full"); });
  await settle();
  answerList();
  await act(async () => { await refreshed; });
  await settle();

  assert.equal(runtimeRef.current!.subscriptionTiers[GATE_INVERSE], "full");
  assert.equal(runtimeRef.current!.subscriptionSeries[GATE_INVERSE]?.identity.volumeSemantics, "contract_count");
  assert.equal(calls.filter((call) => call.method === "PUT").length, 1, "the older list read starts no second request");
  await act(async () => { root.unmount(); });
});

test("a backend series this client cannot read waits for the user's own tier choice", async () => {
  const calls = backend([{ symbol: GATE_INVERSE, tier: "full", intervals: ["5m"], identity_unreadable: true }]);
  const { root, runtimeRef, render } = mount(options);
  await render();
  await settle();

  assert.deepEqual(calls.filter((call) => call.method === "PUT"), [], "no automatic replacement");
  assert.equal(runtimeRef.current!.subscriptionSeries[GATE_INVERSE]?.unreadable, true);
  assert.equal(runtimeRef.current!.subscriptionResourceSummaries[GATE_INVERSE]?.totalIntervals, 0,
    "it follows no candles");

  await act(async () => { runtimeRef.current!.handleTierChange(GATE_INVERSE, "full"); });
  await settle();
  const puts = calls.filter((call) => call.method === "PUT");
  assert.equal(puts.length, 1);
  assert.deepEqual(puts[0]!.body?.identity, CONTRACTS_WIRE);
  assert.equal(runtimeRef.current!.subscriptionSeries[GATE_INVERSE]?.identity.volumeSemantics, "contract_count");
  await act(async () => { root.unmount(); });
});

test("the Full menu counts the intervals the series is followed at, not the ones asked for", async () => {
  const custom = { value: "10m", createdAt: 1, lastUsedAt: 1, usageCount: 1, pinned: false, order: 0 };
  const calls = backend([{ symbol: GATE_INVERSE, tier: "price", intervals: [] }]);
  const { root, runtimeRef, render } = mount({
    ...options,
    subscriptionContext: { exchangeCatalog, exchangeCatalogStatus: "ready", customIntervalRecords: [custom] },
  });
  await render();
  await settle();
  assert.equal(runtimeRef.current!.subscriptionResourceSummaries[GATE_INVERSE]?.totalIntervals, 2);

  await act(async () => { runtimeRef.current!.handleTierChange(GATE_INVERSE, "full"); });
  await settle();

  assert.deepEqual(calls.find((call) => call.method === "PUT")?.body?.intervals, ["5m", "10m"]);
  assert.equal(runtimeRef.current!.subscriptionResourceSummaries[GATE_INVERSE]?.totalIntervals, 1);
  await act(async () => { root.unmount(); });
});

test("an older list read that answers last does not undo a newer one", async () => {
  let answerOlder = () => {};
  const older = new Promise<void>((resolve) => { answerOlder = resolve; });
  const stored: Array<Record<string, unknown>> = [{ symbol: GATE_INVERSE, tier: "price", intervals: [] }];
  const calls = backend(stored, [Promise.resolve(), older, Promise.resolve()]);
  const { root, runtimeRef, render } = mount(options);
  await render();
  await settle();

  let olderRead: Promise<unknown> = Promise.resolve();
  await act(async () => { olderRead = runtimeRef.current!.refreshSubscriptions(); });
  await settle();
  // Another window turns Full on for the row's series; a newer read sees it.
  stored[0] = { symbol: GATE_INVERSE, tier: "full", intervals: ["5m"], identity: CONTRACTS_WIRE, series_intervals: ["5m"] };
  await act(async () => { await runtimeRef.current!.refreshSubscriptions(); });
  await settle();
  answerOlder();
  await act(async () => { await olderRead; });
  await settle();

  assert.equal(runtimeRef.current!.subscriptionTiers[GATE_INVERSE], "full");
  assert.equal(runtimeRef.current!.subscriptionSeries[GATE_INVERSE]?.identity.volumeSemantics, "contract_count");
  assert.deepEqual(calls.filter((call) => call.method === "PUT"), []);
  await act(async () => { root.unmount(); });
});

test("a resync that fails after the row moved to another series is followed by one for that series", async () => {
  let refuse: (response: Response | null) => void = () => {};
  const refused = new Promise<Response | null>((resolve) => { refuse = resolve; });
  // The backend holds Full on the exchange's own series at another interval set.
  const calls = backend([{ symbol: GATE_INVERSE, tier: "full", intervals: ["1m"] }], [], [refused]);
  const own = { ...options, seriesIdentities: {} };
  const { root, runtimeRef, render } = mount(own);
  await render(own);
  await settle();
  assert.equal(calls.filter((call) => call.method === "PUT").length, 1, "a resync of the exchange's own series is pending");

  // The row is saved again with the contract-count series while that request waits.
  await render(options);
  await settle();
  assert.equal(calls.filter((call) => call.method === "PUT").length, 1);

  // Gate refuses the exchange's own series at 5m.
  refuse(new Response(JSON.stringify({ detail: "gate/swap.inverse/5m requires volume_semantics=contract_count" }),
    { status: 400, headers: { "Content-Type": "application/json" } }));
  await settle();

  const puts = calls.filter((call) => call.method === "PUT");
  assert.equal(puts.length, 2);
  assert.deepEqual(puts[1]!.body?.identity, CONTRACTS_WIRE);
  assert.equal(runtimeRef.current!.subscriptionSeries[GATE_INVERSE]?.identity.volumeSemantics, "contract_count");
  await act(async () => { root.unmount(); });
});

test("a list read that started before an automatic resync was confirmed keeps the confirmed tier", async () => {
  let answerPut: (response: Response | null) => void = () => {};
  const put = new Promise<Response | null>((resolve) => { answerPut = resolve; });
  let answerList = () => {};
  const listed = new Promise<void>((resolve) => { answerList = resolve; });
  const stored: Array<Record<string, unknown>> = [{ symbol: GATE_INVERSE, tier: "full", intervals: ["5m"] }];
  const calls = backend(stored, [Promise.resolve(), listed], [put]);
  const { root, runtimeRef, render } = mount(options);
  await render();
  await settle();
  assert.equal(calls.filter((call) => call.method === "PUT").length, 1, "the resync to the saved series waits");

  // A read sees Price (another window turned Full off) before the resync's Full lands.
  stored[0] = { symbol: GATE_INVERSE, tier: "price", intervals: [] };
  let read: Promise<unknown> = Promise.resolve();
  await act(async () => { read = runtimeRef.current!.refreshSubscriptions(); });
  answerPut(null);
  await settle();
  answerList();
  await act(async () => { await read; });
  await settle();

  assert.equal(runtimeRef.current!.subscriptionTiers[GATE_INVERSE], "full");
  assert.equal(runtimeRef.current!.subscriptionSeries[GATE_INVERSE]?.identity.volumeSemantics, "contract_count");
  assert.equal(calls.filter((call) => call.method === "PUT").length, 1);
  await act(async () => { root.unmount(); });
});

test("emptying the last watchlist sends the empty desired membership to the backend", async () => {
  const calls = backend([{ symbol: GATE_INVERSE, tier: "price", intervals: [] }]);
  const { render, root } = mount(options);
  try {
    await render();
    await render({ ...options, watchlists: [{ ...options.watchlists[0]!, symbols: [] }] });
    await act(async () => { await new Promise(resolve => setTimeout(resolve, 600)); });
    assert.deepEqual(calls.filter(call => call.url.endsWith("/subscriptions/sync")).map(call => call.body), [{ symbols: [] }]);
  } finally { await act(async () => root.unmount()); }
});

test("the final empty sync cannot overtake a slow initial registration", async () => {
  let release!: () => void;
  const calls = backend([], [], [], [new Promise<void>(resolve => { release = resolve; })]);
  const syncs = () => calls.filter(call => call.url.endsWith("/subscriptions/sync")).map(call => call.body);
  const { root, render } = mount(options);
  try {
    await render();
    await act(async () => { await new Promise(resolve => setTimeout(resolve, 600)); });
    await render({ ...options, watchlists: [] });
    await act(async () => { await new Promise(resolve => setTimeout(resolve, 600)); });
    assert.deepEqual(syncs(), [{ symbols: [GATE_INVERSE] }]);
    release();
    await settle();
    assert.deepEqual(syncs(), [{ symbols: [GATE_INVERSE] }, { symbols: [] }]);
  } finally { release(); await act(async () => root.unmount()); }
});
