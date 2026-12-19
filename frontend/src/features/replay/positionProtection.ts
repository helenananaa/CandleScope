import type { ReplayPositionProtectionOrder, ReplayTrainingPortfolioPosition } from "./replayV2Types.js";

const PROTECTION_TYPES = new Set(["STOP_MARKET", "TAKE_PROFIT_MARKET"]);

/**
 * The stop and take-profit orders protecting one position. Hedge legs carry them; a
 * one-way position does not, so they are read from the open reduce-only orders of its
 * market that close its direction.
 */
export function positionProtectionOrders(
  position: ReplayTrainingPortfolioPosition,
  openOrders: readonly Readonly<Record<string, unknown>>[],
): readonly ReplayPositionProtectionOrder[] {
  if (position.protection) return position.protection.orders;
  const quantity = Number(position.position.quantity);
  const long = position.position_side ? position.position_side === "LONG" : quantity > 0;
  if (!position.position_side && (!Number.isFinite(quantity) || quantity === 0)) return [];
  const closingSide = long ? "SELL" : "BUY";
  const orders: ReplayPositionProtectionOrder[] = [];
  for (const order of openOrders) {
    if (order.track_id !== position.track_id || order.side !== closingSide || order.reduce_only !== true) continue;
    if (typeof order.order_type !== "string" || !PROTECTION_TYPES.has(order.order_type)) continue;
    if (order.position_side !== undefined && order.position_side !== null && position.position_side !== undefined
      && order.position_side !== position.position_side) continue;
    if (typeof order.stop_price !== "string" || typeof order.order_id !== "string") continue;
    orders.push({
      order_id: order.order_id,
      order_type: order.order_type as ReplayPositionProtectionOrder["order_type"],
      quantity: String(order.quantity ?? ""),
      remaining_quantity: String(order.remaining_quantity ?? order.quantity ?? ""),
      stop_price: order.stop_price,
      status: order.status === "PARTIALLY_FILLED" ? "PARTIALLY_FILLED" : "OPEN",
    });
  }
  return orders;
}
