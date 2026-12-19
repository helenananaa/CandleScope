import type { PracticeOrder, Trade } from "./tradingTypes.js";

/**
 * The quantity a working order can still fill. A reduce-only order fills at most the
 * position it reduces (the matcher clamps it), so after a partial close its own quantity
 * overstates it. Returns the order's quantity when no such position is known.
 */
export function workingOrderEffectiveQty(order: PracticeOrder, positions: readonly Trade[]): string {
  if (!order.reduceOnly) return order.qty;
  const reduces = order.side === "sell" ? "long" : "short";
  const position = positions.find((trade) => trade.exchange === order.exchange
    && trade.marketType === order.marketType && trade.symbol === order.symbol
    && trade.direction === reduces
    && (order.positionSide === undefined || trade.positionSide === undefined || trade.positionSide === order.positionSide));
  if (!position) return order.qty;
  const open = Number(position.openQty);
  const own = Number(order.qty);
  if (!Number.isFinite(open) || !Number.isFinite(own) || open <= 0) return order.qty;
  return open < own ? position.openQty : order.qty;
}
