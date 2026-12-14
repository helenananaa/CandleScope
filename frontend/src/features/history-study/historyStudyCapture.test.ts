import assert from "node:assert/strict";
import test, { type TestContext } from "node:test";
import { act, createElement, useLayoutEffect } from "react";
import { hookRoot } from "../../test/hookRoot.js";
import { epochSeconds, structuralMock } from "../../test/testHelpers.js";
import type { MarketDataManager } from "../market-data/manager/marketDataManager.js";
import { SharedMarketCache } from "../market-data/manager/sharedMarketCache.js";
import type { MarketSeries } from "../market-data/marketDataTypes.js";
import { useHistoryStudy } from "./useHistoryStudy.js";

const stock = { exchange: "twelvedata", providerId: "twelvedata", symbol: "AAPL", marketType: "stock",
  assetClass: "stock", venue: "xnas", sessionVariant: "regular", interval: "1h" };
const crypto = { exchange: "binance", symbol: "BTCUSDT", marketType: "spot", interval: "1m" };

async function capture(t: TestContext, series: MarketSeries, times: number[], start: number, end: number, width = 60, source = series.interval) {
  const root = hookRoot(t);
  const cache = new SharedMarketCache();
  const requests: number[][] = [];
  const manager = structuralMock<MarketDataManager>({
    cache, read: cache.read.bind(cache),
    async fetchKlinesRange(_symbol: string, _interval: string, from: number, to: number) {
      requests.push([from, to]);
      const token = cache.beginRead(series);
      const data = times.filter(time => time >= from && time <= to).map(time => ({
        time: epochSeconds(time), open: 1, high: 2, low: 1, close: 2, volume: 1, is_closed: true,
      }));
      const result = cache.admitResponse(token, { data, endpoint: "range", all_rows_final: true,
        complete: true, retryable: false, history_state: "ready", verified_contiguous: true,
        missing_ranges: [], has_tail_gap: false, truncated: false });
      token.release();
      return result;
    },
    historyStudy: {
      read: async () => ({ active: false, study: null, revision: 0, cursorMs: null }),
      capture: async (_owner: string, input: { id: string; cursorMs: number; endMs?: number; rows: { time: number }[] }) => ({
        revision: 1, active: true, cursorMs: Math.min(input.cursorMs, (times.at(-1)! + width) * 1000), study: { id: input.id, series,
          rows: input.rows.map(row => ({ ...row, is_closed: true, closeTimeMs: (row.time + width) * 1000 })) },
      }),
    },
  });
  let state!: ReturnType<typeof useHistoryStudy>;
  function Host() {
    const study = useHistoryStudy("test", manager);
    useLayoutEffect(() => { state = study; });
    return null;
  }
  await act(async () => root.render(createElement(Host)));
  await act(async () => { await state.capture(series, start * 1000, end * 1000, end * 1000, source); });
  return { state, requests };
}

test("Twelve Data equity capture retains the native half-hour opens through the shared cache", async t => {
  const open = Date.parse("2025-01-02T14:30Z") / 1000;
  const { state, requests } = await capture(t, stock, [open, open + 3600], open, open + 7200, 3600);
  assert.deepEqual(requests, [[open, open + 3600]]);
  assert.equal(state.playback?.store.barCount, 2);
});

test("a daily study refuses session-aligned hourly input before loading or activating", async t => {
  const open = Date.parse("2025-01-02T14:30Z") / 1000;
  const { state, requests } = await capture(t, { ...stock, interval: "1d" }, [open], open, open + 3600, 3600, "1h");
  assert.deepEqual(requests, []);
  assert.equal(state.active, false);
});

test("an end inside a minute never admits that minute's future close", async t => {
  const { state } = await capture(t, crypto, [60, 120, 180], 60, 195);
  assert.equal(state.playback?.maximumMs, 180000);
  assert.equal(state.playback?.cursorMs, 180000);
});

test("a range without a full candle cannot create a study", async t => {
  const { state, requests } = await capture(t, crypto, [60], 60, 119);
  assert.deepEqual(requests, []);
  assert.equal(state.active, false);
});

test("a session-ending half hour is playable through its actual close", async t => {
  const last = Date.parse("2025-01-02T20:30Z") / 1000;
  const { state, requests } = await capture(t, stock, [last], last, last + 1800, 1800);
  assert.deepEqual(requests, [[last, last]]);
  assert.equal(state.playback?.maximumMs, (last + 1800) * 1000);
  assert.equal(state.playback?.store.barCount, 1);
});
