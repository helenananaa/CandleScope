"""Periodic audits must distinguish a qualified sparse download from a hole."""
import asyncio

import pytest

from app.data_engine.data_manager.backfill_coordinator import BackfillCoordinator
from app.data_engine.data_manager.backfill_contracts import RepairRequest
from app.data_engine.storage import klines_repo
from app.data_engine.storage.gap_ledger import GapLedger
from tests.test_mixed_history_reader import MINUTE, row

WIDTH = 10007 * MINUTE
CONTRACT = "binance.usdm.trade-klines/base-utc/1"
SERIES = ("binance", "futures", "BTCUSDT", "1m")
START = 60 * MINUTE
END = 9959 * MINUTE


@pytest.fixture
def repository(tmp_path, monkeypatch):
    path = tmp_path / "composed.db"
    monkeypatch.setattr(klines_repo, "KLINES_DB_PATH", path)
    klines_repo.init_klines_storage()
    storage = klines_repo.KlinesRepoAdapter()
    ledger = GapLedger(path)
    # The hour grid supplies the interior. A separate, real 1m gap just
    # beyond this target is intentionally left for maintenance to discover.
    storage.upsert_bars("BTCUSDT", "1m", [row(i * MINUTE, MINUTE) for i in
        (*range(60), *range(9960, 10008), 10009)], source="backfill", market_type="futures")
    storage.upsert_bars("BTCUSDT", "1h", [row(i * MINUTE, 60 * MINUTE)
        for i in range(60, 9960, 60)], source="backfill", market_type="futures")
    return storage, ledger


def publish(repository, *, contract=CONTRACT, source="backfill_aggregated", status="filled", symbol="BTCUSDT"):
    storage, ledger = repository
    if source:
        storage.upsert_bars(symbol, "10007m", [row(0, WIDTH)], source=source, market_type="futures")
    if contract:
        request = RepairRequest(symbol, "10007m", 0, 0, market_type="futures",
            requester="klines_history", reason="initial_history", metadata={
                "required_history_composition": contract,
                "acquisition_revision": storage.revision_store.head(),
            })
        ledger.upsert_detected(request, status=status)
        if status == "filled":
            ledger.mark_resolved(request, status="filled", missing_count=0)


async def audit(repository, *, detailed=False, repair=True, max_gaps=100):
    storage, ledger = repository
    coordinator = BackfillCoordinator(storage=storage, gap_ledger=ledger, loop=asyncio.get_running_loop(),
        bars_backfilled=lambda *args: None, emit_event=lambda *args: None)
    scheduled = []

    def queue(request):
        scheduled.append((request.start_ms, request.end_ms))
        return request.request_id

    coordinator.request = queue
    try:
        report = await coordinator.audit_storage_series([SERIES], detailed=detailed, repair=repair,
                                                       max_gaps=max_gaps)
        assert report.failed == 0, report.errors
        return scheduled, report
    finally:
        await coordinator.shutdown()


@pytest.mark.parametrize("status", ["filled", "verifying", "repairing"])
def test_an_inactive_composed_chart_does_not_trigger_a_speculative_download_on_restart(repository, status):
    publish(repository, status=status)
    scheduled, report = asyncio.run(audit(repository, max_gaps=1))
    assert scheduled == [(WIDTH + MINUTE, WIDTH + MINUTE)]
    assert report.queued == 1
    # No ledger suppression or mutation of the actual native inventory.
    storage, ledger = repository
    raw = storage.scan_gaps("BTCUSDT", "1m", market_type="futures")
    assert [(g["start_ms"], g["end_ms"]) for g in raw["gaps"]] == [
        (START, END), (WIDTH + MINUTE, WIDTH + MINUTE)]
    assert ledger.get_status(RepairRequest("BTCUSDT", "1m", START, END, market_type="futures")) is None
    _, dry = asyncio.run(audit(repository, repair=False))
    assert dry.repaired == 2
    manual, _ = asyncio.run(audit(repository, detailed=True))
    assert manual == [(START, END), (WIDTH + MINUTE, WIDTH + MINUTE)]


@pytest.mark.parametrize("change", [
    {"source": None}, {"source": "backfill"}, {"contract": None},
    {"contract": "unqualified"}, {"symbol": "ETHUSDT"}, {"status": "failed"},
])
def test_advisory_or_unrelated_history_cannot_hide_a_native_gap(repository, change):
    publish(repository, **change)
    scheduled, _ = asyncio.run(audit(repository))
    assert scheduled == [(START, END), (WIDTH + MINUTE, WIDTH + MINUTE)]


def test_deleting_a_projected_candle_reopens_the_interior_at_the_next_audit(repository):
    publish(repository)
    storage, _ = repository
    storage.delete_bars("BTCUSDT", "10007m", 0, 0, market_type="futures")
    scheduled, _ = asyncio.run(audit(repository))
    assert scheduled[0] == (START, END)


@pytest.mark.parametrize("change, preserve", [
    ("finer_import", True), ("explicit_delete", False), ("interrupted", False),
])
def test_invalidated_history_only_preserves_completed_demand_without_a_delete(repository, change, preserve):
    storage, _ = repository
    publish(repository, status="verifying" if change == "interrupted" else "filled")
    # A legitimate finer input discards the old projection via the SQLite
    # trigger. It does not ask to download the other 9,899 minutes.
    storage.upsert_bars("BTCUSDT", "1m", [row(START, MINUTE)], source="backfill", market_type="futures")
    assert storage.count_bars("BTCUSDT", "10007m", 0, WIDTH, market_type="futures") == 0
    if change == "explicit_delete":
        storage.delete_bars("BTCUSDT", "1m", START, START, market_type="futures")
    scheduled, _ = asyncio.run(audit(repository))
    assert (scheduled == [(WIDTH + MINUTE, WIDTH + MINUTE)]) is preserve


@pytest.mark.parametrize("reason, flags, retry", [
    ("background_gap_audit", {}, False),
    ("background_gap_audit", {"manual_audit": True}, True),
    ("background_gap_audit", {"audit_lane": "tail"}, True),
    ("background_gap_audit+visible_range_gap", {}, True),
    ("visible_range_gap", {}, True),
])
def test_legacy_interior_lease_never_suppresses_direct_or_tail_demand(repository, reason, flags, retry):
    storage, ledger = repository
    publish(repository)
    legacy = RepairRequest("BTCUSDT", "1m", START, END, market_type="futures",
        requester="background_audit", reason=reason, metadata={
            "origin": "background_gap_audit", "audit_lane": "interior", "gap_type": "interior_gap", **flags,
        })
    ledger.upsert_detected(legacy)
    scheduled = []

    async def check():
        coordinator = BackfillCoordinator(storage=storage, gap_ledger=ledger, loop=asyncio.get_running_loop(),
            bars_backfilled=lambda *args: None, emit_event=lambda *args: None)
        coordinator.request = lambda request: scheduled.append(request)
        try:
            report = await coordinator.reconcile_gap_ledger(stale_after_ms=0)
            assert report.failed == 0, report.errors
            assert report.resolved == 0
        finally:
            await coordinator.shutdown()

    asyncio.run(check())
    assert bool(scheduled) is retry
    if not retry:
        status = ledger.get_status(legacy)
        assert status["status"] == "queued" and status["next_retry_at"] is not None
        assert not ledger.list_suppressions()


def test_partial_overlap_does_not_drop_an_adjacent_native_hole(repository):
    storage, _ = repository
    storage.delete_bars("BTCUSDT", "1m", END + MINUTE, WIDTH, market_type="futures")
    publish(repository)
    scheduled, _ = asyncio.run(audit(repository))
    assert scheduled == [(START, WIDTH + MINUTE)]


def test_cached_audit_runs_are_scoped_to_one_default_family_and_loaded_off_loop(monkeypatch):
    import threading
    from app.data_engine.data_manager.composed_audit import ComposedAuditWindows

    loop_thread = threading.get_ident()
    reads = []

    class Storage:
        def retained_compositions(self, exchange, market_type, symbol):
            assert threading.get_ident() != loop_thread
            reads.append((exchange, market_type, symbol))
            return (("10007m", CONTRACT, 0, WIDTH),) if symbol == "BTCUSDT" else ()

    async def run():
        audit_windows = ComposedAuditWindows(Storage())
        qualify = audit_windows._resolver.require_history_composition

        def checked(**kwargs):
            assert threading.get_ident() != loop_thread
            return qualify(**kwargs)

        monkeypatch.setattr(audit_windows._resolver, "require_history_composition", checked)
        minute = RepairRequest("BTCUSDT", "1m", START, END, market_type="futures")
        assert await audit_windows.covers(minute)
        assert await audit_windows.covers(RepairRequest("BTCUSDT", "1h", 0, 0, market_type="futures"))
        assert not await audit_windows.covers(RepairRequest("BTCUSDT", "10007m", 0, 0, market_type="futures"))
        assert not await audit_windows.covers(RepairRequest("ETHUSDT", "1m", START, END, market_type="futures"))
        assert reads == [SERIES[:3], ("binance", "futures", "ETHUSDT")]
        assert await audit_windows.covers(minute)
        assert reads[-1] == SERIES[:3]

    asyncio.run(run())
