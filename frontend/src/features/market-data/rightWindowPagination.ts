import { hasVerifiedCoverage, isKlineResultRepairPending } from "./quality/klineQualityPolicy.js";
import type { KlineFetchResult } from "./klineContracts.js";
import type { KlineBar } from "./marketDataTypes.js";
import { createIntervalTimeline } from "../../utils/intervalTimeline.js";

export const RIGHT_WINDOW_PAGE_SIZE = 500;

export interface RightWindowPagePlan {
  start: number;
  end: number;
  bars: number;
}

function finiteNumber(value: unknown): number | null {
  if (value == null) return null;
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : null;
}

export function planRightWindowPage(
  interval: string,
  lastLoadedTime: unknown,
  bars = RIGHT_WINDOW_PAGE_SIZE,
): RightWindowPagePlan | null {
  const timeline = createIntervalTimeline(interval);
  const last = finiteNumber(lastLoadedTime);
  const pageBars = Math.floor(Number(bars));
  if (!timeline || last == null || !Number.isSafeInteger(pageBars) || pageBars <= 0) return null;

  const start = timeline.next(last);
  if (start == null) return null;
  let end = start;
  for (let index = 1; index < pageBars; index += 1) {
    const next = timeline.next(end);
    if (next == null || next <= end) return null;
    end = next;
  }
  return { start, end, bars: pageBars };
}

export function rightWindowPageReachedLatest(
  result: KlineFetchResult | null | undefined,
  plan: RightWindowPagePlan | null | undefined,
): boolean {
  if (!result || !plan) return false;
  if (result.reached_latest_closed_bar === true) return true;
  if (result.reached_latest_closed_bar === false) return false;
  const effectiveEndMs = finiteNumber(result.effective_end_ms);
  return effectiveEndMs != null && effectiveEndMs < plan.end * 1_000;
}

export function rightWindowPageRowsAreBounded(
  rows: readonly KlineBar[] | null | undefined,
  plan: RightWindowPagePlan | null | undefined,
): boolean {
  if (!plan || !rows) return false;
  let previousTime: number | null = null;
  for (const row of rows) {
    const time = finiteNumber(row?.time);
    if (
      time == null
      || time < plan.start
      || time > plan.end
      || (previousTime != null && time <= previousTime)
    ) return false;
    previousTime = time;
  }
  return true;
}

// Several empty pages can make up a market closure. A later action resumes
// from the last verified page if the closure exceeds this budget.
const RIGHT_WINDOW_PAGES_PER_ACTION = 12;
const emptyThrough = new WeakMap<object, number>();

export async function readRightWindowPage({
  window, interval, ownsRequest, read,
}: {
  window: { readonly rightWindowToken: object | null; last(): KlineBar | null };
  interval: string;
  ownsRequest(): boolean;
  read(plan: RightWindowPagePlan, current: () => boolean): Promise<KlineFetchResult>;
}): Promise<{ result: KlineFetchResult; reachedLatest: boolean } | null> {
  const cursor = window.rightWindowToken;
  const last = window.last()?.time;
  if (!cursor || last === undefined) return null;
  const current = () => window.rightWindowToken === cursor && ownsRequest();
  for (let page = 0; page < RIGHT_WINDOW_PAGES_PER_ACTION && current(); page += 1) {
    const plan = planRightWindowPage(interval, Math.max(last, emptyThrough.get(cursor) ?? last));
    if (!plan) return null;
    const result = await read(plan, current);
    const rows = result.data ?? [];
    if (!current() || result.stale || result.active === false
      || isKlineResultRepairPending(result) || !hasVerifiedCoverage(result, "range")
      || !rightWindowPageRowsAreBounded(rows, plan)) return null;
    const reachedLatest = rightWindowPageReachedLatest(result, plan);
    if (rows.length === 0 && reachedLatest) return { result, reachedLatest };
    if (result.all_rows_final !== true || result.renderable === false) return null;
    if (rows.length > 0) return { result, reachedLatest };
    // An empty page that will be fetched again later is not a closure.
    if (result.excluded_ranges?.some((range) => range.retry_at_ms != null)) return null;
    emptyThrough.set(cursor, plan.end);
  }
  return null;
}
