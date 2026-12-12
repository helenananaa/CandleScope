from __future__ import annotations

import asyncio
import base64
import time
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.v1.trading_accounts import router as trading_router
from app.trading_accounts.journal import locked_plan, phase_at, plan_direction
from app.trading_accounts.models import TradingAccountError
from app.simulation.practice_account import (
    Cursor,
    PathChunk,
    PracticeBuyingPower,
    PracticeMatcher,
    PracticeSettings,
    WorkingOrder,
    advance_cursor,
)
from app.data_engine.data_manager.models import DataEvent, DataEventType, SeriesKey
from app.trading_accounts import practice_runtime
from app.trading_accounts.practice_runtime import PracticeRuntime, contiguous_bars
from app.trading_accounts.service import CURSOR_FLUSH_MS, TradingAccountService
from app.trading_accounts.stats import LOW_SAMPLE_TRADES, TradeFacts, compute_stats, journal_tags
from app.trading_accounts.store import TradingStore
from app.trading_accounts.trades import build_trades

D = Decimal
T0 = 1_760_000_040_000  # a minute boundary in ms


def fill(fid: str, side: str, qty: str, price: str, ts: int, fee: str = "0") -> dict[str, Any]:
    return {
        "id": fid, "side": side, "qty": D(qty), "price": D(price), "fee": D(fee), "ts_ms": ts,
        "exchange": "binance", "market_type": "futures", "symbol": "BTCUSDT",
        "liquidity": "taker", "order_id": None,
    }


# ── trades ──────────────────────────────────────────────────────

def test_trade_grouping_scale_in_partial_exit_and_close():
    trades = build_trades("acc", [
        fill("f1", "buy", "1", "100", 1, fee="0.1"),
        fill("f2", "buy", "1", "110", 2, fee="0.1"),
        fill("f3", "sell", "1", "120", 3, fee="0.1"),
        fill("f4", "sell", "1", "100", 4, fee="0.1"),
    ])
    assert len(trades) == 1
    trade = trades[0]
    assert trade.status == "closed"
    assert trade.avg_entry_price == D("105")
    assert trade.realized_pnl == D("15") + D("-5")
    assert trade.fees == D("0.4")
    assert trade.net_pnl == D("9.6")
    assert [leg.role for leg in trade.legs] == ["open", "add", "reduce", "close"]


def test_reversal_splits_fill_and_fee_into_two_trades():
    trades = build_trades("acc", [
        fill("f1", "buy", "1", "100", 1),
        fill("f2", "sell", "3", "90", 2, fee="0.3"),
    ])
    assert [trade.id for trade in trades] == ["f1", "f2~r"]
    first, second = trades
    assert first.status == "closed" and first.realized_pnl == D("-10") and first.fees == D("0.1")
    assert second.direction == "short" and second.open_qty == D("2") and second.fees == D("0.2")
    assert second.status == "open"


def test_short_remaining_basis_through_repeated_reductions_and_reversal():
    fills = [
        fill("f1", "sell", "4", "100", 1),
        fill("f2", "buy", "1", "90", 2),
        fill("f3", "sell", "3", "130", 3),
        fill("f4", "buy", "2", "110", 4),
        fill("f5", "sell", "2", "145", 5),
        fill("f6", "buy", "8", "120", 6, fee="0.8"),
    ]
    open_trade, = build_trades("acc", fills[:-1])
    assert open_trade.avg_entry_price == 125
    assert open_trade.realized_pnl == 20
    assert open_trade.unrealized_pnl(D(120)) == 30
    closed, reversal = build_trades("acc", fills)
    assert closed.avg_entry_price == 120
    assert closed.realized_pnl == 50 and closed.net_pnl == D("49.4")
    assert (reversal.id, reversal.direction, reversal.open_qty, reversal.avg_entry_price, reversal.fees) == (
        "f6~r", "long", D(2), D(120), D("0.2"),
    )


def test_one_way_full_close_uses_cost_without_rounding_the_average():
    fills = [
        fill("f1", "buy", "1", "100", 1),
        fill("f2", "buy", "2", "101", 2),
        fill("f3", "sell", "3", "102", 3),
    ]
    open_trade, = build_trades("acc", fills[:-1])
    closed, = build_trades("acc", fills)
    assert open_trade.unrealized_pnl(D(102)) == closed.realized_pnl == 4


# ── practice matcher ───────────────────────────────────────────

SETTINGS = PracticeSettings(
    taker_fee_rate=D("0.001"), maker_fee_rate=D("0"), slippage_bps=D("0"), allow_short=True,
)


def matcher(orders: list[WorkingOrder], position: str = "0") -> PracticeMatcher:
    counter = iter(range(1000))
    return PracticeMatcher(orders, D(position), SETTINGS, new_order_id=lambda: f"child{next(counter)}")


def test_limit_needs_trade_through_and_stop_fills_at_level():
    limit = WorkingOrder(id="l", side="buy", type="limit", qty=D("1"), created_at_ms=0, limit_price=D("99"))
    m = matcher([limit])
    m.run(PathChunk([D("100"), D("99"), D("100")], 0, 10))
    assert not m.result.fills  # a touch is not a fill
    m.run(PathChunk([D("100"), D("98.5")], 10, 20))
    assert m.result.fills[0].price == D("99")
    assert m.result.fills[0].liquidity == "maker"

    stop = WorkingOrder(id="s", side="sell", type="stop", qty=D("1"), created_at_ms=0, stop_price=D("95"))
    m2 = matcher([stop], position="1")
    m2.run(PathChunk([D("100"), D("94")], 0, 10))
    assert m2.result.fills[0].price == D("95")
    assert m2.result.position == 0


def test_bracket_children_and_oco_inside_one_candle():
    entry = WorkingOrder(
        id="e", side="buy", type="stop", qty=D("2"), created_at_ms=0, stop_price=D("101"),
        bracket_stop=D("99"), bracket_target=D("104"),
    )
    m = matcher([entry])
    # open 100 -> low 99.5 -> high 105 -> close 104.5 (close >= open path)
    m.run(PathChunk([D("100"), D("99.5"), D("105"), D("104.5")], 0, 60_000))
    tags = {fill.order_id: fill for fill in m.result.fills}
    assert "e" in tags
    target = next(child for child in m.result.created if child.tag == "take_profit")
    stop = next(child for child in m.result.created if child.tag == "stop_loss")
    assert target.id in tags and tags[target.id].price == D("104")
    assert m.result.cancelled[stop.id] == ("oco_sibling_filled", tags[target.id].ts_ms)
    assert m.result.position == 0


def test_orders_ignore_candles_from_before_they_existed():
    order = WorkingOrder(id="l", side="buy", type="limit", qty=D("1"), created_at_ms=600_000, limit_price=D("99"))
    m = matcher([order])
    m.run(PathChunk([D("100"), D("90"), D("100")], 0, 59_999))
    assert not m.result.fills


def test_cursor_only_counts_new_extremes_of_a_forming_candle():
    cursor = Cursor(bar_time=60, seen_high=D("101"), seen_low=D("99"), last_close=D("100"), observed_ms=60_500)
    nxt, chunk = advance_cursor(cursor, 60, D("100"), D("101"), D("98"), D("99.5"), observed_ms=61_000)
    assert chunk is not None and chunk.points == [D("100"), D("98"), D("99.5")]
    assert nxt.seen_low == D("98")
    _, new_bar = advance_cursor(nxt, 120, D("99.6"), D("100"), D("99"), D("99.2"), observed_ms=121_000)
    assert new_bar is not None and new_bar.points == [D("99.5"), D("99.6"), D("100"), D("99"), D("99.2")]


def test_contiguous_bars_stops_at_unexplained_gap():
    bars = [{"time": 60}, {"time": 120}, {"time": 240}]
    usable, gap = contiguous_bars(bars, 60, complete=False)
    assert [bar["time"] for bar in usable] == [60, 120] and gap
    usable, gap = contiguous_bars(bars, 60, complete=True)
    assert len(usable) == 3 and not gap


# ── journal rules ──────────────────────────────────────────────

def test_plan_locks_at_first_fill_and_phases_follow_trade_times():
    trade = build_trades("acc", [fill("f1", "buy", "1", "100", 1_000), fill("f2", "sell", "1", "110", 5_000)])[0]
    revisions = [
        {"saved_at_ms": 500, "fields": {"stopPrice": "95", "riskUsdt": "5"}},
        {"saved_at_ms": 2_000, "fields": {"stopPrice": "90", "riskUsdt": "10"}},
    ]
    plan = locked_plan(revisions, trade)
    assert plan is not None and plan["stopPrice"] == "95" and plan["riskUsdt"] == "5"
    assert phase_at(500, trade) == "pre" and phase_at(2_000, trade) == "open" and phase_at(6_000, trade) == "post"



# ── service ────────────────────────────────────────────────────

class FakeMarket:
    def __init__(self) -> None:
        self.bar: dict[str, Any] | None = None
        self.history: list[dict[str, Any]] = []
        self.calls: list[str] = []

    def latest_bar(self, exchange, market_type, symbol):
        return self.bar

    def bars(self, exchange, market_type, symbol, interval, start_ms, end_ms, limit):
        self.calls.append(symbol)
        return [bar for bar in self.history if start_ms // 1000 <= bar["time"]], True


class Clock:
    def __init__(self, now: int) -> None:
        self.now = now

    def __call__(self) -> int:
        return self.now


@pytest.fixture()
def service(tmp_path: Path):
    market = FakeMarket()
    clock = Clock(T0 + 30_000)
    store = TradingStore(tmp_path / "trading.sqlite3")
    svc = TradingAccountService(store, snapshot_dir=tmp_path / "snaps", market=market, clock=clock)
    svc.test_market = market  # type: ignore[attr-defined]
    svc.test_clock = clock  # type: ignore[attr-defined]
    yield svc
    store.close()


def test_journal_at_time_reads_real_revisions_and_hides_future_text_without_financial_reads(service, monkeypatch):
    account = service.create_account({"kind": "manual", "name": "Source"})
    clock = service.test_clock
    first_time = clock.now
    note = service.create_entry(account["id"], {"exchange": "binance", "marketType": "spot", "symbol": "BTCUSDT",
        "kind": "quick", "body": "earlier", "fields": {"entryBasis": "earlier"}})
    clock.now += 2000
    edited_time = clock.now
    service.save_entry(note["id"], {"body": "future", "fields": {"entryBasis": "future"}})
    assert "revisions" not in service.list_entries(account["id"])["entries"][0]
    clock.now += 2000
    service.create_entry(account["id"], {"exchange": "binance", "marketType": "spot", "symbol": "BTCUSDT",
        "kind": "quick", "body": "future-created"})
    before = {table: service.store.one(f"SELECT COUNT(*) AS n FROM {table}")["n"]
              for table in ("accounts", "orders", "fills", "cash_flows", "journal_entries", "journal_revisions")}
    def forbidden(*_args, **_kwargs):
        raise AssertionError("At-time text must not materialize financial data or snapshots")
    monkeypatch.setattr(service, "_trades", forbidden)
    monkeypatch.setattr(service.store, "snapshots", forbidden)
    params = {"exchange": "binance", "market_type": "spot", "symbol": "BTCUSDT"}
    assert service.journal_at_time(account["id"], cursor_ms=first_time, **params)["original"] == []
    for cursor, text in ((edited_time, "earlier"), (edited_time + 1, "future"), (edited_time, "earlier")):
        result = service.journal_at_time(account["id"], cursor_ms=cursor, **params)
        assert len(result["original"]) == 1 and result["reviews"] == []
        item = result["original"][0]
        assert item["body"] == text and item["fields"]["entryBasis"] == text
        assert item["savedAtMs"] == (first_time if text == "earlier" else edited_time)
        assert not item["historyUnavailable"]
        assert not {"tags", "tradeId", "plan", "snapshots", "revisions", "fieldTiming"}.intersection(item)
    assert service.journal_at_time(account["id"], cursor_ms=edited_time + 1, **{**params, "symbol": "ETHUSDT"})["original"] == []
    after = {table: service.store.one(f"SELECT COUNT(*) AS n FROM {table}")["n"] for table in before}
    assert after == before


def test_journal_at_time_preserves_missing_history_supplement_write_time_and_historical_deletion(service):
    account = service.create_account({"kind": "manual", "name": "Source"})
    clock = service.test_clock
    start = clock.now
    instrument = {"exchange": "binance", "marketType": "spot", "symbol": "BTCUSDT"}
    note = service.create_entry(account["id"], {**instrument, "kind": "quick", "body": "legacy latest"})
    with service.store.transaction() as db:
        db.execute("UPDATE journal_revisions SET history_complete=0 WHERE entry_id=?", (note["id"],))
    clock.now += 10_000
    review = service.create_entry(account["id"], {**instrument, "kind": "quick", "body": "later review", "marketTimeMs": start + 1})
    params = {"exchange": "binance", "market_type": "spot", "symbol": "BTCUSDT"}
    result = service.journal_at_time(account["id"], cursor_ms=start + 2, **params)
    assert result["original"][0]["historyUnavailable"]
    assert result["original"][0]["body"] == "" and result["original"][0]["fields"] == {}
    assert result["reviews"][0]["reviewNote"] and result["reviews"][0]["body"] == "later review"
    assert result["reviews"][0]["savedAtMs"] == clock.now
    assert service.journal_at_time(account["id"], cursor_ms=start + 1, **params)["reviews"] == []
    clock.now += 10_000
    service.delete_entry(note["id"])
    assert len(service.journal_at_time(account["id"], cursor_ms=clock.now, **params)["original"]) == 1
    assert service.journal_at_time(account["id"], cursor_ms=clock.now + 1, **params)["original"] == []
    service.delete_entry(review["id"])
    assert service.journal_at_time(account["id"], cursor_ms=start + 2, **params)["reviews"] == []


def test_journal_at_time_bounds_and_http_adapter_keep_account_and_instrument_scope(service):
    account = service.create_account({"kind": "manual", "name": "Source"})
    other = service.create_account({"kind": "manual", "name": "Other"})
    instrument = {"exchange": "binance", "marketType": "spot", "symbol": "BTCUSDT"}
    for i in range(4):
        service.test_clock.now += 1
        service.create_entry(account["id"], {**instrument, "kind": "quick", "body": f"note-{i}"})
    service.create_entry(other["id"], {**instrument, "kind": "quick", "body": "foreign"})
    app = FastAPI()
    app.include_router(trading_router)
    app.state.trading_accounts = service
    client = TestClient(app)
    params = {**instrument, "cursorMs": service.test_clock.now + 1, "limit": 2}
    result = client.get(f"/trading/accounts/{account['id']}/journal-at-time", params=params)
    assert result.status_code == 200
    assert result.json()["hasMore"]
    assert [note["body"] for note in result.json()["original"]] == ["note-2", "note-3"]
    for patch in ({"limit": 0}, {"limit": 101}, {"cursorMs": -1}, {"noteSource": "latest"}, {"noteFilter": "state"}):
        assert client.get(f"/trading/accounts/{account['id']}/journal-at-time", params={**params, **patch}).status_code == 422
    assert client.get("/trading/accounts/not-an-account/journal-at-time", params=params).status_code == 404


def test_journal_at_time_filters_before_limit_without_revealing_future_metadata(service):
    account = service.create_account({"kind": "manual", "name": "Source"})
    foreign = service.create_account({"kind": "manual", "name": "Foreign"})
    clock = service.test_clock
    instrument = {"exchange": "binance", "marketType": "spot", "symbol": "BTCUSDT"}
    def quick(body, **extra):
        return service.create_entry(account["id"], {**instrument, "kind": "quick", "body": body, **extra})

    original = quick("original")
    service.add_fill(account["id"], {**instrument, "side": "buy", "qty": "1", "price": "100"})
    trade_id = service.list_trades(account["id"])["trades"][0]["id"]
    clock.now += 10
    service.add_snapshot(original["id"], {"state": {"interval": "1m"}})
    clock.now += 10
    attachment_time = clock.now
    png = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"0" * 16).decode()
    service.add_snapshot(original["id"], {"image": png})
    service.link_entry(original["id"], trade_id)
    clock.now += 10
    quick("newer unlinked")
    state_only = quick("newer state only")
    service.add_snapshot(state_only["id"], {"state": {"interval": "5m"}})
    service.save_entry(original["id"], {"body": "later text"})
    foreign_note = service.create_entry(foreign["id"], {**instrument, "kind": "quick", "body": "foreign"})
    service.add_snapshot(foreign_note["id"], {"image": png})
    other_market = quick("other market", symbol="ETHUSDT")
    service.add_snapshot(other_market["id"], {"image": png})
    clock.now += 10
    late_review = quick("review", marketTimeMs=attachment_time - 1, tradeId=trade_id)
    service.add_snapshot(late_review["id"], {"image": png})

    app = FastAPI()
    app.include_router(trading_router)
    app.state.trading_accounts = service
    client = TestClient(app)
    def read(cursor, source, attachment):
        response = client.get(f"/trading/accounts/{account['id']}/journal-at-time", params={
            "exchange": "BINANCE", "marketType": "SPOT", "symbol": "btcusdt",
            "cursorMs": cursor, "limit": 1, "noteSource": source, "noteFilter": attachment,
        })
        assert response.status_code == 200
        data = response.json()
        assert {k: data[k] for k in ("exchange", "marketType", "symbol", "accountId", "cursorMs", "noteSource", "noteFilter")} == {
            **instrument, "accountId": account["id"], "cursorMs": cursor, "noteSource": source, "noteFilter": attachment,
        }
        return data

    for attachment in ("linked", "screenshots"):
        assert read(attachment_time, "original", attachment)["original"] == []
        assert read(attachment_time + 1, "original", attachment)["original"][0]["body"] == "original"
        current = read(clock.now + 1, "original", attachment)
        assert not current["hasMore"] and not current["reviews"]
        assert [note["body"] for note in current["original"]] == ["later text"]
        assert not {"tradeId", "snapshots", "tradeLinkedAtMs"}.intersection(current["original"][0])
        assert read(attachment_time - 1, "review", attachment)["reviews"] == []
        review = read(attachment_time, "review", attachment)
        assert not review["original"] and not review["hasMore"]
        assert review["reviews"][0]["id"] == late_review["id"]
        assert review["reviews"][0]["savedAtMs"] > attachment_time

    with service.store.transaction() as db:
        db.execute("UPDATE journal_entries SET trade_linked_at_ms=NULL WHERE id=?", (original["id"],))
    assert read(attachment_time + 1, "original", "linked")["original"] == []
    assert read(clock.now + 1, "original", "linked")["original"][0]["id"] == original["id"]


def test_journal_at_time_uses_one_committed_generation_for_entry_and_text(service, monkeypatch):
    account = service.create_account({"kind": "manual", "name": "Source"})
    instrument = {"exchange": "binance", "marketType": "spot", "symbol": "BTCUSDT"}
    note = service.create_entry(account["id"], {**instrument, "kind": "quick", "body": "before"})
    writer_store = TradingStore(service.store.path)
    writer = TradingAccountService(writer_store, snapshot_dir=service.snapshot_dir,
                                   market=FakeMarket(), clock=lambda: service.test_clock.now + 1000)
    original = service.store.all
    changed = False
    def between(sql, params=()):
        nonlocal changed
        rows = original(sql, params)
        if "FROM journal_entries" in sql and not changed:
            changed = True
            writer.save_entry(note["id"], {"body": "after"})
        return rows
    monkeypatch.setattr(service.store, "all", between)
    params = {"exchange": "binance", "market_type": "spot", "symbol": "BTCUSDT", "cursor_ms": service.test_clock.now + 2000}
    try:
        assert service.journal_at_time(account["id"], **params)["original"][0]["body"] == "before"
        assert service.journal_at_time(account["id"], **params)["original"][0]["body"] == "after"
    finally:
        writer_store.close()


def test_journal_at_time_caps_text_without_relabeling_an_existing_version_as_missing_history(service):
    import json
    account = service.create_account({"kind": "manual", "name": "Source"})
    instrument = {"exchange": "binance", "marketType": "spot", "symbol": "BTCUSDT"}
    note = service.create_entry(account["id"], {**instrument, "kind": "quick", "body": "large version",
        "fields": {f"field{i}": "x" * 20_000 for i in range(6)}})
    params = {"exchange": "binance", "market_type": "spot", "symbol": "BTCUSDT"}
    result = service.journal_at_time(account["id"], cursor_ms=service.test_clock.now + 1, **params)["original"][0]
    assert result["revision"] == 1 and not result["historyUnavailable"]
    assert result["textUnavailable"] and result["body"] == "" and result["fields"] == {}
    assert len(service.entry_detail(note["id"])["fields"]["field0"]) == 20_000
    for i in range(30):
        service.test_clock.now += 1
        service.create_entry(account["id"], {**instrument, "kind": "quick", "body": str(i).zfill(2) + "x" * 19_998})
    projected = service.journal_at_time(account["id"], cursor_ms=service.test_clock.now + 1, **params)
    assert len(projected["original"]) == 31
    assert sum(not item["textUnavailable"] for item in projected["original"]) == 25
    assert len(json.dumps(projected).encode()) < 550_000


def bar(time_s: int, o: str, h: str, low: str, c: str) -> dict[str, Any]:
    return {"time": time_s, "open": D(o), "high": D(h), "low": D(low), "close": D(c)}


INSTRUMENT = {"exchange": "binance", "marketType": "futures", "symbol": "BTCUSDT"}


def test_journal_changed_saves_are_immutable_even_inside_two_minutes(service):
    account = service.create_account({"kind": "manual", "name": "History"})
    first_time = service.test_clock.now
    note = service.create_entry(account["id"], {**INSTRUMENT, "fields": {"entryBasis": "original"}})
    service.test_clock.now += 1000
    saved = service.save_entry(note["id"], {"fields": {"entryBasis": "changed"}, "expectedRevision": 1})
    assert saved["revisionCount"] == 2
    revisions = service.entry_revisions(note["id"])["revisions"]
    assert [(r["savedAtMs"], r["fields"]["entryBasis"]) for r in revisions] == [
        (first_time, "original"), (first_time + 1000, "changed"),
    ]
    assert all(r["historyComplete"] for r in revisions)
    assert service.save_entry(note["id"], {"fields": {"entryBasis": "changed"}, "expectedRevision": 1})["revisionCount"] == 2
    with pytest.raises(TradingAccountError) as failure:
        service.save_entry(note["id"], {"fields": {"entryBasis": "stale"}, "expectedRevision": 1})
    assert failure.value.status == 409
    assert service.entry_detail(note["id"])["fields"]["entryBasis"] == "changed"


def test_journal_creation_retry_is_idempotent_and_account_scoped(service):
    account = service.create_account({"kind": "manual", "name": "First"})
    other = service.create_account({"kind": "manual", "name": "Other"})
    payload = {**INSTRUMENT, "clientEntryId": "je_01234567890123456789", "fields": {"entryBasis": "one"}}
    created = service.create_entry(account["id"], payload)
    assert service.create_entry(account["id"], payload)["id"] == created["id"]
    assert len(service.store.entries(account["id"])) == 1
    with pytest.raises(TradingAccountError):
        service.create_entry(other["id"], payload)
    service.delete_entry(created["id"])
    with pytest.raises(TradingAccountError):
        service.create_entry(account["id"], payload)


def test_journal_revision_conflict_is_atomic(service):
    from concurrent.futures import ThreadPoolExecutor
    account = service.create_account({"kind": "manual", "name": "Concurrent"})
    note = service.create_entry(account["id"], {**INSTRUMENT, "fields": {"entryBasis": "base"}})
    def save(value):
        try:
            return service.save_entry(note["id"], {"fields": {"entryBasis": value}, "expectedRevision": 1})
        except TradingAccountError as exc:
            return exc.status
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(save, ["a", "b"]))
    assert sum(result == 409 for result in results) == 1
    assert service.entry_detail(note["id"])["revisionCount"] == 2


def test_v1_history_migration_preserves_bytes_and_marks_unknown_coverage(tmp_path):
    import sqlite3
    path = tmp_path / "history.sqlite3"
    store = TradingStore(path)
    service = TradingAccountService(store, snapshot_dir=tmp_path / "snaps", clock=Clock(T0))
    account = service.create_account({"kind": "manual", "name": "Legacy"})
    note = service.create_entry(account["id"], {**INSTRUMENT, "fields": {"entryBasis": "surviving version"}})
    store.close()
    with sqlite3.connect(path) as conn:
        conn.execute("ALTER TABLE journal_revisions DROP COLUMN history_complete")
        conn.execute("ALTER TABLE orders DROP COLUMN cancelled_at_ms")
        conn.execute("ALTER TABLE orders DROP COLUMN protection_trade_id")
        conn.execute("UPDATE meta SET value = '1' WHERE key = 'schema_version'")
        before = conn.execute("SELECT entry_id, revision, saved_at_ms, fields_json, body FROM journal_revisions").fetchall()
    reopened = TradingStore(path)
    try:
        restored = TradingAccountService(reopened, snapshot_dir=tmp_path / "snaps", clock=Clock(T0 + 1000))
        with sqlite3.connect(path) as conn:
            assert conn.execute("SELECT entry_id, revision, saved_at_ms, fields_json, body FROM journal_revisions").fetchall() == before
            assert {"cancelled_at_ms", "protection_trade_id"} <= {row[1] for row in conn.execute("PRAGMA table_info(orders)")}
        assert not restored.entry_revisions(note["id"])["revisions"][0]["historyComplete"]
        restored.save_entry(note["id"], {"fields": {"entryBasis": "new observation"}, "expectedRevision": 1})
        revisions = restored.entry_revisions(note["id"])["revisions"]
        assert [r["historyComplete"] for r in revisions] == [False, True]
        assert revisions[0]["fields"]["entryBasis"] == "surviving version"
    finally:
        reopened.close()


@pytest.mark.parametrize("instrument", [
    INSTRUMENT,
    {**INSTRUMENT, "marketType": "spot"},
    {"exchange": "twelvedata", "marketType": "stock", "symbol": "AAPL:NASDAQ"},
], ids=["one-way", "spot", "stock"])
def test_practice_close_after_partial_exit_and_add_rebuilds_pnl(service, instrument):
    account = service.create_account({"kind": "practice", "name": "Basis", "settings": {
        "positionMode": "ONE_WAY", "initialBalance": "1000", "takerFeeRate": "0.01", "slippageBps": "0",
    }})["id"]

    def execute(side, qty, price):
        service.test_clock.now += 60_000
        service.test_market.bar = bar(service.test_clock.now // 1000, price, price, price, price)
        assert service.place_order(account, {
            **instrument, "side": side, "type": "market", "qty": qty, "referencePrice": price,
        })["order"]["status"] == "filled"

    execute("buy", "2", "100")
    execute("sell", "1", "110")
    execute("buy", "2", "130")
    before = service.account_summary(account)
    assert D(before["positions"][0]["avgEntryPrice"]) == 120
    assert D(before["unrealizedPnl"]) == 30
    execute("sell", "3", "130")

    reopened = TradingStore(service.store.path)
    try:
        restored = TradingAccountService(reopened, snapshot_dir=service.snapshot_dir, clock=service.test_clock)
        after = restored.account_summary(account)
        assert not after["positions"]
        assert D(after["equity"]) == D(after["balance"]) == D(before["equity"]) - D("3.9") == D("1030.4")
        trade, = restored.list_trades(account)["trades"]
        assert D(trade["avgEntryPrice"]) == 115
        assert D(trade["realizedPnl"]) == 40 and D(trade["fees"]) == D("9.6")
        stats = restored.account_stats(account)
        assert D(stats["realizedPnl"]) == 40 and D(stats["netPnl"]) == D("30.4")
    finally:
        reopened.close()


def one_way_account(service, **settings):
    return service.create_account({"kind": "practice", "name": "One-way", "settings": {
        "positionMode": "ONE_WAY", "initialBalance": "1000", "leverage": "10",
        "takerFeeRate": "0", "makerFeeRate": "0", "slippageBps": "0", **settings,
    }})["id"]


SPOT = {**INSTRUMENT, "marketType": "spot"}


def practice_order(service, account, instrument, side, qty, **fields):
    return service.place_order(account, {
        **instrument, "side": side, "qty": str(qty), "type": "market", "referencePrice": "110", **fields,
    })["order"]["id"]


def practice_candle(service, instrument, o, h, low, c):
    now = service.clock()
    key = (instrument["exchange"], instrument["marketType"], instrument["symbol"])
    return service.apply_market_bars(key, [bar(now // 60_000 * 60, o, h, low, c)], observed_ms=now)


@pytest.mark.parametrize("first_qty,first_price,second_qty,second_price,fee,available", [
    (6, "100", 6, "85", "0", "400"),
    (5, "110", 5, "89.88", "0.001", "449.45"),
], ids=["overspend", "first-fill-fee"])
def test_one_way_resting_buys_share_cash(service, first_qty, first_price, second_qty, second_price, fee, available):
    account = one_way_account(service, makerFeeRate=fee)
    first = practice_order(service, account, SPOT, "buy", first_qty, referencePrice="115",
                           type="limit", limitPrice=first_price)
    second = practice_order(service, account, SPOT, "buy", second_qty, type="limit", limitPrice=second_price)
    service.test_clock.now += 60_000
    matched = practice_candle(service, SPOT, "115", "116", "84", "115")
    assert service.store.order(first)["status"] == "filled"
    assert service.store.order(second)["reason"] == "insufficient_balance"
    assert matched == 1
    summary = service.account_summary(account)
    assert D(summary["available"]) == D(available)
    assert D(summary["balance"]) >= 0


def test_one_way_sell_frees_cash_for_a_later_buy_in_the_same_candle(service):
    account = one_way_account(service, initialBalance="990")
    buy = practice_order(service, account, SPOT, "buy", 10, type="limit", limitPrice="90")
    practice_order(service, account, SPOT, "buy", 9)
    sell = practice_order(service, account, SPOT, "sell", 9, type="limit", limitPrice="112")
    assert D(service.account_summary(account)["available"]) == 0
    service.test_clock.now += 60_000
    assert practice_candle(service, SPOT, "110", "114", "88", "100") == 2
    assert [row["order_id"] for row in service.store.fills(account)[-2:]] == [sell, buy]
    assert D(service.account_summary(account)["available"]) == 108


def test_one_way_resting_orders_share_funds_across_markets(service):
    account = one_way_account(service)
    eth = {**SPOT, "symbol": "ETHUSDT"}
    btc_buy = practice_order(service, account, SPOT, "buy", 6, type="limit", limitPrice="100")
    eth_buy = practice_order(service, account, eth, "buy", 6, type="limit", limitPrice="95")
    service.test_clock.now += 60_000
    practice_candle(service, SPOT, "110", "111", "98", "110")
    practice_candle(service, eth, "110", "111", "93", "110")
    assert service.store.order(btc_buy)["status"] == "filled"
    assert service.store.order(eth_buy)["reason"] == "insufficient_balance"
    assert D(service.account_summary(account)["available"]) == 400


def test_one_way_resting_futures_shorts_share_leveraged_margin(service):
    account = one_way_account(service, initialBalance="100")
    first = practice_order(service, account, INSTRUMENT, "sell", 6, type="limit", limitPrice="115")
    second = practice_order(service, account, INSTRUMENT, "sell", 6, type="limit", limitPrice="116")
    service.test_clock.now += 60_000
    practice_candle(service, INSTRUMENT, "110", "117", "109", "115")
    assert service.store.order(first)["status"] == "filled"
    assert service.store.order(second)["reason"] == "insufficient_balance"
    assert D(service.account_summary(account)["usedMargin"]) == 69


def test_one_way_resting_reduction_fills_even_when_out_of_margin(service):
    account = one_way_account(service, initialBalance="110")
    practice_order(service, account, INSTRUMENT, "sell", 10)
    assert D(service.account_summary(account)["available"]) == 0
    cover = practice_order(service, account, INSTRUMENT, "buy", 10, type="stop", stopPrice="125")
    service.test_clock.now += 60_000
    assert practice_candle(service, INSTRUMENT, "110", "126", "109", "125") == 1
    assert service.store.order(cover)["status"] == "filled"
    assert not service.account_summary(account)["positions"]


@pytest.mark.parametrize("side,opposite,targets,candle", [
    ("buy", "sell", ("130", "80", "140"), ("110", "142", "109", "135")),
    ("sell", "buy", ("90", "150", "80"), ("110", "111", "78", "85")),
], ids=["long-short-long", "short-long-short"])
def test_one_way_market_reversals_retire_old_brackets(service, side, opposite, targets, candle):
    account = one_way_account(service)

    def enter(direction, qty, target):
        parent = practice_order(service, account, INSTRUMENT, direction, qty, bracketTarget=target)
        child, = [row for row in service.store.orders(account) if row["parent_id"] == parent]
        return child["id"]

    first = enter(side, 1, targets[0])
    second = enter(opposite, 2, targets[1])
    assert service.store.order(first)["reason"] == "position_closed"
    third = enter(side, 2, targets[2])
    assert service.store.order(second)["reason"] == "position_closed"
    position, = service.account_summary(account)["positions"]
    assert service.store.order(third)["protection_trade_id"] == position["id"]
    service.test_clock.now += 60_000
    assert practice_candle(service, INSTRUMENT, *candle) == 1
    assert service.store.order(third)["status"] == "filled"


@pytest.mark.parametrize("same_candle", [False, True], ids=["resting-reversal", "both-in-one-candle"])
def test_one_way_resting_reversal_keeps_only_the_new_bracket(service, same_candle):
    account = one_way_account(service)
    long = practice_order(service, account, INSTRUMENT, "buy", 1, bracketTarget="130")
    short = practice_order(service, account, INSTRUMENT, "sell", 2, type="stop", stopPrice="100", bracketTarget="85")
    if same_candle:
        new_long = practice_order(service, account, INSTRUMENT, "buy", 2,
                                  type="stop", stopPrice="120", bracketTarget="140")
        service.test_clock.now += 60_000
        assert practice_candle(service, INSTRUMENT, "110", "142", "95", "135") == 3
    else:
        service.test_clock.now += 60_000
        assert practice_candle(service, INSTRUMENT, "110", "111", "95", "105") == 1
        new_long = practice_order(service, account, INSTRUMENT, "buy", 2, bracketTarget="140")
        service.test_clock.now += 60_000
        assert practice_candle(service, INSTRUMENT, "105", "142", "104", "135") == 1
    exits = {row["parent_id"]: row for row in service.store.orders(account) if row["parent_id"]}
    assert exits[long]["reason"] == exits[short]["reason"] == "position_closed"
    assert exits[new_long]["status"] == "filled"
    newest = next(trade for trade in service.list_trades(account)["trades"]
                  if trade["id"] == exits[new_long]["protection_trade_id"])
    assert newest["avgExitPrice"] == "140"


@pytest.mark.parametrize("link", ["trade-id", "legacy-parent", "unknown"])
def test_saved_one_way_exits_cannot_close_a_later_trade_when_ownership_is_known(service, link):
    account = one_way_account(service)
    if link == "legacy-parent":
        entry = practice_order(service, account, INSTRUMENT, "buy", 1, bracketTarget="130")
        old_exit, = [row["id"] for row in service.store.orders(account) if row["parent_id"] == entry]
    else:
        practice_order(service, account, INSTRUMENT, "buy", 1)
        old_exit = practice_order(service, account, INSTRUMENT, "sell", 1, type="limit",
                                  limitPrice="130", reduceOnly=True)
    practice_order(service, account, INSTRUMENT, "sell", 2)
    practice_order(service, account, INSTRUMENT, "buy", 2)

    with service.store.transaction() as conn:
        fields = {"status": "working", "reason": None, "cancelled_at_ms": None}
        if link != "trade-id":
            fields["protection_trade_id"] = None
        service.store.update(conn, "orders", fields, "id = ?", (old_exit,))

    reopened = TradingStore(service.store.path)
    try:
        restored = TradingAccountService(reopened, snapshot_dir=service.snapshot_dir, clock=service.test_clock)
        service.test_clock.now += 60_000
        matched = practice_candle(restored, INSTRUMENT, "110", "132", "109", "130")
        if link == "unknown":
            assert matched == 1 and reopened.order(old_exit)["status"] == "filled"
        else:
            assert matched == 0 and reopened.order(old_exit)["reason"] == "position_closed"
            assert len(restored.account_summary(account)["positions"]) == 1
    finally:
        reopened.close()


def test_saved_one_way_stop_follows_a_trade_that_an_old_late_fill_renamed(service):
    account = one_way_account(service)
    practice_order(service, account, INSTRUMENT, "buy", 1)
    stop = practice_order(service, account, INSTRUMENT, "sell", 1, type="stop", stopPrice="95", reduceOnly=True)
    with service.store.transaction() as conn:
        conn.execute("UPDATE fills SET ts_ms = ts_ms + 1000")
    late = practice_order(service, account, INSTRUMENT, "buy", 1)
    with service.store.transaction() as conn:
        conn.execute("UPDATE fills SET ts_ms = ts_ms - 2000 WHERE order_id = ?", (late,))
    position, = service.account_summary(account)["positions"]
    assert service.store.order(stop)["protection_trade_id"] != position["id"]

    service.test_clock.now += 60_000
    assert practice_candle(service, INSTRUMENT, "110", "111", "94", "96") == 1
    assert service.store.order(stop)["status"] == "filled"


def test_exit_of_a_late_entry_stays_in_the_history_of_its_trade(service):
    account = one_way_account(service)
    entry = practice_order(service, account, INSTRUMENT, "buy", 1, bracketStop="90")
    position, = service.account_summary(account)["positions"]
    with service.store.transaction() as conn:
        conn.execute("UPDATE orders SET created_at_ms = created_at_ms - 60000 WHERE parent_id = ?", (entry,))
    shown, = service.trade_detail(account, position["id"])["protectionOrders"]
    assert (shown["kind"], shown["activeFromMs"]) == ("stopLoss", service.test_clock.now)


def test_one_way_exit_of_a_late_entry_works_from_the_candle_that_filled_it():
    book = PracticeBuyingPower(D("10000"), D(1), {}, {}, committed_ms=300_000, one_way=True)
    entry = WorkingOrder(id="entry", side="buy", type="limit", qty=D(1), created_at_ms=0, limit_price=D(100),
                         bracket_stop=D(90))
    matcher = PracticeMatcher([entry], D(0), SETTINGS, buying_power=book,
                              new_fill_id=lambda: "fill", new_order_id=lambda: "exit")
    assert matcher.execute(entry, D(100), 60_000, liquidity="maker")
    assert matcher.result.fills[0].ts_ms == 300_000
    assert matcher.result.created[0].created_at_ms == 60_000


def test_practice_flow_market_entry_bracket_and_candle_replay(service):
    market, clock = service.test_market, service.test_clock
    minute = T0 // 1000
    market.bar = bar(minute, "100", "100.5", "99.8", "100")
    account = service.create_account({"kind": "practice", "name": "Practice", "settings": {"positionMode": "ONE_WAY", "slippageBps": "0"}})
    placed = service.place_order(account["id"], {
        **INSTRUMENT, "side": "buy", "type": "market", "qty": "1",
        "bracketStop": "98", "bracketTarget": "103",
    })
    assert placed["order"]["status"] == "filled"
    summary = service.account_summary(account["id"])
    assert len(summary["positions"]) == 1
    assert {order["tag"] for order in summary["workingOrders"]} == {"stop_loss", "take_profit"}
    trade_id = service.list_trades(account["id"])["trades"][0]["id"]
    protection = service.trade_detail(account["id"], trade_id)["protectionOrders"]
    assert {(order["kind"], order["price"]) for order in protection} == {
        ("stopLoss", "98"), ("takeProfit", "103"),
    }
    assert all(order["activeFromMs"] == clock.now and order["inactiveFromMs"] is None for order in protection)

    # Same candle: old high 100.5 must not count; next candle reaches 103.5.
    clock.now = T0 + 130_000
    fills = service.apply_market_bars(
        ("binance", "futures", "BTCUSDT"),
        [bar(minute, "100", "100.5", "99.8", "100.2"), bar(minute + 60, "100.2", "103.5", "100.1", "103.2")],
        observed_ms=clock.now,
    )
    assert fills == 1
    summary = service.account_summary(account["id"])
    assert summary["positions"] == [] and summary["workingOrders"] == []
    trades = service.list_trades(account["id"])["trades"]
    assert trades[0]["status"] == "closed" and trades[0]["avgExitPrice"] == "103"
    assert trades[0]["closedAtMs"] == T0 + 119_999 < clock.now
    protection = service.trade_detail(account["id"], trade_id)["protectionOrders"]
    assert {order["inactiveFromMs"] for order in protection} == {trades[0]["closedAtMs"]}
    stop_id = next(order["id"] for order in protection if order["kind"] == "stopLoss")
    stop_row = service.store.order(stop_id)
    assert stop_row["updated_at_ms"] == clock.now
    with service.store.transaction() as conn:
        service.store.update(conn, "orders", {"cancelled_at_ms": None}, "id = ?", (stop_id,))
    assert [order["kind"] for order in service.trade_detail(account["id"], trade_id)["protectionOrders"]] == ["takeProfit"]
    # 10000 + 3 profit - taker fee on entry - maker fee on target
    assert D(summary["balance"]) == D("10000") + D("3") - D("100") * D("0.0005") - D("103") * D("0.0002")


def test_trade_protection_orders_preserve_explicit_ownership_and_cancellation_on_restart(service, tmp_path):
    clock = service.test_clock
    service.test_market.bar = bar(T0 // 1000, "100", "100", "100", "100")
    account_id = service.create_account({"kind": "practice", "name": "Protection", "settings": {"positionMode": "ONE_WAY"}})["id"]
    service.place_order(account_id, {**INSTRUMENT, "side": "buy", "type": "market", "qty": "1"})
    trade_id = service.list_trades(account_id)["trades"][0]["id"]
    admission = clock.now
    stop_id = service.place_order(account_id, {
        **INSTRUMENT, "side": "sell", "type": "stop", "qty": "1", "stopPrice": "95", "reduceOnly": True,
    })["order"]["id"]
    clock.now += 1000
    service.cancel_order(account_id, stop_id)
    cancelled = clock.now
    legacy_id = service.place_order(account_id, {
        **INSTRUMENT, "side": "sell", "type": "limit", "qty": "1", "limitPrice": "105", "reduceOnly": True,
    })["order"]["id"]
    service.place_order(account_id, {
        **INSTRUMENT, "side": "sell", "type": "limit", "qty": "1", "limitPrice": "110",
    })
    with service.store.transaction() as conn:
        service.store.update(conn, "orders", {"protection_trade_id": None}, "id = ?", (legacy_id,))
    reopened = TradingStore(service.store.path)
    try:
        restored = TradingAccountService(reopened, snapshot_dir=tmp_path / "snaps", clock=clock)
        assert restored.trade_detail(account_id, trade_id)["protectionOrders"] == [{
            "id": stop_id, "kind": "stopLoss", "price": "95", "qty": "1",
            "activeFromMs": admission, "inactiveFromMs": cancelled,
        }]
    finally:
        reopened.close()


def test_practice_market_order_retry_returns_the_committed_placement(service, tmp_path):
    service.test_market.bar = bar(T0 // 1000, "100", "100", "100", "100")
    account = service.create_account({
        "kind": "practice", "name": "Retry", "settings": {"positionMode": "ONE_WAY"},
    })
    account_id = account["id"]
    payload = {**INSTRUMENT, "side": "buy", "type": "market", "qty": "1",
               "clientOrderId": "ord_01234567890123456789"}
    first = service.place_order(account_id, payload)
    assert service.place_order(account_id, payload) == first

    # The response was lost after commit. Retry through HTTP with an empty market cache.
    service.test_clock.now += 5 * 60_000
    reopened = TradingStore(service.store.path)
    try:
        app = FastAPI()
        app.include_router(trading_router, prefix="/api/v1")
        app.state.trading_accounts = TradingAccountService(
            reopened, snapshot_dir=tmp_path / "snaps", clock=service.test_clock,
        )
        reply = TestClient(app).post(f"/api/v1/trading/accounts/{account_id}/orders", json=payload)
        assert reply.status_code == 200, reply.json()
        assert reply.json() == first
        assert first["order"]["id"] == payload["clientOrderId"]
        [fill] = reopened.fills(account_id)
        assert fill["order_id"] == payload["clientOrderId"]
        assert fill["fee"] == D(first["order"]["fillPrice"]) * D("0.0005")
    finally:
        reopened.close()


def test_practice_order_retry_refuses_conflicts_and_returns_cancelled_state(service):
    service.test_market.bar = bar(T0 // 1000, "100", "100", "100", "100")
    settings = {"positionMode": "ONE_WAY"}
    account_id = service.create_account({"kind": "practice", "name": "First", "settings": settings})["id"]
    other_id = service.create_account({"kind": "practice", "name": "Other", "settings": settings})["id"]
    payload = {**INSTRUMENT, "side": "buy", "type": "limit", "qty": "1", "limitPrice": "90",
               "clientOrderId": "ord_01234567890123456789"}
    first = service.place_order(account_id, payload)
    with pytest.raises(TradingAccountError, match="already in use") as different_account:
        service.place_order(other_id, payload)
    assert different_account.value.status == 409
    for changed in (
        {"qty": "2"}, {"side": "sell"}, {"type": "market"}, {"symbol": "ETHUSDT"},
        {"limitPrice": "91"}, {"stopPrice": "95"}, {"reduceOnly": True},
        {"bracketStop": "80"},
    ):
        with pytest.raises(TradingAccountError, match="already in use") as different_order:
            service.place_order(account_id, {**payload, **changed})
        assert different_order.value.status == 409
    for invalid_id in ("je_01234567890123456789", "ord_01234567890123456789~r", "ord_bad", ""):
        with pytest.raises(TradingAccountError, match="Invalid clientOrderId"):
            service.place_order(account_id, {**payload, "clientOrderId": invalid_id})

    assert service.place_order(account_id, {**payload, "referencePrice": "101"}) == first

    cancelled = service.cancel_order(account_id, first["order"]["id"])
    retry = service.place_order(account_id, {**payload, "qty": "1.00"})
    assert retry == {**first, **cancelled}
    assert retry["order"]["status"] == "cancelled"
    assert len(service.store.orders(account_id)) == 1
    assert service.store.orders(other_id) == []


def test_practice_order_retry_compares_prices_as_stored(service):
    service.test_market.bar = bar(T0 // 1000, "100", "100", "100", "100")
    account_id = service.create_account({
        "kind": "practice", "name": "Precise", "settings": {"positionMode": "ONE_WAY"},
    })["id"]
    payload = {**INSTRUMENT, "side": "buy", "type": "limit", "qty": "1",
               "limitPrice": "90.12345678901234567890123456789",
               "clientOrderId": "ord_01234567890123456789"}
    first = service.place_order(account_id, payload)
    assert service.place_order(account_id, payload) == first
    assert len(service.store.orders(account_id)) == 1


def test_practice_orders_without_client_ids_are_independent(service):
    service.test_market.bar = bar(T0 // 1000, "100", "100", "100", "100")
    account = service.create_account({
        "kind": "practice", "name": "Independent", "settings": {"positionMode": "ONE_WAY"},
    })
    payload = {**INSTRUMENT, "side": "buy", "type": "market", "qty": "1"}
    first, second = (service.place_order(account["id"], payload) for _ in range(2))
    assert first["order"]["id"] != second["order"]["id"]
    assert len(service.store.fills(account["id"])) == 2


def test_concurrent_practice_order_retries_share_one_fill(service, tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    service.test_market.bar = bar(T0 // 1000, "100", "100", "100", "100")
    account = service.create_account({
        "kind": "practice", "name": "Concurrent", "settings": {"positionMode": "ONE_WAY"},
    })
    account_id = account["id"]
    payload = {**INSTRUMENT, "side": "buy", "type": "market", "qty": "1",
               "clientOrderId": "ord_01234567890123456789"}
    ready = Barrier(2, timeout=5)

    def submit(writer):
        ready.wait()
        return writer.place_order(account_id, payload)

    second_store = TradingStore(service.store.path)
    try:
        second_writer = TradingAccountService(
            second_store, snapshot_dir=tmp_path / "snaps", market=service.test_market, clock=service.test_clock,
        )
        with ThreadPoolExecutor(max_workers=2) as executor:
            first, second = executor.map(submit, (service, second_writer))
        assert first == second
        assert len(service.store.fills(account_id)) == 1
    finally:
        second_store.close()


def test_practice_rejects_spot_short_and_wrong_side_stop(service):
    service.test_market.bar = bar(T0 // 1000, "100", "100", "100", "100")
    account = service.create_account({"kind": "practice", "name": "Spot", "settings": {"positionMode": "ONE_WAY"}})
    with pytest.raises(TradingAccountError) as short:
        service.place_order(account["id"], {**INSTRUMENT, "marketType": "spot", "side": "sell", "type": "market", "qty": "1"})
    assert short.value.code == "TRADING_INSUFFICIENT_POSITION"
    with pytest.raises(TradingAccountError) as stop:
        service.place_order(account["id"], {**INSTRUMENT, "side": "buy", "type": "stop", "qty": "1", "stopPrice": "99"})
    assert stop.value.code == "TRADING_STOP_WOULD_TRIGGER"


def test_exchange_account_kinds_are_planned_not_creatable(service):
    with pytest.raises(TradingAccountError) as exc:
        service.create_account({"kind": "exchange_readonly", "name": "OKX"})
    assert exc.value.code == "TRADING_ACCOUNT_KIND_PLANNED"


def test_manual_journal_plan_link_and_hindsight_flags(service):
    clock = service.test_clock
    account = service.create_account({"kind": "manual", "name": "Manual"})
    note = service.create_entry(account["id"], {
        **INSTRUMENT, "kind": "note", "templateId": "full", "templateVersion": 1,
        "fields": {"entryPrice": "100", "stopPrice": "95", "riskUsdt": "50", "entryBasis": "breakout"},
    })
    clock.now += 60_000
    service.add_fill(account["id"], {**INSTRUMENT, "side": "buy", "qty": "10", "price": "100", "fee": "1"})
    clock.now += 60_000
    service.add_fill(account["id"], {**INSTRUMENT, "side": "sell", "qty": "10", "price": "110", "fee": "1"})
    trade = service.list_trades(account["id"])["trades"][0]
    detail = service.trade_detail(account["id"], trade["id"])
    assert [item["id"] for item in detail["linkSuggestions"]] == [note["id"]]

    linked_at = clock.now
    assert service.link_entry(note["id"], trade["id"])["tradeLinkedAtMs"] == linked_at
    clock.now += 10_000
    assert service.link_entry(note["id"], trade["id"])["tradeLinkedAtMs"] == linked_at
    saved = service.save_entry(note["id"], {"fields": {
        "entryPrice": "100", "stopPrice": "90", "riskUsdt": "100",
        "entryBasis": "breakout", "errors": "moved stop",
    }})
    assert saved["revisionCount"] == 2
    assert saved["tradeLinkedAtMs"] == linked_at
    assert saved["fieldTiming"]["errors"]["phase"] == "post"
    detail = service.trade_detail(account["id"], trade["id"])
    assert detail["plan"]["riskUsdt"] == "50"
    assert detail["metrics"]["netR"] == "1.96"  # (100 - 2) / 50
    assert [r["fields"]["riskUsdt"] for r in detail["entries"][0]["revisions"]] == ["50", "100"]
    assert all(r["historyComplete"] for r in detail["entries"][0]["revisions"])


def test_unlinked_plan_edited_soon_after_fill_keeps_pre_entry_revision(service):
    clock = service.test_clock
    account = service.create_account({"kind": "manual", "name": "Manual"})
    plan_fields = {"entryPrice": "100", "stopPrice": "95", "riskUsdt": "50", "entryBasis": "breakout"}
    note = service.create_entry(account["id"], {**INSTRUMENT, "kind": "note", "fields": plan_fields})
    clock.now += 30_000
    service.add_fill(account["id"], {**INSTRUMENT, "side": "buy", "qty": "10", "price": "100", "fee": "1"})
    clock.now += 30_000  # rapid save while the note is not linked yet
    saved = service.save_entry(note["id"], {"fields": {**plan_fields, "riskUsdt": "80", "timeframe": "15m"}})
    assert saved["revisionCount"] == 2
    clock.now += 60_000
    service.add_fill(account["id"], {**INSTRUMENT, "side": "sell", "qty": "10", "price": "110", "fee": "1"})
    trade = service.list_trades(account["id"])["trades"][0]
    service.link_entry(note["id"], trade["id"])

    detail = service.trade_detail(account["id"], trade["id"])
    assert detail["plan"]["lockedAtMs"] == note["createdAtMs"] and detail["plan"]["riskUsdt"] == "50"
    assert detail["metrics"]["netR"] == "1.96"  # (100 - 2) / 50
    timing = {group["key"]: group for group in service.account_stats(account["id"])["breakdowns"]["planTiming"]}
    assert timing["mixed"]["tradeCount"] == 1 and timing["after"]["tradeCount"] == 0


def test_link_suggestions_carry_plan_fields_so_same_minute_plans_differ(service):
    clock = service.test_clock
    account = service.create_account({"kind": "manual", "name": "Manual"})
    long_plan = service.create_entry(account["id"], {
        **INSTRUMENT, "kind": "note",
        "fields": {"entryPrice": "82100", "stopPrice": "81000", "targetPrice": "84000", "riskUsdt": "25"},
    })
    clock.now += 5_000
    short_plan = service.create_entry(account["id"], {
        **INSTRUMENT, "kind": "note", "fields": {"entryPrice": "82100.50", "stopPrice": "83000"},
    })
    clock.now += 5_000
    bare_plan = service.create_entry(account["id"], {
        **INSTRUMENT, "kind": "note", "fields": {"entryBasis": "range", "riskUsdt": "a lot"},
    })
    service.create_entry(account["id"], {**INSTRUMENT, "kind": "quick", "body": "watching"})
    clock.now += 150_000  # later changed save also appends a new revision
    service.save_entry(long_plan["id"], {"fields": {
        "entryPrice": "82100", "stopPrice": "81000", "targetPrice": "84000", "riskUsdt": "30",
    }})
    clock.now += 60_000
    service.add_fill(account["id"], {**INSTRUMENT, "side": "buy", "qty": "0.01", "price": "82150", "fee": "0"})
    trade = service.list_trades(account["id"])["trades"][0]
    suggestions = service.trade_detail(account["id"], trade["id"])["linkSuggestions"]

    assert {item["createdAtMs"] // 60_000 for item in suggestions} == {T0 // 60_000}
    keys = ("entryPrice", "stopPrice", "targetPrice", "riskUsdt", "direction")
    by_id = {item["id"]: tuple(item[key] for key in keys) for item in suggestions}
    assert by_id == {
        long_plan["id"]: ("82100", "81000", "84000", "30", "long"),
        short_plan["id"]: ("82100.5", "83000", None, None, "short"),
        bare_plan["id"]: (None, None, None, None, None),
    }
    # Stop and target on the same side of entry imply no direction.
    assert plan_direction({"entryPrice": D("100"), "stopPrice": D("95"), "targetPrice": D("90")}) is None


def test_snapshot_requires_png(service):
    account = service.create_account({"kind": "manual", "name": "Manual"})
    note = service.create_entry(account["id"], {**INSTRUMENT, "kind": "quick", "body": "watching"})
    with pytest.raises(TradingAccountError):
        service.add_snapshot(note["id"], {"image": base64.b64encode(b"not a png").decode()})
    png = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"0" * 16).decode()
    detail = service.add_snapshot(note["id"], {"image": f"data:image/png;base64,{png}", "state": {"interval": "1h"}})
    snap = detail["snapshots"][0]
    assert snap["hasImage"] and service.snapshot_image_path(snap["id"]).is_file()


def test_http_adapter_maps_domain_errors(service):
    app = FastAPI()
    app.include_router(trading_router, prefix="/api/v1")
    app.state.trading_accounts = service
    client = TestClient(app)
    created = client.post("/api/v1/trading/accounts", json={"kind": "manual", "name": "M"})
    assert created.status_code == 200
    account_id = created.json()["id"]
    assert client.get(f"/api/v1/trading/accounts/{account_id}/summary").status_code == 200
    rejected = client.post(f"/api/v1/trading/accounts/{account_id}/orders", json={**INSTRUMENT, "side": "buy", "type": "market", "qty": 1})
    assert rejected.status_code == 409
    assert rejected.json()["detail"]["code"] == "TRADING_ORDERS_UNSUPPORTED"
    assert client.get("/api/v1/trading/journal/je_00000000000000000000").status_code == 404


# ── practice feed and runtime ─────────────────────────────────

FUTURES = ("binance", "futures", "BTCUSDT")


def test_cursor_stays_in_memory_until_candle_extremes_change(service):
    market, clock = service.test_market, service.test_clock
    minute = T0 // 1000
    market.bar = bar(minute, "100", "101", "99", "100")
    account = service.create_account({"kind": "practice", "name": "P", "settings": {"positionMode": "ONE_WAY", "slippageBps": "0"}})
    service.place_order(account["id"], {**INSTRUMENT, "side": "buy", "type": "limit", "qty": "1", "limitPrice": "90"})
    seeded = service.store.cursor(*FUTURES)
    loads: list[str] = []
    load_trades = service._trades
    service._trades = lambda account_id: loads.append(account_id) or load_trades(account_id)

    # A new close inside the seen range: visible at once, not written, and
    # far from the order so no ledger is loaded.
    clock.now = T0 + 31_000
    service.apply_market_bars(FUTURES, [bar(minute, "100", "101", "99", "100.4")], observed_ms=clock.now)
    assert loads == []
    assert service.store.cursor(*FUTURES)["updated_at_ms"] == seeded["updated_at_ms"]
    feed = service.account_summary(account["id"])["feeds"][0]
    assert feed["lastPrice"] == "100.4" and feed["observedMs"] == clock.now

    # A new extreme is written immediately.
    clock.now += 1_000
    service.apply_market_bars(FUTURES, [bar(minute, "100", "101.5", "99", "101")], observed_ms=clock.now)
    assert service.store.cursor(*FUTURES)["seen_high"] == D("101.5")

    # Close-only drift is flushed after CURSOR_FLUSH_MS, and on shutdown.
    clock.now += CURSOR_FLUSH_MS
    service.apply_market_bars(FUTURES, [bar(minute, "100", "101.5", "99", "100.9")], observed_ms=clock.now)
    assert service.store.cursor(*FUTURES)["last_close"] == D("100.9")
    clock.now += 1_000
    service.apply_market_bars(FUTURES, [bar(minute, "100", "101.5", "99", "100.7")], observed_ms=clock.now)
    assert service.store.cursor(*FUTURES)["last_close"] == D("100.9")
    service.flush_feeds()
    assert service.store.cursor(*FUTURES)["last_close"] == D("100.7")

    # Reaching the order loads the ledger and writes the fill with the cursor.
    clock.now += 1_000
    loads.clear()
    fills = service.apply_market_bars(FUTURES, [bar(minute, "100", "101.5", "89.5", "89.8")], observed_ms=clock.now)
    assert fills == 1 and loads == [account["id"]]
    assert service.store.cursor(*FUTURES)["seen_low"] == D("89.5")
    assert service.account_summary(account["id"])["positions"][0]["avgEntryPrice"] == "90"


def test_status_change_is_written_but_repeats_are_not(service):
    service.test_market.bar = bar(T0 // 1000, "100", "100", "100", "100")
    account = service.create_account({"kind": "practice", "name": "P", "settings": {"positionMode": "ONE_WAY"}})
    service.place_order(account["id"], {**INSTRUMENT, "side": "buy", "type": "limit", "qty": "1", "limitPrice": "90"})
    service.test_clock.now += 5_000
    service.set_feed_status(FUTURES, "catching_up", "gap")
    written = service.store.cursor(*FUTURES)
    assert written["status"] == "catching_up"
    service.test_clock.now += 5_000
    service.set_feed_status(FUTURES, "catching_up", "gap")
    assert service.store.cursor(*FUTURES)["updated_at_ms"] == written["updated_at_ms"]


def test_account_summary_exposes_feed_lag(service):
    service.test_market.bar = bar(T0 // 1000, "100", "100", "100", "100")
    account = service.create_account({"kind": "practice", "name": "P", "settings": {"positionMode": "ONE_WAY"}})
    service.place_order(account["id"], {**INSTRUMENT, "side": "buy", "type": "limit", "qty": "1", "limitPrice": "90"})
    service.record_feed_timing(FUTURES, {"lagMs": 120, "queueMs": 3, "queryMs": 5, "applyMs": 2})
    feed = service.account_summary(account["id"])["feeds"][0]
    assert feed["lagMs"] == 120 and feed["timing"]["queueMs"] == 3


class FakeDataManager:
    def __init__(self) -> None:
        self.handles: dict[object, tuple[str, Any]] = {}
        self.ensured: list[str] = []
        self.released: list[str] = []

    async def ensure_stream(self, symbol, interval, **_kwargs):
        self.ensured.append(symbol)

    async def release_stream(self, symbol, interval, **_kwargs):
        self.released.append(symbol)

    def subscribe(self, callback, symbol=None, interval=None, exchange="binance", market_type="spot",
                  event_types=None, *, on_recovery=None):
        assert DataEventType.BAR_UPDATED in event_types
        handle = object()
        self.handles[handle] = (symbol, callback)
        return handle

    def unsubscribe(self, handle):
        self.handles.pop(handle, None)

    async def emit(self, symbol: str, bar_time: int) -> None:
        event = DataEvent(
            event_type=DataEventType.BAR_UPDATED,
            key=SeriesKey(symbol, "1m", market_type="futures"),
            bar=SimpleNamespace(time=bar_time),
        )
        for subscribed, callback in list(self.handles.values()):
            if subscribed == symbol:
                await callback(event)


def live_service(tmp_path: Path) -> tuple[TradingAccountService, FakeMarket]:
    market = FakeMarket()
    store = TradingStore(tmp_path / "live.sqlite3")
    return TradingAccountService(store, snapshot_dir=tmp_path / "snaps", market=market), market


def test_practice_sweep_keeps_a_cached_candle_stale_until_history_catches_up(service, monkeypatch):
    market, clock = service.test_market, service.test_clock
    market.bar = bar(T0 // 1000, "100", "100", "100", "100")
    market.history = [market.bar]
    original_bars = market.bars

    def incomplete_bars(*args):
        rows, _ = original_bars(*args)
        return rows, False

    monkeypatch.setattr(market, "bars", incomplete_bars)
    monkeypatch.setattr(practice_runtime, "_wall_ms", clock)
    account = service.create_account({
        "kind": "practice", "name": "Cached candle",
        "settings": {"positionMode": "ONE_WAY", "slippageBps": "0"},
    })
    payload = {**INSTRUMENT, "side": "buy", "type": "market", "qty": "1"}
    service.place_order(account["id"], payload)
    runtime = PracticeRuntime(service, FakeDataManager(), market=market)

    def sweep(at):
        clock.now = at
        runtime._step(FUTURES, at, time.perf_counter(), None)

    sweep(T0 + 55_000)
    feed = service._feed(FUTURES)
    assert (feed.status, feed.cursor.observed_ms) == ("live", clock.now)
    assert service.account_summary(account["id"])["positions"][0]["markSource"] == "practice"

    sweep(T0 + 5 * 60_000)
    with pytest.raises(TradingAccountError, match="No current price") as error:
        service.place_order(account["id"], payload)
    assert error.value.code == "TRADING_NO_PRICE"
    assert (feed.status, feed.cursor.observed_ms) == ("catching_up", T0 + 59_999)
    summary = service.account_summary(account["id"])
    assert (summary["valuationStatus"], summary["positions"][0]["markSource"]) == ("stale", "stale")
    assert len(service.store.fills(account["id"])) == 1

    for minute in range(1, 6):
        market.history.append(bar(T0 // 1000 + minute * 60, "110", "110", "110", "110"))
    market.bar = market.history[-1]
    sweep(T0 + 5 * 60_000 + 1_000)
    assert (feed.status, feed.cursor.observed_ms) == ("live", clock.now)
    placed = service.place_order(account["id"], payload)
    assert placed["priceSource"] == "practice_feed"
    assert placed["order"]["fillPrice"] == "110"


def test_practice_market_order_cannot_use_a_recent_cursor_while_catching_up(service):
    account = service.create_account({
        "kind": "practice", "name": "Catching up", "settings": {"positionMode": "ONE_WAY"},
    })
    payload = {**INSTRUMENT, "side": "buy", "type": "market", "qty": "1"}
    service.test_market.bar = bar(T0 // 1000, "100", "100", "100", "100")
    service.place_order(account["id"], payload)
    service.set_feed_status(FUTURES, "catching_up", "Waiting for 1m history")
    service.test_market.bar = None

    with pytest.raises(TradingAccountError, match="No current price"):
        service.place_order(account["id"], payload)
    # The ticket sends the chart's last price, which is just as late.
    with pytest.raises(TradingAccountError, match="No current price"):
        service.place_order(account["id"], {**payload, "referencePrice": "100"})


def test_sweep_steps_only_instruments_without_live_updates(tmp_path):
    service, market = live_service(tmp_path)
    minute = int(time.time()) // 60 * 60
    market.bar = bar(minute, "100", "100", "100", "100")
    market.history = [market.bar]
    account = service.create_account({"kind": "practice", "name": "P", "settings": {"positionMode": "ONE_WAY"}})
    for symbol in ("BTCUSDT", "ETHUSDT"):
        service.place_order(account["id"], {
            **INSTRUMENT, "symbol": symbol, "side": "buy", "type": "limit", "qty": "1", "limitPrice": "50",
        })
    dm = FakeDataManager()
    runtime = PracticeRuntime(service, dm, tick_seconds=60, market=market)

    async def scenario() -> None:
        await runtime.tick()
        assert sorted(dm.ensured) == ["BTCUSDT", "ETHUSDT"] and len(dm.handles) == 2
        assert sorted(market.calls) == ["BTCUSDT", "ETHUSDT"]
        market.calls.clear()
        await dm.emit("BTCUSDT", minute)
        await runtime.drain_events()
        assert market.calls == ["BTCUSDT"]
        market.calls.clear()
        await runtime.tick()  # BTC was just stepped by its live update
        assert market.calls == ["ETHUSDT"]
        market.calls.clear()
        await runtime.tick()
        assert sorted(market.calls) == ["BTCUSDT", "ETHUSDT"]
        await runtime.stop()
        assert sorted(dm.released) == ["BTCUSDT", "ETHUSDT"] and dm.handles == {}

    try:
        asyncio.run(scenario())
    finally:
        service.store.close()


def test_live_update_fills_limit_within_a_second_and_reports_lag(tmp_path):
    service, market = live_service(tmp_path)
    minute = int(time.time()) // 60 * 60
    market.bar = bar(minute, "100", "100", "100", "100")
    market.history = [market.bar]
    account = service.create_account({"kind": "practice", "name": "P", "settings": {"positionMode": "ONE_WAY", "slippageBps": "0"}})
    order = service.place_order(account["id"], {
        **INSTRUMENT, "side": "buy", "type": "limit", "qty": "1", "limitPrice": "99",
    })["order"]
    dm = FakeDataManager()
    # The sweep is a minute away: only the live update can fill the order.
    runtime = PracticeRuntime(service, dm, tick_seconds=60, market=market)

    async def wait_for(predicate, timeout: float) -> float:
        started = time.perf_counter()
        while not predicate():
            assert time.perf_counter() - started < timeout, "timed out"
            await asyncio.sleep(0.005)
        return time.perf_counter() - started

    async def scenario() -> float:
        await runtime.start()
        try:
            await wait_for(lambda: dm.handles and market.calls, 2.0)
            market.history = [bar(minute, "100", "100", "98.5", "98.7")]
            await dm.emit("BTCUSDT", minute)
            elapsed = await wait_for(lambda: service.store.order(order["id"])["status"] == "filled", 1.0)
            await runtime.tick()
            assert dm.released == []  # the filled entry still owns an open position
            assert service.account_summary(account["id"])["feeds"][0]["symbol"] == "BTCUSDT"
            return elapsed
        finally:
            await runtime.stop()

    try:
        elapsed = asyncio.run(scenario())
        assert elapsed < 1.0
        assert service.store.order(order["id"])["fill_price"] == D("99")
        # The completed entry still needs its feed for position valuation.
        timing = service._feed(FUTURES).timing
        assert timing["fills"] == 1 and 0 <= timing["lagMs"] < 1_000
        assert {"wakeMs", "queueMs", "queryMs", "applyMs"} <= timing.keys()
    finally:
        service.store.close()


def test_position_only_runtime_keeps_valuation_and_releases_after_last_close(tmp_path):
    service, market = live_service(tmp_path)
    minute = int(time.time()) // 60 * 60
    market.bar = bar(minute, "100", "100", "100", "100")
    market.history = [market.bar]
    account = service.create_account({"kind": "practice", "name": "Positions", "settings": {"positionMode": "ONE_WAY", "slippageBps": "0"}})
    for symbol in ("BTCUSDT", "ETHUSDT"):
        service.place_order(account["id"], {**INSTRUMENT, "symbol": symbol, "side": "buy", "type": "market", "qty": "1"})
    assert service.store.orders(account["id"], status="working") == []
    dm = FakeDataManager()
    runtime = PracticeRuntime(service, dm, tick_seconds=60, market=market)

    async def scenario():
        await runtime.tick()
        assert sorted(dm.ensured) == ["BTCUSDT", "ETHUSDT"]
        market.history = [bar(minute, "100", "110", "100", "110")]
        await dm.emit("BTCUSDT", minute)
        await runtime.drain_events()
        summary = service.account_summary(account["id"])
        assert summary["unrealizedPnl"] == "10"
        assert {feed["symbol"] for feed in summary["feeds"]} == {"BTCUSDT", "ETHUSDT"}
        service.place_order(account["id"], {**INSTRUMENT, "side": "sell", "type": "market", "qty": "1", "reduceOnly": True})
        await runtime.tick()
        assert dm.released == ["BTCUSDT"]
        assert {symbol for symbol, _ in dm.handles.values()} == {"ETHUSDT"}
        service.place_order(account["id"], {**INSTRUMENT, "symbol": "ETHUSDT", "side": "sell", "type": "market", "qty": "1", "reduceOnly": True})
        await runtime.tick()
        assert sorted(dm.released) == ["BTCUSDT", "ETHUSDT"]
        assert dm.handles == {}
        await runtime.stop()
    try:
        asyncio.run(scenario())
    finally:
        service.store.close()


def test_position_demands_do_not_net_across_accounts_or_start_manual_account_feeds(service):
    service.test_market.bar = bar(T0 // 1000, "100", "100", "100", "100")
    long = service.create_account({"kind": "practice", "name": "Long", "settings": {"positionMode": "ONE_WAY"}})
    short = service.create_account({"kind": "practice", "name": "Short", "settings": {"positionMode": "ONE_WAY"}})
    manual = service.create_account({"kind": "manual", "name": "Notes"})
    for account, side in ((long, "buy"), (short, "sell")):
        service.place_order(account["id"], {**INSTRUMENT, "side": side, "type": "market", "qty": "0.3"})
    service.add_fill(manual["id"], {**INSTRUMENT, "symbol": "ETHUSDT", "side": "buy", "qty": "1", "price": "100", "tsMs": T0})
    assert service.working_instruments() == [FUTURES]
    # Hiding an account does not silently stop valuation of its open position.
    service.update_account(short["id"], {"archived": True})
    service.place_order(long["id"], {**INSTRUMENT, "side": "sell", "type": "market", "qty": "0.3", "reduceOnly": True})
    assert service.working_instruments() == [FUTURES]
    service.update_account(short["id"], {"archived": False})
    service.place_order(short["id"], {**INSTRUMENT, "side": "buy", "type": "market", "qty": "0.3", "reduceOnly": True})
    assert service.working_instruments() == []


def test_position_demands_restore_from_persisted_fills_without_orders(tmp_path):
    service, market = live_service(tmp_path)
    minute = int(time.time()) // 60 * 60
    market.bar = bar(minute, "100", "100", "100", "100")
    market.history = [market.bar]
    account = service.create_account({"kind": "practice", "name": "Restart", "settings": {"positionMode": "ONE_WAY"}})
    for qty in ("0.1", "0.2"):
        service.place_order(account["id"], {**INSTRUMENT, "side": "buy", "type": "market", "qty": qty})
    service.flush_feeds()
    service.store.close()
    reopened = TradingAccountService(TradingStore(tmp_path / "live.sqlite3"), snapshot_dir=tmp_path / "snaps", market=market)
    dm = FakeDataManager()
    runtime = PracticeRuntime(reopened, dm, tick_seconds=60, market=market)
    async def scenario():
        await runtime.tick()
        assert dm.ensured == ["BTCUSDT"]
        assert reopened.cursor_start_ms(FUTURES) == minute * 1000
        reopened.place_order(account["id"], {**INSTRUMENT, "side": "sell", "type": "market", "qty": "0.3", "reduceOnly": True})
        await runtime.tick()
        assert dm.released == ["BTCUSDT"]
        assert reopened.working_instruments() == []  # no binary-float dust demand
        await runtime.stop()
    try:
        asyncio.run(scenario())
    finally:
        reopened.store.close()


def test_position_demand_does_not_rebuild_ledgers_on_price_or_cursor_updates(service, monkeypatch):
    minute = T0 // 1000
    service.test_market.bar = bar(minute, "100", "100", "100", "100")
    account = service.create_account({"kind": "practice", "name": "Cached demand", "settings": {"positionMode": "ONE_WAY"}})
    service.place_order(account["id"], {**INSTRUMENT, "side": "buy", "type": "market", "qty": "1"})
    reads = []
    trades = service._trades
    def read_trades(account_id):
        reads.append(account_id)
        return trades(account_id)
    monkeypatch.setattr(service, "_trades", read_trades)
    assert service.working_instruments() == [FUTURES]
    assert reads == [account["id"]]
    for _ in range(3):
        service.test_clock.now += CURSOR_FLUSH_MS
        service.apply_market_bars(FUTURES, [bar(minute, "100", "101", "100", "101")], observed_ms=service.test_clock.now)
        service.flush_feeds()
        assert service.working_instruments() == [FUTURES]
    assert reads == [account["id"]]
    service.place_order(account["id"], {**INSTRUMENT, "side": "sell", "type": "market", "qty": "1", "reduceOnly": True})
    reads.clear()
    assert service.working_instruments() == []
    assert reads == [account["id"]]
    assert service.working_instruments() == []
    assert reads == [account["id"]]


def test_position_demand_does_not_adopt_rolled_back_sequence(service):
    service.test_market.bar = bar(T0 // 1000, "100", "100", "100", "100")
    account = service.create_account({"kind": "practice", "name": "Rollback", "settings": {"positionMode": "ONE_WAY"}})
    service.place_order(account["id"], {**INSTRUMENT, "side": "buy", "type": "market", "qty": "1"})
    original = service.store.fills(account["id"])[0]
    original.pop("seq")
    assert service.working_instruments() == [FUTURES]
    with pytest.raises(RuntimeError, match="rollback"):
        with service.store.transaction() as conn:
            service.store.insert(conn, "fills", {**original, "id": "fil_rollback", "symbol": "ETHUSDT"})
            assert ("binance", "futures", "ETHUSDT") in service.working_instruments()
            raise RuntimeError("rollback")
    with service.store.transaction() as conn:
        service.store.insert(conn, "fills", {**original, "id": "fil_committed", "symbol": "SOLUSDT"})
    assert service.working_instruments() == [FUTURES, ("binance", "futures", "SOLUSDT")]


# ── statistics ─────────────────────────────────────────────────

def closed_trade(tid: str, pnl: str, ts: int, *, direction: str = "long", fee: str = "0"):
    """A one-unit round trip at 100 whose gross P&L is ``pnl``; net is pnl - fee."""
    sides = ("buy", "sell") if direction == "long" else ("sell", "buy")
    exit_price = D(100) + D(pnl) if direction == "long" else D(100) - D(pnl)
    return build_trades("acc", [
        fill(f"{tid}a", sides[0], "1", "100", ts, fee=fee),
        fill(f"{tid}b", sides[1], "1", str(exit_price), ts + 1),
    ])[0]


def test_stats_wins_losses_profit_factor_and_drawdown():
    facts = [
        TradeFacts(closed_trade("t1", "11", 1_000, fee="1")),  # +10
        TradeFacts(closed_trade("t2", "-5", 2_000)),
        TradeFacts(closed_trade("t3", "-3", 3_000, direction="short")),
        TradeFacts(closed_trade("t4", "20", 4_000)),
        TradeFacts(closed_trade("t5", "0", 5_000)),
    ]
    stats = compute_stats(reversed(facts))  # order comes from close time, not input
    assert (stats["tradeCount"], stats["wins"], stats["losses"], stats["breakeven"]) == (5, 2, 2, 1)
    assert stats["winRate"] == "0.4"
    assert stats["avgWin"] == "15" and stats["avgLoss"] == "-4"
    assert stats["profitFactor"] == "3.75"  # 30 / 8
    assert stats["netPnl"] == "22" and stats["fees"] == "1" and stats["realizedPnl"] == "23"
    # Equity 10, 5, 2, 22, 22: the worst fall is 10 -> 2 after t1's close.
    assert stats["maxDrawdown"] == {"amount": "8", "peakAtMs": 1_001, "troughAtMs": 3_001}


def test_stats_profit_factor_without_losses_and_empty_account():
    stats = compute_stats([TradeFacts(closed_trade("t1", "5", 1_000)), TradeFacts(closed_trade("t2", "0", 2_000))])
    assert stats["profitFactor"] is None and stats["grossLoss"] == "0" and stats["grossProfit"] == "5"
    assert stats["maxDrawdown"]["amount"] == "0" and stats["maxDrawdown"]["troughAtMs"] is None
    empty = compute_stats([])
    assert empty["tradeCount"] == 0 and empty["winRate"] is None and empty["profitFactor"] is None
    assert empty["r"]["coverage"] is None and empty["r"]["expectancyR"] is None


def test_stats_r_only_over_locked_risk_with_coverage_and_buckets():
    facts = [
        TradeFacts(closed_trade("t1", "-10", 1_000), risk=D("10")),  # exactly -1R
        TradeFacts(closed_trade("t2", "20", 2_000), risk=D("10")),  # exactly +2R
        TradeFacts(closed_trade("t3", "5", 3_000), risk=D("10")),  # 0.5R
        TradeFacts(closed_trade("t4", "500", 4_000)),  # no locked plan: ignored by R
    ]
    r = compute_stats(facts)["r"]
    assert (r["count"], r["missing"], r["coverage"]) == (3, 1, "0.75")
    assert r["expectancyR"] == "0.5"  # (-1 + 2 + 0.5) / 3, not diluted or inflated by t4
    assert r["avgWinR"] == "1.25" and r["avgLossR"] == "-1" and r["totalR"] == "1.5"
    assert r["winRate"] == "0.6667"
    buckets = {(b["fromR"], b["toR"]): b["count"] for b in compute_stats(facts)["rDistribution"]}
    assert buckets[("-2", "-1")] == 1 and buckets[("-1", "0")] == 0
    assert buckets[("0", "1")] == 1 and buckets[("2", "3")] == 1
    assert sum(buckets.values()) == 3


def test_stats_breakdowns_by_tag_direction_and_plan_timing():
    facts = [
        TradeFacts(closed_trade("t1", "10", 1_000), tags=("breakout", "trend"), plan_timing="before"),
        TradeFacts(closed_trade("t2", "-4", 2_000, direction="short"), tags=("breakout",), plan_timing="after"),
        TradeFacts(closed_trade("t3", "6", 3_000), plan_timing="before"),
    ]
    breakdowns = compute_stats(facts)["breakdowns"]
    tags = {group["key"]: group for group in breakdowns["tag"]}
    assert [group["key"] for group in breakdowns["tag"]] == ["breakout", "trend", None]
    assert tags["breakout"]["tradeCount"] == 2 and tags["breakout"]["netPnl"] == "6"
    assert tags["trend"]["tradeCount"] == 1 and tags[None]["netPnl"] == "6"
    timing = {group["key"]: group for group in breakdowns["planTiming"]}
    assert list(timing) == ["before", "mixed", "after", "none"]
    assert timing["before"]["tradeCount"] == 2 and timing["before"]["winRate"] == "1"
    assert timing["after"]["netPnl"] == "-4" and timing["mixed"]["tradeCount"] == 0
    direction = {group["key"]: group["tradeCount"] for group in breakdowns["direction"]}
    assert direction == {"long": 2, "short": 1}


def test_stats_low_sample_flags():
    few = [TradeFacts(closed_trade(f"t{i}", "1", i * 10), risk=D("1")) for i in range(LOW_SAMPLE_TRADES - 1)]
    stats = compute_stats(few)
    assert stats["lowSample"] and stats["r"]["lowSample"]
    enough = [*few, TradeFacts(closed_trade("tx", "1", 10_000), tags=("a",))]
    stats = compute_stats(enough)
    assert not stats["lowSample"]
    assert stats["r"]["lowSample"]  # only 19 of the 20 have a locked risk
    assert all(group["lowSample"] for group in stats["breakdowns"]["tag"])
    assert not next(g for g in stats["breakdowns"]["direction"] if g["key"] == "long")["lowSample"]


def test_journal_tags_merge_entry_tags_and_strategy_tag():
    entries = [{"tags": ["fomo", "a"]}, {"tags": []}]
    assert journal_tags(entries, {"strategyTag": " breakout, a ，trend"}) == ("fomo", "a", "breakout", "trend")
    assert journal_tags([], {}) == ()


def manual_round_trip(service, account_id: str, *, buy: str, sell: str, fee: str = "0") -> dict[str, Any]:
    """A 10-unit long entered by hand one minute apart; returns the closed trade."""
    clock = service.test_clock
    clock.now += 60_000
    service.add_fill(account_id, {**INSTRUMENT, "side": "buy", "qty": "10", "price": buy, "fee": fee})
    clock.now += 60_000
    service.add_fill(account_id, {**INSTRUMENT, "side": "sell", "qty": "10", "price": sell, "fee": fee})
    return service.list_trades(account_id)["trades"][0]


def test_account_stats_use_locked_plan_timing_tags_and_filters(service):
    account = service.create_account({"kind": "manual", "name": "Real"})
    plan = service.create_entry(account["id"], {
        **INSTRUMENT, "kind": "note",
        "fields": {"entryPrice": "100", "stopPrice": "95", "riskUsdt": "50", "strategyTag": "breakout, trend"},
    })
    planned = manual_round_trip(service, account["id"], buy="100", sell="110", fee="1")  # net 98
    service.link_entry(plan["id"], planned["id"])
    chased = manual_round_trip(service, account["id"], buy="100", sell="97")  # net -30
    service.test_clock.now += 60_000
    service.create_entry(account["id"], {
        **INSTRUMENT, "kind": "note", "tradeId": chased["id"], "tags": ["fomo"],
        "fields": {"entryBasis": "chased the move", "riskUsdt": "20"},
    })
    manual_round_trip(service, account["id"], buy="100", sell="100.5")  # net 5, no note

    stats = service.account_stats(account["id"])
    assert stats["accountKind"] == "manual" and stats["openTrades"] == 0
    assert stats["tradeCount"] == 3 and stats["netPnl"] == "73"
    # Only the planned trade had risk locked at its first fill; risk typed afterwards is no denominator.
    assert (stats["r"]["count"], stats["r"]["coverage"], stats["r"]["expectancyR"]) == (1, "0.3333", "1.96")
    timing = {group["key"]: group for group in stats["breakdowns"]["planTiming"]}
    assert timing["before"]["netPnl"] == "98" and timing["after"]["netPnl"] == "-30"
    assert timing["none"]["tradeCount"] == 1 and timing["mixed"]["tradeCount"] == 0
    assert [group["key"] for group in stats["breakdowns"]["tag"]] == ["breakout", "fomo", "trend", None]

    tagged = service.account_stats(account["id"], tags=["breakout"])
    assert tagged["tradeCount"] == 1 and tagged["filters"]["tags"] == ["breakout"]
    assert service.account_stats(account["id"], from_ms=chased["closedAtMs"])["tradeCount"] == 2
    assert service.account_stats(account["id"], to_ms=chased["closedAtMs"])["tradeCount"] == 1
    with pytest.raises(TradingAccountError):
        service.account_stats(account["id"], from_ms=10, to_ms=5)


def test_http_account_stats_route(service):
    app = FastAPI()
    app.include_router(trading_router, prefix="/api/v1")
    app.state.trading_accounts = service
    client = TestClient(app)
    account = service.create_account({"kind": "manual", "name": "M"})
    manual_round_trip(service, account["id"], buy="100", sell="102")
    url = f"/api/v1/trading/accounts/{account['id']}/stats"
    body = client.get(url).json()
    assert body["tradeCount"] == 1 and body["netPnl"] == "20" and body["lowSampleThreshold"] == LOW_SAMPLE_TRADES
    filtered = client.get(url, params={"fromMs": 0, "tag": ["x", "y"]})
    assert filtered.status_code == 200
    assert filtered.json()["filters"] == {"fromMs": 0, "toMs": None, "tags": ["x", "y"]}
    assert filtered.json()["tradeCount"] == 0
    assert client.get(url, params={"fromMs": 10, "toMs": 5}).status_code == 422
    assert client.get(url, params={"fromMs": -1}).status_code == 422
    assert client.get("/api/v1/trading/accounts/acc_00000000000000000000/stats").status_code == 404
