import assert from "node:assert/strict";
import test, { type TestContext } from "node:test";
import { act, createElement, useLayoutEffect } from "react";
import { createRoot } from "react-dom/client";
import { epochSeconds, structuralMock } from "../../../test/testHelpers.js";
import { klineDependencyKey, registerCacheResource, unregisterCacheResource } from "../../cache-gc/cacheRegistry.js";
import { buildChartSessionKey } from "../../chart-session/chartSessionTransition.js";
import type { IndicatorRangeEvent } from "../../market-data/klineContracts.js";
import { useIndicatorRuntime, type UseIndicatorRuntimeOptions } from "../useIndicatorRuntime.js";

async function mount(t: TestContext, symbol: string, live = false) {
  t.mock.timers.enable({ apis: ["setTimeout", "setInterval"] });
  const document = Object.assign(new EventTarget(), { nodeType: 9, nodeName: "#document", activeElement: null });
  const sockets: Socket[] = [];
  class Socket {
    OPEN = 1;
    readyState = 0;
    onopen?: () => void;
    onmessage?: (event: { data: string }) => void;
    onclose?: (event: { code: number }) => void;
    sent: string[] = [];
    constructor() { sockets.push(this); }
    open() { this.readyState = 1; this.onopen?.(); }
    send(data: string) { this.sent.push(data); }
    close() { this.readyState = 3; }
    ack(through: number) {
      this.onmessage?.({ data: JSON.stringify({ type: "indicator.subscribed", clientId: "ma", ok: true,
        resumeStatus: "history_required", resumeReason: "cold-cache", dataRevision: {
          closedThrough: through, serverEpoch: "server", correctionRevision: 1 } }) });
    }
  }
  const previous = new Map<string, PropertyDescriptor | undefined>();
  for (const [key, value] of Object.entries({ window: globalThis, document, HTMLIFrameElement: class {},
    IS_REACT_ACT_ENVIRONMENT: true, WebSocket: Socket, location: new URL("http://localhost"),
    requestAnimationFrame: (fn: () => void) => setTimeout(fn, 1), cancelAnimationFrame: clearTimeout })) {
    previous.set(key, Object.getOwnPropertyDescriptor(globalThis, key));
    Object.defineProperty(globalThis, key, { configurable: true, value });
  }
  const root = createRoot(structuralMock<Element>({ nodeType: 1, nodeName: "DIV", tagName: "DIV",
    ownerDocument: document, addEventListener() {}, removeEventListener() {} }));
  t.after(async () => {
    await act(async () => root.unmount());
    for (const [key, descriptor] of previous) {
      if (descriptor) Object.defineProperty(globalThis, key, descriptor);
      else Reflect.deleteProperty(globalThis, key);
    }
  });

  const calls: Array<{ start: number; end: number; reason: string; params: { period: number } }> = [];
  let respond: ((response: Response) => void) | undefined;
  let hold = false;
  t.mock.method(globalThis, "fetch", async (url: string, options: RequestInit) => {
    assert.ok(String(url).endsWith("/indicators/range/batch"));
    const { requests } = JSON.parse(String(options.body)) as { requests: (typeof calls[number] & { clientId: string })[] };
    calls.push(...requests);
    if (hold) return new Promise<Response>(resolve => { respond = resolve; });
    return Response.json({ ok: true, results: requests.map(({ clientId, start, end }) => ({
      clientId, payload: { ok: true, range: { start, end }, lines: [{ name: "ma", type: "line", pane: "main",
        data: [60, 120, 180, 240].filter(time => start <= time && time <= end).map(time => ({ time, value: time / 60 })) }] },
    })) });
  });
  const stock = symbol === "AAPL";
  const seriesIdentity = stock ? { providerId: "twelvedata", assetClass: "stock", venue: "xnas" } : {};
  const series = { exchange: stock ? "twelvedata" : "binance", marketType: stock ? "stock" : "spot", symbol, interval: "1m" };
  const sessionKey = buildChartSessionKey({ ...series, ...seriesIdentity });
  registerCacheResource("chart-data-cache", sessionKey, {
    type: "kline", dependencyKey: klineDependencyKey({ ...series, ...seriesIdentity }), bars: 3,
  });
  t.after(() => { unregisterCacheResource("chart-data-cache", sessionKey); });
  const consumed: number[] = [];
  const options: UseIndicatorRuntimeOptions = {
    ...series, seriesIdentity, realtimeEnabled: live, sessionKey, datasetKey: sessionKey, seriesReady: 1,
    autoAddVolume: false, chartDataMeta: structuralMock({ source: "fixture", status: "ready", version: 1 }),
    indicatorPersistence: { controlled: true, load: () => [{ id: "ma", name: "MA", kind: "builtin", engineName: "MA",
      params: { period: 1 }, visible: true }], save() {} },
    consumeIndicatorRangeRequest: id => { consumed.push(id); },
    chartData: [60, 120, 180].map(time => ({ time: epochSeconds(time), is_closed: !live || time < 180,
      open: 10, high: 11, low: 9, close: 10, volume: 1 })),
  };
  let current!: ReturnType<typeof useIndicatorRuntime>;
  function Host() {
    const runtime = useIndicatorRuntime(options);
    useLayoutEffect(() => { current = runtime; });
    return null;
  }
  const render = () => act(async () => root.render(createElement(Host)));
  const tick = (ms = 100) => act(async () => { t.mock.timers.tick(ms); });
  await render();
  await tick();
  await tick();
  if (live) await act(async () => { sockets[0]!.open(); sockets[0]!.ack(120); });
  await tick();
  await tick();
  assert.ok(calls.length, "expected initial hosted range");
  const repair = async (key = sessionKey) => {
    const event: IndicatorRangeEvent = { sessionKey: key, id: 10, start: epochSeconds(120), end: epochSeconds(120),
      interval: "1m", reason: "window-mid-merge", createdAt: 1 };
    options.indicatorRangeRequests = [event];
    await render();
    await tick();
  };
  return { calls, consumed, repair, sockets, options, render, tick, get current() { return current; },
    hold() { hold = true; }, fail() { hold = false; assert.ok(respond); respond(Response.json({}, { status: 503 })); } };
}

test("a non-default series consumes its own repair event but ignores another venue", async t => {
  const h = await mount(t, "AAPL");
  const before = h.calls.length;
  await h.repair(h.options.sessionKey!.replace("xnas", "xnys"));
  assert.equal(h.calls.length, before);
  await h.repair();
  assert.ok(h.calls.length > before);
  assert.deepEqual(h.consumed, [10]);
});

test("a range failure for superseded parameters never marks the new definition failed", async t => {
  const h = await mount(t, "OLD");
  h.hold();
  await h.repair();
  await act(async () => { h.current.actions.updateIndicatorParams("ma", { period: 2 }); });
  await act(async () => h.fail());
  const indicator = h.current.view.activeIndicators[0]!;
  assert.equal(indicator.params?.period, 2);
  assert.ok(!indicator.error, indicator.error ?? "");
});

test("a cold indicator-only reconnect requests the newly closed candle", async t => {
  const h = await mount(t, "COLD", true);
  assert.equal(h.calls.at(-1)?.end, 120);
  await act(async () => {
    h.sockets[0]!.onmessage?.({ data: JSON.stringify({ type: "indicator.preview", clientId: "ma",
      values: { ma: 99 }, barTime: 180 }) });
  });
  await h.tick();
  assert.equal(h.current.view.activeIndicators[0]?.lines?.[0]?.data.at(-1)?.value, 99);
  await act(async () => { h.sockets[0]!.onclose?.({ code: 1013 }); });
  h.options.chartData!.at(-1)!.is_closed = true;
  await h.tick(3000);
  const socket = h.sockets.at(-1)!;
  assert.notEqual(socket, h.sockets[0]);
  await act(async () => { socket.open(); socket.ack(180); });
  await h.tick();
  await h.tick();
  assert.equal(h.calls.at(-1)?.start, 180);
  assert.equal(h.calls.at(-1)?.end, 180);
  assert.equal(h.current.view.activeIndicators[0]?.lines?.[0]?.data.at(-1)?.value, 3);
});
