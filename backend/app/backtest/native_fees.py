"""Read-only fee attribution for already executed Pine reports.

The sealed report and its net P&L belong to the broker. Keep this projection
outside the replay hash. The 0.4 Pine wire omits commissions, so use only
unambiguous settings and actual fill quantities, never current editor values.
"""
from __future__ import annotations

from collections import defaultdict, deque
from decimal import Decimal, DecimalException
from itertools import groupby

from .pine_declaration import PINE_NUMBER, strategy_declaration

ZERO = Decimal(0)


def _money(value):
    amount = Decimal(str(value))
    if not amount.is_finite():
        raise ValueError("nonfinite fee input")
    return amount


def _text(amount):
    return "0" if not amount else format(amount.normalize(), "f")


def _legs(entry, exit_):
    return {"entry_fee": _text(entry), "exit_fee": _text(exit_), "fees": _text(entry + exit_)}


def _breakdown(basis, fills, trades, rate=None):
    return {"basis": basis, "rate": _text(rate) if rate is not None else None,
            "total": _text(sum(fills, ZERO)),
            "closed_total": _text(sum((Decimal(row["fees"]) for row in trades), ZERO)),
            "fills": [_text(f) for f in fills], "trades": trades}


def _external_fees(report):
    """Accumulate fees at recorded net-position boundaries (host-net-position-episode/1).

    Keep the sealed broker and its replay identity unchanged. Check side,
    quantity and both event times before attributing fees to a stored row.
    """
    fills = report.get("trades")
    stored = report.get("closed_trades") or []
    if not isinstance(fills, list):
        return None
    amounts, rows = [], []
    position = entry_fee = exit_fee = opened = ZERO
    start = None
    for fill in fills:
        fee, quantity = _money(fill["fee"]), _money(fill["qty"])
        direction = {"BUY": 1, "SELL": -1}[fill["side"]]
        if quantity <= 0:
            return None
        amounts.append(fee)
        closing = min(abs(position), quantity) if position * direction < 0 else ZERO
        opening = quantity - closing
        close_fee = fee * closing / quantity
        if closing:
            exit_fee += close_fee
            if closing == abs(position):
                if len(rows) >= len(stored):
                    return None
                trade = stored[len(rows)]
                if (trade["side"] != ("long" if position > 0 else "short")
                        or _money(trade["qty"]) != opened or trade["entryTime"] != start / 1000
                        or trade["exitTime"] != fill["event_time_ms"] / 1000):
                    return None
                rows.append(_legs(entry_fee, exit_fee))
                opened = entry_fee = exit_fee = ZERO
        if opening:
            if not opened:
                start = fill["event_time_ms"]
            opened += opening
            entry_fee += fee - close_fee
        position += direction * quantity
    if len(rows) != len(stored):
        return None
    return _breakdown("host-fills", amounts, rows)


def order_sign(direction, position):
    if direction == "strategy.long":
        return 1
    if direction == "strategy.short":
        return -1
    if direction in ("strategy.close", "strategy.close_all", "strategy.exit"):
        return -1 if position > 0 else 1
    raise ValueError(f"unknown native order direction {direction!r}")


def _close_all_fills(report):
    """In Pine 0.4 close_all is reported via one fill alert per closed lot.

    It is absent from the public orders array. Combine the broker's alerts
    into one execution only when its price, quantity and time match the lots.
    Keep these separate so raw order indexes (including older exports) hold.
    """
    broker = (report.get("raw_output") or {}).get("strategy") or {}
    alerts = [row for row in broker.get("alerts") or [] if row.get("direction") == "strategy.close_all"]
    if not alerts or any(row.get("direction") == "strategy.close_all" for row in report.get("orders") or []):
        return []
    # A reversal may emit the same close_all alerts, but its transaction
    # quantity already includes the close. Only fill a gap proved by the
    # broker's position changes on this very bar.
    missing = defaultdict(Decimal)
    position = ZERO
    for change in report.get("position") or []:
        size = _money(change["size"])
        missing[change["barIndex"]] += abs(size - position)
        position = size
    for order in report.get("orders") or []:
        missing[order["barIndex"]] -= abs(_money(order["qty"]))
    exits = defaultdict(Decimal)
    for row in report["trades"]:
        exits[row["exitBarIndex"], row["exitTime"], row["exitPrice"]] += abs(_money(row["qty"]))
    extra = []
    for key, parts in groupby(alerts, lambda r: (r["barIndex"], r["time"] / 1000, r["price"])):
        qty = sum((_money(item["qty"]) for item in parts), ZERO)
        bar, time, price = key
        tolerance = qty * Decimal("1e-12")
        if abs(missing[bar]) <= tolerance:
            continue
        if qty <= 0 or abs(exits[key] - qty) > tolerance or abs(missing[bar] - qty) > tolerance:
            raise ValueError("ambiguous close_all execution")
        missing[bar] -= qty
        extra.append(dict(barIndex=bar, time=time, price=price, qty=_text(qty), direction="strategy.close_all"))
    return extra


def _flat_charges(orders, rate):
    """A single strategy.exit can produce several order rows, one per lot."""
    amounts = [rate] * len(orders)
    def key(item):
        row = item[1]
        if row["direction"] == "strategy.exit":
            return row["id"], row["barIndex"], row["price"]
        return None

    for group, rows in groupby(enumerate(orders), key):
        if group is None:
            continue
        lots = [(i, _money(r["qty"])) for i, r in rows]
        total = sum(qty for _, qty in lots)
        remaining = rate
        for i, qty in lots[:-1]:
            amounts[i] = rate * qty / total
            remaining -= amounts[i]
        amounts[lots[-1][0]] = remaining
    return amounts


class _OrderCharges:
    """Allocate a flat per-order charge to the lots already matched by Pine.

    An entry reversing an existing position is one fill. Split its fee across
    both legs using the original transaction quantity, not the final position.
    """
    def __init__(self, pairs):
        self.entries = defaultdict(deque)
        self.exits = defaultdict(deque)
        position = ZERO
        for order, rate in pairs:
            quantity = _money(order["qty"])
            direction = order_sign(order["direction"], position)
            closing = min(abs(position), quantity) if position * direction < 0 else ZERO
            opening = quantity - closing
            key = (order["barIndex"], _money(order["price"]))
            close_fee = rate * closing / quantity
            if closing:
                self.exits[(*key, -direction)].append((closing, close_fee))
            if opening:
                self.entries[(*key, direction, order["id"])].append((opening, rate - close_fee))
            position += direction * quantity

    @staticmethod
    def take(parts, qty):
        if not parts:
            raise ValueError("fee allocation has no matching execution")
        size, fee = parts.popleft()
        if abs(qty - size) <= size * Decimal("1e-12"):
            return fee
        if qty > size:
            raise ValueError("ambiguous order allocation")
        share = fee * qty / size
        parts.appendleft((size - qty, fee - share))
        return share

    def allocate(self, trade, entry, exit_, size):
        direction = 1 if size > 0 else -1
        opened = self.entries[(trade["entryBarIndex"], entry, direction, trade["id"])]
        closed = self.exits[(trade["exitBarIndex"], exit_, direction)]
        return self.take(opened, abs(size)), self.take(closed, abs(size))


def _rate(raw):
    if PINE_NUMBER.fullmatch(raw):
        return _money(raw)
    # Decimal basis-point conversions such as 3.5 / 100 have just one
    # operation. Leave version-dependent integer division and code unknown.
    left, op, right = raw.partition("/")
    if op and "." in raw and PINE_NUMBER.fullmatch(left) and PINE_NUMBER.fullmatch(right):
        return _money(left) / _money(right)
    raise ValueError("unknown commission expression")


def _script_fees(report, config, metadata):
    orders = report.get("orders") or []
    trades = report.get("trades") or []
    fields = strategy_declaration(config.get("source", ""))
    if fields is None:
        return None
    rate = _rate(fields.get("commission_value", "0"))
    mode = fields.get("commission_type", "strategy.commission.percent").strip("'\"")
    if mode == "percent":  # Supported by Pine v5.
        mode = "strategy.commission.percent"
    currency = fields.get("currency", "currency.NONE").strip("'\"")
    if rate and currency not in ("currency.NONE", "NONE", metadata.get("currency"), "currency." + str(metadata.get("currency"))):
        return None  # Cross-currency fills require the engine's per-event exchange rates.
    multiplier = _money(metadata.get("pointValue") or 1)
    if multiplier <= 0:
        return None
    extra = _close_all_fills(report)
    all_orders = [*orders, *extra] if extra else orders
    charges = None
    if not rate:
        mode = "pine-zero"
    if mode in ("strategy.commission.percent", "pine-zero"):
        unit = rate * multiplier / 100

        def cost(qty, price):
            return qty * price * unit
    elif mode == "strategy.commission.cash_per_contract":
        def cost(qty, price):
            return qty * rate
    elif mode != "strategy.commission.cash_per_order":
        return None

    if mode == "strategy.commission.cash_per_order":
        amounts = _flat_charges(all_orders, rate)
        pairs = zip(all_orders, amounts, strict=True)
        charges = _OrderCharges(sorted(pairs, key=lambda pair: pair[0]["barIndex"]) if extra else pairs)
    else:
        amounts = [cost(abs(_money(row["qty"])), _money(row["price"])) for row in all_orders]
    rows = []
    for trade in trades:
        entry, exit_ = _money(trade["entryPrice"]), _money(trade["exitPrice"])
        size = _money(trade["qty"])
        if charges:
            paid, received = charges.allocate(trade, entry, exit_, size)
        else:
            paid, received = cost(abs(size), entry), cost(abs(size), exit_)
        # Guard only: the public profit is already net. Do not derive a fee
        # from a floating-point P&L residual or subtract it again in the UI.
        gross = (exit_ - entry) * size * multiplier
        scale = max(abs(entry), abs(exit_)) * abs(size) * multiplier + abs(paid) + abs(received)
        if rate and abs(gross - paid - received - _money(trade["profit"])) > scale * Decimal("1e-11"):
            return None
        rows.append(_legs(paid, received))
    # A script can disable fill alerts. Never publish a total that misses
    # an exit which is present only in the closed-trade ledger.
    if rate and report.get("position"):
        turnover = sum((abs(_money(o["qty"])) for o in all_orders), ZERO)
        traded = 2 * sum((abs(_money(t["qty"])) for t in trades), ZERO)
        held = abs(_money(report["position"][-1]["size"]))
        if abs(turnover - traded - held) > turnover * Decimal("1e-11"):
            return None
    breakdown = _breakdown(mode, amounts, rows, rate)
    if extra:
        breakdown["additional_fills"] = [{**order, "fee": fee} for order, fee in
                                         zip(extra, breakdown["fills"][len(orders):], strict=True)]
        del breakdown["fills"][len(orders):]
    return breakdown


def fee_breakdown(record, *, frozen_metadata=None):
    """A missing rule is unknown, not a zero-cost backtest."""
    report = record.get("result")
    if not isinstance(report, dict):
        return None
    try:
        if record.get("execution_mode") == "CANDLESCOPE":
            return _external_fees(report)
        config = record.get("config") or {}
        if frozen_metadata is None:
            frozen_metadata = ((config.get("context") or {}).get("metadata"),
                               (config.get("host_inputs") or {}).get("chartMetadata"))
        metadata = {k: v for part in frozen_metadata if part for k, v in part.items() if v is not None}
        return _script_fees(report, config, metadata)
    except (KeyError, TypeError, ValueError, AttributeError, DecimalException):
        # Older reports can lack the execution fields needed for attribution.
        return None
