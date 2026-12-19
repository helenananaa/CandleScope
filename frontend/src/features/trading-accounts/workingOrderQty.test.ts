import assert from "node:assert/strict";
import test from "node:test";

import type { PracticeOrder, Trade } from "./tradingTypes.js";
import { workingOrderEffectiveQty } from "./workingOrderQty.js";

const order = (over: Partial<PracticeOrder> = {}): PracticeOrder => ({
  id: "o1", accountId: "a", exchange: "binance", marketType: "spot", symbol: "ETHUSDT", side: "sell", type: "stop",
  qty: "1", limitPrice: null, stopPrice: "1500", reduceOnly: true, tag: "stop_loss", bracketStop: null, bracketTarget: null,
  status: "working", createdAtMs: 0, fillPrice: null, filledAtMs: null, reason: null, ...over,
} as PracticeOrder);
const position = (over: Partial<Trade> = {}): Trade => ({
  exchange: "binance", marketType: "spot", symbol: "ETHUSDT", direction: "long", openQty: "0.6", ...over,
} as Trade);

test("a protective order shows no more than the position left after a partial close", () => {
  assert.equal(workingOrderEffectiveQty(order(), [position()]), "0.6");
  assert.equal(workingOrderEffectiveQty(order({ qty: "0.25" }), [position()]), "0.25");
});

test("orders that open, other markets and the other direction keep their own quantity", () => {
  assert.equal(workingOrderEffectiveQty(order({ reduceOnly: false }), [position()]), "1");
  assert.equal(workingOrderEffectiveQty(order(), [position({ symbol: "BTCUSDT" })]), "1");
  assert.equal(workingOrderEffectiveQty(order(), [position({ direction: "short" })]), "1");
  assert.equal(workingOrderEffectiveQty(order(), []), "1");
});

test("a hedge leg's exit follows its own leg", () => {
  const legs = [position({ positionSide: "LONG", openQty: "0.4" }), position({ positionSide: "SHORT", direction: "short", openQty: "0.2" })];
  assert.equal(workingOrderEffectiveQty(order({ positionSide: "LONG" }), legs), "0.4");
  assert.equal(workingOrderEffectiveQty(order({ positionSide: "SHORT", side: "buy" }), legs), "0.2");
});
