import assert from "node:assert/strict";
import test from "node:test";

import { positionProtectionOrders } from "./positionProtection.js";
import type { ReplayTrainingPortfolioPosition } from "./replayV2Types.js";

const position = (over: Partial<ReplayTrainingPortfolioPosition> = {}): ReplayTrainingPortfolioPosition => ({
  track_id: "track-1", symbol: "ETHUSDT", position: { quantity: "1" }, ...over,
});
const order = (over: Record<string, unknown> = {}) => ({
  order_id: "o1", track_id: "track-1", side: "SELL", order_type: "STOP_MARKET", reduce_only: true,
  quantity: "1", remaining_quantity: "1", stop_price: "1550", status: "OPEN", ...over,
});

test("a one-way position lists its open stop and take-profit orders", () => {
  const orders = positionProtectionOrders(position(), [
    order(), order({ order_id: "o2", order_type: "TAKE_PROFIT_MARKET", stop_price: "1565" }),
  ]);
  assert.deepEqual(orders.map((item) => [item.order_type, item.stop_price]),
    [["STOP_MARKET", "1550"], ["TAKE_PROFIT_MARKET", "1565"]]);
});

test("orders that do not protect this position are left out", () => {
  assert.deepEqual(positionProtectionOrders(position(), [
    order({ track_id: "track-2" }),            // another market
    order({ side: "BUY" }),                     // does not close a long
    order({ reduce_only: false }),              // a stop entry
    order({ order_type: "LIMIT" }),             // a plain exit
    order({ stop_price: null }),
  ]), []);
  assert.deepEqual(positionProtectionOrders(position({ position: { quantity: "0" } }), [order()]), []);
});

test("a short position is closed by buy orders", () => {
  assert.equal(positionProtectionOrders(position({ position: { quantity: "-2" } }), [order({ side: "BUY" })]).length, 1);
});

test("a hedge leg keeps the orders it carries", () => {
  const carried = [{ order_id: "leg", order_type: "STOP_MARKET" as const, quantity: "1", remaining_quantity: "1",
    stop_price: "1400", status: "OPEN" as const }];
  assert.deepEqual(positionProtectionOrders(position({ position_side: "LONG", protection: { orders: carried } }), [order()]), carried);
  assert.deepEqual(positionProtectionOrders(position({ position_side: "LONG", protection: { orders: [] } }), [order()]), []);
});
