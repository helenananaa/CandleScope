import assert from "node:assert/strict";
import test from "node:test";

import {
  planRightWindowPage,
  readRightWindowPage,
  rightWindowPageReachedLatest,
  rightWindowPageRowsAreBounded,
} from "../rightWindowPagination.js";
import { SeriesWindowStore } from "../window/seriesWindowStore.js";
import type { KlineFetchResult } from "../klineContracts.js";
import type { KlineBar } from "../marketDataTypes.js";
import { epochSeconds } from "../../../test/testHelpers.js";

function rows(times: number[]): KlineBar[] {
  return times.map((time) => ({ time: epochSeconds(time) }));
}

test("right-window paging plans the exact adjacent fixed-interval page", () => {
  assert.deepEqual(planRightWindowPage("1m", 600, 3), {
    start: 660,
    end: 780,
    bars: 3,
  });
});

test("right-window paging preserves calendar-month boundaries", () => {
  const january = Date.UTC(2024, 0, 1) / 1_000;
  assert.deepEqual(planRightWindowPage("1M", january, 3), {
    start: Date.UTC(2024, 1, 1) / 1_000,
    end: Date.UTC(2024, 3, 1) / 1_000,
    bars: 3,
  });
});

test("right-window paging detects only a server-clipped current tail", () => {
  const plan = { start: 100, end: 300, bars: 3 };
  assert.equal(rightWindowPageReachedLatest({
    data: [],
    effective_end_ms: 300_000,
    reached_latest_closed_bar: true,
  }, plan), true);
  assert.equal(rightWindowPageReachedLatest({
    data: [],
    effective_end_ms: 299_000,
    reached_latest_closed_bar: false,
  }, plan), false);
  assert.equal(rightWindowPageReachedLatest({ data: [], effective_end_ms: 299_000 }, plan), true);
  assert.equal(rightWindowPageReachedLatest({ data: [], effective_end_ms: 300_000 }, plan), false);
  assert.equal(rightWindowPageReachedLatest({ data: [] }, plan), false);
  assert.equal(rightWindowPageReachedLatest({ data: [], effective_end_ms: null }, plan), false);
});

test("right-window page rows must stay ordered inside the requested range", () => {
  const plan = { start: 100, end: 300, bars: 3 };
  assert.equal(rightWindowPageRowsAreBounded(rows([100, 200, 300]), plan), true);
  assert.equal(rightWindowPageRowsAreBounded(rows([99, 200]), plan), false);
  assert.equal(rightWindowPageRowsAreBounded(rows([100, 301]), plan), false);
  assert.equal(rightWindowPageRowsAreBounded(rows([200, 100]), plan), false);
});

const verifiedEmpty = {
  data: [], history_state: "ready", complete: true, retryable: false, reached_latest_closed_bar: false,
  truncated: false, verified_contiguous: true, has_tail_gap: false, all_rows_final: true, missing_ranges: [],
} satisfies KlineFetchResult;

function forwardWindow(last: number, read: (start: number, end: number) => Promise<KlineFetchResult>) {
  const window = new SeriesWindowStore();
  window.replace(rows([last]), {}, { rightEdgeCurrent: false });
  return {
    window,
    next: () => readRightWindowPage({
      window, interval: "1m", ownsRequest: () => true,
      read: ({ start, end }) => read(start, end),
    }),
  };
}

for (const [closure, minutes] of [["overnight", 17.5 * 60], ["weekend", 65.5 * 60]] as const) {
  test(`one forward action crosses a verified ${closure} closure`, async () => {
    const nextBar = 600 + minutes * 60;
    const starts: number[] = [];
    const { next, window } = forwardWindow(600, async (start, end) => {
      starts.push(start);
      return end < nextBar ? verifiedEmpty : { ...verifiedEmpty, data: rows([nextBar]), all_rows_final: true };
    });
    const result = await next();
    assert.deepEqual(result?.result.data, rows([nextBar]));
    assert.equal(result?.reachedLatest, false);
    assert.deepEqual(starts, Array.from({ length: Math.ceil(minutes / 500) }, (_, i) => 660 + i * 30_000));
    assert.deepEqual(window.snapshot(), rows([600]), "no fabricated or intermediate rows");
  });
}

test("forward paging bounds a long holiday per action and retains its progress", async () => {
  const starts: number[] = [];
  const { next } = forwardWindow(600, async (start) => { starts.push(start); return verifiedEmpty; });
  assert.equal(await next(), null);
  const firstCount = starts.length;
  assert.ok(firstCount > 1 && firstCount <= 12);
  assert.equal(await next(), null);
  assert.equal(starts[firstCount], starts[firstCount - 1]! + 30_000);
});

test("pending or unverified forward results do not move the cursor", async () => {
  const starts: number[] = [];
  const unverified: KlineFetchResult = { ...verifiedEmpty };
  delete unverified.verified_contiguous;
  const answers: KlineFetchResult[] = [
    verifiedEmpty,
    { ...verifiedEmpty, history_state: "pending", complete: false, retryable: true },
    unverified,
    { ...verifiedEmpty, renderable: false },
    { ...verifiedEmpty, excluded_ranges: [{ start_ms: 30_660_000, end_ms: 60_600_000, retry_at_ms: 1 }] },
    { ...verifiedEmpty, reached_latest_closed_bar: true },
  ];
  const { next } = forwardWindow(600, async (start) => { starts.push(start); return answers.shift()!; });
  assert.equal(await next(), null);
  assert.equal(await next(), null);
  assert.equal(await next(), null);
  assert.equal(await next(), null);
  assert.equal((await next())?.reachedLatest, true);
  assert.deepEqual(starts, [660, 30_660, 30_660, 30_660, 30_660, 30_660]);
});

test("replacing the window during a forward read fences the result and its cursor", async () => {
  const starts: number[] = [];
  let settle!: (result: KlineFetchResult) => void;
  const { next, window } = forwardWindow(600, async (start) => {
    starts.push(start);
    if (starts.length === 1) return new Promise((resolve) => { settle = resolve; });
    return { ...verifiedEmpty, reached_latest_closed_bar: true };
  });
  const inflight = next();
  window.replace(rows([600]), {}, { rightEdgeCurrent: false });
  settle(verifiedEmpty);
  assert.equal(await inflight, null);
  assert.equal((await next())?.reachedLatest, true);
  assert.deepEqual(starts, [660, 660]);
});
