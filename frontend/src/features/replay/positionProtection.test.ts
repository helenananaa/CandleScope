import assert from "node:assert/strict";
import test from "node:test";

import { currentProtectionQuantity, positionProtectionOrders } from "./positionProtection.js";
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

test("a reduced position caps the current stop and take-profit without changing the submitted size", () => {
  const held = [position({ position: { quantity: "250" } })];
  for (const order_type of ["STOP_MARKET", "TAKE_PROFIT_MARKET"]) {
    const open = order({ order_type, quantity: "500", remaining_quantity: "500" });
    assert.equal(currentProtectionQuantity(held, "track-1", open), "250");
    assert.equal(open.quantity, "500");
    assert.equal(currentProtectionQuantity(held, "track-1", {
      ...open, remaining_quantity: "203", status: "PARTIALLY_FILLED",
    }), "203");
    assert.equal(currentProtectionQuantity(held, "track-1", { ...open, status: "CANCELED" }), null);
    assert.equal(currentProtectionQuantity(held, "track-1", { ...open, reduce_only: false }), null);
    assert.equal(currentProtectionQuantity(held, "track-2", open), null);
    assert.equal(currentProtectionQuantity(held, "track-1", { ...open, side: "BUY" }), null);
  }
});

test("cap a hedge order by the exact quantity on its own track and side", () => {
  const quantity = "0.99999999999999999991";
  const legs = [
    position({ position_side: "LONG" }),
    position({ position_side: "SHORT", position: { quantity: "-" + quantity } }),
  ];
  assert.equal(currentProtectionQuantity(legs, "track-1", order({ position_side: "SHORT", side: "BUY" })), quantity);
  assert.equal(currentProtectionQuantity(legs, "track-1", order({ position_side: "LONG" })), "1");
  assert.equal(currentProtectionQuantity([position({ position: { quantity: "-0.1" } })],
    "track-1", order({ side: "BUY" })), "0.1");
});

test("a hedge leg keeps the orders it carries", () => {
  const carried = [{ order_id: "leg", order_type: "STOP_MARKET" as const, quantity: "1", remaining_quantity: "1",
    stop_price: "1400", status: "OPEN" as const }];
  assert.deepEqual(positionProtectionOrders(position({ position_side: "LONG", protection: { orders: carried } }), [order()]), carried);
  assert.deepEqual(positionProtectionOrders(position({ position_side: "LONG", protection: { orders: [] } }), [order()]), []);
});
