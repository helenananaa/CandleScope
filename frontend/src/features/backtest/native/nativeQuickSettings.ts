import type { ChartRangeMode } from "./nativeChartFollow.js";
import type { NativeExecutionMode } from "./nativeBacktestApi.js";
import { defaultExecutionDraft, restoreExecutionDraft, type NativeHostSettings } from "./nativeExecutionSettings.js";

export interface DateSelection { mode: ChartRangeMode; start: string; end: string }
export interface QuickChange { range?: DateSelection; source?: string; hostSettings?: NativeHostSettings }

export const defaultSma = { capital: 10000, size: 10, fast: 3, slow: 5, fee: 0 };
export type SmaSettings = typeof defaultSma;

export function smaSource({ capital, size, fast, slow, fee }: SmaSettings) {
  const commission = fee ? `, commission_type=strategy.commission.percent, commission_value=${fee}` : "";
  return `//@version=6
strategy("Native SMA", overlay=true, initial_capital=${capital}, default_qty_type=strategy.percent_of_equity, default_qty_value=${size}${commission})
fast = ta.sma(close, ${fast})
slow = ta.sma(close, ${slow})
if ta.crossover(fast, slow)
    strategy.entry("L", strategy.long)
if ta.crossunder(fast, slow)
    strategy.close("L")
plot(fast)
plot(slow)
`;
}

// Only the exact built-in template has a structured editor. Even a comment is a
// user edit. Never apply a regex replacement to arbitrary Pine source.
export function readSma(source: string): SmaSettings | null {
  if (!source || source.length > 600 || !source.startsWith('//@version=6\nstrategy("Native SMA"')) return null;
  const settings = {
    capital: Number(/initial_capital=([^,]+)/.exec(source)?.[1]),
    size: Number(/default_qty_value=([^,)]+)/.exec(source)?.[1]),
    fast: Number(/fast = ta\.sma\(close, (\d+)\)/.exec(source)?.[1]),
    slow: Number(/slow = ta\.sma\(close, (\d+)\)/.exec(source)?.[1]),
    fee: Number(/commission_value=([^)]+)/.exec(source)?.[1] ?? 0),
  };
  return Object.values(settings).every(Number.isFinite) && settings.capital > 0 && settings.size > 0
    && settings.fee >= 0 && settings.fast > 0 && settings.slow > 0 && smaSource(settings) === source ? settings : null;
}

export function pineTitle(source: string) {
  return /^\s*strategy\(\s*(?:title\s*=\s*)?(?:"([^"\n]+)"|'([^'\n]+)')\s*[,)]/m.exec(source)?.slice(1).find(Boolean)?.trim().slice(0, 80);
}

/** First visit only. The external broker rejects script commission declarations.
 * Keep the original script intact and express its fee in the matching account. */
export function seedExecutionMode(raw: string, target: NativeExecutionMode, storedAccount?: string) {
  const draft: unknown = JSON.parse(raw);
  if (!draft || typeof draft !== "object" || !("source" in draft) || typeof draft.source !== "string") return { raw };
  const sma = readSma(draft.source);
  if (!sma) return { raw };
  if (target === "NATIVE") {
    if (!storedAccount) return { raw };
    const { initial_balance, taker_fee_bps } = restoreExecutionDraft(storedAccount).hostSettings;
    if (initial_balance <= 0 || taker_fee_bps < 0 || taker_fee_bps > 1000) return { raw };
    return { raw: JSON.stringify({ ...draft, source: smaSource({ ...sma, capital: initial_balance, fee: Number((taker_fee_bps / 100).toPrecision(15)) }) }) };
  }
  const account = storedAccount ? restoreExecutionDraft(storedAccount) : defaultExecutionDraft();
  if (!storedAccount) {
    account.hostSettings.initial_balance = sma.capital;
    account.hostSettings.taker_fee_bps = Number((sma.fee * 100).toPrecision(15));
  }
  const source = smaSource({ ...sma, capital: account.hostSettings.initial_balance, fee: 0 });
  return { raw: JSON.stringify({ ...draft, source }), account: storedAccount ? undefined : account };
}

// Manual dates are UTC and the end is exclusive. Presets cover whole days.
export function recentDates(days: number, now = Date.now()): DateSelection {
  const date = (offset: number) => new Date(now - offset * 86400000).toISOString().slice(0, 10);
  return { mode: "manual", start: date(days), end: date(0) };
}

export function manualBounds(range: DateSelection) {
  const start = Date.parse(range.start + "T00:00:00Z"), end = Date.parse(range.end + "T00:00:00Z");
  return Number.isFinite(start) && start >= 0 && Number.isFinite(end) && end > start
    && new Date(start).toISOString().slice(0, 10) === range.start && new Date(end).toISOString().slice(0, 10) === range.end
    ? { start_time_ms: start, end_time_ms: end - 1 } : null;
}
