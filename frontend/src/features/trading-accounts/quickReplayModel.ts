/**
 * Quick replay: a cursor over already-loaded candles.
 *
 * Nothing after the cursor reaches the chart. Candles, fill markers, notes,
 * position and P&L are all cut by the same `time < cursor` rule, so the exit
 * and post-exit notes are simply absent until the cursor passes them. The
 * cursor is in epoch seconds and can be between boundaries after switching steps.
 * A candle that opened at
 * `t` is complete once its next boundary is reached, and a candle forming at
 * the cursor is rebuilt from finer candles that closed before it.
 */
import { addUtcCalendarMonths, type IntervalTimeline } from "../../utils/intervalTimeline.js";
import type { JournalEntry, Trade, TradeLeg, TradeProtectionOrder } from "./tradingTypes.js";
import { reduceOnlyQty } from "./workingOrderQty.js";

export interface ReplayBar {
  time: number;
  open: number;
  high: number;
  low: number;
  close: number;
  volume: number;
}

export interface ReplayEvent {
  kind: "fill" | "note" | "funding";
  timeMs: number;
  id: string;
}

export interface ReplayPosition {
  qty: number;
  avgEntry: number | null;
  realized: number;
  fees: number;
  funding: number;
  unrealized: number | null;
  mfe: number;
  mae: number;
  lastPrice: number | null;
}

export const STANDARD_STEPS = ["1m", "5m", "15m", "1h", "4h", "1d"] as const;

type ReplayPeriod = number | IntervalTimeline;

export function shiftReplayTime(time: number, period: ReplayPeriod, steps = 1): number {
  if (typeof period === "number") return time + steps * period;
  if (steps === 0) return time;
  if (period.spec.monthCount) {
    // A fine step can leave the cursor inside a month. Going backwards
    // reaches this month's start first, going forwards reaches the next one.
    const start = period.floor(time);
    if (start === null) throw new RangeError("Invalid replay month");
    if (steps < 0 && start < time) steps += 1;
    time = start;
  }
  if (period.spec.monthCount && !period.spec.timezone) {
    const next = addUtcCalendarMonths(time, steps * period.spec.monthCount);
    if (next === null) throw new RangeError("Invalid replay month");
    return next;
  }
  const shift = steps < 0 ? period.previous : period.next;
  for (let i = 0; i < Math.abs(steps); i++) {
    const next = shift(time);
    if (next === null) throw new RangeError("Invalid replay boundary");
    time = next;
  }
  return time;
}

export function floorTo(timeSec: number, stepSec: ReplayPeriod): number {
  if (typeof stepSec !== "number") return stepSec.floor(timeSec) ?? timeSec;
  return Math.floor(timeSec / stepSec) * stepSec;
}

/**
 * Go to date in quick replay (PL-6) moves the cursor, not just the view: the
 * step containing `timeMs` becomes the last revealed one, so candles, fills,
 * notes and P&L are cut exactly as if the replay had been stepped there.
 * Times outside the replay's range land on its nearest end (`clamped`).
 */
export function quickReplayCursorAt(
  timeMs: number,
  { stepSec, minCursor, maxCursor }: { readonly stepSec: ReplayPeriod; readonly minCursor: number; readonly maxCursor: number },
): { cursor: number; lastStepSec: number; clamped: boolean } | null {
  if (!Number.isFinite(timeMs) || timeMs < 0 || (typeof stepSec === "number" && !(stepSec > 0)) || minCursor > maxCursor) return null;
  const wanted = cursorRevealing(timeMs, stepSec);
  const cursor = Math.max(minCursor, Math.min(maxCursor, wanted));
  return { cursor, lastStepSec: shiftReplayTime(cursor, stepSec, -1), clamped: cursor !== wanted };
}

/** Bars visible at the cursor, with the forming bar rebuilt from finer bars. */
export function visibleBars(
  chartBars: readonly ReplayBar[],
  fineBars: readonly ReplayBar[] | null,
  cursorSec: number,
  period: ReplayPeriod,
  stepSec: number,
): ReplayBar[] {
  const out: ReplayBar[] = [];
  for (const bar of chartBars) {
    if (shiftReplayTime(bar.time, period) <= cursorSec) out.push(bar);
    else break;
  }
  if (!fineBars || (typeof period === "number" && stepSec >= period)) return out;
  // Stock bars start with the session, not on a full UTC hour.
  const next = chartBars[out.length];
  const phase = typeof period === "number" ? (chartBars.at(-1)?.time ?? 0) % period : 0;
  const formingStart = next && next.time <= cursorSec ? next.time : floorTo(cursorSec - phase, period) + phase;
  if (formingStart === cursorSec) return out;
  let partial: ReplayBar | null = null;
  for (const bar of fineBars) {
    if (bar.time < formingStart) continue;
    if (bar.time + stepSec > cursorSec) break;
    partial = partial === null
      ? { ...bar, time: formingStart }
      : {
          time: formingStart,
          open: partial.open,
          high: Math.max(partial.high, bar.high),
          low: Math.min(partial.low, bar.low),
          close: bar.close,
          volume: partial.volume + bar.volume,
        };
  }
  if (partial) out.push(partial);
  return out;
}

export function legsBefore(legs: readonly TradeLeg[], cursorSec: number): TradeLeg[] {
  return legs.filter((leg) => leg.tsMs < cursorSec * 1000);
}

export function protectionOrdersAt(
  orders: readonly TradeProtectionOrder[],
  cursorSec: number,
  openQty: number,
): TradeProtectionOrder[] {
  const cut = cursorSec * 1000;
  return orders.filter((order) => order.activeFromMs < cut
    && (order.inactiveFromMs === null || order.inactiveFromMs >= cut))
    .map(order => ({ ...order, qty: reduceOnlyQty(order.qty, openQty) }));
}

/** Position, P&L and excursions as they stood at the cursor. */
export function positionAt(
  trade: Pick<Trade, "direction" | "legs" | "readonlySource">,
  bars: readonly ReplayBar[],
  cursorSec: number,
  period: ReplayPeriod,
): ReplayPosition {
  const sign = trade.direction === "long" ? 1 : -1;
  let qty = 0;
  let cost = 0;
  let realized = 0;
  let fees = 0;
  let firstFillSec: number | null = null;
  let lastFillSec: number | null = null;
  let enteredQty = 0;
  let enteredCost = 0;
  for (const leg of legsBefore(trade.legs, cursorSec)) {
    const legQty = Number(leg.qty);
    const price = Number(leg.price);
    fees += Number(leg.fee);
    if (firstFillSec === null) firstFillSec = Math.floor(leg.tsMs / 1000);
    lastFillSec = Math.floor(leg.tsMs / 1000);
    if (leg.role === "open" || leg.role === "add") {
      qty += legQty;
      cost += legQty * price;
      enteredQty += legQty;
      enteredCost += legQty * price;
    } else {
      const avg = qty > 0 ? cost / qty : price;
      realized += (price - avg) * legQty * sign;
      cost -= avg * legQty;
      qty -= legQty;
    }
  }
  if (trade.readonlySource) {
    realized = trade.readonlySource.fills.filter((fill) => fill.tsMs < cursorSec * 1000)
      .reduce((sum, fill) => sum + Number(fill.realizedPnl), 0);
  }
  const funding = (trade.readonlySource?.fundingEvents ?? []).filter((event) => event.eventTimeMs < cursorSec * 1000)
    .reduce((sum, event) => sum + Number(event.amount), 0);
  const last = bars.at(-1) ?? null;
  const lastPrice = last ? last.close : null;
  const avgEntry = qty > 1e-12 ? cost / qty : null;
  const unrealized = avgEntry !== null && lastPrice !== null ? (lastPrice - avgEntry) * qty * sign : null;
  let mfe = 0;
  let mae = 0;
  const reference = enteredQty > 0 ? enteredCost / enteredQty : null;
  const flat = qty <= 1e-12;
  if (reference !== null && firstFillSec !== null) {
    for (const bar of bars) {
      // Candle-level estimate: entry and exit candles count in full.
      if (shiftReplayTime(bar.time, period) <= firstFillSec) continue;
      if (flat && lastFillSec !== null && bar.time > lastFillSec) continue;
      const favorable = sign > 0 ? bar.high - reference : reference - bar.low;
      const adverse = sign > 0 ? reference - bar.low : bar.high - reference;
      mfe = Math.max(mfe, favorable);
      mae = Math.max(mae, adverse);
    }
  }
  return { qty, avgEntry, realized, fees, funding, unrealized, mfe, mae, lastPrice };
}

export function replayEvents(trade: Trade, entries: readonly JournalEntry[]): ReplayEvent[] {
  const events: ReplayEvent[] = trade.legs.map((leg) => ({ kind: "fill", timeMs: leg.tsMs, id: leg.fillId }));
  for (const event of trade.readonlySource?.fundingEvents ?? []) {
    events.push({ kind: "funding", timeMs: event.eventTimeMs, id: event.billId });
  }
  for (const entry of entries) {
    events.push({ kind: "note", timeMs: entry.marketTimeMs ?? entry.createdAtMs, id: entry.id });
    if (entry.marketTimeMs === null) {
      for (const revision of entry.revisions ?? []) {
        if (revision.savedAtMs !== entry.createdAtMs) {
          events.push({ kind: "note", timeMs: revision.savedAtMs, id: `${entry.id}:${revision.revision}` });
        }
      }
    }
  }
  return events.sort((left, right) => left.timeMs - right.timeMs);
}

/** Smallest step-aligned cursor that reveals an event at `timeMs`. */
export function cursorRevealing(timeMs: number, stepSec: ReplayPeriod): number {
  return shiftReplayTime(floorTo(Math.floor(timeMs / 1000), stepSec), stepSec);
}

export function nextEventCursor(events: readonly ReplayEvent[], cursorSec: number, stepSec: ReplayPeriod): number | null {
  for (const event of events) {
    const reveal = cursorRevealing(event.timeMs, stepSec);
    if (reveal > cursorSec) return reveal;
  }
  return null;
}

export function previousEventCursor(events: readonly ReplayEvent[], cursorSec: number, stepSec: ReplayPeriod): number | null {
  let found: number | null = null;
  for (const event of events) {
    const reveal = cursorRevealing(event.timeMs, stepSec);
    if (reveal < cursorSec) found = reveal;
  }
  return found;
}

/** Start just before the entry candle: the entry appears on the first step. */
export function initialCursor(trade: Pick<Trade, "openedAtMs">, period: ReplayPeriod): number {
  return floorTo(Math.floor(trade.openedAtMs / 1000), period);
}

export function notesBefore<T extends { createdAtMs: number; marketTimeMs: number | null }>(
  entries: readonly T[],
  cursorSec: number,
): T[] {
  return entries.filter((entry) => (entry.marketTimeMs ?? entry.createdAtMs) < cursorSec * 1000);
}

export interface ReplayJournalEntry extends JournalEntry {
  historyUnavailable: boolean;
}

/** Original notes use save time; later review annotations stay in a separate list. */
export function journalAtCursor(entries: readonly JournalEntry[], cursorSec: number): {
  notes: ReplayJournalEntry[]; reviewNotes: JournalEntry[];
} {
  const cut = cursorSec * 1000;
  const notes: ReplayJournalEntry[] = [];
  const reviewNotes: JournalEntry[] = [];
  for (const entry of entries) {
    const { positionSide, ...source } = entry;
    const knownLink = entry.tradeId !== null && (entry.tradeLinkedAtMs ?? entry.updatedAtMs) < cut;
    const visibleEntry = knownLink && positionSide ? { ...source, positionSide } : source;
    if (entry.marketTimeMs !== null) {
      if (entry.marketTimeMs < cut) reviewNotes.push({ ...visibleEntry,
        // Linking a note also updates entry metadata; it is not a text save.
        updatedAtMs: entry.revisions?.at(-1)?.savedAtMs ?? entry.updatedAtMs,
      });
      continue;
    }
    if (entry.createdAtMs >= cut) continue;
    const revision = entry.revisions?.filter((item) => item.savedAtMs < cut).at(-1);
    const historyUnavailable = !revision?.historyComplete;
    notes.push({ ...visibleEntry,
      fields: historyUnavailable ? {} : revision.fields,
      body: historyUnavailable ? "" : revision.body,
      updatedAtMs: revision?.savedAtMs ?? entry.createdAtMs,
      // The current link is only known to have existed since its recorded
      // change time. Legacy rows expose a safe upper bound via the last edit.
      tradeLinkedAtMs: entry.tradeId === null ? null : entry.tradeLinkedAtMs ?? entry.updatedAtMs,
      revisionCount: revision?.revision ?? 0,
      // These latest-only metadata are not historical facts.
      tags: [], fieldTiming: {}, revisions: [],
      snapshots: entry.snapshots.filter((snapshot) => snapshot.createdAtMs < cut),
      plan: entry.plan && entry.plan.lockedAtMs < cut ? entry.plan : null,
      historyUnavailable,
    });
  }
  return { notes, reviewNotes };
}

/** Load window: warm-up history before entry, a short tail after the exit. */
export function replayWindow(
  trade: Pick<Trade, "openedAtMs" | "closedAtMs">,
  period: ReplayPeriod,
  nowMs: number,
  { warmupBars = 300, tailBars = 60 }: { warmupBars?: number; tailBars?: number } = {},
): { startSec: number; endSec: number } {
  const open = Math.floor(trade.openedAtMs / 1000);
  const close = Math.floor((trade.closedAtMs ?? nowMs) / 1000);
  const startSec = Math.max(0, shiftReplayTime(floorTo(open, period), period, -warmupBars));
  const endSec = Math.min(Math.floor(nowMs / 1000), shiftReplayTime(floorTo(close, period), period, tailBars));
  return { startSec, endSec };
}
