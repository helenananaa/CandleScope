"""Running total of working market quantities for the projected position.

``TradeSimulationKernel.projected_position_qty`` adds the signed quantity of
every working MARKET order to ``Decimal("0")`` in the current context. When
orders pile up that scan runs over hundreds of orders for each strategy
output. This tracker keeps the same sum as orders change.

The Decimal spelling must match the scan, because the planner writes
``str(abs(target - projected))`` into the order quantity and the decision hash.
While no partial sum of the scan rounds or is subnormal, the scan raises no
Decimal signal and its result is the exact value with the smallest exponent
among its operands (0 from the start value included), in any order. That is
guaranteed when that exponent is at least Emin and the sum of absolute
quantities, written down to that exponent, fits the context precision. The
tracker keeps the exact value, counts the exponents of the live quantities and
answers only in that case. The caller scans otherwise, so a context that traps
or rounds still sees the scan's own result or exception.
"""
from __future__ import annotations

from decimal import (
    MAX_EMAX, MIN_EMIN, ROUND_FLOOR, Context, Decimal, Inexact, InvalidOperation, Overflow,
    getcontext,
)

LIVE = frozenset({"OPEN", "PARTIAL"})
# Exact bookkeeping. Departed quantities can leave trailing zeros in the total,
# so this needs more digits than any answer; past them the tracker stops.
_EXACT = Context(prec=200, Emin=MIN_EMIN, Emax=MAX_EMAX, traps=[InvalidOperation, Inexact, Overflow])
_ZERO = Decimal(0)


class PendingMarketTotal:
    __slots__ = ("parts", "total", "size", "exponents", "changes")

    def __init__(self) -> None:
        self.parts: dict[str, tuple[Decimal, bool]] = {}
        self.total = _ZERO
        self.size = _ZERO
        self.exponents: dict[int, int] = {}
        # Order changes applied since the last value() call.
        self.changes = 0

    @classmethod
    def of(cls, orders) -> PendingMarketTotal | None:
        tracker = cls()
        for order in orders:
            if not tracker.update(order):
                return None
        return tracker

    def update(self, order) -> bool:
        """Follow one order's change. False means the tracker can no longer answer."""
        live = order.type == "MARKET" and order.status in LIVE
        old = self.parts.get(order.order_id)
        if old is not None:
            if live and old[0] is order.qty:
                return True
            del self.parts[order.order_id]
        elif not live:
            return True
        self.changes += 1
        try:
            if old is not None:
                self._apply(old[0], old[1], -1)
            if live:
                buy = order.side == "BUY"
                self._apply(order.qty, buy, 1)
                self.parts[order.order_id] = (order.qty, buy)
        except (Inexact, InvalidOperation, Overflow, TypeError):
            return False
        return True

    def _apply(self, qty: Decimal, buy: bool, direction: int) -> None:
        exponent = qty.as_tuple().exponent
        if type(exponent) is not int:
            raise TypeError("non-finite order quantity")
        signed = qty if buy == (direction > 0) else qty.copy_negate()
        self.total = _EXACT.add(self.total, signed)
        magnitude = qty.copy_abs()
        self.size = (_EXACT.add(self.size, magnitude) if direction > 0
                     else _EXACT.subtract(self.size, magnitude))
        count = self.exponents.get(exponent, 0) + direction
        if count:
            self.exponents[exponent] = count
        else:
            del self.exponents[exponent]

    def value(self) -> Decimal | None:
        """The scan's exact result, or None when a scan could round or signal."""
        self.changes = 0
        context = getcontext()
        exponent = min(0, min(self.exponents, default=0))
        size = self.size
        if (context.rounding == ROUND_FLOOR or context.clamp or exponent < context.Emin
                or (size and (size.adjusted() - exponent >= context.prec
                              or size.adjusted() > context.Emax))):
            return None
        if not self.total:
            return Decimal((0, (0,), exponent))
        # The total is a multiple of 10**exponent; this only drops trailing zeros.
        return self.total.quantize(Decimal((0, (1,), exponent)), context=_EXACT)
