"""A-share market rules for spot cash bar runs (ADR-DATA-002 D2h).

``CN_A_SHARE_V1`` orders in the quantities of the stock's listing board, sells shares
from the trading day after they were bought (T+1), charges commission with a 5 CNY
minimum per order (none when the commission rate is 0; an order's fills share it) and
charges stamp duty at the rate in force on each fill's trading day. The import
calendar labels each session with its exchange date at 00:00 UTC, so a fill's
trading day is the UTC day of its bar. Runs start on or after 1991-10-10, when both
exchanges first charged the same stamp duty; before that the rate depended on the venue.
"""
from __future__ import annotations

import re
from bisect import bisect_right
from datetime import date
from decimal import Decimal
from typing import Mapping

from app.market_dataset.snapshot import MarketDatasetError
from .spot_cash_account import SpotCashAccount

MARKET_RULES = "CN_A_SHARE_V1"
LOT = Decimal("100")
MIN_COMMISSION = Decimal("5")
DAY_MS = 86_400_000
BPS = Decimal("10000")
ZERO = Decimal("0")

# (first trading day, rate in bps, charged on buys too). Seller-only since 2008-09-19.
_STAMP_DUTY = (
    (date(1991, 10, 10), Decimal("30"), True),
    (date(1997, 5, 12), Decimal("50"), True),
    (date(1998, 6, 12), Decimal("40"), True),
    (date(2001, 11, 16), Decimal("20"), True),
    (date(2005, 1, 24), Decimal("10"), True),
    (date(2007, 5, 30), Decimal("30"), True),
    (date(2008, 4, 24), Decimal("10"), True),
    (date(2008, 9, 19), Decimal("10"), False),
    (date(2023, 8, 28), Decimal("5"), False),
)
# Order quantity (minimum, step) by listing board. STAR Market orders (688, 689) take at least
# 200 shares and Beijing Stock Exchange orders (4, 8, 920) at least 100, both in 1-share steps;
# a holding below the minimum sells in one order. The other boards trade 100-share lots.
BOARD_QUANTITIES = {
    "MAIN": (LOT, LOT),
    "STAR": (Decimal("200"), Decimal("1")),
    "BEIJING": (LOT, Decimal("1")),
}

_STAMP_DUTY_DAYS = [(start - date(1970, 1, 1)).days for start, _, _ in _STAMP_DUTY]
FIRST_TRADE_MS = _STAMP_DUTY_DAYS[0] * DAY_MS
# An order fills on a later session, at most a long holiday away; rates change at most once in that time.
ESTIMATE_DAYS = 14


def session_day(event_time_ms: int) -> int:
    return int(event_time_ms) // DAY_MS


# Stock codes by exchange and board; funds, bonds and indices trade under other rules. Shanghai
# indices also use 000 codes (000001 is the composite), so 000 stocks need the SZ marker.
_STOCK_CODES = (
    ("SH", ("600", "601", "603", "605"), "MAIN"),
    ("SH", ("688", "689"), "STAR"),
    ("SZ", ("001", "002", "003", "300", "301", "302"), "MAIN"),
    ("BJ", ("43", "83", "87", "920"), "BEIJING"),
)
_SYMBOL = re.compile(r"(SH|SZ|BJ)?[._-]?(\d{6})(?:[._-]?(SH|SZ|BJ))?")


def listing_board(symbol: str) -> str | None:
    """The board of an A-share stock symbol (SH600519, 600519.SH, 300750); None for other securities."""
    match = _SYMBOL.fullmatch(symbol.strip().upper())
    if match is None:
        return None
    exchange, code = match.group(1) or match.group(3), match.group(2)
    if code.startswith("000"):
        return "MAIN" if exchange == "SZ" else None
    return next((board for venue, prefixes, board in _STOCK_CODES
                 if code.startswith(prefixes) and exchange in {None, venue}), None)


def stamp_duty_bps(day: int, side: str) -> Decimal:
    _, rate, on_buys = _STAMP_DUTY[bisect_right(_STAMP_DUTY_DAYS, day) - 1]
    return rate if side == "SELL" or on_buys else ZERO


class AShareCashAccount(SpotCashAccount):
    def __init__(self, *, board: str = "MAIN", **kwargs):
        self.min_qty, step = BOARD_QUANTITIES[board]
        super().__init__(**kwargs, step=step)
        self.board = board
        self.rule_version = MARKET_RULES
        self.bought_day: int | None = None
        self.bought_qty = ZERO
        # Per order with fills: (commission at its rates, commission charged, a rate above 0 applied).
        self.order_commission: dict[str, tuple[Decimal, Decimal, bool]] = {}

    def _commission(self, order_id, notional, commission_bps) -> tuple[Decimal, tuple[Decimal, Decimal, bool]]:
        """The commission a fill adds to its order's, which is at least 5 CNY once a rate above 0 applies."""
        accrued, charged, floored = self.order_commission.get(order_id, (ZERO, ZERO, False))
        accrued += notional * commission_bps / BPS
        floored = floored or commission_bps > 0
        total = max(accrued, MIN_COMMISSION) if floored else accrued
        return total - charged, (accrued, total, floored)

    def fill_fee(self, *, side, price, qty, commission_bps, day, order_id=None) -> Decimal:
        notional = price * qty
        return self._commission(order_id, notional, commission_bps)[0] + notional * stamp_duty_bps(day, side) / BPS

    def order_fee_estimate(self, *, side, price, qty, commission_bps, day, order_id=None) -> Decimal:
        """The fee an order's cash reservation and fee limit count, at the lowest stamp duty before it can fill."""
        notional = price * qty
        duty = min(stamp_duty_bps(day, side), stamp_duty_bps(day + ESTIMATE_DAYS, side))
        return self._commission(order_id, notional, commission_bps)[0] + notional * duty / BPS

    def quantity_reason(self, side: str, qty: Decimal) -> str | None:
        if qty >= self.min_qty or (side == "SELL" and qty == self.position_qty):
            return None
        return "MIN_QTY"

    def sellable(self, day: int) -> Decimal:
        return self.position_qty - (self.bought_qty if day == self.bought_day else ZERO)

    def apply_fill(self, *, side, price, qty, fee=None, day=None, order_id=None, commission_bps=ZERO,
                   order_done=True):
        super().apply_fill(side=side, price=price, qty=qty, fee=fee)
        _, state = self._commission(order_id, price * qty, commission_bps)
        if order_done:
            self.order_commission.pop(order_id, None)
        else:
            self.order_commission[order_id] = state
        if side == "BUY":
            if day != self.bought_day:
                self.bought_day, self.bought_qty = day, ZERO
            self.bought_qty += qty

    def snapshot(self):
        return {**super().snapshot(), "market_rules": MARKET_RULES, "board": self.board,
                "bought_day": self.bought_day, "bought_qty": str(self.bought_qty),
                "order_commission": {order_id: [str(accrued), str(charged), floored]
                                     for order_id, (accrued, charged, floored) in self.order_commission.items()}}

    def restore(self, payload: Mapping):
        if payload.get("market_rules") != MARKET_RULES or payload.get("board") != self.board:
            raise MarketDatasetError("A-share checkpoint market rules changed", code="IDENTITY_MUTATION")
        super().restore(payload)
        self.bought_day = None if payload.get("bought_day") is None else int(payload["bought_day"])
        self.bought_qty = Decimal(str(payload.get("bought_qty") or "0"))
        self.order_commission = {order_id: (Decimal(accrued), Decimal(charged), bool(floored))
                                 for order_id, (accrued, charged, floored)
                                 in (payload.get("order_commission") or {}).items()}
