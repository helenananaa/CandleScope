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
interface BackendHooks {
  missing?: Array<[number, number]>;
  /** Ranges the source can never serve (outside its retention). */
  terminal?: Array<[number, number]>;
  /** A confirmed retention boundary: older rows are gone; a read across it returns the verified suffix. */
  retainedFrom?: number;
  /** Runs before each range page is served, with its 1-based call count and bounds. */
  onRange?: (call: number, start: number, end: number) => void;
  /** Runs before each latest read is served, with its 1-based call count. */
  onLatest?: (call: number) => void;
}

function backend(interval: string, initialLatestClosed: number, { missing = [], terminal = [], retainedFrom, onRange, onLatest }: BackendHooks = {}) {
  const step = STEPS[interval]!;
  const reads: Array<[number, number]> = [];
  const corrections = new Map<number, number>();
  let sequence = 10;
  let latestReads = 0;
  const state = { latestClosed: initialLatestClosed };
  const stored = (time: number) => bar(time, corrections.get(time) ?? 2);
  const api: KlineApi = {
    fetchKlinesHistory: async () => ({ data: [], history_state: "pending", complete: false, retryable: true }),
    fetchKlinesBefore: async () => ({ data: [], history_state: "pending", complete: false, retryable: true }),
    fetchKlinesRange: async (_symbol, _interval, start, end): Promise<KlineFetchResult> => {
      const startSec = Number(start);
      const endSec = Number(end);
      reads.push([startSec, endSec]);
      onRange?.(reads.length, startSec, endSec);
      const latestClosed = state.latestClosed;
      const effective = Math.min(endSec, latestClosed);
      const queryStart = Math.max(startSec, effective - (PAGE - 1) * step);
      const truncated = queryStart > startSec;
      const holes = missing.filter(([from, to]) => from <= effective && to >= queryStart);
      if (terminal.some(([from, to]) => from <= effective && to >= queryStart)) {
        return { data: [], truncated, next_end_ms: truncated ? (queryStart - step) * 1_000 : null,
          query_start_ms: queryStart * 1_000, query_end_ms: effective * 1_000, effective_end_ms: effective * 1_000,
          verified_contiguous: false, missing_ranges: [], complete: false, retryable: false,
          history_state: "exhausted", terminal_reason: "outside_retention", stream_version: version(interval, sequence++) };
      }
      if (retainedFrom !== undefined && queryStart < retainedFrom) {
        const first = Math.max(queryStart, retainedFrom);
        return { data: first > effective ? [] : span(first, effective, step).map((row) => stored(Number(row.time))),
          truncated: false, next_end_ms: null, query_start_ms: queryStart * 1_000, query_end_ms: effective * 1_000,
          effective_end_ms: effective * 1_000, reached_latest_closed_bar: endSec >= latestClosed,
          verified_contiguous: true, all_rows_final: true, has_tail_gap: false, missing_ranges: [],
          complete: true, retryable: false, history_state: "exhausted", terminal_reason: "outside_retention",
          stream_version: version(interval, sequence++) };
      }
      return {
        data: holes.length ? [] : span(queryStart, effective, step).map((row) => stored(Number(row.time))),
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
      onLatest?.(latestReads);
      return {
        data: [stored(state.latestClosed), bar(state.latestClosed + step, 3, false)], all_rows_final: false,
        stream_version: version(interval, sequence++),
      };
    },
  };
  return { api, reads, step, state, corrections };
}

function harness(interval: string, latestClosed: number, held: readonly KlineBar[], hooks: BackendHooks = {}) {
  const series: MarketSeries = { exchange: "binance", marketType: "spot", symbol: "BTCUSDT", interval } as MarketSeries;
  const server = backend(interval, latestClosed, hooks);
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
  // One bucket past the capped read's oldest page: room for the forming end to close.
  const reach = latestClosed - (CAP_BARS - 2);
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
  const { series, store, feed, recovery } = harness("1s", latestClosed, [...held, ...reloaded], { missing });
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

test("a forming end that closes between the capped read and the live read still settles", async () => {
  const held = span(T0, T0 + 7_999, 1);
  const latestClosed = held.at(-1)!.time + 95_000;
  const reloaded = span(latestClosed - 1_499, latestClosed, 1, 2);
  const hooks: BackendHooks = {
    // The forming bar closes once the capped read's 20 pages are served.
    onRange: (call) => { if (call === 20) context.server.state.latestClosed += 1; },
  };
  const context = harness("1s", latestClosed, [...held, ...reloaded], hooks);
  const { series, store, feed, recovery } = context;
  recovery.capture(feed, series, held);
  recovery.capture(feed, series, held.slice(-1), { discoverTail: true });
  await recovery.recover(feed, () => true);
  assert.equal(recovery.required, false);
  assert.equal(store.last()?.time, latestClosed + 1);
  assert.equal(store.last()?.is_closed, true);
});

test("a break an earlier recovery accepted is not re-proved by a later one", async () => {
  const held = [bar(T0)];
  const reloaded = span(T0 + 99_001, T0 + 100_000, 1, 2);
  // The source can never fill this break.
  const missing: Array<[number, number]> = [[T0 + 1, T0 + 99_000]];
  const { series, server, store, feed, recovery } = harness("1s", reloaded.at(-1)!.time, [...held, ...reloaded], { missing });
  recovery.capture(feed, series, held);
  recovery.capture(feed, series, held, { discoverTail: true });
  await recovery.recover(feed, () => true);
  assert.equal(recovery.required, false);
  assert.equal(store.coverage().gaps.length, 1);

  // Asleep again: the socket closes holding the whole window, the reconnect
  // reloads the newest bars, and the window shows again. This time the
  // capped read reaches into the first reload, so the held rows behind it
  // span the accepted break while fitting under the page cap.
  const suspended = store.snapshot().slice(-1);
  recovery.capture(feed, series, store.snapshot());
  server.state.latestClosed = reloaded[0]!.time + 100_498;
  store.applyRange(span(server.state.latestClosed - 499, server.state.latestClosed, 1, 2));
  recovery.capture(feed, series, suspended, { discoverTail: true });
  const before = server.reads.length;
  await recovery.recover(feed, () => true);
  assert.equal(recovery.required, false, "each side of the accepted break is proved on its own");
  assert.ok(!server.reads.slice(before).some(([start, end]) => start <= T0 && end >= reloaded[0]!.time
    && end - start < CAP_BARS), "no uncapped read spans the accepted break");
  assert.ok(server.reads.slice(before).some(([start, end]) => start === T0 && end === T0));
});

test("stored history rewritten during an attempt is read again instead of overwritten", async () => {
  const held = span(T0, T0 + 1_499, 1);
  const latestClosed = held.at(-1)!.time + CAP_BARS + 8_000;
  const reloaded = span(latestClosed - 1_499, latestClosed, 1, 2);
  const hooks: BackendHooks = {
    onLatest: (call) => {
      // While the forming proof is read, a correction rewrites a held row.
      if (call !== 2) return;
      context.server.corrections.set(T0, 8);
      context.recovery.observeAvailability({ interval: "1s", startMs: T0 * 1_000, endMs: T0 * 1_000 });
    },
  };
  const context = harness("1s", latestClosed, [...held, ...reloaded], hooks);
  const { series, store, feed, recovery } = context;
  recovery.capture(feed, series, held);
  recovery.capture(feed, series, held.slice(-1), { discoverTail: true });
  await recovery.recover(feed, () => true);
  assert.equal(recovery.required, true, "the attempt that read the old row does not commit it");
  assert.equal(store.getByTime(T0 as EpochSeconds)?.close, 1);
  await recovery.recover(feed, () => true);
  assert.equal(recovery.required, false);
  assert.equal(store.getByTime(T0 as EpochSeconds)?.close, 8);
});

test("a tail that closed while it was read does not move the last price behind streamed ticks", async () => {
  const held = span(T0, T0 + 599, 1);
  const latestClosed = held.at(-1)!.time + 20_000;
  const forming = latestClosed + 1;
  const hooks: BackendHooks = {
    // The paged read finishes; the forming bar closes and the stream moves on.
    onRange: (call) => {
      if (call !== 5) return;
      context.server.state.latestClosed = forming;
      context.store.applyTick(bar(forming, 2));
      context.store.applyTick(bar(forming + 1, 4, false));
    },
  };
  const context = harness("1s", latestClosed, held, hooks);
  const { series, store, feed, recovery } = context;
  recovery.capture(feed, series, held);
  recovery.capture(feed, series, held.slice(-1), { discoverTail: true });
  const resumed = await recovery.recover(feed, () => true);
  assert.equal(recovery.required, false);
  assert.deepEqual(resumed, [], "the recovered tail is older than the streamed forming bar");
  assert.equal(store.last()?.time, forming + 1);
});

test("an accepted break partly filled since still splits where its hole remains", async () => {
  const held = [bar(T0)];
  const reloaded = span(T0 + 99_001, T0 + 100_000, 1, 2);
  const missing: Array<[number, number]> = [[T0 + 1, T0 + 99_000]];
  const { series, server, store, feed, recovery } = harness("1s", reloaded.at(-1)!.time, [...held, ...reloaded], { missing });
  recovery.capture(feed, series, held);
  recovery.capture(feed, series, held, { discoverTail: true });
  await recovery.recover(feed, () => true);
  assert.equal(recovery.required, false);
  // The held-window gap scan then fills the newest 300 bars of the break.
  missing[0]![1] = reloaded[0]!.time - 301;
  store.applyRange(span(reloaded[0]!.time - 300, reloaded[0]!.time - 1, 1, 2));

  const suspended = store.snapshot().slice(-1);
  recovery.capture(feed, series, store.snapshot());
  server.state.latestClosed = reloaded[0]!.time + 100_498;
  store.applyRange(span(server.state.latestClosed - 499, server.state.latestClosed, 1, 2));
  recovery.capture(feed, series, suspended, { discoverTail: true });
  await recovery.recover(feed, () => true);
  assert.equal(recovery.required, false, "the filled edge is read with the newer side, the hole is left");
});

test("window rows captured after an earlier readback are read back too", async () => {
  const held = span(T0, T0 + 299, 1);
  const reloaded = span(T0 + 99_301, T0 + 100_300, 1, 2);
  const missing: Array<[number, number]> = [[T0 + 300, T0 + 99_300]];
  const { series, server, store, feed, recovery } = harness("1s", reloaded.at(-1)!.time, [...held, ...reloaded], { missing });
  recovery.capture(feed, series, held);
  recovery.capture(feed, series, held.slice(-1), { discoverTail: true });
  await recovery.recover(feed, () => true);
  assert.equal(recovery.required, false);

  // Stored rows behind the break are corrected while a single-row amendment
  // readback is pending; then the socket closes holding the whole window.
  for (const row of held) server.corrections.set(Number(row.time), 5);
  recovery.capture(feed, series, [store.getByTime(held[100]!.time)!]);
  const suspended = store.snapshot().slice(-1);
  recovery.capture(feed, series, store.snapshot());
  // Asleep past reach again, and this break cannot be filled either.
  const lastHeld = Number(suspended[0]!.time);
  server.state.latestClosed = lastHeld + 100_500;
  missing.push([lastHeld + 1, server.state.latestClosed - 500]);
  store.applyRange(span(server.state.latestClosed - 499, server.state.latestClosed, 1, 2));
  recovery.capture(feed, series, suspended, { discoverTail: true });
  await recovery.recover(feed, () => true);
  assert.equal(recovery.required, false);
  assert.ok(held.every((row) => store.getByTime(row.time)?.close === 5), "no retained held row is skipped");
});

test("a remembered forming tick does not report a price the stream has since closed past", async () => {
  const held = span(T0, T0 + 1_499, 1);
  const latestClosed = held.at(-1)!.time + CAP_BARS + 8_000;
  const reloaded = span(latestClosed - 1_499, latestClosed, 1, 2);
  const forming = latestClosed + 1;
  const hooks: BackendHooks = {
    onRange: (_call, start, end) => {
      // While the held rows are read, the stream sends the forming bar and
      // then closes it at another price.
      if (start !== T0 || end !== held.at(-1)!.time) return;
      const { feed, series, recovery, store, server } = context;
      recovery.observeRealtime(feed, series, bar(forming, 3, false), version("1s", 1_000));
      store.applyTick(bar(forming, 3, false));
      server.state.latestClosed = forming;
      store.applyTick(bar(forming, 9, true));
    },
  };
  const context = harness("1s", latestClosed, [...held, ...reloaded], hooks);
  const { series, feed, recovery } = context;
  recovery.capture(feed, series, held);
  recovery.capture(feed, series, held.slice(-1), { discoverTail: true });
  const resumed = await recovery.recover(feed, () => true);
  assert.equal(recovery.required, false);
  const committed = context.store.getByTime(forming as EpochSeconds);
  assert.equal(committed?.is_closed, true);
  assert.deepEqual(resumed.map((item) => item.latest), [committed], "never the remembered forming tick");
});

test("every hole left inside a partly filled accepted break splits the held reads", async () => {
  const held = [bar(T0)];
  const reloaded = span(T0 + 99_001, T0 + 100_000, 1, 2);
  const missing: Array<[number, number]> = [[T0 + 1, T0 + 99_000]];
  const { series, server, store, feed, recovery } = harness("1s", reloaded.at(-1)!.time, [...held, ...reloaded], { missing });
  recovery.capture(feed, series, held);
  recovery.capture(feed, series, held, { discoverTail: true });
  await recovery.recover(feed, () => true);
  assert.equal(recovery.required, false);
  // A block in the middle of the break is filled since, leaving two holes.
  missing.splice(0, 1, [T0 + 1, T0 + 39_999], [T0 + 40_300, T0 + 99_000]);
  store.applyRange(span(T0 + 40_000, T0 + 40_299, 1, 2));

  const suspended = store.snapshot().slice(-1);
  recovery.capture(feed, series, store.snapshot());
  server.state.latestClosed = reloaded[0]!.time + 100_498;
  store.applyRange(span(server.state.latestClosed - 499, server.state.latestClosed, 1, 2));
  recovery.capture(feed, series, suspended, { discoverTail: true });
  await recovery.recover(feed, () => true);
  assert.equal(recovery.required, false);
  assert.ok(server.reads.some(([start, end]) => start === T0 + 40_000 && end === T0 + 40_299),
    "the filled block is proved on its own");
});

test("backfill written into the skipped break does not block the sides it lies between", async () => {
  const held = span(T0, T0 + 1_499, 1);
  const latestClosed = held.at(-1)!.time + CAP_BARS + 8_000;
  const reloaded = span(latestClosed - 1_499, latestClosed, 1, 2);
  const inside = (held.at(-1)!.time + 50_000) * 1_000;
  const hooks: BackendHooks = {
    onRange: (_call, start, end) => {
      if (start === T0 && end === held.at(-1)!.time) {
        context.recovery.observeAvailability({ interval: "1s", startMs: inside, endMs: inside + 4_999_000 });
      }
    },
  };
  const context = harness("1s", latestClosed, [...held, ...reloaded], hooks);
  const { series, feed, recovery } = context;
  recovery.capture(feed, series, held);
  recovery.capture(feed, series, held.slice(-1), { discoverTail: true });
  await recovery.recover(feed, () => true);
  assert.equal(recovery.required, false);
});

test("held rows the source can no longer serve stop blocking once the window evicts them", async () => {
  const held = span(T0, T0 + 1_499, 1);
  const latestClosed = held.at(-1)!.time + CAP_BARS + 8_000;
  const reloaded = span(latestClosed - 1_499, latestClosed, 1, 2);
  const terminal: Array<[number, number]> = [[T0, held.at(-1)!.time]];
  const { series, store, feed, recovery } = harness("1s", latestClosed, [...held, ...reloaded], { terminal });
  recovery.capture(feed, series, held);
  recovery.capture(feed, series, held.slice(-1), { discoverTail: true });
  await recovery.recover(feed, () => true);
  assert.equal(recovery.required, true, "a retained held row that cannot be verified keeps recovery open");
  await recovery.recover(feed, () => true);
  assert.equal(recovery.required, true);
  // Healthy ticks then push those rows out of the window.
  store.replace(store.snapshot().filter((row) => row.time > held.at(-1)!.time));
  await recovery.recover(feed, () => true);
  assert.equal(recovery.required, false);
});

test("a forming-only window keeps the closed bucket recovery read before it", async () => {
  const latestClosed = T0 + 600;
  const { series, store, feed, recovery } = harness("1s", latestClosed, [bar(latestClosed + 1, 3, false)]);
  recovery.capture(feed, series, store.snapshot());
  await recovery.recover(feed, () => true);
  assert.equal(recovery.required, false);
  assert.deepEqual(times(store.snapshot()), [latestClosed, latestClosed + 1]);
});

test("a forming bar that closes while held rows are read is proved from a fresh tip", async () => {
  const held = span(T0, T0 + 1_499, 1);
  const latestClosed = held.at(-1)!.time + CAP_BARS + 8_000;
  const reloaded = span(latestClosed - 1_499, latestClosed, 1, 2);
  const forming = latestClosed + 1;
  const hooks: BackendHooks = {
    onRange: (_call, start, end) => {
      if (start !== T0 || end !== held.at(-1)!.time) return;
      context.server.state.latestClosed = forming;
      context.store.applyTick(bar(forming, 2));
      context.store.applyTick(bar(forming + 1, 4, false));
    },
  };
  const context = harness("1s", latestClosed, [...held, ...reloaded], hooks);
  const { series, store, feed, recovery } = context;
  recovery.capture(feed, series, held);
  recovery.capture(feed, series, held.slice(-1), { discoverTail: true });
  await recovery.recover(feed, () => true);
  assert.equal(recovery.required, false);
  assert.equal(store.last()?.time, forming + 1);
});

test("an accepted break survives its older edge while backfilled rows still bracket a hole", async () => {
  const held = [bar(T0)];
  const reloaded = span(T0 + 99_001, T0 + 100_000, 1, 2);
  const missing: Array<[number, number]> = [[T0 + 1, T0 + 99_000]];
  const { series, server, store, feed, recovery } = harness("1s", reloaded.at(-1)!.time, [...held, ...reloaded], { missing });
  recovery.capture(feed, series, held);
  recovery.capture(feed, series, held, { discoverTail: true });
  await recovery.recover(feed, () => true);
  assert.equal(recovery.required, false);
  missing.splice(0, 1, [T0 + 1, T0 + 39_999], [T0 + 40_300, T0 + 99_000]);
  store.applyRange(span(T0 + 40_000, T0 + 40_299, 1, 2));
  // The break's older edge leaves the window, then a short reconnect settles.
  store.replace(store.snapshot().filter((row) => row.time > T0));
  recovery.capture(feed, series, store.snapshot().slice(-1));
  await recovery.recover(feed, () => true);
  assert.equal(recovery.required, false);

  const suspended = store.snapshot().slice(-1);
  recovery.capture(feed, series, store.snapshot());
  server.state.latestClosed = reloaded[0]!.time + 100_498;
  store.applyRange(span(server.state.latestClosed - 499, server.state.latestClosed, 1, 2));
  recovery.capture(feed, series, suspended, { discoverTail: true });
  await recovery.recover(feed, () => true);
  assert.equal(recovery.required, false);
});

test("a streamed amendment to a row the window does not hold yet is not overwritten by staged reads", async () => {
  const held = span(T0, T0 + 1_499, 1);
  const latestClosed = held.at(-1)!.time + CAP_BARS + 8_000;
  // The reconnect reload has not populated the newest closed rows yet.
  const reloaded = span(latestClosed - 1_499, latestClosed - 10, 1, 2);
  const amendedTime = latestClosed - 5;
  const amended = bar(amendedTime, 9);
  const hooks: BackendHooks = {
    onRange: (_call, start, end) => {
      // The live side is staged; the amendment arrives while held rows are read.
      if (start !== T0 || end !== held.at(-1)!.time || context.server.corrections.has(amendedTime)) return;
      context.server.corrections.set(amendedTime, 9);
      context.feed.recordRealtimeRows(context.series, [amended]);
      context.store.applyTick(amended);
      context.recovery.observeAmendment(context.series, amended);
    },
  };
  const context = harness("1s", latestClosed, [...held, ...reloaded], hooks);
  const { series, store, feed, recovery } = context;
  recovery.capture(feed, series, held);
  recovery.capture(feed, series, held.slice(-1), { discoverTail: true });
  await recovery.recover(feed, () => true);
  assert.equal(store.getByTime(amendedTime as EpochSeconds)?.close, 9, "the amendment is not rolled back");
  assert.equal(recovery.required, true, "the attempt that read the older row does not commit it");
  await recovery.recover(feed, () => true);
  assert.equal(recovery.required, false);
  assert.equal(store.getByTime(amendedTime as EpochSeconds)?.close, 9);
});

test("holes left in an accepted break stay remembered however many blocks were filled in it", async () => {
  const held = [bar(T0)];
  const reloaded = span(T0 + 99_001, T0 + 100_000, 1, 2);
  const missing: Array<[number, number]> = [[T0 + 1, T0 + 99_000]];
  const { series, server, store, feed, recovery } = harness("1s", reloaded.at(-1)!.time, [...held, ...reloaded], { missing });
  recovery.capture(feed, series, held);
  recovery.capture(feed, series, held, { discoverTail: true });
  await recovery.recover(feed, () => true);
  assert.equal(recovery.required, false);
  // Backfill fills 20 scattered blocks inside the break, leaving 21 holes.
  const blocks = Array.from({ length: 20 }, (_, index) => T0 + 1_000 + index * 2_000);
  const holes: Array<[number, number]> = [[T0 + 1, blocks[0]! - 1]];
  blocks.forEach((first, index) => holes.push([first + 100, (blocks[index + 1] ?? T0 + 99_001) - 1]));
  missing.splice(0, missing.length, ...holes);
  for (const first of blocks) store.applyRange(span(first, first + 99, 1, 2));

  for (let reconnect = 1; reconnect <= 2; reconnect += 1) {
    const suspended = store.snapshot().slice(-1);
    recovery.capture(feed, series, store.snapshot());
    server.state.latestClosed += 500;
    store.applyRange(span(server.state.latestClosed - 499, server.state.latestClosed, 1, 2));
    recovery.capture(feed, series, suspended, { discoverTail: true });
    await recovery.recover(feed, () => true);
    assert.equal(recovery.required, false, `reconnect ${reconnect} settles without reading across a hole`);
  }
});

test("held rows behind a retention boundary stop blocking once the window evicts only them", async () => {
  const held = span(T0, T0 + 1_499, 1);
  const latestClosed = held.at(-1)!.time + CAP_BARS + 8_000;
  const reloaded = span(latestClosed - 1_499, latestClosed, 1, 2);
  const retainedFrom = T0 + 1_000;
  const { series, store, feed, recovery } = harness("1s", latestClosed, [...held, ...reloaded], { retainedFrom });
  recovery.capture(feed, series, held);
  recovery.capture(feed, series, held.slice(-1), { discoverTail: true });
  await recovery.recover(feed, () => true);
  assert.equal(recovery.required, true, "held rows the source no longer serves keep recovery open");
  // Healthy ticks push out only the rows before the retention boundary.
  store.replace(store.snapshot().filter((row) => row.time >= retainedFrom));
  await recovery.recover(feed, () => true);
  assert.equal(recovery.required, false, "the retained suffix is read back without waiting for its own eviction");
  assert.equal(store.getByTime(retainedFrom as EpochSeconds)?.close, 2);
});
