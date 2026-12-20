import assert from "node:assert/strict";
import test from "node:test";
import { createIntervalTimeline } from "../../utils/intervalTimeline.js";
import {
  initialCursor,
  journalAtCursor,
  nextEventCursor,
  notesBefore,
  positionAt,
  protectionOrdersAt,
  quickReplayCursorAt,
  replayEvents,
  shiftReplayTime,
  visibleBars,
  type ReplayBar,
} from "./quickReplayModel.js";
import { filterJournalNoteMarkers } from "./journalNoteMarkers.js";
import type { JournalEntry, Trade, TradeLeg } from "./tradingTypes.js";

const HOUR = 3_600;
const baseNote: JournalEntry = {
  id: "note", accountId: "account", exchange: "binance", marketType: "futures", symbol: "BTCUSDT",
  kind: "note", tradeId: "trade", createdAtMs: 0, updatedAtMs: 0, marketTimeMs: null,
  templateId: null, templateVersion: null, tags: [], fields: {}, body: "", revisionCount: 1,
  stage: "pre", reviewNote: false, fieldTiming: {}, plan: null, snapshots: [],
};

test("rewind selects saved content, clips snapshots and separates later review notes", () => {
  const note: JournalEntry = { ...baseNote,
    id: "note", createdAtMs: 9 * HOUR * 1000, updatedAtMs: 11 * HOUR * 1000,
    marketTimeMs: null, fields: { entryBasis: "future" }, body: "future",
    snapshots: [{ id: "before", createdAtMs: 9 * HOUR * 1000, hasImage: false, state: {} }, { id: "after", createdAtMs: 11 * HOUR * 1000, hasImage: false, state: {} }],
    plan: { lockedAtMs: 10 * HOUR * 1000, entryPrice: "100", stopPrice: "90", targetPrice: "110", riskUsdt: "10" },
    revisions: [
      { revision: 1, savedAtMs: 9 * HOUR * 1000, fields: { entryBasis: "original" }, body: "original", historyComplete: true },
      { revision: 2, savedAtMs: 11 * HOUR * 1000, fields: { entryBasis: "future" }, body: "future", historyComplete: true },
    ],
  };
  const review = { ...note, id: "review", createdAtMs: 20 * HOUR * 1000, marketTimeMs: 9 * HOUR * 1000 };
  for (const cursor of [10 * HOUR, 12 * HOUR, 10 * HOUR]) {
    const cut = journalAtCursor([note, review], cursor);
    assert.equal(cut.notes.length, 1);
    assert.equal(cut.notes[0]!.body, cursor === 12 * HOUR ? "future" : "original");
    assert.equal(cut.notes[0]!.snapshots.length, cursor === 12 * HOUR ? 2 : 1);
    assert.equal(cut.notes[0]!.plan === null, cursor === 10 * HOUR);
    assert.equal(cut.reviewNotes[0]!.id, "review");
  }
  assert.equal(journalAtCursor([note], 9 * HOUR).notes.length, 0);
  assert.equal(journalAtCursor([note], 11 * HOUR).notes[0]!.body, "original");
  assert.equal(note.body, "future"); // projection never mutates source
});

test("a hedge leg becomes visible only once the note was linked to that trade", () => {
  const note: JournalEntry = { ...baseNote, positionSide: "SHORT", tradeLinkedAtMs: 3000 };
  const review = { ...note, marketTimeMs: 1000 };
  for (const cursor of [2, 3, 4, 2]) {
    const result = journalAtCursor([note, review], cursor);
    assert.equal(result.notes[0]!.positionSide, cursor > 3 ? "SHORT" : undefined);
    assert.equal(result.reviewNotes[0]!.positionSide, cursor > 3 ? "SHORT" : undefined);
  }
});

test("legacy or missing revision coverage never falls back to current text", () => {
  const note: JournalEntry = { ...baseNote, id: "old", createdAtMs: 1000, marketTimeMs: null, fields: { entryBasis: "future" },
    body: "future", snapshots: [], plan: null,
    revisions: [{ revision: 1, savedAtMs: 5000, body: "future", fields: {}, historyComplete: false }],
  };
  for (const cursor of [2, 6]) {
    const result = journalAtCursor([note], cursor).notes[0]!;
    assert.equal(result.historyUnavailable, true);
    assert.equal(result.body, "");
    assert.deepEqual(result.fields, {});
  }
  const missing = { ...note };
  delete missing.revisions;
  assert.equal(journalAtCursor([missing], 6).notes[0]!.body, "");
});

test("review save time is not moved by later trade-link metadata changes", () => {
  const review: JournalEntry = { ...baseNote, id: "review", kind: "quick",
    createdAtMs: 5000, updatedAtMs: 9000, marketTimeMs: 1000, body: "review text",
    revisions: [{ revision: 1, savedAtMs: 5000, fields: {}, body: "review text", historyComplete: true }],
  };
  const projected = journalAtCursor([review], 2).reviewNotes[0]!;
  assert.equal(projected.updatedAtMs, 5000);
  assert.equal(projected.body, "review text");
  assert.equal(review.updatedAtMs, 9000);
});

test("note filters respect exclusive screenshot and trade-link times across rewind", () => {
  const original: JournalEntry = { ...baseNote, createdAtMs: 1000, updatedAtMs: 7000, tradeLinkedAtMs: 4000,
    snapshots: [
      { id: "state", createdAtMs: 1100, hasImage: false, state: {} },
      { id: "image", createdAtMs: 5000, hasImage: true, state: {} },
    ],
    revisions: [{ revision: 1, savedAtMs: 1000, fields: {}, body: "original", historyComplete: true }],
  };
  const legacy = { ...original, id: "legacy" };
  delete legacy.tradeLinkedAtMs;
  const review = { ...original, id: "review", reviewNote: true, createdAtMs: 8000, marketTimeMs: 3000 };
  const filtered = (cursor: number, settings: Parameters<typeof filterJournalNoteMarkers>[1]) => {
    const { notes, reviewNotes } = journalAtCursor([original, legacy, review], cursor);
    return filterJournalNoteMarkers([...notes, ...reviewNotes], settings, cursor * 1000).map(note => note.id);
  };
  assert.deepEqual(filtered(4, { noteSource: "original", noteFilter: "linked" }), []);
  assert.deepEqual(filtered(5, { noteSource: "original", noteFilter: "linked" }), ["note"]);
  assert.deepEqual(filtered(5, { noteSource: "original", noteFilter: "screenshots" }), []);
  assert.deepEqual(filtered(6, { noteSource: "original", noteFilter: "screenshots" }), ["note", "legacy"]);
  assert.deepEqual(filtered(8, { noteSource: "original", noteFilter: "linked" }), ["note", "legacy"]);
  assert.deepEqual(filtered(3, { noteSource: "review", noteFilter: "screenshots" }), []);
  assert.deepEqual(filtered(4, { noteSource: "review", noteFilter: "screenshots" }), ["review"]);
  assert.deepEqual(filtered(2, { noteFilter: "screenshots" }), []);
});

function bar(time: number, open: number, high: number, low: number, close: number): ReplayBar {
  return { time, open, high, low, close, volume: 1 };
}

function leg(fillId: string, side: "buy" | "sell", role: TradeLeg["role"], qty: string, price: string, tsMs: number): TradeLeg {
  return { fillId, side, role, qty, price, fee: "0", tsMs, liquidity: "taker", orderId: null };
}

const hourly = [bar(0, 100, 101, 99, 100), bar(HOUR, 100, 110, 95, 105), bar(2 * HOUR, 105, 120, 104, 118)];
const fiveMinute = Array.from({ length: 12 }, (_, index) => bar(HOUR + index * 300, 100 + index, 101 + index, 99 + index, 100.5 + index));

test("candles that are not complete at the cursor never reach the chart", () => {
  const shown = visibleBars(hourly, null, 2 * HOUR, HOUR, HOUR);
  assert.deepEqual(shown.map((item) => item.time), [0, HOUR]);
  // The 2h candle's high of 120 is in the future and must not leak.
  assert.ok(shown.every((item) => item.high < 120));
});

test("the forming candle of a stock starts with its session hour", () => {
  const start = 13.5 * HOUR; // 13:30
  const stock = [0, 1, 2].map((index) => bar(start + index * HOUR, 100, 110, 90, 100));
  const minutes = Array.from({ length: 180 }, (_, index) => bar(start + index * 60, 100, 101 + index, 99, 100));
  const open = visibleBars(stock, minutes, 15.75 * HOUR, HOUR, 60); // 15:45
  assert.deepEqual(open.map((item) => item.time), [start, start + HOUR, start + 2 * HOUR]);
  assert.equal(open.at(-1)!.volume, 15);
  // The bar that is still open in the market is not in the loaded candles.
  const live = visibleBars(stock.slice(0, 2), minutes, 15.75 * HOUR, HOUR, 60);
  assert.deepEqual(live, open);
});

test("finer steps rebuild the forming candle only from closed finer candles", () => {
  const cursor = HOUR + 25 * 60; // 01:25
  const shown = visibleBars(hourly, fiveMinute, cursor, HOUR, 300);
  const partial = shown.at(-1)!;
  assert.equal(partial.time, HOUR);
  assert.equal(partial.open, 100);
  assert.equal(partial.high, 105); // five 5m candles: 01:00..01:20
  assert.equal(partial.close, 104.5);
  assert.notEqual(partial.high, 110); // the full 1h high happens later
});

test("protection orders enter and leave on the same exclusive cut as fills", () => {
  const stop = { id: "stop", kind: "stopLoss" as const, price: "98", qty: "1", activeFromMs: 2000, inactiveFromMs: 4000 };
  const target = { id: "target", kind: "takeProfit" as const, price: "105", qty: "1", activeFromMs: 2500, inactiveFromMs: null };
  const immediate = { ...stop, id: "immediate", inactiveFromMs: stop.activeFromMs };
  const orders = [stop, target, immediate];
  assert.deepEqual(protectionOrdersAt(orders, 2, 1), []);
  assert.deepEqual(protectionOrdersAt(orders, 2.5, 1), [stop]);
  assert.deepEqual(protectionOrdersAt(orders, 4, 1), [stop, target]);
  assert.deepEqual(protectionOrdersAt(orders, 4.001, 1), [target]);
  assert.deepEqual(protectionOrdersAt(orders, 3, 1), [stop, target]);
});

test("protection quantities follow the position at the cursor in both directions", () => {
  const trade = { direction: "long" as const, legs: [
    leg("open", "buy", "open", "1", "100", 1000),
    leg("partial", "sell", "reduce", "0.75", "105", 3000),
  ] };
  const stop = { id: "stop", kind: "stopLoss" as const, price: "98", qty: "0.5", activeFromMs: 1500, inactiveFromMs: null };
  const qtyAt = (cursor: number) => {
    const position = positionAt(trade, [], cursor, HOUR);
    return protectionOrdersAt([stop], cursor, position.qty)[0]?.qty;
  };
  assert.equal(qtyAt(3), "0.5");
  assert.equal(qtyAt(3.001), "0.25");
  assert.equal(qtyAt(2), "0.5");
});

test("position, P&L and excursions are computed as of the cursor", () => {
  const trade: Pick<Trade, "direction" | "legs"> = {
    direction: "long",
    legs: [
      leg("f1", "buy", "open", "2", "100", HOUR * 1000 + 600_000),
      leg("f2", "sell", "close", "2", "118", 2 * HOUR * 1000 + 1_800_000),
    ],
  };
  const atEntry = positionAt(trade, visibleBars(hourly, null, 2 * HOUR, HOUR, HOUR), 2 * HOUR, HOUR);
  assert.equal(atEntry.qty, 2);
  assert.equal(atEntry.avgEntry, 100);
  assert.equal(atEntry.unrealized, 10);
  assert.equal(atEntry.realized, 0);
  assert.equal(atEntry.mfe, 10);
  assert.equal(atEntry.mae, 5);
  const afterExit = positionAt(trade, visibleBars(hourly, null, 3 * HOUR, HOUR, HOUR), 3 * HOUR, HOUR);
  assert.equal(afterExit.qty, 0);
  assert.equal(afterExit.realized, 36);
});

test("events and notes are revealed by the cursor in order", () => {
  const trade = {
    legs: [leg("f1", "buy", "open", "1", "100", HOUR * 1000 + 600_000)],
    openedAtMs: HOUR * 1000 + 600_000,
  } as Trade;
  const note = { id: "n1", createdAtMs: 2 * HOUR * 1000 + 60_000, marketTimeMs: null } as never;
  const events = replayEvents(trade, [note]);
  assert.equal(initialCursor(trade, HOUR), HOUR);
  assert.equal(nextEventCursor(events, HOUR, HOUR), 2 * HOUR);
  assert.equal(nextEventCursor(events, 2 * HOUR, HOUR), 3 * HOUR);
  assert.deepEqual(notesBefore([note], 2 * HOUR), []);
  assert.equal(notesBefore([note], 3 * HOUR).length, 1);
});

test("go to date reveals the step containing the time and stays inside the replay (PL-6)", () => {
  const range = { stepSec: 60, minCursor: 1_000 * 60, maxCursor: 2_000 * 60 };
  // 01:23:45 into minute 1500 → minute 1500 is the last revealed step.
  assert.deepEqual(quickReplayCursorAt((1_500 * 60 + 45) * 1000, range), { cursor: 1_501 * 60, lastStepSec: 1_500 * 60, clamped: false });
  assert.deepEqual(quickReplayCursorAt(1_500 * 60 * 1000, range), { cursor: 1_501 * 60, lastStepSec: 1_500 * 60, clamped: false }, "on a boundary");
  assert.deepEqual(quickReplayCursorAt(10 * 60 * 1000, range), { cursor: 1_000 * 60, lastStepSec: 999 * 60, clamped: true }, "before the setup bars");
  assert.deepEqual(quickReplayCursorAt(9_000 * 60 * 1000, range), { cursor: 2_000 * 60, lastStepSec: 1_999 * 60, clamped: true }, "after the loaded end");
  assert.equal(quickReplayCursorAt(-1, range), null);
  assert.equal(quickReplayCursorAt(Number.NaN, range), null);
  assert.equal(quickReplayCursorAt(0, { ...range, stepSec: 0 }), null);
  // An hourly step reveals the whole hour that contains the time.
  assert.deepEqual(quickReplayCursorAt((10 * HOUR + 1_800) * 1000, { stepSec: HOUR, minCursor: 0, maxCursor: 100 * HOUR }),
    { cursor: 11 * HOUR, lastStepSec: 10 * HOUR, clamped: false });
});

test("switching from a fine step to months moves to the next or previous calendar boundary", () => {
  const month = createIntervalTimeline("1M")!;
  const jan = Date.UTC(2024, 0, 1) / 1000;
  const lateJan = Date.UTC(2024, 0, 31, 16) / 1000;
  const feb = Date.UTC(2024, 1, 1) / 1000;
  const mar = Date.UTC(2024, 2, 1) / 1000;
  assert.equal(shiftReplayTime(lateJan, month), feb);
  assert.equal(shiftReplayTime(lateJan, month, -1), jan);
  assert.equal(shiftReplayTime(feb, month, -1), jan);
  assert.equal(shiftReplayTime(lateJan, month, 2), mar);
  assert.equal(shiftReplayTime(lateJan, month, -2), Date.UTC(2023, 11, 1) / 1000);
  assert.equal(shiftReplayTime(lateJan, month, 0), lateJan);
  assert.equal(shiftReplayTime(lateJan, createIntervalTimeline("3M")!), Date.UTC(2024, 3, 1) / 1000);
});

test("monthly replay reveals only closed candles across January and leap February", () => {
  const month = createIntervalTimeline("1M")!;
  const jan = Date.UTC(2024, 0, 1) / 1000;
  const feb = Date.UTC(2024, 1, 1) / 1000;
  const mar = Date.UTC(2024, 2, 1) / 1000;
  const bars = [bar(jan, 10, 90, 1, 80), bar(feb, 80, 98, 2, 90)];
  const day = 24 * HOUR;
  const fine = [bar(jan, 10, 12, 9, 11), bar(feb - day, 11, 90, 1, 80)];
  assert.equal(visibleBars(bars, fine, feb - day, month, day).at(-1)?.high, 12);
  assert.deepEqual(visibleBars(bars, null, feb, month, day), bars.slice(0, 1));
  assert.deepEqual(visibleBars(bars, null, mar, month, day), bars);
  assert.equal(initialCursor({ openedAtMs: (feb - 1) * 1000 }, month), jan);
  assert.deepEqual(quickReplayCursorAt((mar - 1) * 1000, { stepSec: month, minCursor: jan, maxCursor: mar }),
    { cursor: mar, lastStepSec: feb, clamped: false });
});
