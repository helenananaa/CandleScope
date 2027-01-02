"""Strict declarations for host-rendered practice views and proposed tickets."""
from __future__ import annotations

import re
from decimal import Decimal

from .manifest import ManifestError, PRACTICE_ACCOUNT, PRACTICE_TICKET, _object
from .series import _label, _list

SECTIONS = ("funds", "positions", "fills")
SIDES = ("buy", "sell")
MAX_ASSETS = 8
MAX_NOTIONAL = Decimal("1000")
MIN_NOTIONAL = Decimal("1")
_DECIMAL = re.compile(r"(?:0|[1-9][0-9]{0,7})(?:\.[0-9]{1,8})?")
_ASSET = re.compile(r"[A-Z][A-Z0-9]{1,9}")


def amount(value: object) -> Decimal:
    if not isinstance(value, str) or not _DECIMAL.fullmatch(value) or Decimal(value) <= 0:
        raise ManifestError("expected a positive plain decimal string with up to eight decimal places")
    return Decimal(value)


def _subset(value, allowed):
    return isinstance(value, list) and bool(value) and value == [k for k in allowed if k in value]


def validate_practice(items, entry_id: str) -> None:
    cards = [i for i in items if i.kind == PRACTICE_ACCOUNT]
    tickets = [i for i in items if i.kind == PRACTICE_TICKET]
    if (len(cards) != 1 or len(tickets) > 1 or len(items) != 1 + len(tickets)
            or any(i.entry_id != entry_id for i in items)):
        raise ManifestError("practice contributions need one local card and at most one local ticket")
    card = cards[0].configuration
    _object(card, {"title", "sections"}, set(), PRACTICE_ACCOUNT)
    _label(card["title"], "practice card title")
    if not _subset(card["sections"], SECTIONS):
        raise ManifestError("invalid practice sections")
    if not tickets:
        return
    ticket = tickets[0].configuration
    _object(ticket, {"title", "account", "assets", "sides", "maxNotional"}, set(), PRACTICE_TICKET)
    _label(ticket["title"], "practice ticket title")
    if ticket["account"] != cards[0].id or not {"funds", "positions"}.issubset(card["sections"]):
        raise ManifestError("practice ticket needs the same card with funds and positions")
    if (not _subset(ticket["sides"], SIDES)
            or not MIN_NOTIONAL <= amount(ticket["maxNotional"]) <= MAX_NOTIONAL):
        raise ManifestError("invalid practice sides or notional limit")
    names = set()
    for asset in _list(ticket["assets"], "practice assets", MAX_ASSETS):
        _object(asset, {"base", "quantity"}, set(), "practice asset")
        name = asset["base"]
        if not isinstance(name, str) or not _ASSET.fullmatch(name) or name == "USDT" or name in names:
            raise ManifestError("invalid or duplicate practice base asset")
        names.add(name)
        amount(asset["quantity"])
