"""Project only explicitly chosen fields from the local publisher profile."""
from __future__ import annotations

from pathlib import Path

from candlescope_plugin_sdk.unified.manifest import PRACTICE_ACCOUNT, PRACTICE_TICKET
from app.trading_accounts import rehearsal
from app.trading_accounts.service import TradingAccountService

from .contract import Card, EXERCISE, require


def card_from(runtime, pid, state):
    package = runtime.packages.get(pid)
    record = state["plugins"].get(pid)
    if not (package and record and package.get("localPublisher") and record.get("localPublisher")):
        return None
    parts = package["manifest"].contributions
    view = next((v for v in parts if v.kind == PRACTICE_ACCOUNT), None)
    if (not view or not runtime.providers._dependency_current(package["identity"], state)
            or runtime.store.local_publishers.status(pid, record) != "active"):
        return None
    instance = package["dataInstances"].get(view.entry_id)
    if not instance:
        return None
    ticket = next((v.to_wire() for v in parts if v.kind == PRACTICE_TICKET), None)
    author = record["localPublisher"]
    actor = {
        **package["identity"].to_wire(), "id": view.id, "instanceId": instance,
        "publisherId": author["publisherId"], "publisherKeyId": author["publisherKeyId"],
        "ticketId": ticket["id"] if ticket else None,
    }
    return Card(actor, view.configuration["title"], view.configuration["sections"], ticket)


def active_cards(runtime, state):
    return {pid: card for pid in runtime.packages if (card := card_from(runtime, pid, state))}


def native_accounts(runtime):
    """The account service must itself belong to this preview, including after a restart."""
    core = getattr(runtime.app.state, "data_manager_core", None)
    manager = getattr(core, "trading", None)
    if manager is None:
        return None
    service = manager.control_plane()
    expected = runtime.store.root.parent.parent / "data" / "trading-accounts.sqlite3"
    if (isinstance(service, TradingAccountService)
            and Path(service.store.path).absolute() == expected and expected.resolve() == expected
            and expected.is_file() and expected.stat().st_nlink == 1):
        return service
    return None


def choices(service):
    return ([{"id": EXERCISE, "quote": "USDT", "name": ""}]
            + (rehearsal.accounts(service) if service else []))


def native_state(service):
    """Only check eligibility and ledger revision, never marks or financial details."""
    if not service:
        return None, set()
    with service.store.read_snapshot():
        return service.store.state_cursor(), {a["id"] for a in rehearsal.accounts(service)}


def account_epoch(book, service, target):
    if target == EXERCISE:
        return book.store.state_cursor()["epoch"]
    require(service and any(a["id"] == target for a in rehearsal.accounts(service)), "PRACTICE_ACCOUNT_CHANGED")
    return service.store.state_cursor()["epoch"]


def read(book, service, grant, now):
    if grant.account == EXERCISE:
        data = book.snapshot(grant.sections, now)
    else:
        require(service is not None, "PRACTICE_ACCOUNT_CHANGED")
        data = rehearsal.projection(service, grant.account, grant.sections)
    require(data["cursor"]["epoch"] == grant.epoch, "PRACTICE_ACCOUNT_CHANGED")
    return {"account": grant.account, "grantId": grant.read.token, "asOfMs": now, **data}
