import assert from "node:assert/strict";
import test from "node:test";
import { createElement } from "react";
import { renderToString } from "react-dom/server";

import { KlineConsumerRecovery } from "../feed/klineConsumerRecovery.js";
import { SeriesDataFeed } from "../feed/seriesDataFeed.js";
import { useChartInitialLoad, type UseChartInitialLoadOptions } from "../useChartInitialLoad.js";
import type { KlineApi, KlineFetchResult, KlineHistoryRequestOptions } from "../klineContracts.js";
import type { KlineBar } from "../marketDataTypes.js";
import { epochSeconds } from "../../../test/testHelpers.js";
import type { ComposedHistoryCapability } from "../composedHistoryAdmission.js";

const series = { exchange: "binance", marketType: "futures", symbol: "BTCUSDT", interval: "10007m" };
const ready: KlineFetchResult = {
  data: [{ time: epochSeconds(600420), open: 1, high: 2, low: 1, close: 2, volume: 3, is_closed: true }],
  source: "storage", complete: true, retryable: false, history_state: "ready",
  all_rows_final: true, verified_contiguous: true, has_tail_gap: false, missing_ranges: [],
};

function harness(response: () => Promise<KlineFetchResult>, interval = "10007m", historyComposition: ComposedHistoryCapability | null = null) {
  const activeSeries = { ...series, interval };
  const calls: KlineHistoryRequestOptions[] = [];
  const commits: KlineBar[][] = [];
  const errors: unknown[] = [];
  const loading: unknown[] = [];
  const pending: unknown[] = [];
  let markStarted!: () => void;
  const started = new Promise<void>(resolve => { markStarted = resolve; });
  let load!: ReturnType<typeof useChartInitialLoad>;
  const forbidden = async (): Promise<KlineFetchResult> => {
    throw new Error("an unbudgeted probe must not fall through to another request");
  };
  const api: KlineApi = {
    fetchKlinesHistory: async (_symbol, _interval, _days, _market, _exchange, options) => {
      calls.push(options);
      markStarted();
      return response();
    },
    fetchKlinesBefore: forbidden, fetchKlinesRange: forbidden, fetchLatestKlines: forbidden,
  };
  const feed = new SeriesDataFeed({ api, getActiveSeries: () => activeSeries,
    commitMergedChartData: (_symbol, _interval, rows) => { commits.push(rows); },
  });
  if (interval === "10007m" && !historyComposition) {
    feed.repairVisibleGaps = async () => { throw new Error("probe must not admit gap repair"); };
  }
  const noop = () => {};
  const options: UseChartInitialLoadOptions = {
    enabled: true, exchange: "binance", marketType: "futures",
    nativeIntervalValues: ["1m", "3m", "5m", "15m", "30m", "1h", "1d"],
    historyComposition,
    getFromCache: () => [], seriesDataFeed: feed,
    activateCachedChartData: () => null, detachActiveChartData: noop,
    replaceChartData: noop, markChartDataTransition: noop,
    commitMergedChartData: (_symbol, _interval, rows) => { commits.push(rows); },
    commitPatchedChartData: noop, pendingInitialHistoryRef: { current: null },
    setInitialHistoryPending: value => { pending.push(value); },
    updateLastPrice: noop, setConnectionStatus: noop, setLoading: value => { loading.push(value); },
    setError: value => { errors.push(value); }, setLoadingMoreLeft: noop,
    setHasMoreLeft: noop, setCrosshairData: noop, setDataSource: noop,
  };
  function Host() {
    // This single SSR render exposes the callback to the test; it does not
    // drive component state or any rendered output.
    // eslint-disable-next-line react-hooks/globals
    load = useChartInitialLoad(options);
    return null;
  }
  // Exercise the real hook callback and feed without mounting a desktop app.
  renderToString(createElement(Host));
  return { calls, commits, errors, pending, feed, load, started, activeSeries, loading };
}

for (const interval of ["45m", "90m", "2d", "4d", "5d"]) {
  test(`${interval} initial hook requests the small first stage through the real feed`, async () => {
    const h = harness(async () => ready, interval);
    await h.load("BTCUSDT", interval);
    assert.equal(h.calls.length, 1);
    assert.equal(h.calls[0]?.countBack, 128);
    assert.notEqual(h.calls[0]?.materializedOnly, true);
    assert.deepEqual(h.commits.filter(rows => rows.length > 0), [ready.data]);
    assert.equal(h.pending.at(-1), false);
  });
}

test("qualified over-budget initial history carries its contract through the real hook and feed", async () => {
  const h = harness(async () => ready, "10007m", {
    contractId: "qualified-v1", sourceWidthsSeconds: [86400, 14400, 3600, 900, 300, 60],
  });
  await h.load("BTCUSDT", "10007m");
  assert.equal(h.calls.length, 1);
  assert.equal(h.calls[0]?.countBack, 128);
  assert.equal(h.calls[0]?.compositionContract, "qualified-v1");
  assert.notEqual(h.calls[0]?.materializedOnly, true);
  assert.deepEqual(h.commits.filter(rows => rows.length), [ready.data]);
});

test("over-budget initial history paints a trusted stored target using one read-only probe", async () => {
  const h = harness(async () => ready);
  await h.load("BTCUSDT", "10007m");
  assert.equal(h.calls.length, 1);
  assert.equal(h.calls[0]?.materializedOnly, true);
  assert.equal(h.calls[0]?.countBack, 500);
  assert.equal(h.calls[0]?.maxWaitMs, 0);
  assert.deepEqual(h.commits, [ready.data]);
  assert.equal(h.pending.at(-1), false);
  assert.equal(h.errors.some(error => error instanceof Error), false);
});

for (const [name, result] of Object.entries({
  empty: { ...ready, data: [], complete: false, history_state: "pending" as const, retryable: true },
  gap: { ...ready, complete: false, missing_ranges: [{ start_ms: 0, end_ms: 1 }] },
  untrusted: { ...ready, all_rows_final: false },
})) {
  test(`over-budget ${name} probe does not commit or retry base history`, async () => {
    const h = harness(async () => result);
    await h.load("BTCUSDT", "10007m");
    assert.equal(h.calls.length, 1);
    assert.deepEqual(h.commits, []);
    assert.equal(h.pending.at(-1), false);
    assert.ok(h.errors.at(-1) instanceof Error);
  });
}

test("a superseded materialized result never publishes into the next generation", async () => {
  let resolve!: (result: KlineFetchResult) => void;
  const h = harness(() => new Promise(done => { resolve = done; }));
  const work = h.load("BTCUSDT", "10007m");
  // Wait for the observable transport boundary, not a timing delay.
  await h.started;
  h.feed.beginEpoch(series);
  resolve(ready);
  await work;
  assert.deepEqual(h.commits, []);
  assert.equal(h.errors.some(error => error instanceof Error), false);
});

for (const interval of ["45m", "10007m"]) {
  test(`resume during the first ${interval} request keeps an owner for the cold window`, async () => {
    let finish!: (value: KlineFetchResult) => void;
    const h = harness(() => new Promise(resolve => { finish = resolve; }), interval);
    const work = h.load(series.symbol, interval);
    await h.started;
    const recovery = new KlineConsumerRecovery();
    recovery.capture(h.feed, h.activeSeries, []);
    recovery.capture(h.feed, h.activeSeries, [], { discoverTail: true });
    finish(ready);
    await work;
    assert.equal(h.loading.at(-1), false);
    assert.deepEqual(h.commits.filter(rows => rows.length), [ready.data]);
    assert.equal(recovery.required, true);
  });
}

test("aborted latest cannot clear loading for the next symbol", async () => {
  let finish!: () => void;
  let started!: () => void;
  const latest = new Promise<void>(resolve => { started = resolve; });
  let release!: () => void;
  const h = harness(async () => {
    if (h.activeSeries.symbol === "ETHUSDT") {
      await new Promise<void>(resolve => { release = resolve; });
      return ready;
    }
    return { ...ready, history_state: "exhausted", complete: false };
  }, "1m");
  h.feed.getLatest = () => new Promise((_resolve, reject) => {
    finish = () => reject(new Error("aborted"));
    started();
  });
  const first = h.load(series.symbol, "1m");
  await Promise.race([latest, first.then(() => assert.fail("latest not requested"))]);
  h.activeSeries.symbol = "ETHUSDT";
  const next = h.load("ETHUSDT", "1m");
  finish();
  await first;
  const stillLoading = h.loading.at(-1);
  release();
  await next;
  assert.equal(stillLoading, true);
  assert.equal(h.loading.at(-1), false);
});
