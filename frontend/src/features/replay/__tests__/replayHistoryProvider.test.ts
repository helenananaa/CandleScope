import assert from "node:assert/strict";
import test from "node:test";
import { act, createElement, useLayoutEffect } from "react";
import { createRoot } from "react-dom/client";

import { SeriesWindowStore } from "../../market-data/window/seriesWindowStore.js";
import { epochSeconds, partialMock } from "../../../test/testHelpers.js";
import {
  ReplayHistoryProvider,
  ReplayHistoryProtocolError,
  applyReplayHistoryPage,
  replayHistoryFirstPageBeforeMs,
  replayHistoryInitialBeforeMs,
  replayHistoryRevealRepairBeforeMs,
  replayHistoryStoreBeforeMs,
  replayHistoryViewportTransferNeedsLatestWindow,
  replayHistoryViewportTransferUnavailable,
  replayHistoryViewportBeforeMs,
} from "../replayHistoryProvider.js";
import type {
  ReplayHistoryIdentity,
  ReplayHistoryPage,
} from "../replayHistoryProvider.js";
import { replayUsesAuthoritativeSourceBucketProjection, rebuildReplayViewerSeries } from "../replayViewerProjection.js";
import { loadReplayReviewPrefix, REVIEW_PREFIX_MAX_BARS } from "../replayReviewPrefix.js";
import { useReplayHistoryRuntime, type ReplayHistoryRuntime } from "../useReplayHistoryRuntime.js";
import type { SurfaceViewportSnapshot } from "../../chart-representation/chartRepresentationTypes.js";
import type { ReplayRuntime } from "../useReplayRuntime.js";
import type { ReplayViewerRuntime } from "../useReplayViewerRuntime.js";


const DATA_EPOCH = `sha256:${"a".repeat(64)}` as const;
const HISTORY_EPOCH = `sha256:${"b".repeat(64)}` as const;
const BOUNDARY_MS = 1_800_000_300_000;
const IDENTITY: ReplayHistoryIdentity = {
  exchange: "binance",
  market_type: "spot",
  symbol: "BTCUSDT",
  source_kind: "BAR",
  base_interval: "1m",
  display_interval: "1m",
};

function bar(openTimeMs: number, intervalMs = 60_000) {
  return {
    open_time_ms: openTimeMs,
    close_time_ms: openTimeMs + intervalMs - 1,
    open: "100",
    high: "102",
    low: "99",
    close: "101",
    volume: "10",
    quote_volume: "1000",
    trades: 5,
    taker_buy_base: "4",
    taker_buy_quote: "400",
    first_base_open_ms: openTimeMs,
    last_base_open_ms: openTimeMs,
    component_count: 1,
    expected_components: 1,
    is_closed: true,
    synthetic: false,
  };
}

function response(overrides: Record<string, unknown> = {}) {
  return {
    protocol: "replay.v3",
    schema_version: "replay.history.v3",
    run_id: "run-1",
    session_id: "adapter-1",
    track_id: "track-1",
    identity: IDENTITY,
    data_epoch: DATA_EPOCH,
    history_epoch: HISTORY_EPOCH,
    history_boundary_ms: 1_800_000_000_000,
    history_policy: {
      schema_version: "replay.data-policy.v1",
      indicator_warmup_bars: 200,
      visible_history_lookback: {
        mode: "DURATION",
        duration_ms: 300_000,
      },
      visible_history_rows: 5,
      effective_warmup_bars: 200,
      forward_cache_ms: 86_400_000,
      interval_ms: 60_000,
      policy_hash: `sha256:${"c".repeat(64)}`,
    },
    revealed_boundary_ms: BOUNDARY_MS,
    bars: [bar(1_800_000_120_000), bar(1_800_000_180_000)],
    excluded_ranges: [],
    next_before_ms: 1_800_000_120_000,
    has_more: true,
    ...overrides,
  };
}

function provider(fetcher: typeof fetch, pendingRetryDelaysMs?: readonly number[]) {
  return new ReplayHistoryProvider({
    sessionId: "adapter-1",
    trackId: "track-1",
    identity: IDENTITY,
    fetcher,
    ...(pendingRetryDelaysMs === undefined ? {} : { pendingRetryDelaysMs }),
  });
}

test("review retains its latest event through twenty older pages and mixed chart intervals", async () => {
  const start = 1_800_000_000_000;
  const end = start + 25_000 * 60_000;
  let calls = 0;
  const history = provider(async () => {
    const last = end - calls++ * 1_000 * 60_000;
    const first = last - 1_000 * 60_000;
    return new Response(JSON.stringify(response({
      bars: Array.from({ length: 1_000 }, (_, i) => ({ ...bar(first + i * 60_000), close: String(100 + (first - start) / 60_000 + i) })),
      revealed_boundary_ms: end - 1, next_before_ms: first,
    })), { status: 200 });
  });
  const { source, bounded } = await loadReplayReviewPrefix(history, DATA_EPOCH, end - 1, new AbortController().signal, REVIEW_PREFIX_MAX_BARS);
  assert.equal(calls, 20);
  assert.equal(bounded, true);
  assert.equal(source.barCount, REVIEW_PREFIX_MAX_BARS);
  assert.equal(Number(source.snapshot()[0]!.time) * 1_000, end - 20_000 * 60_000);
  for (const interval of ["1m", "90m", "7m", "1d"]) {
    const target = new SeriesWindowStore({ maxBars: REVIEW_PREFIX_MAX_BARS });
    rebuildReplayViewerSeries(target, source, "1m", interval);
    const tail = target.snapshot().at(-1)!;
    assert.equal(tail.close, 25_099, interval);
    assert.equal(tail.replayLastBaseOpenMs, end - 60_000, interval);
    assert.ok(Number(tail.time) * 1_000 <= end - 1);
    if (interval === "1m") assert.equal(target.barCount, 20_000);
  }
});

test("review stops at a short terminal prefix and cancels stale selections", async () => {
  const history = provider(async () => new Response(JSON.stringify(response({ has_more: false })), { status: 200 }));
  const result = await loadReplayReviewPrefix(history, DATA_EPOCH, BOUNDARY_MS, new AbortController().signal);
  assert.equal(result.bounded, false);
  assert.equal(result.source.barCount, 2);
  const abort = new AbortController();
  const canceled = provider(async () => { abort.abort(); return new Response(JSON.stringify(response()), { status: 200 }); });
  await assert.rejects(loadReplayReviewPrefix(canceled, DATA_EPOCH, BOUNDARY_MS, abort.signal), { name: "AbortError" });
});

test("history provider deduplicates an in-flight before-page and stays on replay routes", async () => {
  const urls: string[] = [];
  let release: () => void = () => undefined;
  const gate = new Promise<void>((resolve) => { release = resolve; });
  const runtime = provider(async (input) => {
    urls.push(String(input));
    await gate;
    return new Response(JSON.stringify(response()), { status: 200 });
  });
  const request = {
    beforeMs: BOUNDARY_MS,
    revealedBoundaryMs: BOUNDARY_MS,
    dataEpoch: DATA_EPOCH,
    limit: 250,
  } as const;

  const first = runtime.loadBefore(request);
  const duplicate = runtime.loadBefore(request);
  assert.equal(urls.length, 1);
  release();
  assert.deepEqual(await first, await duplicate);
  assert.equal(urls.length, 1);
  assert.match(urls[0] ?? "", /^\/api\/v1\/replay\/runs\/session\/adapter-1\/history\?/);
  assert.match(urls[0] ?? "", /display_interval=1m/);
  assert.doesNotMatch(urls[0] ?? "", /klines|market|order.?book|liquidation|indicator/i);
});

test("history parser rejects source, epoch, unknown-field, and lookahead drift", async () => {
  const cases = [
    response({ identity: { ...IDENTITY, symbol: "ETHUSDT" } }),
    response({ data_epoch: `sha256:${"c".repeat(64)}` }),
    response({ bars: [bar(BOUNDARY_MS + 1)] }),
    response({
      bars: [bar(1_800_000_120_000), bar(1_800_000_240_000)],
    }),
    { ...response(), future_field: true },
  ];
  for (const payload of cases) {
    const runtime = provider(async () => new Response(JSON.stringify(payload), { status: 200 }));
    await assert.rejects(
      runtime.loadBefore({
        beforeMs: BOUNDARY_MS,
        revealedBoundaryMs: BOUNDARY_MS,
        dataEpoch: DATA_EPOCH,
        limit: 250,
      }),
      ReplayHistoryProtocolError,
    );
  }
});

test("independent chart providers share transport but own validated page objects", async () => {
  let release!: () => void;
  const gate = new Promise<void>((resolve) => { release = resolve; });
  let requests = 0;
  const fetcher: typeof fetch = async () => {
    requests += 1;
    await gate;
    return Response.json(response());
  };
  const charts = [provider(fetcher), provider(fetcher), provider(fetcher), provider(fetcher)];
  const pending = charts.map((chart) => chart.loadBefore({
    beforeMs: BOUNDARY_MS, revealedBoundaryMs: BOUNDARY_MS, dataEpoch: DATA_EPOCH,
  }));
  assert.equal(requests, 1);
  release();
  const pages = await Promise.all(pending);
  assert.deepEqual(pages[0], pages[1]);
  assert.notEqual(pages[0], pages[1]);
  assert.notEqual(pages[0]!.bars, pages[1]!.bars);
  assert.notEqual(pages[0]!.bars[0], pages[1]!.bars[0]);
  charts[0]!.cancel();
  assert.equal(charts[0]!.historyEpoch, null);
  assert.equal(charts[1]!.historyEpoch, HISTORY_EPOCH);
});

test("declared exchange gaps remain empty while history continues before them", async () => {
  const payload = response({
    bars: [bar(1_800_000_120_000), bar(1_800_000_240_000)],
    excluded_ranges: [{
      start_ms: 1_800_000_180_000,
      end_ms: 1_800_000_239_999,
      reason: "source_gap",
      source_reason: "replay_archive_gap",
    }],
    next_before_ms: 1_800_000_120_000,
  });
  const runtime = provider(async () => new Response(JSON.stringify(payload), { status: 200 }));
  const page = await runtime.loadBefore({
    beforeMs: BOUNDARY_MS,
    revealedBoundaryMs: BOUNDARY_MS,
    dataEpoch: DATA_EPOCH,
    limit: 250,
  });
  const store = new SeriesWindowStore({ maxBars: 100 });
  store.replace([
    { time: 1_800_000_300, open: 103, high: 104, low: 102, close: 103.5, volume: 8 },
  ]);

  applyReplayHistoryPage(store, page, {
    expectedBeforeMs: BOUNDARY_MS,
    contextHistory: true,
  });

  assert.deepEqual(store.snapshot().map((row) => Number(row.time)), [
    1_800_000_120,
    1_800_000_240,
    1_800_000_300,
  ]);
  assert.equal(store.snapshot().some((row) => Number(row.time) === 1_800_000_180), false);
  assert.deepEqual(page.excluded_ranges, payload.excluded_ranges);
});

test("declared market closures connect session bars without a gap notice (ADR-DATA-002 D2)", async () => {
  const closure = {
    start_ms: 1_800_000_180_000,
    end_ms: 1_800_000_299_999,
    reason: "market_closed",
    source_reason: "twelvedata.exchange-date.weekdays.utc",
  } as const;
  const payload = response({ bars: [bar(1_800_000_120_000)], excluded_ranges: [closure] });
  const runtime = provider(async () => new Response(JSON.stringify(payload), { status: 200 }));
  const page = await runtime.loadBefore({
    beforeMs: BOUNDARY_MS,
    revealedBoundaryMs: BOUNDARY_MS,
    dataEpoch: DATA_EPOCH,
    limit: 250,
  });
  const store = new SeriesWindowStore({ maxBars: 100 });
  store.replace([{ time: 1_800_000_300, open: 103, high: 104, low: 102, close: 103.5, volume: 8 }]);
  // The closure runs up to the replay cursor, so the page still connects.
  applyReplayHistoryPage(store, page, { expectedBeforeMs: BOUNDARY_MS, contextHistory: true });
  assert.deepEqual(store.snapshot().map((row) => Number(row.time)), [1_800_000_120, 1_800_000_300]);
  assert.deepEqual(page.excluded_ranges, [closure]);

  const unknown = provider(async () => new Response(JSON.stringify(response({
    bars: [bar(1_800_000_120_000)], excluded_ranges: [{ ...closure, reason: "holiday" }],
  })), { status: 200 }));
  await assert.rejects(unknown.loadBefore({
    beforeMs: BOUNDARY_MS, revealedBoundaryMs: BOUNDARY_MS, dataEpoch: DATA_EPOCH, limit: 250,
  }), ReplayHistoryProtocolError);
});

test("all-available policy may expose more rows than the execution warmup", async () => {
  const payload = response({
    history_policy: {
      schema_version: "replay.data-policy.v1",
      indicator_warmup_bars: 200,
      visible_history_lookback: {
        mode: "ALL_AVAILABLE",
        duration_ms: null,
      },
      visible_history_rows: 250_000,
      effective_warmup_bars: 200,
      forward_cache_ms: 86_400_000,
      interval_ms: 60_000,
      policy_hash: `sha256:${"d".repeat(64)}`,
    },
  });
  const runtime = provider(async () => new Response(JSON.stringify(payload), { status: 200 }));
  const page = await runtime.loadBefore({
    beforeMs: BOUNDARY_MS,
    revealedBoundaryMs: BOUNDARY_MS,
    dataEpoch: DATA_EPOCH,
    limit: 250,
  });
  assert.equal(page.history_policy.visible_history_rows, 250_000);
  assert.equal(page.history_policy.effective_warmup_bars, 200);
});

test("history application prepends once and preserves the authoritative replay tail", async () => {
  const runtime = provider(async () => new Response(JSON.stringify(response()), { status: 200 }));
  const page = await runtime.loadBefore({
    beforeMs: BOUNDARY_MS,
    revealedBoundaryMs: BOUNDARY_MS,
    dataEpoch: DATA_EPOCH,
    limit: 250,
  });
  const store = new SeriesWindowStore({ maxBars: 100 });
  store.replace([
    { time: 1_800_000_240, open: 103, high: 104, low: 102, close: 103.5, volume: 8 },
  ]);

  const expectedBeforeMs = replayHistoryStoreBeforeMs(store);
  assert.equal(expectedBeforeMs, 1_800_000_240_000);
  const first = applyReplayHistoryPage(store, page, {
    expectedBeforeMs: expectedBeforeMs!,
    contextHistory: true,
  });
  const duplicate = applyReplayHistoryPage(store, page, {
    contextHistory: true,
  });
  assert.equal(first.type, "prepend");
  assert.equal(duplicate.type, "noop");
  assert.deepEqual(store.snapshot().map((row) => Number(row.time)), [
    1_800_000_120,
    1_800_000_180,
    1_800_000_240,
  ]);
  assert.equal(store.last()?.close, 103.5);
  assert.equal(store.first()?.replayContextHistory, true);
  assert.equal(store.last()?.replayContextHistory, undefined);
});

test("initial display history starts at the replay seam instead of an incomplete warmup bucket", () => {
  assert.equal(
    replayHistoryInitialBeforeMs(946_684_800_000, "1h"),
    946_684_800_000,
  );
  assert.equal(
    replayHistoryInitialBeforeMs(946_684_860_000, "1h"),
    946_684_800_000,
  );
  assert.equal(replayHistoryInitialBeforeMs(null, "1h"), null);
  assert.equal(replayHistoryInitialBeforeMs(946_684_800_000, "invalid"), null);
});

test("non-blind coarse BAR history connects to the authoritative source-bucket seam", () => {
  const usesSourceBucketProjection = replayUsesAuthoritativeSourceBucketProjection(
    "bar",
    "1m",
    "1d",
  );
  assert.equal(usesSourceBucketProjection, true);
  const cases = [
    { interval: "1d", firstOpenMs: 946_598_400_000, calendarSeamMs: 946_684_800_000 },
    { interval: "3d", firstOpenMs: 946_598_400_000, calendarSeamMs: 946_598_400_000 },
    { interval: "1w", firstOpenMs: 945_648_000_000, calendarSeamMs: 946_252_800_000 },
    { interval: "1M", firstOpenMs: 941_414_400_000, calendarSeamMs: 946_684_800_000 },
  ] as const;

  for (const { interval, firstOpenMs, calendarSeamMs } of cases) {
    const store = new SeriesWindowStore({ maxBars: 100 });
    store.replace([{
      time: firstOpenMs / 1_000,
      open: 100,
      high: 101,
      low: 99,
      close: 100.5,
      volume: 1,
      replayClosed: true,
    }]);

    assert.equal(
      replayHistoryFirstPageBeforeMs(
        store,
        946_684_800_000,
        interval,
        usesSourceBucketProjection,
      ),
      firstOpenMs,
    );
    assert.equal(
      replayHistoryFirstPageBeforeMs(store, 946_684_800_000, interval, false),
      calendarSeamMs,
    );
  }
});

test("source-bucket history waits for its authoritative projection", () => {
  const store = new SeriesWindowStore({ maxBars: 100, intervalSeconds: 604_800 });

  assert.equal(
    replayHistoryFirstPageBeforeMs(store, 946_684_800_000, "1w", true),
    null,
  );
  assert.equal(
    replayHistoryFirstPageBeforeMs(store, 946_684_800_000, "1w", false),
    946_252_800_000,
  );
});

test("local first-page cursor falls back to the store when the replay seam is unavailable", () => {
  const store = new SeriesWindowStore({ maxBars: 100 });
  store.replace([{ time: 946_598_400, open: 100, high: 101, low: 99, close: 100.5, volume: 1 }]);

  assert.equal(
    replayHistoryFirstPageBeforeMs(store, null, "1d", false),
    946_598_400_000,
  );
});

test("viewport history targets the aligned bucket around an uncovered interval anchor", () => {
  const store = new SeriesWindowStore({ intervalSeconds: 3_600 });
  store.replace([{
    time: 946_771_200,
    open: 100,
    high: 101,
    low: 99,
    close: 100,
    volume: 1,
    replayCloseTimeMs: 946_774_799_999,
    replayLastBaseOpenMs: 946_772_000_000,
    sourceFromTime: 946_771_200,
    sourceToTime: 946_772_000,
  }]);

  assert.equal(replayHistoryViewportBeforeMs(store, {
    anchorSourceTime: 946_684_800,
    displayInterval: "1h",
    revealedBoundaryMs: 946_800_000_000,
  }), 946_688_400_000);
  assert.equal(replayHistoryViewportBeforeMs(store, {
    anchorSourceTime: 946_772_000,
    displayInterval: "1h",
    revealedBoundaryMs: 946_800_000_000,
  }), null);
  assert.equal(replayHistoryViewportBeforeMs(store, {
    anchorSourceTime: 946_774_000,
    displayInterval: "1h",
    revealedBoundaryMs: 946_800_000_000,
  }), 946_774_800_000, "a forming bucket's nominal close is not revealed coverage");
  assert.equal(replayHistoryViewportBeforeMs(store, {
    anchorSourceTime: 946_900_000,
    displayInterval: "1h",
    revealedBoundaryMs: 946_800_000_000,
  }), null);
});

test("a targeted history page settles when a display-bucket gap still leaves no anchor coverage", () => {
  const start = 946_684_800;
  const store = new SeriesWindowStore({ intervalSeconds: 900 });
  store.replace([
    {
      time: start,
      open: 100,
      high: 101,
      low: 99,
      close: 100,
      sourceFromTime: start,
      sourceToTime: start + 5 * 60,
    },
    {
      time: start + 15 * 60,
      open: 101,
      high: 102,
      low: 100,
      close: 101,
      sourceFromTime: start + 15 * 60,
      sourceToTime: start + 20 * 60,
    },
  ]);
  const transfer = {
    anchorSourceTime: start + 7 * 60,
    anchorTime: start + 7 * 60,
    axisMode: "time",
    barSpacing: 6,
    datasetKey: "viewer:1m",
    logicalSpan: 100,
    screenOffset: 50,
    sourceRange: null,
    surfaceConfigKey: "time",
  } as const;

  assert.equal(
    replayHistoryViewportTransferUnavailable(store, transfer, (start + 15 * 60) * 1_000),
    true,
  );
  assert.equal(replayHistoryViewportTransferUnavailable(store, transfer, null), false);
});

test("a forming anchor restores latest from a reactivated right-truncated interval cache", () => {
  const start = 946_684_800;
  const store = new SeriesWindowStore({
    intervalSeconds: 900,
    maxBars: 2,
    seriesKey: "replay-base|viewer:15m",
  });
  store.replace([{
    time: start + 15 * 60,
    open: 100,
    high: 101,
    low: 99,
    close: 100,
    sourceFromTime: start + 15 * 60,
    sourceToTime: start + 17 * 60,
  }]);
  store.applyRange([
    {
      time: start - 15 * 60,
      open: 98,
      high: 99,
      low: 97,
      close: 98,
      sourceFromTime: start - 15 * 60,
      sourceToTime: start - 60,
    },
    {
      time: start,
      open: 99,
      high: 100,
      low: 98,
      close: 99,
      sourceFromTime: start,
      sourceToTime: start + 14 * 60,
    },
  ]);
  const transfer = {
    anchorSourceTime: start + 17 * 60,
    anchorTime: start + 17 * 60,
    axisMode: "time",
    barSpacing: 6,
    datasetKey: "replay-base|viewer:1m",
    logicalSpan: 100,
    screenOffset: 50,
    sourceRange: null,
    surfaceConfigKey: "time",
  } as const;

  assert.equal(store.rightTruncated, true);
  assert.equal(replayHistoryViewportTransferNeedsLatestWindow(store, transfer, {
    displayInterval: "15m",
    revealedBoundaryMs: (start + 17 * 60) * 1_000,
  }), true);
});

test("viewport history uses calendar boundaries for monthly display intervals", () => {
  const store = new SeriesWindowStore();
  const january = Date.UTC(2000, 0, 15) / 1_000;
  assert.equal(replayHistoryViewportBeforeMs(store, {
    anchorSourceTime: january,
    displayInterval: "1M",
    revealedBoundaryMs: Date.UTC(2000, 5, 1),
  }), Date.UTC(2000, 1, 1));
});

test("revealed history repair replaces an elapsed partial left bucket without reading the future", () => {
  const dayMs = 86_400_000;
  const replayStartMs = 946_684_800_000;
  const initial = new SeriesWindowStore({ intervalSeconds: dayMs / 1_000 });
  initial.replace([{
    ...bar(replayStartMs - dayMs, dayMs),
    time: (replayStartMs - dayMs) / 1_000,
    replayCloseTimeMs: replayStartMs - 1,
    replayClosed: false,
  }]);
  assert.equal(
    replayHistoryRevealRepairBeforeMs(
      initial,
      replayStartMs,
      replayStartMs,
      "1d",
    ),
    null,
  );

  const store = new SeriesWindowStore({ intervalSeconds: dayMs / 1_000 });
  store.replace([
    {
      ...bar(replayStartMs - dayMs, dayMs),
      time: (replayStartMs - dayMs) / 1_000,
      replayCloseTimeMs: replayStartMs - 1,
      replayClosed: true,
      replayContextHistory: true,
    },
    {
      ...bar(replayStartMs + 3 * dayMs, dayMs),
      time: (replayStartMs + 3 * dayMs) / 1_000,
      replayCloseTimeMs: replayStartMs + 4 * dayMs - 1,
      replayClosed: false,
    },
    {
      ...bar(replayStartMs + 4 * dayMs, dayMs),
      time: (replayStartMs + 4 * dayMs) / 1_000,
      replayCloseTimeMs: replayStartMs + 5 * dayMs - 1,
      replayClosed: true,
    },
  ]);

  assert.equal(
    replayHistoryRevealRepairBeforeMs(
      store,
      replayStartMs,
      replayStartMs + 5 * dayMs - 1,
      "1d",
    ),
    replayStartMs + 4 * dayMs,
  );

  const forming = new SeriesWindowStore({ intervalSeconds: dayMs / 1_000 });
  forming.replace([{
    ...bar(replayStartMs, dayMs),
    time: replayStartMs / 1_000,
    replayCloseTimeMs: replayStartMs + dayMs - 1,
    replayClosed: false,
  }]);
  assert.equal(
    replayHistoryRevealRepairBeforeMs(
      forming,
      replayStartMs,
      replayStartMs + 60_000,
      "1d",
    ),
    null,
  );
});

test("revealed history repair detects a missing replay prefix and stops after continuity is restored", () => {
  const hourMs = 3_600_000;
  const replayStartMs = 946_684_800_000;
  const store = new SeriesWindowStore({ intervalSeconds: hourMs / 1_000 });
  store.replace([
    {
      ...bar(replayStartMs - hourMs, hourMs),
      time: (replayStartMs - hourMs) / 1_000,
      replayCloseTimeMs: replayStartMs - 1,
      replayClosed: true,
      replayContextHistory: true,
    },
    {
      ...bar(replayStartMs + 2 * hourMs, hourMs),
      time: (replayStartMs + 2 * hourMs) / 1_000,
      replayCloseTimeMs: replayStartMs + 3 * hourMs - 1,
      replayClosed: true,
    },
  ]);
  assert.equal(
    replayHistoryRevealRepairBeforeMs(
      store,
      replayStartMs,
      replayStartMs + 3 * hourMs - 1,
      "1h",
    ),
    replayStartMs + 2 * hourMs,
  );

  store.applyRange([
    {
      ...bar(replayStartMs, hourMs),
      time: replayStartMs / 1_000,
      replayCloseTimeMs: replayStartMs + hourMs - 1,
      replayClosed: true,
      replayContextHistory: true,
    },
    {
      ...bar(replayStartMs + hourMs, hourMs),
      time: (replayStartMs + hourMs) / 1_000,
      replayCloseTimeMs: replayStartMs + 2 * hourMs - 1,
      replayClosed: true,
      replayContextHistory: true,
    },
  ]);
  assert.equal(
    replayHistoryRevealRepairBeforeMs(
      store,
      replayStartMs,
      replayStartMs + 3 * hourMs - 1,
      "1h",
    ),
    null,
  );
});

test("initial display page replaces an overlapping partial warmup bucket", async () => {
  const runtime = provider(async () => new Response(JSON.stringify(response()), { status: 200 }));
  const page = await runtime.loadBefore({
    beforeMs: 1_800_000_240_000,
    revealedBoundaryMs: BOUNDARY_MS,
    dataEpoch: DATA_EPOCH,
    limit: 250,
  });
  const store = new SeriesWindowStore({ maxBars: 100 });
  store.replace([
    {
      time: 1_800_000_180,
      open: 90,
      high: 91,
      low: 89,
      close: 90.5,
      volume: 1,
      replayClosed: false,
    },
    {
      time: 1_800_000_240,
      open: 103,
      high: 104,
      low: 102,
      close: 103.5,
      volume: 8,
      replayClosed: true,
    },
  ]);

  const delta = applyReplayHistoryPage(store, page, {
    expectedBeforeMs: 1_800_000_240_000,
    contextHistory: true,
  });
  assert.equal(delta.type, "mid-merge");
  assert.deepEqual(store.snapshot().map((row) => Number(row.time)), [
    1_800_000_120,
    1_800_000_180,
    1_800_000_240,
  ]);
  assert.equal(store.snapshot()[1]?.replayClosed, true);
  assert.equal(store.snapshot()[1]?.replayContextHistory, true);
  assert.equal(store.last()?.replayContextHistory, undefined);
});

test("history application rejects a page that skips the authoritative source cursor", async () => {
  const runtime = provider(async () => new Response(JSON.stringify(response()), { status: 200 }));
  const page = await runtime.loadBefore({
    beforeMs: BOUNDARY_MS,
    revealedBoundaryMs: BOUNDARY_MS,
    dataEpoch: DATA_EPOCH,
    limit: 250,
  });
  const store = new SeriesWindowStore({ maxBars: 100 });
  store.replace([
    { time: 1_800_000_300, open: 103, high: 104, low: 102, close: 103.5, volume: 8 },
  ]);
  const expectedBeforeMs = replayHistoryStoreBeforeMs(store);
  assert.equal(expectedBeforeMs, 1_800_000_300_000);

  assert.throws(
    () => applyReplayHistoryPage(store, page, {
      expectedBeforeMs: expectedBeforeMs!,
    }),
    /does not connect to the authoritative replay source window/,
  );
  assert.deepEqual(store.snapshot().map((row) => Number(row.time)), [
    1_800_000_300,
  ]);
});

test("display-owned cursor extends coarse history without mutating execution bars", () => {
  const hourMs = 3_600_000;
  const initialFirstMs = 946_670_400_000;
  const execution = new SeriesWindowStore({ maxBars: 10_000 });
  execution.replace(Array.from({ length: 658 }, (_, index) => ({
    time: (initialFirstMs + index * 60_000) / 1_000,
    open: 100,
    high: 101,
    low: 99,
    close: 100,
    volume: 1,
  })));
  const executionSnapshot = structuredClone(execution.snapshot());
  const viewer = new SeriesWindowStore({ maxBars: 10_000, intervalSeconds: 3_600 });
  viewer.replace(Array.from({ length: 3 }, (_, index) => ({
    time: (initialFirstMs + index * hourMs) / 1_000,
    open: 100,
    high: 101,
    low: 99,
    close: 100,
    volume: 1,
  })));

  for (let pageIndex = 0; pageIndex < 3; pageIndex += 1) {
    const beforeMs = replayHistoryStoreBeforeMs(viewer);
    assert.notEqual(beforeMs, null);
    const pageStartMs = beforeMs! - 500 * hourMs;
    const bars = Array.from(
      { length: 500 },
      (_, index) => bar(pageStartMs + index * hourMs, hourMs),
    );
    const page = response({
      identity: { ...IDENTITY, display_interval: "1h" },
      history_boundary_ms: initialFirstMs - 20_000 * hourMs,
      revealed_boundary_ms: initialFirstMs + 658 * 60_000,
      bars,
      next_before_ms: pageStartMs,
      has_more: true,
    }) as unknown as ReplayHistoryPage;
    applyReplayHistoryPage(viewer, page, {
      expectedBeforeMs: beforeMs!,
      contextHistory: true,
    });
  }

  assert.deepEqual(execution.snapshot(), executionSnapshot);
  const rows = viewer.snapshot();
  assert.equal(rows.length, 1_503);
  for (let index = 1; index < rows.length; index += 1) {
    assert.equal(
      Number(rows[index]?.time) - Number(rows[index - 1]?.time),
      3_600,
    );
  }
  assert.equal(rows[0]?.replayContextHistory, true);
  assert.equal(rows.at(-4)?.replayContextHistory, true);
  assert.equal(rows.at(-3)?.replayContextHistory, undefined);
});

test("cancel aborts the active history request and a later epoch starts cleanly", async () => {
  const captured: { signal: AbortSignal | null } = { signal: null };
  const runtime = provider(async (_input, init) => {
    captured.signal = init?.signal ?? null;
    return await new Promise<Response>((_resolve, reject) => {
      captured.signal?.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError")), { once: true });
    });
  });
  const pending = runtime.loadBefore({
    beforeMs: BOUNDARY_MS,
    revealedBoundaryMs: BOUNDARY_MS,
    dataEpoch: DATA_EPOCH,
    limit: 250,
  });
  runtime.cancel();
  await assert.rejects(pending, { name: "AbortError" });
  assert.equal(captured.signal?.aborted, true);
  assert.equal(runtime.historyEpoch, null);
});

test("revealing a blind BAR start reopens exhausted chart history on the same track", async (context) => {
  const scope = globalThis as Record<string, unknown>;
  const shims = { window: globalThis, HTMLIFrameElement: class {}, IS_REACT_ACT_ENVIRONMENT: true };
  for (const [name, value] of Object.entries(shims)) {
    const previous = scope[name];
    scope[name] = value;
    context.after(() => { if (previous === undefined) delete scope[name]; else scope[name] = previous; });
  }
  const noop = () => {};
  const document: Record<string, unknown> = { nodeType: 9, nodeName: "#document", activeElement: null,
    addEventListener: noop, removeEventListener: noop };
  const container = { nodeType: 1, nodeName: "DIV", tagName: "DIV", namespaceURI: "http://www.w3.org/1999/xhtml",
    ownerDocument: document, addEventListener: noop, removeEventListener: noop };
  document.documentElement = document.body = container;
  const root = createRoot(container as unknown as Element);
  const warmupStart = BOUNDARY_MS - 120_000;
  const olderStart = warmupStart - 60_000;
  const revealEpoch = `sha256:${"e".repeat(64)}` as const;
  let revealed = false;
  const requested: (string | null)[] = [];
  context.mock.method(globalThis, "fetch", async (input: string) => {
    const params = new URL(input, "http://fixture.test").searchParams;
    const before = Number(params.get("before_ms"));
    const epoch = params.get("history_epoch");
    requested.push(epoch);
    if (revealed && epoch === HISTORY_EPOCH) return Response.json({
      error: { code: "HISTORY_EPOCH_MISMATCH", message: "history changed" },
    }, { status: 409 });
    const first = revealed ? olderStart : warmupStart;
    const rows = [];
    for (let time = first; time < before; time += 60_000) rows.push(bar(time));
    return Response.json(response({
      history_epoch: revealed ? revealEpoch : HISTORY_EPOCH,
      history_boundary_ms: first,
      history_policy: revealed ? { ...response().history_policy,
        visible_history_lookback: { mode: "ALL_AVAILABLE", duration_ms: null } } : response().history_policy,
      bars: rows, next_before_ms: rows[0]?.open_time_ms ?? before, has_more: false,
    }));
  });
  const seriesStore = new SeriesWindowStore({ maxBars: 100, intervalSeconds: 60 });
  seriesStore.replace([{ time: epochSeconds(warmupStart / 1000), open: 100, high: 102, low: 99, close: 101, volume: 10 }]);
  const viewer = partialMock<ReplayViewerRuntime>({
    seriesStore, actions: partialMock<ReplayViewerRuntime["actions"]>({}),
    viewerState: partialMock<NonNullable<ReplayViewerRuntime["viewerState"]>>({
      run_id: "run-1", selected_track_id: "track-1", display_interval: "1m",
    }),
  });
  const probe: { history?: ReplayHistoryRuntime } = {};
  function Host({ disclosed }: { disclosed: boolean }) {
    const store = partialMock<ReplayRuntime["store"]>({
      sessionId: "adapter-1", dataEpoch: DATA_EPOCH, generation: 1, revealed: disclosed,
      replayStartMs: BOUNDARY_MS, virtualTimeMs: BOUNDARY_MS, sourceSequence: 0,
      sessionConfig: partialMock<NonNullable<ReplayRuntime["store"]["sessionConfig"]>>({
        exchange: "binance", market_type: "spot", symbol: "BTCUSDT", source_kind: "bar", base_interval: "1m",
      }),
    });
    const history = useReplayHistoryRuntime(partialMock<ReplayRuntime>({
      store, replayStore: partialMock<ReplayRuntime["replayStore"]>({ seriesStore }),
    }), viewer);
    useLayoutEffect(() => { probe.history = history; });
    return null;
  }
  try {
    await act(async () => { root.render(createElement(Host, { disclosed: false })); });
    await act(async () => { await probe.history!.loadMoreLeft(); });
    assert.equal(probe.history!.historyEpoch, HISTORY_EPOCH);
    assert.equal(probe.history!.hasMore, false);
    assert.equal(seriesStore.first()?.time, warmupStart / 1000);

    revealed = true;
    await act(async () => { root.render(createElement(Host, { disclosed: true })); });
    assert.equal(probe.history!.hasMore, true);
    await act(async () => { await probe.history!.loadMoreLeft(); });
    assert.deepEqual(requested, [null, null]);
    assert.equal(probe.history!.historyEpoch, revealEpoch);
    assert.equal(seriesStore.first()?.time, olderStart / 1000);
  } finally {
    await act(async () => { root.unmount(); });
  }
});


test("a closed-bar tail snapshot pages back to its window and a rewind reopens exhausted history", async (context) => {
  const scope = globalThis as Record<string, unknown>;
  const shims = { window: globalThis, HTMLIFrameElement: class {}, IS_REACT_ACT_ENVIRONMENT: true };
  for (const [name, value] of Object.entries(shims)) {
    const previous = scope[name];
    scope[name] = value;
    context.after(() => { if (previous === undefined) delete scope[name]; else scope[name] = previous; });
  }
  const noop = () => {};
  const document: Record<string, unknown> = { nodeType: 9, nodeName: "#document", activeElement: null,
    addEventListener: noop, removeEventListener: noop };
  const container = { nodeType: 1, nodeName: "DIV", tagName: "DIV", namespaceURI: "http://www.w3.org/1999/xhtml",
    ownerDocument: document, addEventListener: noop, removeEventListener: noop };
  document.documentElement = document.body = container;
  const root = createRoot(container as unknown as Element);
  // Six closed minutes exist before the first chart row; pages hold two.
  const floor = BOUNDARY_MS - 7 * 60_000;
  const before: number[] = [];
  context.mock.method(globalThis, "fetch", async (input: string) => {
    const end = Number(new URL(input, "http://fixture.test").searchParams.get("before_ms"));
    before.push(end);
    const rows = [end - 120_000, end - 60_000].filter(time => time >= floor).map(time => bar(time));
    return Response.json(response({ history_boundary_ms: floor, bars: rows,
      next_before_ms: rows[0]?.open_time_ms ?? end, has_more: (rows[0]?.open_time_ms ?? floor) > floor }));
  });
  const row = (time: number) => ({ time: epochSeconds(time / 1000), open: 100, high: 102, low: 99, close: 101, volume: 10 });
  const seriesStore = new SeriesWindowStore({ maxBars: 100, intervalSeconds: 60 });
  seriesStore.replace([row(BOUNDARY_MS - 60_000)]);
  const viewer = partialMock<ReplayViewerRuntime>({
    seriesStore, actions: partialMock<ReplayViewerRuntime["actions"]>({}),
    viewerState: partialMock<NonNullable<ReplayViewerRuntime["viewerState"]>>({
      run_id: "run-1", selected_track_id: "track-1", display_interval: "1m",
    }),
  });
  const probe: { history?: ReplayHistoryRuntime } = {};
  function Host({ historyTargetBars }: { historyTargetBars: number }) {
    const store = partialMock<ReplayRuntime["store"]>({
      sessionId: "adapter-1", dataEpoch: DATA_EPOCH, generation: 1, revealed: true, historyTargetBars,
      replayStartMs: BOUNDARY_MS - 60_000, virtualTimeMs: BOUNDARY_MS, sourceSequence: 0,
      sessionConfig: partialMock<NonNullable<ReplayRuntime["store"]["sessionConfig"]>>({
        exchange: "binance", market_type: "spot", symbol: "BTCUSDT", source_kind: "bar", base_interval: "1m",
      }),
    });
    const history = useReplayHistoryRuntime(partialMock<ReplayRuntime>({
      store, replayStore: partialMock<ReplayRuntime["replayStore"]>({ seriesStore }),
    }), viewer);
    useLayoutEffect(() => { probe.history = history; });
    return null;
  }
  const settle = async () => {
    for (let turn = 0; turn < 20; turn += 1) {
      await act(async () => { await new Promise(resolve => setTimeout(resolve, 0)); });
    }
  };
  try {
    // A v1 snapshot carried its whole window: no target, no page.
    await act(async () => { root.render(createElement(Host, { historyTargetBars: 0 })); });
    await settle();
    assert.deepEqual(before, []);

    // The snapshot window held five closed bars: page until the chart has them.
    await act(async () => { root.render(createElement(Host, { historyTargetBars: 5 })); });
    await settle();
    assert.equal(seriesStore.barCount, 5);
    assert.deepEqual(before, [BOUNDARY_MS - 60_000, BOUNDARY_MS - 180_000]);
    assert.equal(probe.history!.hasMore, true);

    // Paging further reaches the start of history.
    await act(async () => { await probe.history!.loadMoreLeft(); });
    await act(async () => { await probe.history!.loadMoreLeft(); });
    assert.equal(probe.history!.hasMore, false);
    assert.equal(seriesStore.first()?.time, floor / 1000);

    // A rewind empties the chart and rebuilds it from the restored tail. The
    // older history is not exhausted for that window, so paging resumes.
    before.length = 0;
    await act(async () => {
      seriesStore.clear({ source: "replay-cell-authority-change" });
      seriesStore.replace([row(BOUNDARY_MS - 60_000)]);
    });
    await settle();
    assert.equal(probe.history!.hasMore, true);
    assert.equal(seriesStore.barCount, 5);
    assert.deepEqual(before, [BOUNDARY_MS - 60_000, BOUNDARY_MS - 180_000]);
  } finally {
    await act(async () => { root.unmount(); });
  }
});


test("pages that fill a closed-bar tail target never push the newest rows out of a full chart", async (context) => {
  const scope = globalThis as Record<string, unknown>;
  const shims = { window: globalThis, HTMLIFrameElement: class {}, IS_REACT_ACT_ENVIRONMENT: true };
  for (const [name, value] of Object.entries(shims)) {
    const previous = scope[name];
    scope[name] = value;
    context.after(() => { if (previous === undefined) delete scope[name]; else scope[name] = previous; });
  }
  const noop = () => {};
  const document: Record<string, unknown> = { nodeType: 9, nodeName: "#document", activeElement: null,
    addEventListener: noop, removeEventListener: noop };
  const container = { nodeType: 1, nodeName: "DIV", tagName: "DIV", namespaceURI: "http://www.w3.org/1999/xhtml",
    ownerDocument: document, addEventListener: noop, removeEventListener: noop };
  document.documentElement = document.body = container;
  const root = createRoot(container as unknown as Element);
  const floor = BOUNDARY_MS - 30 * 60_000;
  const limits: number[] = [];
  // The fixture server ignores the limit and always answers with two rows.
  context.mock.method(globalThis, "fetch", async (input: string) => {
    const url = new URL(input, "http://fixture.test");
    const end = Number(url.searchParams.get("before_ms"));
    limits.push(Number(url.searchParams.get("limit")));
    const rows = [end - 120_000, end - 60_000].map(time => bar(time));
    return Response.json(response({ history_boundary_ms: floor, bars: rows,
      next_before_ms: rows[0]!.open_time_ms, has_more: true }));
  });
  const row = (time: number) => ({ time: epochSeconds(time / 1000), open: 100, high: 102, low: 99, close: 101, volume: 10 });
  // The server window is larger than this chart's budget.
  const seriesStore = new SeriesWindowStore({ maxBars: 4, intervalSeconds: 60 });
  seriesStore.replace([row(BOUNDARY_MS - 60_000)]);
  const viewer = partialMock<ReplayViewerRuntime>({
    seriesStore, actions: partialMock<ReplayViewerRuntime["actions"]>({}),
    viewerState: partialMock<NonNullable<ReplayViewerRuntime["viewerState"]>>({
      run_id: "run-1", selected_track_id: "track-1", display_interval: "1m",
    }),
  });
  function Host() {
    const store = partialMock<ReplayRuntime["store"]>({
      sessionId: "adapter-1", dataEpoch: DATA_EPOCH, generation: 1, revealed: true, historyTargetBars: 10_000,
      replayStartMs: BOUNDARY_MS - 60_000, virtualTimeMs: BOUNDARY_MS, sourceSequence: 0,
      sessionConfig: partialMock<NonNullable<ReplayRuntime["store"]["sessionConfig"]>>({
        exchange: "binance", market_type: "spot", symbol: "BTCUSDT", source_kind: "bar", base_interval: "1m",
      }),
    });
    useReplayHistoryRuntime(partialMock<ReplayRuntime>({
      store, replayStore: partialMock<ReplayRuntime["replayStore"]>({ seriesStore }),
    }), viewer);
    return null;
  }
  try {
    await act(async () => { root.render(createElement(Host)); });
    for (let turn = 0; turn < 20; turn += 1) {
      await act(async () => { await new Promise(resolve => setTimeout(resolve, 0)); });
    }
    // The second page asked for the one free slot and kept only its newest row.
    assert.deepEqual(limits, [3, 1]);
    assert.equal(seriesStore.barCount, 4);
    assert.equal(seriesStore.rightTruncated, false);
    assert.equal(seriesStore.last()?.time, (BOUNDARY_MS - 60_000) / 1000);
  } finally {
    await act(async () => { root.unmount(); });
  }
});

test("a closed-bar tail fill asks only for the rows the snapshot left out and restarts after a forward reset", async (context) => {
  const scope = globalThis as Record<string, unknown>;
  const shims = { window: globalThis, HTMLIFrameElement: class {}, IS_REACT_ACT_ENVIRONMENT: true };
  for (const [name, value] of Object.entries(shims)) {
    const previous = scope[name];
    scope[name] = value;
    context.after(() => { if (previous === undefined) delete scope[name]; else scope[name] = previous; });
  }
  const noop = () => {};
  const document: Record<string, unknown> = { nodeType: 9, nodeName: "#document", activeElement: null,
    addEventListener: noop, removeEventListener: noop };
  const container = { nodeType: 1, nodeName: "DIV", tagName: "DIV", namespaceURI: "http://www.w3.org/1999/xhtml",
    ownerDocument: document, addEventListener: noop, removeEventListener: noop };
  document.documentElement = document.body = container;
  const root = createRoot(container as unknown as Element);
  // The frozen warmup has ten bars before the replay start. The server
  // honours the limit and stops at the warmup start.
  const start = BOUNDARY_MS - 60_000;
  const floor = start - 10 * 60_000;
  const requests: { before: number; limit: number }[] = [];
  context.mock.method(globalThis, "fetch", async (input: string) => {
    const url = new URL(input, "http://fixture.test");
    const end = Number(url.searchParams.get("before_ms"));
    const limit = Number(url.searchParams.get("limit"));
    requests.push({ before: end, limit });
    const rows: ReturnType<typeof bar>[] = [];
    for (let time = end - 60_000; time >= floor && rows.length < limit; time -= 60_000) rows.unshift(bar(time));
    return Response.json(response({ history_boundary_ms: floor, bars: rows, revealed_boundary_ms: start,
      next_before_ms: rows[0]?.open_time_ms ?? end, has_more: (rows[0]?.open_time_ms ?? floor) > floor }));
  });
  const row = (time: number) => ({ time: epochSeconds(time / 1000), open: 100, high: 102, low: 99, close: 101,
    volume: 10, replayClosed: true });
  // At the start the snapshot held the last three warmup bars of the ten.
  const seriesStore = new SeriesWindowStore({ maxBars: 100, intervalSeconds: 60 });
  seriesStore.replace([3, 2, 1].map(back => row(start - back * 60_000)));
  const viewer = partialMock<ReplayViewerRuntime>({
    seriesStore, actions: partialMock<ReplayViewerRuntime["actions"]>({}),
    viewerState: partialMock<NonNullable<ReplayViewerRuntime["viewerState"]>>({
      run_id: "run-1", selected_track_id: "track-1", display_interval: "1m",
    }),
  });
  const probe: { history?: ReplayHistoryRuntime } = {};
  function Host({ historyTargetBars }: { historyTargetBars: number }) {
    const store = partialMock<ReplayRuntime["store"]>({
      sessionId: "adapter-1", dataEpoch: DATA_EPOCH, generation: 1, revealed: true, historyTargetBars,
      replayStartMs: start, virtualTimeMs: start, sourceSequence: 0,
      sessionConfig: partialMock<NonNullable<ReplayRuntime["store"]["sessionConfig"]>>({
        exchange: "binance", market_type: "spot", symbol: "BTCUSDT", source_kind: "bar", base_interval: "1m",
      }),
    });
    const history = useReplayHistoryRuntime(partialMock<ReplayRuntime>({
      store, replayStore: partialMock<ReplayRuntime["replayStore"]>({ seriesStore }),
    }), viewer);
    useLayoutEffect(() => { probe.history = history; });
    return null;
  }
  const settle = async () => {
    for (let turn = 0; turn < 20; turn += 1) {
      await act(async () => { await new Promise(resolve => setTimeout(resolve, 0)); });
    }
  };
  try {
    // One page, before the oldest bar shown rather than the replay start,
    // for the seven warmup bars the snapshot left out.
    await act(async () => { root.render(createElement(Host, { historyTargetBars: 10 })); });
    await settle();
    assert.deepEqual(requests, [{ before: start - 3 * 60_000, limit: 7 }]);
    assert.equal(seriesStore.barCount, 10);
    assert.equal(seriesStore.first()?.time, floor / 1000);
    assert.equal(probe.history!.hasMore, false);

    // A forward snapshot that starts after these rows replaces them. The
    // old window's exhausted history does not stop the new fill.
    requests.length = 0;
    await act(async () => {
      seriesStore.replace([row(start - 60_000)], { replayHistoryReset: true });
    });
    await settle();
    assert.equal(probe.history!.hasMore, false);
    assert.deepEqual(requests, [{ before: start - 60_000, limit: 9 }]);
    assert.equal(seriesStore.barCount, 10);
  } finally {
    await act(async () => { root.unmount(); });
  }
});

test("a page still loading when the chart starts over is aborted and the new window is filled", async (context) => {
  const scope = globalThis as Record<string, unknown>;
  const shims = { window: globalThis, HTMLIFrameElement: class {}, IS_REACT_ACT_ENVIRONMENT: true };
  for (const [name, value] of Object.entries(shims)) {
    const previous = scope[name];
    scope[name] = value;
    context.after(() => { if (previous === undefined) delete scope[name]; else scope[name] = previous; });
  }
  const noop = () => {};
  const document: Record<string, unknown> = { nodeType: 9, nodeName: "#document", activeElement: null,
    addEventListener: noop, removeEventListener: noop };
  const container = { nodeType: 1, nodeName: "DIV", tagName: "DIV", namespaceURI: "http://www.w3.org/1999/xhtml",
    ownerDocument: document, addEventListener: noop, removeEventListener: noop };
  document.documentElement = document.body = container;
  const root = createRoot(container as unknown as Element);
  const start = BOUNDARY_MS - 60_000;
  const floor = start - 10 * 60_000;
  const later = start + 30 * 60_000;
  const requests: { before: number; limit: number }[] = [];
  let hold: (() => void) | null = null;
  context.mock.method(globalThis, "fetch", async (input: string) => {
    const url = new URL(input, "http://fixture.test");
    const end = Number(url.searchParams.get("before_ms"));
    const limit = Number(url.searchParams.get("limit"));
    requests.push({ before: end, limit });
    // The first page is still on its way when the chart starts over.
    if (requests.length === 1) await new Promise<void>(resolve => { hold = resolve; });
    const rows: ReturnType<typeof bar>[] = [];
    for (let time = end - 60_000; time >= floor && rows.length < limit; time -= 60_000) rows.unshift(bar(time));
    return Response.json(response({ history_boundary_ms: floor, bars: rows, revealed_boundary_ms: later,
      next_before_ms: rows[0]?.open_time_ms ?? end, has_more: (rows[0]?.open_time_ms ?? floor) > floor }));
  });
  const row = (time: number) => ({ time: epochSeconds(time / 1000), open: 100, high: 102, low: 99, close: 101,
    volume: 10, replayClosed: true });
  const seriesStore = new SeriesWindowStore({ maxBars: 100, intervalSeconds: 60 });
  seriesStore.replace([3, 2, 1].map(back => row(start - back * 60_000)));
  const viewer = partialMock<ReplayViewerRuntime>({
    seriesStore, actions: partialMock<ReplayViewerRuntime["actions"]>({}),
    viewerState: partialMock<NonNullable<ReplayViewerRuntime["viewerState"]>>({
      run_id: "run-1", selected_track_id: "track-1", display_interval: "1m",
    }),
  });
  function Host() {
    const store = partialMock<ReplayRuntime["store"]>({
      sessionId: "adapter-1", dataEpoch: DATA_EPOCH, generation: 1, revealed: true, historyTargetBars: 10,
      replayStartMs: start, virtualTimeMs: later, sourceSequence: 0,
      sessionConfig: partialMock<NonNullable<ReplayRuntime["store"]["sessionConfig"]>>({
        exchange: "binance", market_type: "spot", symbol: "BTCUSDT", source_kind: "bar", base_interval: "1m",
      }),
    });
    useReplayHistoryRuntime(partialMock<ReplayRuntime>({
      store, replayStore: partialMock<ReplayRuntime["replayStore"]>({ seriesStore }),
    }), viewer);
    return null;
  }
  const settle = async () => {
    for (let turn = 0; turn < 20; turn += 1) {
      await act(async () => { await new Promise(resolve => setTimeout(resolve, 0)); });
    }
  };
  try {
    await act(async () => { root.render(createElement(Host)); });
    await settle();
    assert.deepEqual(requests, [{ before: start - 3 * 60_000, limit: 7 }]);
    // A forward snapshot replaces the chart with a tail that starts later.
    // The old page is aborted, so the new window pages at once.
    await act(async () => {
      seriesStore.replace([3, 2, 1].map(back => row(later - back * 60_000)), { replayHistoryReset: true });
    });
    await settle();
    assert.deepEqual(requests.slice(1), [{ before: later - 3 * 60_000, limit: 7 }]);
    assert.equal(seriesStore.barCount, 10);
    assert.equal(seriesStore.first()?.time, (later - 10 * 60_000) / 1000);
    // The old window's page, answered late, does not land.
    await act(async () => { hold!(); });
    await settle();
    assert.equal(requests.length, 2);
    assert.equal(seriesStore.barCount, 10);
    assert.equal(seriesStore.first()?.time, (later - 10 * 60_000) / 1000);
  } finally {
    await act(async () => { root.unmount(); });
  }
});

test("a seam repair page is not cut to the rows a tail snapshot left out", async (context) => {
  const scope = globalThis as Record<string, unknown>;
  const shims = { window: globalThis, HTMLIFrameElement: class {}, IS_REACT_ACT_ENVIRONMENT: true };
  for (const [name, value] of Object.entries(shims)) {
    const previous = scope[name];
    scope[name] = value;
    context.after(() => { if (previous === undefined) delete scope[name]; else scope[name] = previous; });
  }
  const noop = () => {};
  const document: Record<string, unknown> = { nodeType: 9, nodeName: "#document", activeElement: null,
    addEventListener: noop, removeEventListener: noop };
  const container = { nodeType: 1, nodeName: "DIV", tagName: "DIV", namespaceURI: "http://www.w3.org/1999/xhtml",
    ownerDocument: document, addEventListener: noop, removeEventListener: noop };
  document.documentElement = document.body = container;
  const root = createRoot(container as unknown as Element);
  const start = BOUNDARY_MS - 60 * 60_000;
  const requests: { before: number; limit: number }[] = [];
  context.mock.method(globalThis, "fetch", async (input: string) => {
    const url = new URL(input, "http://fixture.test");
    const end = Number(url.searchParams.get("before_ms"));
    const limit = Number(url.searchParams.get("limit"));
    requests.push({ before: end, limit });
    const rows: ReturnType<typeof bar>[] = [];
    for (let time = end - 60_000; time >= start - 100 * 60_000 && rows.length < limit; time -= 60_000) rows.unshift(bar(time));
    return Response.json(response({ history_boundary_ms: start - 100 * 60_000, bars: rows, revealed_boundary_ms: BOUNDARY_MS,
      next_before_ms: rows[0]?.open_time_ms ?? end, has_more: true }));
  });
  const row = (minute: number, contextRow = false) => ({ time: epochSeconds((start + minute * 60_000) / 1000),
    open: 100, high: 102, low: 99, close: 101, volume: 10, replayClosed: true,
    replayCloseTimeMs: start + (minute + 1) * 60_000 - 1, replayLastBaseOpenMs: start + minute * 60_000,
    ...(contextRow ? { replayContextHistory: true } : {}) });
  // Several snapshots landed between two chart refreshes: the chart kept
  // minutes 0..9 and the series now starts at minute 26.
  const seriesStore = new SeriesWindowStore({ maxBars: 1_000, intervalSeconds: 60 });
  seriesStore.replace([...Array.from({ length: 10 }, (_, minute) => row(minute, true)),
    ...[26, 27, 28].map(minute => row(minute))]);
  const viewer = partialMock<ReplayViewerRuntime>({
    seriesStore, actions: partialMock<ReplayViewerRuntime["actions"]>({}),
    viewerState: partialMock<NonNullable<ReplayViewerRuntime["viewerState"]>>({
      run_id: "run-1", selected_track_id: "track-1", display_interval: "1m",
    }),
  });
  function Host() {
    const store = partialMock<ReplayRuntime["store"]>({
      sessionId: "adapter-1", dataEpoch: DATA_EPOCH, generation: 1, revealed: true, historyTargetBars: 15,
      replayStartMs: start, virtualTimeMs: BOUNDARY_MS, sourceSequence: 0,
      sessionConfig: partialMock<NonNullable<ReplayRuntime["store"]["sessionConfig"]>>({
        exchange: "binance", market_type: "spot", symbol: "BTCUSDT", source_kind: "bar", base_interval: "1m",
      }),
    });
    useReplayHistoryRuntime(partialMock<ReplayRuntime>({
      store, replayStore: partialMock<ReplayRuntime["replayStore"]>({ seriesStore }),
    }), viewer);
    return null;
  }
  try {
    await act(async () => { root.render(createElement(Host)); });
    for (let turn = 0; turn < 20; turn += 1) {
      await act(async () => { await new Promise(resolve => setTimeout(resolve, 0)); });
    }
    // The repair bridges all 16 missing minutes, not the two the target lacks.
    assert.deepEqual(requests[0], { before: start + 26 * 60_000, limit: 500 });
    const minutes = seriesStore.snapshot().map(item => (Number(item.time) * 1_000 - start) / 60_000);
    for (let minute = 0; minute <= 28; minute += 1) assert.ok(minutes.includes(minute), `minute ${minute}`);
  } finally {
    await act(async () => { root.unmount(); });
  }
});

test("a repair that opens the chart keeps the newest rows when playback adds bars during the page", async (context) => {
  const scope = globalThis as Record<string, unknown>;
  const shims = { window: globalThis, HTMLIFrameElement: class {}, IS_REACT_ACT_ENVIRONMENT: true };
  for (const [name, value] of Object.entries(shims)) {
    const previous = scope[name];
    scope[name] = value;
    context.after(() => { if (previous === undefined) delete scope[name]; else scope[name] = previous; });
  }
  const noop = () => {};
  const document: Record<string, unknown> = { nodeType: 9, nodeName: "#document", activeElement: null,
    addEventListener: noop, removeEventListener: noop };
  const container = { nodeType: 1, nodeName: "DIV", tagName: "DIV", namespaceURI: "http://www.w3.org/1999/xhtml",
    ownerDocument: document, addEventListener: noop, removeEventListener: noop };
  document.documentElement = document.body = container;
  const root = createRoot(container as unknown as Element);
  const start = BOUNDARY_MS - 60 * 60_000;
  const row = (minute: number) => ({ time: epochSeconds((start + minute * 60_000) / 1000),
    open: 100, high: 102, low: 99, close: 101, volume: 10, replayClosed: true,
    replayCloseTimeMs: start + (minute + 1) * 60_000 - 1, replayLastBaseOpenMs: start + minute * 60_000 });
  // A closed-bar tail that opens after the replay start: the first page is a
  // seam repair at the chart's oldest row that also fills the snapshot target.
  const seriesStore = new SeriesWindowStore({ maxBars: 6, intervalSeconds: 60 });
  seriesStore.replace([26, 27, 28].map(row));
  const requests: { before: number; limit: number }[] = [];
  context.mock.method(globalThis, "fetch", async (input: string) => {
    const url = new URL(input, "http://fixture.test");
    const end = Number(url.searchParams.get("before_ms"));
    const limit = Number(url.searchParams.get("limit"));
    requests.push({ before: end, limit });
    // Playback reveals two more bars while the first page is in flight.
    if (requests.length === 1) for (const minute of [29, 30]) seriesStore.applyTick(row(minute));
    const rows: ReturnType<typeof bar>[] = [];
    for (let time = end - 60_000; time >= start && rows.length < limit; time -= 60_000) rows.unshift(bar(time));
    return Response.json(response({ history_boundary_ms: start, bars: rows, revealed_boundary_ms: BOUNDARY_MS,
      next_before_ms: rows[0]?.open_time_ms ?? end, has_more: true }));
  });
  const viewer = partialMock<ReplayViewerRuntime>({
    seriesStore, actions: partialMock<ReplayViewerRuntime["actions"]>({}),
    viewerState: partialMock<NonNullable<ReplayViewerRuntime["viewerState"]>>({
      run_id: "run-1", selected_track_id: "track-1", display_interval: "1m",
    }),
  });
  function Host() {
    const store = partialMock<ReplayRuntime["store"]>({
      sessionId: "adapter-1", dataEpoch: DATA_EPOCH, generation: 1, revealed: true, historyTargetBars: 6,
      replayStartMs: start, virtualTimeMs: BOUNDARY_MS, sourceSequence: 0,
      sessionConfig: partialMock<NonNullable<ReplayRuntime["store"]["sessionConfig"]>>({
        exchange: "binance", market_type: "spot", symbol: "BTCUSDT", source_kind: "bar", base_interval: "1m",
      }),
    });
    useReplayHistoryRuntime(partialMock<ReplayRuntime>({
      store, replayStore: partialMock<ReplayRuntime["replayStore"]>({ seriesStore }),
    }), viewer);
    return null;
  }
  try {
    await act(async () => { root.render(createElement(Host)); });
    for (let turn = 0; turn < 20; turn += 1) {
      await act(async () => { await new Promise(resolve => setTimeout(resolve, 0)); });
    }
    assert.deepEqual(requests[0], { before: start + 26 * 60_000, limit: 3 });
    // Only the page's newest row still fit; the live edge stays in the chart.
    assert.equal(seriesStore.barCount, 6);
    assert.equal(seriesStore.rightTruncated, false);
    const minutes = seriesStore.snapshot().map(item => (Number(item.time) * 1_000 - start) / 60_000);
    assert.deepEqual(minutes, [25, 26, 27, 28, 29, 30]);
  } finally {
    await act(async () => { root.unmount(); });
  }
});

test("the tail fill starts when the chart's first rows arrive and runs before a viewport page", async (context) => {
  const scope = globalThis as Record<string, unknown>;
  const shims = { window: globalThis, HTMLIFrameElement: class {}, IS_REACT_ACT_ENVIRONMENT: true };
  for (const [name, value] of Object.entries(shims)) {
    const previous = scope[name];
    scope[name] = value;
    context.after(() => { if (previous === undefined) delete scope[name]; else scope[name] = previous; });
  }
  const noop = () => {};
  const document: Record<string, unknown> = { nodeType: 9, nodeName: "#document", activeElement: null,
    addEventListener: noop, removeEventListener: noop };
  const container = { nodeType: 1, nodeName: "DIV", tagName: "DIV", namespaceURI: "http://www.w3.org/1999/xhtml",
    ownerDocument: document, addEventListener: noop, removeEventListener: noop };
  document.documentElement = document.body = container;
  // The frozen warmup has 30 bars before the replay start; the chart is
  // paused there.
  const start = BOUNDARY_MS - 60_000;
  const floor = start - 30 * 60_000;
  const requests: { before: number; limit: number }[] = [];
  context.mock.method(globalThis, "fetch", async (input: string) => {
    const url = new URL(input, "http://fixture.test");
    const end = Number(url.searchParams.get("before_ms"));
    const limit = Number(url.searchParams.get("limit"));
    requests.push({ before: end, limit });
    const rows: ReturnType<typeof bar>[] = [];
    for (let time = end - 60_000; time >= floor && rows.length < limit; time -= 60_000) rows.unshift(bar(time));
    return Response.json(response({ history_boundary_ms: floor, bars: rows, revealed_boundary_ms: start,
      next_before_ms: rows[0]?.open_time_ms ?? end, has_more: (rows[0]?.open_time_ms ?? floor) > floor }));
  });
  const row = (time: number) => ({ time: epochSeconds(time / 1000), open: 100, high: 102, low: 99, close: 101,
    volume: 10, replayClosed: true });
  const settle = async () => {
    for (let turn = 0; turn < 20; turn += 1) {
      await act(async () => { await new Promise(resolve => setTimeout(resolve, 0)); });
    }
  };
  const mount = async (historyTargetBars: number, viewportTransfer: SurfaceViewportSnapshot | null, maxBars = 100) => {
    const root = createRoot(container as unknown as Element);
    const seriesStore = new SeriesWindowStore({ maxBars, intervalSeconds: 60 });
    const viewer = partialMock<ReplayViewerRuntime>({
      seriesStore, actions: partialMock<ReplayViewerRuntime["actions"]>({}),
      viewerState: partialMock<NonNullable<ReplayViewerRuntime["viewerState"]>>({
        run_id: "run-1", selected_track_id: "track-1", display_interval: "1m",
      }),
    });
    function Host() {
      const store = partialMock<ReplayRuntime["store"]>({
        sessionId: "adapter-1", dataEpoch: DATA_EPOCH, generation: 1, revealed: true, historyTargetBars,
        replayStartMs: start, virtualTimeMs: start, sourceSequence: 0,
        sessionConfig: partialMock<NonNullable<ReplayRuntime["store"]["sessionConfig"]>>({
          exchange: "binance", market_type: "spot", symbol: "BTCUSDT", source_kind: "bar", base_interval: "1m",
        }),
      });
      useReplayHistoryRuntime(partialMock<ReplayRuntime>({
        store, replayStore: partialMock<ReplayRuntime["replayStore"]>({ seriesStore }),
      }), viewer, viewportTransfer);
      return null;
    }
    await act(async () => { root.render(createElement(Host)); });
    await settle();
    return { root, seriesStore };
  };
  const tail = [3, 2, 1].map(back => row(start - back * 60_000));
  // The chart mounts before its projection installs the tail.
  const empty = await mount(20, null);
  try {
    await act(async () => { empty.seriesStore.replace(tail); });
    await settle();
    assert.deepEqual(requests, [{ before: start - 3 * 60_000, limit: 17 }]);
    assert.equal(empty.seriesStore.barCount, 20);
  } finally {
    await act(async () => { empty.root.unmount(); });
  }
  // A viewport anchored 25 minutes back waits for the fill. The window
  // reaches the anchor, so no viewport page is needed and nothing is skipped.
  requests.length = 0;
  const transfer = partialMock<SurfaceViewportSnapshot>({
    datasetKey: "replay-5m", anchorSourceTime: (start - 25 * 60_000) / 1000 });
  const shifted = await mount(30, transfer);
  try {
    await act(async () => { shifted.seriesStore.replace(tail); });
    await settle();
    assert.deepEqual(requests, [{ before: start - 3 * 60_000, limit: 27 }]);
    const minutes = shifted.seriesStore.snapshot().map(item => (Number(item.time) * 1_000 - start) / 60_000);
    assert.deepEqual(minutes, Array.from({ length: 30 }, (_, index) => index - 30));
  } finally {
    await act(async () => { shifted.root.unmount(); });
  }
  // A long window is restored in pages of the /history maximum.
  requests.length = 0;
  const long = await mount(1_500, null, 2_000);
  try {
    await act(async () => { long.seriesStore.replace(tail); });
    await settle();
    assert.deepEqual(requests[0], { before: start - 3 * 60_000, limit: 1_000 });
  } finally {
    await act(async () => { long.root.unmount(); });
  }
});

test("history download errors retain retry information and do not poison subsequent loads", async () => {
  let attempts = 0;
  const runtime = provider(async () => {
    attempts += 1;
    return attempts === 1
      ? new Response(JSON.stringify({ protocol: "replay.v3", error: {
        code: "HISTORY_DOWNLOAD_FAILED", message: "Earlier history download failed",
      } }), { status: 503 })
      : new Response(JSON.stringify(response()), { status: 200 });
  });
  const request = { beforeMs: BOUNDARY_MS, revealedBoundaryMs: BOUNDARY_MS, dataEpoch: DATA_EPOCH };
  await assert.rejects(runtime.loadBefore(request), (error: unknown) => {
    assert.ok(error instanceof ReplayHistoryProtocolError);
    assert.equal(error.code, "HISTORY_DOWNLOAD_FAILED");
    assert.match(error.message, /download failed/);
    return true;
  });
  assert.equal(runtime.historyEpoch, null);
  assert.equal((await runtime.loadBefore(request)).bars.length, 2);
  assert.equal(runtime.historyEpoch, HISTORY_EPOCH);
  assert.equal(attempts, 2);
});

test("pending preparation automatically resumes the same deduplicated history page", async () => {
  const urls: string[] = [];
  const runtime = provider(async (input) => {
    urls.push(String(input));
    return urls.length < 3
      ? new Response(JSON.stringify({ protocol: "replay.v3", error: {
          code: "HISTORY_DOWNLOAD_PENDING", message: "Still preparing",
        } }), { status: 503 })
      : new Response(JSON.stringify(response()), { status: 200 });
  }, [1, 1]);
  const request = { beforeMs: BOUNDARY_MS, revealedBoundaryMs: BOUNDARY_MS, dataEpoch: DATA_EPOCH };
  const first = runtime.loadBefore(request);
  assert.equal(runtime.loadBefore(request), first);
  assert.equal((await first).bars.length, 2);
  assert.equal(urls.length, 3);
  assert.equal(new Set(urls).size, 1);
  assert.equal(runtime.historyEpoch, HISTORY_EPOCH);
});

test("pending retries stop on cancellation and cannot publish an epoch", async () => {
  let attempts = 0;
  const runtime = provider(async () => {
    attempts += 1;
    return new Response(JSON.stringify({ protocol: "replay.v3", error: {
      code: "HISTORY_DOWNLOAD_PENDING", message: "Still preparing",
    } }), { status: 503 });
  }, [30_000]);
  const pending = runtime.loadBefore({ beforeMs: BOUNDARY_MS, revealedBoundaryMs: BOUNDARY_MS, dataEpoch: DATA_EPOCH });
  const rejected = assert.rejects(pending, (error: unknown) => error instanceof DOMException && error.name === "AbortError");
  await new Promise((resolve) => setTimeout(resolve, 5));
  runtime.cancel();
  await rejected;
  assert.equal(attempts, 1);
  assert.equal(runtime.historyEpoch, null);
});

test("pending retries are finite and never retry a permanent failure", async () => {
  let attempts = 0;
  const runtime = provider(async () => {
    attempts += 1;
    return new Response(JSON.stringify({ protocol: "replay.v3", error: {
      code: "HISTORY_DOWNLOAD_PENDING", message: "Still preparing",
    } }), { status: 503 });
  }, [1]);
  await assert.rejects(runtime.loadBefore({ beforeMs: BOUNDARY_MS, revealedBoundaryMs: BOUNDARY_MS, dataEpoch: DATA_EPOCH }),
    (error: unknown) => error instanceof ReplayHistoryProtocolError && error.code === "HISTORY_DOWNLOAD_PENDING");
  assert.equal(attempts, 2);
  assert.equal(runtime.historyEpoch, null);
});


test("empty coarse charts bootstrap only from a server-provided source-grid cursor", () => {
  const store = new SeriesWindowStore({ maxBars: 100, intervalSeconds: 86400 });
  const cursor = 946_512_000_000;
  assert.equal(replayHistoryFirstPageBeforeMs(store, 946_684_800_000, "3d", true), null);
  assert.equal(replayHistoryFirstPageBeforeMs(store, 946_684_800_000, "3d", true, cursor), cursor);
  assert.equal(replayHistoryFirstPageBeforeMs(store, 946_684_800_000, "3d", true, -1), null);
  store.replace([{ time: 946_425_600, open: 100, high: 101, low: 99, close: 100, volume: 1 }]);
  assert.equal(replayHistoryFirstPageBeforeMs(store, 946_684_800_000, "3d", true, cursor), 946_425_600_000);
});

test("temporary source transport keeps the page and retries twice; permanent source failures stop", async () => {
  for (const code of ["HISTORY_SOURCE_UNAVAILABLE", "HISTORY_CACHE_BUSY"]) for (const retryable of [true, false]) {
    const urls: string[] = [];
    const runtime = provider(async input => {
      urls.push(String(input));
      return urls.length < 3 ? new Response(JSON.stringify({ protocol: "replay.v3", error: {
        code, message: "read failed", details: { retryable },
      } }), { status: 503 }) : new Response(JSON.stringify(response()));
    }, [0, 0, 0]);
    const request = runtime.loadBefore({ beforeMs: BOUNDARY_MS, revealedBoundaryMs: BOUNDARY_MS, dataEpoch: DATA_EPOCH });
    if (retryable) assert.equal((await request).bars.length, 2);
    else await assert.rejects(request, /read failed/);
    assert.equal(urls.length, retryable ? 3 : 1);
    assert.equal(new Set(urls).size, 1);
    runtime.cancel();
  }
});

test("persistent cache pressure exhausts two retries without publishing history", async () => {
  const urls: string[] = [];
  const runtime = provider(async input => {
    urls.push(String(input));
    return new Response(JSON.stringify({ protocol: "replay.v3", error: {
      code: "HISTORY_CACHE_BUSY", message: "busy", details: { retryable: true },
    } }), { status: 503 });
  }, [0, 0, 0, 0]);
  await assert.rejects(runtime.loadBefore({ beforeMs: BOUNDARY_MS, revealedBoundaryMs: BOUNDARY_MS, dataEpoch: DATA_EPOCH }),
    (error: unknown) => error instanceof ReplayHistoryProtocolError && error.code === "HISTORY_CACHE_BUSY");
  assert.equal(urls.length, 3);
  assert.equal(new Set(urls).size, 1);
  assert.equal(runtime.historyEpoch, null);
  runtime.cancel();
});
