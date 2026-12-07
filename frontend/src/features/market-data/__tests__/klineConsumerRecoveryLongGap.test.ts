import assert from "node:assert/strict";
import test from "node:test";

import { KlineConsumerRecovery } from "../feed/klineConsumerRecovery.js";
import { SeriesDataFeed } from "../feed/seriesDataFeed.js";
import type { KlineApi, KlineFetchResult } from "../klineContracts.js";
import type { EpochSeconds, KlineBar, MarketSeries } from "../marketDataTypes.js";
import { SeriesWindowStore } from "../window/seriesWindowStore.js";

// #449: a chart away for longer than one strict recovery read can reach
// (20 pages × 5,000 expected bars: ~27.8 h on 1s) must settle instead of
// re-reading the same capped range forever while showing "reconnecting".
const PAGE = 5_000;
const CAP_BARS = 20 * PAGE;
const T0 = 1_800_000_000; // a multiple of 3600, so 1s/1m/5m buckets align
const STEPS: Record<string, number> = { "1s": 1, "1m": 60, "5m": 300 };

const bar = (time: number, close = 1, isClosed = true): KlineBar => ({
  time: time as EpochSeconds, open: close, high: close, low: close, close, volume: 1, is_closed: isClosed,
});
const span = (first: number, last: number, step: number, close = 1): KlineBar[] =>
  Array.from({ length: Math.floor((last - first) / step) + 1 }, (_, index) => bar(first + index * step, close));

const version = (interval: string, sequence: number) => ({
  protocol: 1, epoch: "server-a", generation: 2, sequence, barrier: 3, observed_at_ms: 1_000_000 + sequence, stable: true,
  series: { exchange: "binance", market_type: "spot", symbol: "BTCUSDT", interval,
    provider_id: "binance", venue: "binance", asset_class: "crypto", series_variant: "native",
    price_adjustment: "raw", session_variant: "continuous", volume_semantics: "base_asset" },
});

/**
 * A strict range backend that pages newest-first by expected bars, like
 * `_cap_range_request`. Stored rows close at 2 so a read-back is visible
 * against held rows that close at 1. `missing` ranges are not repaired yet.
 */
function backend(interval: string, latestClosed: number, missing: Array<[number, number]> = []) {
  const step = STEPS[interval]!;
  const reads: Array<[number, number]> = [];
  let sequence = 10;
  let latestReads = 0;
  const api: KlineApi = {
    fetchKlinesHistory: async () => ({ data: [], history_state: "pending", complete: false, retryable: true }),
    fetchKlinesBefore: async () => ({ data: [], history_state: "pending", complete: false, retryable: true }),
    fetchKlinesRange: async (_symbol, _interval, start, end): Promise<KlineFetchResult> => {
      const startSec = Number(start);
      const endSec = Number(end);
      reads.push([startSec, endSec]);
      const effective = Math.min(endSec, latestClosed);
      const queryStart = Math.max(startSec, effective - (PAGE - 1) * step);
      const truncated = queryStart > startSec;
      const holes = missing.filter(([from, to]) => from <= effective && to >= queryStart);
      return {
        data: holes.length ? [] : span(queryStart, effective, step, 2),
        truncated, next_end_ms: truncated ? (queryStart - step) * 1_000 : null,
        query_start_ms: queryStart * 1_000, query_end_ms: effective * 1_000, effective_end_ms: effective * 1_000,
        reached_latest_closed_bar: endSec >= latestClosed,
        verified_contiguous: holes.length === 0, all_rows_final: true, has_tail_gap: false,
        missing_ranges: holes.map(([from, to]) => ({
          start_ms: Math.max(from, queryStart) * 1_000, end_ms: Math.min(to, effective) * 1_000,
        })),
        complete: holes.length === 0, retryable: holes.length > 0,
        history_state: holes.length ? "pending" : "ready",
        stream_version: version(interval, sequence++),
      };
    },
    fetchLatestKlines: async () => {
      latestReads += 1;
      return {
        data: [bar(latestClosed, 2), bar(latestClosed + step, 3, false)], all_rows_final: false,
        stream_version: version(interval, sequence++),
      };
    },
  };
  return { api, reads, step, get latestReads() { return latestReads; } };
}

function harness(interval: string, latestClosed: number, held: readonly KlineBar[], missing: Array<[number, number]> = []) {
  const series: MarketSeries = { exchange: "binance", marketType: "spot", symbol: "BTCUSDT", interval } as MarketSeries;
  const server = backend(interval, latestClosed, missing);
  const store = new SeriesWindowStore({ intervalSeconds: server.step });
  store.replace(held);
  const commits: KlineBar[][] = [];
  const feed = new SeriesDataFeed({
    api: server.api, getActiveSeries: () => series,
    commitMergedChartData: (_symbol, _interval, rows) => { commits.push(rows); store.applyRange(rows); },
    commitPatchedChartData: (_symbol, _interval, rows) => { for (const row of rows) store.applyTick(row); },
  });
  const recovery = new KlineConsumerRecovery({ windowRows: () => store.snapshot() });
  return { series, server, store, feed, recovery, commits };
}

const times = (rows: readonly KlineBar[]) => rows.map((row) => Number(row.time));

for (const interval of ["1s", "1m", "5m"]) {
  test(`${interval}: a break beyond the recovery read settles, reads held rows back and leaves the gap`, async () => {
    const step = STEPS[interval]!;
    const held = span(T0, T0 + 1_499 * step, step);
    const gapBars = CAP_BARS + 8_000;
    const latestClosed = held.at(-1)!.time + gapBars * step;
    const reloaded = span(latestClosed - 1_499 * step, latestClosed, step, 2);
    // Asleep: the socket closed (held rows captured), the reconnect reloaded
    // the newest bars, then the window became visible again.
    const { series, server, store, feed, recovery } = harness(interval, latestClosed, [...held, ...reloaded]);
    recovery.capture(feed, series, held);
    recovery.capture(feed, series, held.slice(-1), { discoverTail: true });

    const resumed = await recovery.recover(feed, () => true);
    assert.equal(recovery.required, false, "the unreachable break no longer keeps the chart reconnecting");
    assert.deepEqual(resumed.map((item) => Number(item.latest.time)), [latestClosed + step]);
    assert.ok(server.reads.some(([start, end]) => start === held[0]!.time && end === held.at(-1)!.time),
      "the held rows are read back on their own");
    const rows = store.snapshot();
    assert.ok(held.every((row) => store.getByTime(row.time)?.close === 2), "held rows carry the read-back values");
    assert.equal(rows.at(-1)?.time, latestClosed + step);
    assert.equal(rows.at(-1)?.is_closed, false);
    assert.deepEqual(store.coverage().gaps.map((gap) => [gap.from, gap.to]),
      [[held.at(-1)!.time, reloaded[0]!.time]], "the unreachable stretch stays a gap");
    assert.equal(store.rightTruncated, false);

    const before = server.reads.length;
    await recovery.recover(feed, () => true);
    assert.equal(server.reads.length, before, "a settled break is not read again");
  });
}

test("a window that kept streaming while hidden goes live without its evicted suspended row", async () => {
  const latestClosed = T0 + CAP_BARS + 30_000;
  const window = span(latestClosed - 9_999, latestClosed, 1);
  const { series, server, store, feed, recovery, commits } = harness("1s", latestClosed, window);
  // Minimized, but the stream kept the window current; the suspended row has
  // long been evicted by the 10,000-bar window budget.
  recovery.capture(feed, series, [bar(T0, 1, false)], { discoverTail: true });
  await recovery.recover(feed, () => true);
  assert.equal(recovery.required, false);
  assert.ok(!server.reads.some(([, end]) => end === T0), "an evicted row is not an obligation to read back");
  assert.ok(commits.flat().every((row) => row.time >= window[0]!.time),
    "recovery never extends the window into history");
  assert.equal(store.rightTruncated, false);
  assert.equal(store.last()?.time, latestClosed + 1);
});

test("a recovery longer than the window cannot move it into history", async () => {
  // Below the page cap: the strict read succeeds, but most of it lies before
  // the window's first row while every retained row is unchanged.
  const latestClosed = T0 + 18_000;
  const window = span(latestClosed - 9_999, latestClosed, 1, 2);
  const { series, store, feed, recovery } = harness("1s", latestClosed, window);
  recovery.capture(feed, series, [bar(T0, 1, true)], { discoverTail: true });
  await recovery.recover(feed, () => true);
  assert.equal(recovery.required, false);
  assert.equal(store.rightTruncated, false);
  // Only the window budget moves its left edge: by the one appended forming bar.
  assert.equal(store.first()?.time, window[1]!.time);
  assert.equal(store.last()?.time, latestClosed + 1);
});

test("a short gap still backfills fully in one read", async () => {
  const held = span(T0, T0 + 599, 1);
  const latestClosed = T0 + 599 + 3_000;
  const { series, server, store, feed, recovery } = harness("1s", latestClosed, held);
  recovery.capture(feed, series, held);
  recovery.capture(feed, series, held.slice(-1), { discoverTail: true });
  await recovery.recover(feed, () => true);
  assert.equal(recovery.required, false);
  assert.deepEqual(server.reads, [[T0, latestClosed + 1]]);
  assert.deepEqual(times(store.snapshot()), [...times(span(T0, latestClosed, 1)), latestClosed + 1]);
  assert.deepEqual(store.coverage().gaps, []);
});

for (const interval of ["1s", "1m"]) {
  test(`${interval}: a multi-page gap with a forming tail backfills fully`, async () => {
    // More than one page but within reach: the forming proof must use the
    // newest page, not the oldest one the aggregate happened to end on.
    const step = STEPS[interval]!;
    const held = span(T0, T0 + 599 * step, step);
    const latestClosed = held.at(-1)!.time + 20_000 * step;
    const { series, store, feed, recovery } = harness(interval, latestClosed, held);
    recovery.capture(feed, series, held);
    recovery.capture(feed, series, held.slice(-1), { discoverTail: true });
    await recovery.recover(feed, () => true);
    assert.equal(recovery.required, false);
    assert.deepEqual(store.coverage().gaps, []);
    assert.equal(store.last()?.time, latestClosed + step);
    assert.equal(store.last()?.is_closed, false);
    assert.equal(store.barCount, 10_000);
  });
}

test("a break that becomes reachable once the older held rows are split off is recovered", async () => {
  const held = span(T0, T0 + 7_999, 1);
  const latestClosed = held.at(-1)!.time + 95_000;
  const reloaded = span(latestClosed - 1_499, latestClosed, 1, 2);
  const { series, server, store, feed, recovery } = harness("1s", latestClosed, [...held, ...reloaded]);
  recovery.capture(feed, series, held);
  recovery.capture(feed, series, held.slice(-1), { discoverTail: true });
  await recovery.recover(feed, () => true);
  assert.equal(recovery.required, false);
  const reach = latestClosed - (CAP_BARS - 1);
  assert.ok(server.reads.some(([start, end]) => start === reach && end === latestClosed + 1),
    "the live read starts at the first retained row the capped read reached");
  assert.deepEqual(store.coverage().gaps, [], "the reachable part of the break is not left as a gap");
  assert.equal(store.last()?.time, latestClosed + 1);
});

test("a break still being repaired upstream settles once both sides are verified", async () => {
  const held = span(T0, T0 + 1_499, 1);
  const latestClosed = held.at(-1)!.time + CAP_BARS + 8_000;
  const reloaded = span(latestClosed - 1_499, latestClosed, 1, 2);
  // The capped read reaches only unrepaired pages: it returns no rows at all.
  const missing: Array<[number, number]> = [[held.at(-1)!.time + 1, reloaded[0]!.time - 1]];
  const { series, store, feed, recovery } = harness("1s", latestClosed, [...held, ...reloaded], missing);
  recovery.capture(feed, series, held);
  recovery.capture(feed, series, held.slice(-1), { discoverTail: true });
  await recovery.recover(feed, () => true);
  assert.equal(recovery.required, false);
  assert.equal(store.coverage().gaps.length, 1);
});

test("held rows that already span an earlier unreachable break are read back part by part", async () => {
  const older = span(T0, T0 + 499, 1);
  const firstLive = span(older.at(-1)!.time + CAP_BARS + 5_000, older.at(-1)!.time + CAP_BARS + 5_999, 1);
  const latestClosed = firstLive.at(-1)!.time + CAP_BARS + 5_000;
  const reloaded = span(latestClosed - 999, latestClosed, 1, 2);
  const held = [...older, ...firstLive];
  const { series, server, store, feed, recovery } = harness("1s", latestClosed, [...held, ...reloaded]);
  recovery.capture(feed, series, held);
  recovery.capture(feed, series, held.slice(-1), { discoverTail: true });
  await recovery.recover(feed, () => true);
  assert.equal(recovery.required, false);
  for (const part of [older, firstLive]) {
    assert.ok(server.reads.some(([start, end]) => start === part[0]!.time && end === part.at(-1)!.time));
  }
  assert.ok(held.every((row) => store.getByTime(row.time)?.close === 2));
  assert.equal(store.coverage().gaps.length, 2);
});
