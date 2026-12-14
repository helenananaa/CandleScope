import assert from "node:assert/strict";
import test, { type TestContext } from "node:test";
import { act, createElement, useLayoutEffect, useRef } from "react";
import { hookRoot } from "../../../test/hookRoot.js";
import { epochSeconds, structuralMock } from "../../../test/testHelpers.js";
import type { ChartSessionRuntime } from "../../chart-session/chartSessionTypes.js";
import type { ChartSurfaceActions } from "../../../chart-adapter/useChartSurfaceRuntime.js";
import { useMarketDataRuntime } from "../useMarketDataRuntime.js";
import { useChartTimeNavigation } from "../useChartTimeNavigation.js";
import { MarketDataWorkspaceContext, type MarketDataWorkspaceResources } from "../marketDataWorkspaceContext.js";
import { MarketWindowRegistry } from "../window/marketWindowSession.js";
import { ForegroundPreloadGate } from "../foregroundPreloadGate.js";
import { SharedMarketCache } from "../manager/sharedMarketCache.js";
import type { KlineApi, KlineFetchResult } from "../klineContracts.js";

const series = { symbol: "BTCUSDT", interval: "1m", exchange: "binance", marketType: "spot" };
const row = (time: number, close = 10) => ({
  time: epochSeconds(time), open: 10, high: 20, low: 5, close, volume: 1, is_closed: true,
});
const ready = (times: number[]): KlineFetchResult => ({
  data: times.map(time => row(time)), complete: true, retryable: false, history_state: "ready",
  all_rows_final: true, verified_contiguous: true, has_tail_gap: false, missing_ranges: [], truncated: false,
});

async function chart(t: TestContext, pending = false, gap = false) {
  const root = hookRoot(t);
  const noop = () => {};
  const session = structuralMock<ChartSessionRuntime>({
    view: { ...series, sessionKey: "chart", trackedIntervals: ["1m"], prefetchIntervals: [],
      nativeIntervals: [{ value: "1m", seconds: 60 }], exchangeConfig: { id: "binance", label: "Binance",
        markets: [{ market_type: "spot", label: "Spot" }], intervalDays: { "1m": 1 }, protocolFeatures: new Set() } },
    status: { exchangeCatalogStatus: "ready", historyIntervalAvailable: true, marketDataReady: true, webSocketReady: false },
    actions: { handleVisibleRangeChange: noop, updateVisibleRangeDataMeta: noop },
    refs: { intervalRef: { current: "1m" } },
  });
  const cache = new SharedMarketCache();
  const foregroundPreloadGate = new ForegroundPreloadGate(0);
  let finish!: () => void, started!: () => void;
  const requested = new Promise<void>(resolve => { started = resolve; });
  const history = ready([60000, 60060, 60120]);
  const api: KlineApi = {
    fetchKlinesHistory: async () => pending ? { ...history, complete: false, retryable: true,
      history_state: "pending", start_ms: 60000000, end_ms: 60120000, verified_contiguous: false } : history,
    fetchKlinesRange: async () => new Promise(resolve => {
      started();
      finish = () => resolve(ready(gap ? [30000, 30120] : [30000, 30060, 30120]));
    }),
    fetchLatestKlines: async () => ready([60120]),
    fetchKlinesBefore: async () => { throw new Error("unexpected pagination"); },
  };
  const resources = structuralMock<MarketDataWorkspaceResources>({
    klineApi: api, dataManager: { cache, read: cache.read.bind(cache) }, streamCoordinator: {},
    windowRegistry: new MarketWindowRegistry(),
  });
  const surface = structuralMock<ChartSurfaceActions>({ getVisibleRange: () => null,
    returnToLatest: async () => true, centerVisibleTime: () => true, subscribeLinkedViewportReady: () => noop });
  let current!: { market: ReturnType<typeof useMarketDataRuntime>; navigation: ReturnType<typeof useChartTimeNavigation> };
  function Host() {
    const market = useMarketDataRuntime({ session, foregroundPreloadGate, realtimePriceRef: useRef(null), backgroundPrefetchEnabled: false });
    const navigation = useChartTimeNavigation({ active: true, enabled: true, cellId: "cell", workspaceId: "workspace",
      sessionKey: "chart", marketData: market, surface, links: null });
    useLayoutEffect(() => { current = { market, navigation }; });
    return null;
  }
  await act(async () => root.render(createElement(MarketDataWorkspaceContext.Provider, { value: resources }, createElement(Host))));
  assert.equal(current.market.view.loading, false);
  assert.equal(current.market.view.bars.at(-1)?.time, 60120);
  return { get current() { return current; }, cache,
    async seek(latest = false) {
      await act(async () => {
        const work = current.navigation.submit(30060000);
        await Promise.race([requested, work]);
        assert.ok(finish, "range not requested");
        if (latest) assert.ok(await current.navigation.shortcuts.latest());
        finish();
        await work;
      });
    },
  };
}

test("latest on an already live window cancels the pending date commit", async t => {
  const h = await chart(t);
  await h.seek(true);
  assert.equal(h.current.market.view.bars.at(-1)?.time, 60120);
});

test("date navigation retires pending initial repair ownership after a partial paint", async t => {
  const h = await chart(t, true);
  assert.equal(h.current.market.status.initialHistoryPending, true);
  await h.seek();
  assert.equal(h.current.market.view.bars.at(-1)?.time, 30120);
  assert.equal(h.current.market.status.initialHistoryPending, false);
});

test("one HTTP row fills a gap in a historical chart without moving its window", async t => {
  const h = await chart(t, false, true);
  await h.seek();
  assert.equal(h.current.market.view.seriesStore?.rightTruncated, true);
  await act(async () => {
    const token = h.cache.beginRead(series);
    h.cache.admitResponse(token, { ...ready([]), endpoint: "range", data: [row(30060, 15)] });
    token.release();
  });
  assert.deepEqual(h.current.market.view.seriesStore?.snapshot().map(item => item.close), [10, 15, 10]);
  assert.equal(h.current.market.view.seriesStore?.rightTruncated, true);
});
