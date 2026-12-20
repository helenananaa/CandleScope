import assert from "node:assert/strict";
import test from "node:test";
import {
  addDecimalStrings,
  liveFillLegs,
  liveJournalEntries,
  positionPriceLines,
  sameInstrument,
} from "./liveChartOverlay.js";
import { createReplayMarkerSource, fillMarkerGroups } from "./replayMarkerSource.js";
import type { JournalEntry, PracticeOrder, Trade, TradeLeg } from "./tradingTypes.js";
import { floorIntervalTime } from "../../utils/intervalTimeline.js";
import { structuralMock } from "../../test/testHelpers.js";
import { setLocale } from "../../i18n/index.js";

const BTC = { exchange: "binance", marketType: "futures", symbol: "BTCUSDT" };
const HOUR = 3_600;

test("live notes and fills use the loaded calendar bucket, including monthly, weekly and DST boundaries", () => {
  for (const [interval, event, expectedOpen] of [
    ["1M", "2023-02-28T12:00:00Z", "2023-02-01T00:00:00Z"],
    ["1w", "2023-11-16T12:00:00Z", "2023-11-13T00:00:00Z"],
    ["1d~c1~America/New_York", "2023-03-12T18:00:00Z", "2023-03-12T05:00:00Z"],
  ]) {
    const eventMs = Date.parse(event!), open = Date.parse(expectedOpen!) / 1000;
    const bucketTime = (time: number) => {
      const bucket = floorIntervalTime(interval, time);
      return bucket === open ? bucket : null; // Only this candle is loaded.
    };
    const note = structuralMock<JournalEntry>({ id: "note", accountId: "acc", ...BTC,
      createdAtMs: eventMs + 86400000, marketTimeMs: eventMs, reviewNote: true });
    const excluded = { ...note, id: "different-market", symbol: "ETHUSDT" };
    const notes = liveJournalEntries([excluded, note], BTC, bucketTime);
    assert.deepEqual(notes, [note]);
    assert.deepEqual(liveJournalEntries([note], BTC, () => null), []);
    const fills = liveFillLegs([trade("t", [leg("f", "buy", "open", "1", "100", eventMs / 1000)])], BTC,
      { firstSec: open, lastSec: open }, 60, 200, bucketTime);
    assert.equal(fills.length, 1);
    const source = createReplayMarkerSource({ up: "green", down: "red", note: "blue" }, "calendar-live");
    source.update({ legs: fills, notes, intervalSec: 60, bucketTime, cursorSec: Infinity, lastVisibleSec: open,
      labels: { buy: "Buy", sell: "Sell", note: "Note", reviewNote: "Review note" } });
    assert.deepEqual(source.getSnapshot().markers.map(marker => Number(marker.time)), [open, open]);
    assert.equal(source.getSnapshot().markers.find(marker => marker.shape === "circle")!.text, "Review note");
  }
});

function leg(fillId: string, side: "buy" | "sell", role: TradeLeg["role"], qty: string, price: string, tsSec: number): TradeLeg {
  return { fillId, side, role, qty, price, fee: "0", tsMs: tsSec * 1000, liquidity: "taker", orderId: null };
}

function trade(id: string, legs: TradeLeg[], extra: Partial<Trade> = {}): Trade {
  return {
    id,
    accountId: "acc",
    ...BTC,
    direction: "long",
    status: "closed",
    openedAtMs: legs[0]!.tsMs,
    closedAtMs: null,
    openQty: "0",
    maxQty: "0",
    entryQty: "0",
    exitQty: "0",
    avgEntryPrice: null,
    avgExitPrice: null,
    realizedPnl: "0",
    fees: "0",
    netPnl: "0",
    markPrice: null,
    unrealizedPnl: null,
    legs,
    ...extra,
  };
}

function order(id: string, extra: Partial<PracticeOrder>): PracticeOrder {
  return {
    id,
    accountId: "acc",
    ...BTC,
    side: "sell",
    type: "stop",
    qty: "0.01",
    limitPrice: null,
    stopPrice: null,
    reduceOnly: true,
    tag: null,
    bracketStop: null,
    bracketTarget: null,
    status: "working",
    createdAtMs: 0,
    fillPrice: null,
    filledAtMs: null,
    reason: null,
    ...extra,
  };
}

test("instrument match ignores case and padding", () => {
  assert.equal(sameInstrument({ exchange: " Binance", marketType: "FUTURES", symbol: "btcusdt" }, BTC), true);
  assert.equal(sameInstrument({ ...BTC, marketType: "spot" }, BTC), false);
  assert.equal(sameInstrument({ ...BTC, symbol: "ETHUSDT" }, BTC), false);
});

test("decimal strings add exactly", () => {
  assert.equal(addDecimalStrings("0.01", "0.02"), "0.03");
  assert.equal(addDecimalStrings("1", "0.5"), "1.5");
  assert.equal(addDecimalStrings("0.25", "0.75"), "1");
  assert.equal(addDecimalStrings("-0.1", "0.3"), "0.2");
  assert.equal(addDecimalStrings("0.1", "-0.3"), "-0.2");
});

test("fill legs keep this instrument inside the loaded bars only", () => {
  const base = 1_700_000_000 - (1_700_000_000 % HOUR);
  const trades = [
    trade("t1", [leg("f1", "buy", "open", "0.01", "100", base - 2 * HOUR), leg("f2", "sell", "close", "0.01", "110", base + 30)]),
    trade("t2", [leg("f3", "buy", "open", "1", "5", base + 60)], { symbol: "ETHUSDT" }),
    trade("t3", [leg("f4", "buy", "open", "0.02", "120", base + HOUR + 10)]),
  ];
  const legs = liveFillLegs(trades, BTC, { firstSec: base, lastSec: base }, HOUR);
  assert.deepEqual(legs.map((item) => item.fillId), ["f2"]);
  assert.deepEqual(liveFillLegs(trades, BTC, null, HOUR), []);
  // the last bar's candle includes fills from anywhere inside it
  assert.deepEqual(
    liveFillLegs(trades, BTC, { firstSec: base, lastSec: base + HOUR }, HOUR).map((item) => item.fillId),
    ["f2", "f4"],
  );
});

test("a reversal fill is drawn once with its full quantity", () => {
  const base = 1_700_000_000 - (1_700_000_000 % HOUR);
  const trades = [
    trade("t1", [leg("f1", "buy", "open", "0.01", "100", base), leg("f2", "sell", "close", "0.01", "110", base + 60)]),
    trade("t1~r", [leg("f2", "sell", "open", "0.02", "110", base + 60)], { direction: "short" }),
  ];
  const legs = liveFillLegs(trades, BTC, { firstSec: base, lastSec: base }, HOUR);
  assert.equal(legs.length, 2);
  assert.equal(legs[1]!.fillId, "f2");
  assert.equal(legs[1]!.qty, "0.03");
});

test("fill legs are capped to the most recent", () => {
  const base = 1_700_000_000 - (1_700_000_000 % 60);
  const legs = Array.from({ length: 5 }, (_, index) => leg(`f${index}`, "buy", "add", "1", "1", base + index * 60));
  const kept = liveFillLegs([trade("t", legs)], BTC, { firstSec: base, lastSec: base + 600 }, 60, 3);
  assert.deepEqual(kept.map((item) => item.fillId), ["f2", "f3", "f4"]);
});

test("position lines: entry plus reduce-only exits on this instrument", () => {
  const colors = { entry: "blue", stopLoss: "red", takeProfit: "green" };
  const label = (kind: string, qty: string) => `${kind} ${qty}`;
  const position = trade("t1", [leg("f1", "buy", "open", "0.01", "100", 0)], {
    status: "open",
    openQty: "0.01",
    avgEntryPrice: "100.5",
  });
  const lines = positionPriceLines({
    positions: [position, { ...position, id: "t2", symbol: "ETHUSDT" }],
    workingOrders: [
      order("sl", { tag: "stop_loss", stopPrice: "95" }),
      order("tp", { tag: "take_profit", type: "limit", limitPrice: "120" }),
      order("manual-stop", { stopPrice: "90" }),
      order("entry", { reduceOnly: false, side: "buy", type: "limit", limitPrice: "98" }),
      order("eth", { symbol: "ETHUSDT", stopPrice: "1" }),
      order("gone", { status: "cancelled", stopPrice: "94" }),
    ],
  }, BTC, colors, label);
  assert.deepEqual(lines.map((line) => [line.id, line.price, line.color, line.title, line.style]), [
    ["trading:entry:t1", 100.5, "blue", "long 0.01", "solid"],
    ["trading:order:sl", 95, "red", "stopLoss 0.01", "dashed"],
    ["trading:order:tp", 120, "green", "takeProfit 0.01", "dashed"],
    ["trading:order:manual-stop", 90, "red", "stopLoss 0.01", "dashed"],
  ]);
  assert.deepEqual(positionPriceLines(null, BTC, colors, label), []);
});

test("exit lines show the quantity each leg can still fill after a partial close", () => {
  const long = trade("long", [leg("buy", "buy", "open", "0.01", "46500", 0)], {
    status: "open", openQty: "0.003", positionSide: "LONG", avgEntryPrice: "46500",
  });
  const short = trade("short", [leg("sell", "sell", "open", "0.002", "46500", 0)], {
    status: "open", direction: "short", openQty: "0.002", positionSide: "SHORT", avgEntryPrice: "46500",
  });
  const orders = [
    order("stop", { qty: "0.006", positionSide: "LONG", stopPrice: "43000" }),
    order("target", { qty: "0.006", positionSide: "LONG", type: "limit", limitPrice: "50000" }),
    order("small", { qty: "0.001", positionSide: "LONG", stopPrice: "42000" }),
    order("short-stop", { qty: "0.006", positionSide: "SHORT", side: "buy", stopPrice: "51000" }),
  ];
  const lines = positionPriceLines({ positions: [long, short], workingOrders: orders }, BTC,
    { entry: "blue", stopLoss: "red", takeProfit: "green" }, (kind, qty) => `${kind} ${qty}`);
  assert.deepEqual(lines.filter(line => line.style === "dashed").map(line => line.title), [
    "stopLoss 0.003", "takeProfit 0.003", "stopLoss 0.001", "stopLoss 0.002",
  ]);
  assert.equal(orders[0]!.qty, "0.006");
});

test("same-side fills in one candle share a marker with exact qty and weighted price", () => {
  const groups = fillMarkerGroups([
    leg("f1", "buy", "open", "0.001", "82000.5", 10 * HOUR + 60),
    leg("f2", "buy", "open", "0.002", "82003", 10 * HOUR + 600),
    leg("f3", "sell", "close", "0.001", "82100", 10 * HOUR + 900),
    leg("f4", "buy", "open", "0.1", "81000", 11 * HOUR),
  ], HOUR);
  assert.deepEqual(groups, [
    { time: 10 * HOUR, side: "buy", qty: "0.003", price: 82002.2, count: 2 },
    { time: 10 * HOUR, side: "sell", qty: "0.001", price: 82100, count: 1 },
    { time: 11 * HOUR, side: "buy", qty: "0.1", price: 81000, count: 1 },
  ]);
});

test("fill marker labels round slipped fill prices to the chart's precision and keep the quantity's step", () => {
  setLocale("en");
  const legs = [
    leg("f1", "sell", "open", "1.178", "1698.270156", 10 * HOUR + 60),
    leg("f2", "buy", "close", "1.191", "1685.998583", 11 * HOUR + 60),
    leg("f3", "buy", "open", "0.5", "1685.998583", 12 * HOUR + 60),
    leg("f4", "buy", "add", "0.25", "1686.020156", 12 * HOUR + 120),
  ];
  const source = createReplayMarkerSource({ up: "green", down: "red", note: "blue" });
  const labels = { buy: "B", sell: "S", note: "N" };
  source.update({ legs, notes: [], cursorSec: Infinity, intervalSec: HOUR, lastVisibleSec: 13 * HOUR, labels, pricePrecision: 2 });
  assert.deepEqual(source.getSnapshot().markers.map(marker => marker.text), [
    "S 1.178 @ 1,698.27",
    "B 1.191 @ 1,686.00",
    "B 0.75 ×2 @ 1,686.01",
  ]);
  source.update({ legs: legs.slice(0, 1), notes: [], cursorSec: Infinity, intervalSec: HOUR, lastVisibleSec: 13 * HOUR, labels });
  assert.equal(source.getSnapshot().markers[0]!.text, "S 1.178 @ 1,698.270156", "without the chart's precision the fill keeps its digits");
});
