import assert from "node:assert/strict";
import test from "node:test";

import type { KlineStreamSocket } from "../klineContracts.js";
import { BatchKlineStreamCoordinator } from "../feed/batchKlineStreamCoordinator.js";
import { klineSeriesIdentityQuery } from "../klineSeriesIdentity.js";
import { SeriesDataFeed } from "../feed/seriesDataFeed.js";
import { KlineConsumerRecovery } from "../feed/klineConsumerRecovery.js";
import type { KlineFetchResult } from "../klineContracts.js";
import { epochSeconds } from "../../../test/testHelpers.js";

class FakeSocket implements KlineStreamSocket {
  readonly OPEN = 1;
  readyState = 0;
  onopen: ((event: Event) => unknown) | null = null;
  onmessage: ((event: MessageEvent<string>) => unknown) | null = null;
  onerror: ((event: Event) => unknown) | null = null;
  onclose: ((event: CloseEvent) => unknown) | null = null;
  readonly sent: string[] = [];
  closed = false;

  send(payload: string): void { this.sent.push(payload); }
  close(): void { this.closed = true; this.readyState = 3; }
  open(): void { this.readyState = 1; this.onopen?.({} as Event); }
  message(payload: unknown): void {
    this.onmessage?.({ data: JSON.stringify(payload) } as MessageEvent<string>);
  }
}

test("batch frames cannot cross the contract-volume identity boundary", () => {
  const socket = new FakeSocket();
  const coordinator = new BatchKlineStreamCoordinator({ url: "ws://test", socketFactory: () => socket });
  const series = { exchange: "gate", marketType: "swap.inverse", symbol: "BTC/USD:BTC", volumeSemantics: "contract_count" };
  const ticks: unknown[] = [];
  coordinator.subscribe(series, { intervals: ["5m"], onKline: ({ tick }) => ticks.push(tick.volume) });
  socket.open();
  const message = JSON.parse(socket.sent[0]!) as { items: Array<{ volume_semantics: string; clientId: string }> };
  const item = message.items[0];
  assert.ok(item);
  assert.equal(item.volume_semantics, "contract_count");
  const event = { type: "kline", exchange: "gate", market_type: "swap.inverse", symbol: series.symbol,
    interval: "5m", client_id: item.clientId, data: { time: 300, open: 1, high: 1, low: 1, close: 1, volume: 10 } };
  socket.message(event);
  socket.message({ ...event, ...klineSeriesIdentityQuery(series.exchange, series) });
  assert.deepEqual(ticks, [10]);
  coordinator.closeAll();
});

for (const retire of ["last-subscriber", "close-all"] as const) {
  test(`retired socket events cannot invalidate a new interval's history (${retire})`, async () => {
    const sockets: FakeSocket[] = [];
    const coordinator = new BatchKlineStreamCoordinator({
      url: "ws://test/stream/klines_batch",
      socketFactory: () => { const socket = new FakeSocket(); sockets.push(socket); return socket; },
    });
    const series = { exchange: "binance", marketType: "spot", symbol: "BTCUSDT", interval: "4h" };
    let finish!: (result: KlineFetchResult) => void;
    const response = new Promise<KlineFetchResult>((resolve) => { finish = resolve; });
    const committed: number[] = [];
    const feed = new SeriesDataFeed({
      api: {
        fetchKlinesHistory: () => response,
        fetchKlinesBefore: () => response,
        fetchKlinesRange: () => response,
        fetchLatestKlines: () => response,
        },
      getActiveSeries: () => series,
      commitMergedChartData: (_symbol, _interval, rows) => { committed.push(rows.length); },
    });
    const recovery = new KlineConsumerRecovery();
    let closes = 0;
    let opens = 0;
    let errors = 0;
    let controls = 0;
    try {
      const previous = coordinator.subscribe(series, { intervals: ["1m"] });
      const oldSocket = sockets[0]!;
      oldSocket.open();
      if (retire === "close-all") coordinator.closeAll();
      else previous.close();
      coordinator.subscribe(series, {
        intervals: ["4h"],
        onClose: () => { closes += 1; recovery.capture(feed, series, []); },
        onOpen: () => { opens += 1; },
        onError: () => { errors += 1; },
        onControlMessage: () => { controls += 1; },
      });
      const currentSocket = sockets[1]!;
      currentSocket.open();
      feed.beginEpoch(series);
      const history = feed.getBars(series, { countBack: 500, source: "initial-history" });
      await new Promise<void>((resolve) => setImmediate(resolve));
      // Browser close events arrive asynchronously, after the new subscription
      // and its HTTP bootstrap have already started.
      oldSocket.onclose?.({} as CloseEvent);
      oldSocket.onerror?.({} as Event);
      oldSocket.onopen?.({} as Event);
      oldSocket.message({ type: "connected" });
      finish({ data: [{ time: epochSeconds(14400), close: 1 }], complete: true, retryable: false });
      const result = await history;
      assert.equal(result.stale, false, "retired socket must not fence the new bootstrap");
      assert.deepEqual(committed, [1]);
      assert.equal(closes, 0);
      assert.equal(errors, 0);
      assert.equal(opens, 1);
      assert.equal(controls, 0);
      assert.equal(currentSocket.sent.length, 1, "retired open must not duplicate subscribe");
      // A genuine close of the current transport still triggers recovery.
      currentSocket.onclose?.({} as CloseEvent);
      assert.equal(closes, 1);
    } finally {
      coordinator.closeAll();
    }
  });
}

test("batch stream resolves the browser origin at subscription time, not during rendering", () => {
  const previousLocation = Object.getOwnPropertyDescriptor(globalThis, "location");
  const urls: string[] = [];
  let coordinator: BatchKlineStreamCoordinator | undefined;
  try {
    Reflect.deleteProperty(globalThis, "location");
    coordinator = new BatchKlineStreamCoordinator({
      socketFactory: (url) => { urls.push(url); return new FakeSocket(); },
    });
    assert.equal(urls.length, 0);
    Object.defineProperty(globalThis, "location", {
      configurable: true, value: { protocol: "https:", host: "charts.example" },
    });
    coordinator.subscribe(
      { exchange: "binance", marketType: "spot", symbol: "BTCUSDT" },
      { intervals: ["1m"], onKline() {} },
    );
    assert.equal(urls.length, 1);
    assert.ok(urls[0]?.startsWith("wss://charts.example/api/v1/"));
  } finally {
    coordinator?.closeAll();
    if (previousLocation) Object.defineProperty(globalThis, "location", previousLocation);
    else Reflect.deleteProperty(globalThis, "location");
  }
});

test("different instruments share one batch socket with isolated stable client IDs", () => {
  const sockets: FakeSocket[] = [];
  const controls: Array<{ owner: string; type: string; active: readonly string[] }> = [];
  const ticks: Array<{ owner: string; interval: string }> = [];
  const coordinator = new BatchKlineStreamCoordinator({
    url: "ws://test/stream/klines_batch",
    socketFactory: () => {
      const socket = new FakeSocket();
      sockets.push(socket);
      return socket;
    },
  });

  const btc = coordinator.subscribe(
    { exchange: "binance", marketType: "spot", symbol: "BTCUSDT" },
    {
      intervals: ["1m"],
      onControlMessage: (message) => controls.push({
        owner: "btc",
        type: message.type,
        active: message.active_intervals || [],
      }),
      onKline: (event) => ticks.push({ owner: "btc", interval: event.interval }),
    },
  );
  const eth = coordinator.subscribe(
    { exchange: "okx", marketType: "spot", symbol: "ETH-USDT" },
    {
      intervals: ["5m"],
      onControlMessage: (message) => controls.push({
        owner: "eth",
        type: message.type,
        active: message.active_intervals || [],
      }),
      onKline: (event) => ticks.push({ owner: "eth", interval: event.interval }),
    },
  );

  assert.equal(sockets.length, 1);
  const socket = sockets[0]!;
  socket.open();
  const subscribe = JSON.parse(socket.sent[0]!) as {
    action: string;
    items: Array<{ clientId: string; symbol: string }>;
  };
  assert.equal(subscribe.action, "subscribe");
  assert.deepEqual(subscribe.items.map((item) => item.symbol), ["BTCUSDT", "ETH-USDT"]);
  assert.equal(new Set(subscribe.items.map((item) => item.clientId)).size, 2);

  const btcId = subscribe.items[0]!.clientId;
  const ethId = subscribe.items[1]!.clientId;
  socket.message({
    type: "subscription_ack",
    action: "subscribe",
    ok: true,
    client_id: btcId,
    active_intervals: ["1m"],
  });
  socket.message({
    type: "kline",
    protocol: "candlescope.kline-batch/1",
    client_id: ethId,
    exchange: "okx",
    market_type: "spot",
    symbol: "ETH-USDT",
    interval: "5m",
    data: { time: 1, open: 1, high: 2, low: 1, close: 2, volume: 3 },
  });
  assert.deepEqual(controls, [{ owner: "btc", type: "subscribed", active: ["1m"] }]);
  assert.deepEqual(ticks, [{ owner: "eth", interval: "5m" }]);

  btc.updateIntervals(["15m"]);
  const update = JSON.parse(socket.sent.at(-1)!) as {
    action: string;
    items: Array<{ clientId: string; intervals: string[] }>;
  };
  assert.equal(update.action, "update");
  assert.equal(update.items[0]!.clientId, btcId);
  assert.deepEqual(update.items[0]!.intervals, ["15m"]);
  assert.deepEqual(coordinator.diagnostics(), {
    mode: "batch",
    physicalStreams: 1,
    open: true,
    logicalSubscribers: 2,
    logicalSubscriptions: 2,
    clientIds: [btcId, ethId].sort(),
    serverStates: { subscribed: 1, subscribing: 1 },
    activeLogicalSubscriptions: 1,
    counts: {
      messages: 2,
      klines: 1,
      closed: 0,
      amended: 0,
      parseErrors: 0,
      socketOpens: 1,
      socketCloses: 0,
      retriesScheduled: 0,
      retriesSent: 0,
    },
  });

  btc.close();
  assert.equal(socket.closed, false);
  eth.close();
  assert.equal(socket.closed, true);
  assert.equal(coordinator.activePhysicalStreamCount(), 0);
});

test("a transient subscribe rejection retries the affected logical client", async () => {
  const socket = new FakeSocket();
  const coordinator = new BatchKlineStreamCoordinator({
    url: "ws://test/stream/klines_batch",
    socketFactory: () => socket,
  });
  coordinator.subscribe(
    { exchange: "binance", marketType: "spot", symbol: "BTCUSDT" },
    { intervals: ["1m"] },
  );
  socket.open();
  const initial = JSON.parse(socket.sent[0]!) as { items: Array<{ clientId: string }> };
  socket.message({
    type: "subscription_ack",
    action: "subscribe",
    ok: false,
    status: "failed",
    code: "kline_app_capacity",
    client_id: initial.items[0]!.clientId,
    active_intervals: [],
  });

  await new Promise((resolve) => setTimeout(resolve, 300));
  assert.equal(socket.sent.length, 2);
  const retry = JSON.parse(socket.sent[1]!) as unknown as { action?: unknown };
  assert.equal(retry.action, "subscribe");
  const diagnostics = coordinator.diagnostics();
  assert.deepEqual(diagnostics.serverStates, { subscribing: 1 });
  assert.equal((diagnostics.counts as Record<string, number>).retriesScheduled, 1);
  assert.equal((diagnostics.counts as Record<string, number>).retriesSent, 1);
  coordinator.closeAll();
});

test("late logical consumers receive the open lifecycle of the shared socket and retired consumers do not", async () => {
  const socket = new FakeSocket();
  const coordinator = new BatchKlineStreamCoordinator({ url: "ws://fixture", socketFactory: () => socket });
  const first = coordinator.subscribe({ exchange: "binance", marketType: "spot", symbol: "BTCUSDT" }, { intervals: ["1m"] });
  socket.open();
  let opened = 0, retiredOpened = 0;
  const second = coordinator.subscribe({ exchange: "binance", marketType: "spot", symbol: "ETHUSDT" }, {
    intervals: ["5m"], onOpen: () => { opened += 1; },
  });
  const retired = coordinator.subscribe({ exchange: "binance", marketType: "spot", symbol: "SOLUSDT" }, {
    intervals: ["5m"], onOpen: () => { retiredOpened += 1; },
  });
  retired.close();
  await new Promise<void>(resolve => setImmediate(resolve));
  assert.equal(opened, 1); assert.equal(retiredOpened, 0); assert.equal(second.isOpen(), true);
  assert.equal(socket.closed, false);
  first.close(); second.close(); coordinator.closeAll();
});

test("partial batch rejection retries with cooldown without resending permanent failures", t => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const socket = new FakeSocket();
  const coordinator = new BatchKlineStreamCoordinator({ url: "ws://fixture", socketFactory: () => socket });
  t.after(() => coordinator.closeAll());
  coordinator.subscribe({ exchange: "binance", marketType: "spot", symbol: "BTCUSDT" }, { intervals: ["1m", "5m", "7s"] });
  socket.open();
  const initial = JSON.parse(socket.sent[0]!) as { items: Array<{ clientId: string }> };
  const id = initial.items[0]!.clientId;
  const partial = { type: "subscription_ack", action: "subscribe", status: "partial", ok: true,
    client_id: id, active_intervals: ["1m"], failed: [
      { interval: "5m", code: "stream_subscription_failed" }, { interval: "7s", code: "no_exact_base" },
    ] };
  socket.message(partial);
  assert.equal(socket.sent.length, 1, "no synchronous retry loop on partial ACK");
  t.mock.timers.tick(250);
  const retry = JSON.parse(socket.sent[1]!) as { action: string; items: Array<{ intervals: string[] }> };
  assert.equal(retry.action, "update");
  assert.deepEqual(retry.items[0]!.intervals, ["1m", "5m"]);
  socket.message({ ...partial, action: "update" });
  t.mock.timers.tick(499);
  assert.equal(socket.sent.length, 2);
  t.mock.timers.tick(1);
  assert.equal(socket.sent.length, 3);
  socket.message({ ...partial, action: "update", active_intervals: ["1m", "5m"], failed: [] });
  t.mock.timers.tick(30_000);
  assert.equal(socket.sent.length, 3, "success cancels recovery; permanent interval stays rejected");
});

test("permanent batch rejection stays quiet and closing a transient subscription cancels retry", t => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const socket = new FakeSocket();
  const coordinator = new BatchKlineStreamCoordinator({ url: "ws://fixture", socketFactory: () => socket });
  t.after(() => coordinator.closeAll());
  const closed = coordinator.subscribe({ exchange: "binance", marketType: "spot", symbol: "BTCUSDT" }, { intervals: ["7s"] });
  socket.open();
  const initial = JSON.parse(socket.sent[0]!) as { items: Array<{ clientId: string }> };
  const id = initial.items[0]!.clientId;
  socket.message({ type: "subscription_ack", action: "subscribe", ok: false, client_id: id,
    active_intervals: [], code: "purpose_unsupported" });
  t.mock.timers.tick(30_000);
  assert.equal(socket.sent.length, 1);
  closed.updateIntervals(["5m"]);
  socket.message({ type: "subscription_ack", action: "subscribe", ok: false, client_id: id,
    active_intervals: [], code: "kline_app_capacity" });
  closed.close();
  const count = socket.sent.length;
  t.mock.timers.tick(30_000);
  assert.equal(socket.sent.length, count);
});

test("authoritative close and amendment counters remain distinct and parse failures stay visible", () => {
  const socket = new FakeSocket();
  const coordinator = new BatchKlineStreamCoordinator({
    url: "ws://test/stream/klines_batch",
    socketFactory: () => socket,
  });
  coordinator.subscribe(
    { exchange: "binance", marketType: "spot", symbol: "BTCUSDT" },
    { intervals: ["1m"] },
  );
  socket.open();
  const clientId = (JSON.parse(socket.sent[0]!) as { items: Array<{ clientId: string }> }).items[0]!.clientId;
  const message = (eventType: string) => ({
    type: "kline",
    event_type: eventType,
    protocol: "candlescope.kline-batch/1",
    client_id: clientId,
    exchange: "binance",
    market_type: "spot",
    symbol: "BTCUSDT",
    interval: "1m",
    data: { time: 1, open: 1, high: 2, low: 1, close: 2, volume: 3, is_closed: true },
  });
  socket.message(message("bar.closed"));
  socket.message(message("bar.amended"));
  socket.onmessage?.({ data: "not-json" } as MessageEvent<string>);
  const counts = coordinator.diagnostics().counts as Record<string, number>;
  assert.equal(counts.closed, 1);
  assert.equal(counts.amended, 1);
  assert.equal(counts.parseErrors, 1);
});

test("a Cell mounted after socket open subscribes only after its intervals are known", () => {
  const socket = new FakeSocket();
  const coordinator = new BatchKlineStreamCoordinator({
    url: "ws://test/stream/klines_batch",
    socketFactory: () => socket,
  });
  const controller = coordinator.subscribe(
    { exchange: "binance", marketType: "spot", symbol: "BTCUSDT" },
    { intervals: [] },
  );

  socket.open();
  assert.equal(socket.sent.length, 0);
  controller.updateIntervals(["1m"]);
  assert.equal(socket.sent.length, 1);
  const subscribe = JSON.parse(socket.sent[0]!) as {
    action: string;
    items: Array<{ clientId: string; intervals: string[] }>;
  };
  assert.equal(subscribe.action, "subscribe");
  assert.deepEqual(subscribe.items[0]!.intervals, ["1m"]);

  controller.updateIntervals(["5m"]);
  assert.equal(socket.sent.length, 1, "updates coalesce while the subscribe ACK is pending");
  socket.message({
    type: "subscription_ack",
    action: "subscribe",
    ok: true,
    client_id: subscribe.items[0]!.clientId,
    active_intervals: ["1m"],
  });
  const update = JSON.parse(socket.sent[1]!) as {
    action: string;
    items: Array<{ intervals: string[] }>;
  };
  assert.equal(update.action, "update");
  assert.deepEqual(update.items[0]!.intervals, ["5m"]);
});

test("closing a client drops every interval the server may hold, not only the latest request", () => {
  const socket = new FakeSocket();
  const coordinator = new BatchKlineStreamCoordinator({ url: "ws://test/stream/klines_batch", socketFactory: () => socket });
  const btc = coordinator.subscribe({ exchange: "binance", marketType: "spot", symbol: "BTCUSDT" }, { intervals: ["1m"] });
  const eth = coordinator.subscribe({ exchange: "binance", marketType: "spot", symbol: "ETHUSDT" }, { intervals: ["1m"] });
  socket.open();
  const subscribe = JSON.parse(socket.sent[0]!) as { items: Array<{ clientId: string; intervals: string[] }> };
  const btcId = subscribe.items[0]!.clientId;
  assert.deepEqual(subscribe.items[0]!.intervals, ["1m"]);
  // The interval changes before the server acknowledges 1m, then the chart unmounts.
  btc.updateIntervals(["15m"]);
  btc.close();
  const unsubscribe = JSON.parse(socket.sent.at(-1)!) as { action: string; items: Array<Record<string, unknown>> };
  assert.equal(unsubscribe.action, "unsubscribe");
  assert.equal(unsubscribe.items.length, 1);
  assert.equal(unsubscribe.items[0]!.clientId, btcId);
  // No interval list: the server removes the whole logical client, including the pending 1m.
  assert.equal(Object.hasOwn(unsubscribe.items[0]!, "intervals"), false);
  assert.equal(socket.closed, false, "the other chart keeps the shared socket");
  eth.close();
  assert.equal(socket.closed, true);
});
