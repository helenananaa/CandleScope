import assert from "node:assert/strict";
import test, { type TestContext } from "node:test";
import { act, createElement } from "react";
import { createRoot } from "react-dom/client";
import { epochSeconds, partialMock } from "../../../test/testHelpers.js";
import { readLatestWindow } from "../readLatestWindow.js";
import { SeriesWindowStore } from "../window/seriesWindowStore.js";
import type { SeriesDataFeed } from "../feed/seriesDataFeed.js";
import { asSeriesKey, type KlineBar, type MarketSeries } from "../marketDataTypes.js";
import type { AppliedKlineResult, KlineStreamControlMessage, KlineStreamController, KlineStreamOptions } from "../klineContracts.js";

import {
  acknowledgeKlineStreamInterval,
  createKlineStreamAcknowledgementState,
  getKlineStreamIntervalStatus,
  planKlineRecoveryCountBack,
  planHeldKlineRecoveryCountBack,
  reduceKlineStreamControlMessage,
  retainTrackedKlineStreamRejections,
  WS_KLINE_FRESHNESS_MS,
  WS_MINUTE_CADENCE_KLINE_FRESHNESS_MS,
  klineFreshnessMsFor,
  useKlineStreamRuntime,
  type UseKlineStreamRuntimeOptions,
  type KlineWebSocketStatus,
} from "../useKlineStreamRuntime.js";

test("stream recovery shares the bounded derived-history policy", () => {
  const nativeIntervals = ["1m", "3m", "5m", "15m", "30m", "1h"];

  assert.equal(planKlineRecoveryCountBack("1m", nativeIntervals), 1_500);
  assert.equal(planKlineRecoveryCountBack("91m", nativeIntervals), 216);
  assert.equal(planKlineRecoveryCountBack("91m", nativeIntervals, 50), 50);
  assert.equal(planKlineRecoveryCountBack("10001m", nativeIntervals), 0);
});

test("reconnect retains staged custom history depth instead of requesting full history", () => {
  const nativeIntervals = ["1m", "15m", "30m", "1d", "2d", "3d"];
  for (const interval of ["45m", "90m", "4d", "5d"]) {
    assert.equal(planHeldKlineRecoveryCountBack(interval, nativeIntervals, 0), 128);
    assert.equal(planHeldKlineRecoveryCountBack(interval, nativeIntervals, 112), 128);
    assert.equal(planHeldKlineRecoveryCountBack(interval, nativeIntervals, 500), 500);
    assert.equal(planHeldKlineRecoveryCountBack(interval, nativeIntervals, 1500), 1500);
  }
  assert.equal(planHeldKlineRecoveryCountBack("1m", nativeIntervals, 0), 500);
  assert.equal(planHeldKlineRecoveryCountBack("10001m", nativeIntervals, 1500), 0);
});

test("socket open remains connecting before any interval is acknowledged", () => {
  const state = createKlineStreamAcknowledgementState();

  assert.equal(getKlineStreamIntervalStatus(state, "1m"), "connecting");
});

test("mixed subscription ACK activates only accepted intervals and rejects failures", () => {
  const state = reduceKlineStreamControlMessage(
    createKlineStreamAcknowledgementState(),
    {
      type: "subscribed",
      request_id: "request-1",
      requested_intervals: ["1m", "7s"],
      intervals: ["1m"],
      failed: [{ interval: "7s", code: "unsupported_interval" }],
      active_intervals: ["1m"],
    },
  );

  assert.deepEqual(state.activeIntervals, ["1m"]);
  assert.deepEqual(state.rejectedIntervals, ["7s"]);
  assert.equal(getKlineStreamIntervalStatus(state, "1m"), "loading");
  assert.equal(getKlineStreamIntervalStatus(state, "7s"), "fallback");
});

test("a first valid current-interval kline confirms legacy backends", () => {
  const state = acknowledgeKlineStreamInterval(
    createKlineStreamAcknowledgementState(),
    "47m",
  );

  assert.equal(getKlineStreamIntervalStatus(state, "47m"), "live");
});

test("ACK state treats fixed-duration aliases as the same interval", () => {
  const state = reduceKlineStreamControlMessage(
    createKlineStreamAcknowledgementState(),
    {
      type: "subscribed",
      requested_intervals: ["60m"],
      intervals: ["1h"],
      failed: [],
      active_intervals: ["1h"],
    },
  );

  assert.equal(getKlineStreamIntervalStatus(state, "60m"), "loading");
  const observed = acknowledgeKlineStreamInterval(state, "60m", 10_000);
  assert.equal(getKlineStreamIntervalStatus(observed, "1h", 10_001), "live");
});

test("a minute-cadence feed stays live between its minute bars", () => {
  assert.equal(klineFreshnessMsFor(new Set(["ws.kline.minute_cadence"])), WS_MINUTE_CADENCE_KLINE_FRESHNESS_MS);
  assert.equal(klineFreshnessMsFor(new Set(["ws.iex_minute_bars"])), WS_KLINE_FRESHNESS_MS);
  let state = reduceKlineStreamControlMessage(createKlineStreamAcknowledgementState(), {
    type: "subscribed", intervals: ["5m"], active_intervals: ["5m"],
  });
  state = acknowledgeKlineStreamInterval(state, "5m", 10_000);
  // Alpaca sends a bar about once a minute: 70 seconds later it is still live.
  const later = 10_000 + 70_000;
  assert.equal(getKlineStreamIntervalStatus(state, "5m", later), "loading");
  assert.equal(getKlineStreamIntervalStatus(state, "5m", later, false, WS_MINUTE_CADENCE_KLINE_FRESHNESS_MS), "live");
  assert.equal(getKlineStreamIntervalStatus(
    state, "5m", 10_000 + WS_MINUTE_CADENCE_KLINE_FRESHNESS_MS, false, WS_MINUTE_CADENCE_KLINE_FRESHNESS_MS,
  ), "loading");
});

test("local ACK and repeated ACK cannot make silent upstream data live", () => {
  const ack: KlineStreamControlMessage = {
    type: "subscribed", intervals: ["1m", "1h"], active_intervals: ["1m", "1h"],
  };
  let state = reduceKlineStreamControlMessage(createKlineStreamAcknowledgementState(), ack);
  assert.equal(getKlineStreamIntervalStatus(state, "1h", 10_000), "loading");
  state = acknowledgeKlineStreamInterval(state, "1m", 10_000);
  assert.equal(getKlineStreamIntervalStatus(state, "1h", 10_001), "loading");
  assert.equal(getKlineStreamIntervalStatus(state, "1m", 10_001), "live");
  state = reduceKlineStreamControlMessage(state, ack);
  assert.equal(getKlineStreamIntervalStatus(state, "1m", 10_000 + WS_KLINE_FRESHNESS_MS), "loading");
  state = acknowledgeKlineStreamInterval(state, "1m", 100_000);
  assert.equal(getKlineStreamIntervalStatus(state, "1m", 100_001), "live");
});

test("a joined chart reuses current shared observations without renewing their age", () => {
  const state = reduceKlineStreamControlMessage(createKlineStreamAcknowledgementState(),
    { type: "subscribed", intervals: ["1m"], active_intervals: ["1m"] });
  assert.equal(getKlineStreamIntervalStatus(state, "1m", 10_000, true), "live");
  assert.deepEqual(state.lastObservedAt, {});
  // The shared owner can expire or revoke evidence on the very next check.
  assert.equal(getKlineStreamIntervalStatus(state, "1m", 10_001, false), "loading");
  assert.equal(getKlineStreamIntervalStatus(state, "1h", 10_001, true), "connecting");
  const rejected = reduceKlineStreamControlMessage(state,
    { type: "subscribed", intervals: [], failed: [{ interval: "1m" }], active_intervals: [] });
  assert.equal(getKlineStreamIntervalStatus(rejected, "1m", 10_001, true), "fallback");
});

test("unsubscribe and rejection discard previous freshness before resubscription", () => {
  const observed = acknowledgeKlineStreamInterval(createKlineStreamAcknowledgementState(), "1h", 10_000);
  const messages: KlineStreamControlMessage[] = [
    { type: "unsubscribed", intervals: ["1h"], active_intervals: [] },
    { type: "subscribed", intervals: [], failed: [{ interval: "1h" }], active_intervals: [] },
  ];
  for (const message of messages) {
    const removed = reduceKlineStreamControlMessage(observed, message);
    const resubscribed = reduceKlineStreamControlMessage(removed,
      { type: "subscribed", intervals: ["1h"], active_intervals: ["1h"] });
    assert.equal(getKlineStreamIntervalStatus(resubscribed, "1h", 10_001), "loading");
  }
});

test("unsubscribed current intervals wait for a new ACK and removed failures can retry", () => {
  const rejected = reduceKlineStreamControlMessage(
    createKlineStreamAcknowledgementState(),
    {
      type: "subscribed",
      requested_intervals: ["7s"],
      intervals: [],
      failed: [{ interval: "7s" }],
      active_intervals: [],
    },
  );
  const removed = retainTrackedKlineStreamRejections(rejected, ["1m"]);
  assert.equal(getKlineStreamIntervalStatus(removed, "7s"), "connecting");

  const live = reduceKlineStreamControlMessage(
    createKlineStreamAcknowledgementState(),
    { type: "subscribed", intervals: ["1m"], active_intervals: ["1m"] },
  );
  const unsubscribed = reduceKlineStreamControlMessage(live, {
    type: "unsubscribed",
    intervals: ["1m"],
    active_intervals: [],
  });
  assert.equal(getKlineStreamIntervalStatus(unsubscribed, "1m"), "connecting");
});


test("trade recovery bounds the history pull", () => {
  assert.equal(planKlineRecoveryCountBack("7s", ["1m"], 1500, true), 85);
  assert.equal(planKlineRecoveryCountBack("7s", ["1m"], 50, true), 50);
});

function streamRoot(t: TestContext) {
  const document = Object.assign(new EventTarget(), {
    nodeType: 9, nodeName: "#document", activeElement: null, visibilityState: "visible",
  });
  const globals = globalThis as Record<string, unknown>;
  for (const [key, value] of Object.entries({
    window: globalThis, document, HTMLIFrameElement: class {}, IS_REACT_ACT_ENVIRONMENT: true,
  })) {
    const previous = Object.getOwnPropertyDescriptor(globals, key);
    globals[key] = value;
    t.after(() => {
      if (previous) Object.defineProperty(globals, key, previous);
      else delete globals[key];
    });
  }
  const container = { nodeType: 1, nodeName: "DIV", tagName: "DIV", namespaceURI: "http://www.w3.org/1999/xhtml",
    ownerDocument: document, addEventListener() {}, removeEventListener() {} };
  return { document, root: createRoot(container as unknown as Element) };
}

test("history-only repair polling settles and follows identity and unmount", async (t) => {
  t.mock.timers.enable({ apis: ["setInterval"] });
  const { root } = streamRoot(t);
  const noop = () => {};
  const pending = new Set(["AAPL", "MSFT"]);
  const requests: string[] = [];
  const options = partialMock<UseKlineStreamRuntimeOptions>({
    enabled: false, historyReady: true, webSocketEnabled: false, exchange: "twelvedata", marketType: "spot",
    intervalRef: { current: "1m" }, trackedIntervals: ["1m"], nativeIntervalValues: ["1m"], setWsStatus: noop,
    seriesDataFeed: partialMock<SeriesDataFeed>({
      pendingRepairCount: (series: MarketSeries) => Number(pending.has(series.symbol)),
      pollPendingRepairs: async (series: MarketSeries) => {
        requests.push(series.symbol);
        pending.delete(series.symbol);
        return 1;
      },
    }),
  });
  function Host({ symbol }: { symbol: string }) {
    useKlineStreamRuntime({ ...options, symbol });
    return null;
  }
  const render = (symbol: string) => act(async () => { root.render(createElement(Host, { symbol })); });
  const tick = () => act(async () => { t.mock.timers.tick(500); });
  try {
    await render("AAPL");
    await tick();
    await tick();
    assert.deepEqual(requests, ["AAPL"]);
    pending.add("AAPL");
    await render("MSFT");
    await tick();
    assert.deepEqual(requests, ["AAPL", "MSFT"]);
  } finally {
    await act(async () => { root.unmount(); });
  }
  pending.add("MSFT");
  await tick();
  assert.deepEqual(requests, ["AAPL", "MSFT"]);
});

test("resume follows the stream for a 90-day-old window and recovers normally after returning live", async (t) => {
  const { root, document } = streamRoot(t);
  const now = Math.floor(Date.now() / 60_000) * 60;
  const row = (time: number): KlineBar => ({
    time: epochSeconds(time), open: 1, high: 1, low: 1, close: 1, volume: 1, is_closed: true,
  });
  const chart = new SeriesWindowStore({ rightTruncatedFuturePolicy: "reject" });
  const old = row(now - 90 * 86_400);
  const previous = row(now - 60);
  const current = row(now);
  chart.replace([old], {}, { rightEdgeCurrent: false });
  const reads: Array<[unknown, unknown]> = [];
  const proof: AppliedKlineResult = {
    data: [previous, current], rows: [previous, current], committed: false, stale: false, active: true,
    history_state: "ready", complete: true, retryable: false,
    truncated: false, verified_contiguous: true, has_tail_gap: false, all_rows_final: true, missing_ranges: [],
  };
  const noop = () => {};
  let stream: KlineStreamOptions | undefined;
  let status: KlineWebSocketStatus = "idle";
  let latestHistoryReads = 0;
  const socket = partialMock<KlineStreamController>({ close: noop, updateIntervals: noop });
  const feed = partialMock<SeriesDataFeed>({
    subscribeBars: (_series, options) => { stream = options; return socket; },
    getLatest: async () => proof,
    getRange: async (_series, options) => { reads.push([options?.startSec, options?.endSec]); return proof; },
    seriesKey: () => asSeriesKey("test"),
    fenceDisconnectedRequests: () => 0,
    isCurrent: () => true,
    applyResult: (_series, result) => { chart.applyRange(result.data); return proof; },
    getBars: async () => { latestHistoryReads += 1; return proof; },
    recordRealtimeRows: noop,
  });
  const options = partialMock<UseKlineStreamRuntimeOptions>({
    enabled: true, historyReady: true, webSocketEnabled: true, exchange: "binance", marketType: "spot", symbol: "BTCUSDT",
    intervalRef: { current: "1m" }, trackedIntervals: ["1m"], nativeIntervalValues: ["1m"],
    setWsStatus: (next) => { status = typeof next === "function" ? next(status) : next; },
    seriesDataFeed: feed, getCacheRows: () => chart.snapshot(), isRightTruncated: () => chart.rightTruncated,
    updateLastPrice: noop, updateRealtimePrice: noop,
    commitPatchedChartData: (_symbol, _interval, rows) => { chart.applyRange(rows); },
  });
  function Host() { useKlineStreamRuntime(options); return null; }
  const visibility = (visible: boolean) => act(async () => {
    document.visibilityState = visible ? "visible" : "hidden";
    document.dispatchEvent(new Event("visibilitychange"));
  });
  try {
    await act(async () => { root.render(createElement(Host)); });
    stream!.onControlMessage?.({ type: "subscribed", intervals: ["1m"] }, socket);
    await visibility(false);
    await visibility(true);
    assert.deepEqual(reads, []);
    stream!.onKline?.({
      interval: "1m", tick: current,
      message: { type: "kline", interval: "1m", data: current, event_type: "bar.closed" },
    }, socket);
    assert.equal(status, "live");
    assert.equal(chart.last()?.time, old.time);

    const restored = await readLatestWindow({
      read: () => feed.getBars({ exchange: "binance", marketType: "spot", symbol: "BTCUSDT", interval: "1m" }),
      ownsRequest: () => true, signal: new AbortController().signal,
    });
    assert.equal(latestHistoryReads, 1);
    assert.deepEqual(restored?.data, [previous, current]);
    chart.replace(restored!.data);
    await visibility(false);
    await visibility(true);
    assert.deepEqual(reads, [[previous.time, current.time]]);
    assert.equal(status, "live");
  } finally {
    await act(async () => { root.unmount(); });
  }
});

for (const [label, freshness, expected] of [
  ["a minute-cadence feed", WS_MINUTE_CADENCE_KLINE_FRESHNESS_MS, "live"],
  ["a default feed", undefined, "loading"],
] as const) {
  test(`the heartbeat keeps ${label} ${expected} 70 seconds after its last bar`, async (t) => {
    t.mock.timers.enable({ apis: ["setInterval", "setTimeout", "Date"], now: 1_800_000_000_000 });
    const { root } = streamRoot(t);
    const noop = () => {};
    let stream: KlineStreamOptions | undefined;
    let status: KlineWebSocketStatus = "idle";
    let polls = 0;
    const socket = partialMock<KlineStreamController>({ close: noop, updateIntervals: noop, sendPing: () => true });
    const bar: KlineBar = { time: epochSeconds(1_800_000_000), open: 1, high: 1, low: 1, close: 1, volume: 1, is_closed: false };
    const feed = partialMock<SeriesDataFeed>({
      subscribeBars: (_series, options) => { stream = options; return socket; },
      getLatest: async () => {
        polls += 1;
        return partialMock<AppliedKlineResult>({ data: [bar], rows: [bar], stale: false, active: true });
      },
      pendingRepairCount: () => 0,
      pollPendingRepairs: async () => 0,
      seriesKey: () => asSeriesKey("test"),
      fenceDisconnectedRequests: () => 0,
      isCurrent: () => true,
      recordRealtimeRows: noop,
    });
    const options = partialMock<UseKlineStreamRuntimeOptions>({
      enabled: true, historyReady: true, webSocketEnabled: true, exchange: "alpaca", marketType: "stock", symbol: "AAPL",
      intervalRef: { current: "5m" }, trackedIntervals: ["5m"], nativeIntervalValues: ["5m"],
      setWsStatus: (next) => { status = typeof next === "function" ? next(status) : next; },
      seriesDataFeed: feed, getCacheRows: () => [], isRightTruncated: () => false,
      updateLastPrice: noop, updateRealtimePrice: noop, commitPatchedChartData: noop, patchCacheTick: noop,
      ...(freshness === undefined ? {} : { klineFreshnessMs: freshness }),
    });
    function Host() { useKlineStreamRuntime(options); return null; }
    try {
      await act(async () => { root.render(createElement(Host)); });
      await act(async () => { stream!.onOpen?.(socket); });
      await act(async () => {
        stream!.onControlMessage?.({ type: "subscribed", intervals: ["5m"], active_intervals: ["5m"] }, socket);
        stream!.onKline?.({
          interval: "5m", tick: bar,
          message: { type: "kline", interval: "5m", data: bar, event_type: "bar.updated" },
        }, socket);
      });
      assert.equal(status, "live");
      // The last tick arrives halfway between socket pings. At the next
      // heartbeat the data is still fresh, but at 45s it has aged by 30s.
      const sendBar = () => stream!.onKline?.({
        interval: "5m", tick: bar,
        message: { type: "kline", interval: "5m", data: bar, event_type: "bar.updated" },
      }, socket);
      await act(async () => { t.mock.timers.tick(15_000); sendBar(); });
      await act(async () => { t.mock.timers.tick(15_000); });
      await act(async () => { t.mock.timers.tick(14_999); });
      assert.equal(status, "live");
      assert.equal(polls, 0);
      await act(async () => { t.mock.timers.tick(501); });
      assert.equal(status, expected, "expiry must not wait for another socket heartbeat");
      await act(async () => { t.mock.timers.tick(1_000); });
      assert.equal(polls, expected === "live" ? 0 : 1);
      await act(async () => { t.mock.timers.tick(38_500); });
      assert.equal(status, expected);
      if (expected === "live") assert.equal(polls, 0);
      const observed = polls;
      await act(async () => { sendBar(); t.mock.timers.tick(2_000); });
      assert.equal(status, "live");
      assert.equal(polls, observed, "new realtime data releases the HTTP fallback");
    } finally {
      await act(async () => { root.unmount(); });
    }
  });
}

test("a chart joining a current shared stream stays live through the fallback timer", async (t) => {
  t.mock.timers.enable({ apis: ["setInterval", "setTimeout", "Date"], now: 1_800_000_000_000 });
  const { root } = streamRoot(t);
  const noop = () => {};
  let stream: KlineStreamOptions | undefined;
  let status: KlineWebSocketStatus = "idle";
  let shared = true;
  let polls = 0;
  const socket = partialMock<KlineStreamController>({ close: noop, updateIntervals: noop, sendPing: () => true });
  const bar: KlineBar = { time: epochSeconds(1_800_000_000), open: 1, high: 1, low: 1, close: 1, volume: 1, is_closed: false };
  const feed = partialMock<SeriesDataFeed>({
    subscribeBars: (_series, options) => { stream = options; return socket; },
    getLatest: async () => {
      polls += 1;
      return partialMock<AppliedKlineResult>({ data: [bar], rows: [bar], stale: false, active: true });
    },
    pendingRepairCount: () => 0,
    pollPendingRepairs: async () => 0,
    seriesKey: () => asSeriesKey("test"),
    fenceDisconnectedRequests: () => 0,
    isCurrent: () => true,
    recordRealtimeRows: noop,
  });
  // The owner's last IEX bar was 30 seconds ago: the shared stream is current, this chart saw nothing.
  const options = partialMock<UseKlineStreamRuntimeOptions>({
    enabled: true, historyReady: true, webSocketEnabled: true, exchange: "alpaca", marketType: "stock", symbol: "AAPL",
    intervalRef: { current: "5m" }, trackedIntervals: ["5m"], nativeIntervalValues: ["5m"],
    setWsStatus: (next) => { status = typeof next === "function" ? next(status) : next; },
    seriesDataFeed: feed, getCacheRows: () => [], isRightTruncated: () => false,
    updateLastPrice: noop, updateRealtimePrice: noop, commitPatchedChartData: noop, patchCacheTick: noop,
    hasCurrentSharedStream: () => shared, klineFreshnessMs: WS_MINUTE_CADENCE_KLINE_FRESHNESS_MS,
  });
  function Host() { useKlineStreamRuntime(options); return null; }
  try {
    await act(async () => { root.render(createElement(Host)); });
    await act(async () => { stream!.onOpen?.(socket); });
    await act(async () => {
      stream!.onControlMessage?.({ type: "subscribed", intervals: ["5m"], active_intervals: ["5m"] }, socket);
    });
    assert.equal(status, "live");
    // One second at a time, so timers started on the way fire too.
    const advance = async (seconds: number) => {
      for (let second = 0; second < seconds; second += 1) await act(async () => { t.mock.timers.tick(1_000); });
    };
    await advance(10);
    assert.equal(status, "live");
    assert.equal(polls, 0, "no polling fallback while the shared stream is current");
    // Once the shared stream lapses, the heartbeat falls back to polling and loading.
    shared = false;
    await advance(25);
    assert.equal(status, "loading");
    assert.ok(polls > 0);
  } finally {
    await act(async () => { root.unmount(); });
  }
});
