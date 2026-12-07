from __future__ import annotations

import asyncio
import threading

import pytest

from app.data_engine import runtime
from app.data_engine.data_manager import DataManager, DataManagerConfig
from app.data_engine.data_manager.backfill_contracts import ScanReport
from app.data_engine.data_manager.config import PrewarmTarget


class _Storage:
    def __init__(self) -> None:
        self.list_threads: list[int] = []

    def list_series(self, custom_only: bool = False):
        assert custom_only is False
        self.list_threads.append(threading.get_ident())
        return [
            {
                "exchange": "okx",
                "market_type": "spot",
                "symbol": "ETH-USDT",
                "interval": "5m",
            }
        ]


class _FailingStorage:
    def list_series(self, custom_only: bool = False):
        raise RuntimeError("database is locked")


def _data_manager(storage) -> DataManager:
    cfg = DataManagerConfig()
    cfg.coordinator.prewarm_targets = [
        PrewarmTarget(symbol="BTC-USDT", exchange="okx", market_type="spot")
    ]
    cfg.coordinator.prewarm_intervals = {"1m": 1}

    dm = DataManager(cfg)
    dm.set_storage(storage)
    dm.bar_aggregator.add_target("SOL-USDT", "15m", exchange="okx", market_type="spot")
    return dm


def test_data_manager_gap_audit_series_includes_prewarm_active_and_storage() -> None:
    dm = _data_manager(_Storage())

    assert dm.gap_audit_series() == [
        ("okx", "spot", "BTC-USDT", "1m"),
        ("okx", "spot", "ETH-USDT", "5m"),
        ("okx", "spot", "SOL-USDT", "15m"),
    ]
    assert dm.gap_audit_tail_series() == [
        ("okx", "spot", "BTC-USDT", "1m"),
        ("okx", "spot", "SOL-USDT", "15m"),
    ]


def test_gap_audit_series_async_lists_storage_off_the_event_loop() -> None:
    storage = _Storage()
    dm = _data_manager(storage)

    async def scenario():
        return await dm.gap_audit_series_async(), threading.get_ident()

    series, loop_thread = asyncio.run(scenario())

    assert series == dm.gap_audit_series()
    assert storage.list_threads[0] != loop_thread


def test_gap_audit_series_keeps_tracked_series_when_storage_listing_fails() -> None:
    dm = _data_manager(_FailingStorage())
    tracked = [
        ("okx", "spot", "BTC-USDT", "1m"),
        ("okx", "spot", "SOL-USDT", "15m"),
    ]

    assert dm.gap_audit_series() == tracked
    assert asyncio.run(dm.gap_audit_series_async()) == tracked


def test_gap_audit_series_async_propagates_cancellation() -> None:
    entered = threading.Event()
    release = threading.Event()

    class _BlockingStorage:
        def list_series(self, custom_only: bool = False):
            entered.set()
            release.wait(5)
            return []

    dm = _data_manager(_BlockingStorage())

    async def scenario() -> None:
        task = asyncio.create_task(dm.gap_audit_series_async())
        await asyncio.get_running_loop().run_in_executor(None, entered.wait, 5)
        task.cancel()
        await asyncio.sleep(0)
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())


def test_background_gap_audit_loop_awaits_async_series_listing() -> None:
    series = [("okx", "spot", "ETH-USDT", "5m")]
    tail_series = [("okx", "spot", "BTC-USDT", "1m")]

    class _DataManager:
        async def gap_audit_series_async(self):
            return series

        def gap_audit_series(self):
            raise AssertionError("the audit loop must not list storage on the loop")

        def gap_audit_tail_series(self):
            return tail_series

    class _Coordinator:
        def __init__(self) -> None:
            self.calls: list[tuple[list, list]] = []
            self.audited = asyncio.Event()

        async def audit_storage_series(self, audit_series, **kwargs):
            self.calls.append((list(audit_series), list(kwargs["tail_series"])))
            self.audited.set()
            return ScanReport()

    async def scenario() -> list[tuple[list, list]]:
        coordinator = _Coordinator()
        task = asyncio.create_task(
            runtime._background_gap_audit_loop(
                _DataManager(),
                coordinator,
                initial_delay_seconds=0,
                interval_seconds=3600,
            )
        )
        await asyncio.wait_for(coordinator.audited.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return coordinator.calls

    assert asyncio.run(scenario()) == [(series, tail_series)]


@pytest.mark.asyncio
async def test_gate_audit_repairs_contract_gap_despite_legacy_cooldown(tmp_path, monkeypatch) -> None:
    from app.data_engine.bar_basis import GATE_INVERSE_CONTRACTS
    from app.data_engine.data_manager.backfill_coordinator import BackfillCoordinator, RepairRequest
    from app.data_engine.storage.gap_ledger import GapLedger

    identity = GATE_INVERSE_CONTRACTS
    route = ("gate", "swap.inverse", "BTC/USD:BTC", "5m")
    legacy = RepairRequest(
        exchange=route[0], market_type=route[1], symbol=route[2], interval=route[3],
        start_ms=300_000, end_ms=900_000,
    )
    ledger = GapLedger(tmp_path / "klines.sqlite")
    ledger.upsert_detected(legacy)
    ledger.mark_resolved(legacy, status="failed", error="legacy volume unit")

    class Storage:
        def list_series(self, custom_only=False):
            raise AssertionError("scoped inventory misses Gate")

        def list_all_series(self, custom_only=False):
            row = dict(zip(("exchange", "market_type", "symbol", "interval"), route))
            return [row, {**row, **identity.to_dict()}]

        def get_bounds(self, symbol, interval, *, exchange, market_type, series_identity):
            assert series_identity == identity
            return {"earliest_open_time": 300_000, "latest_open_time": 300_000}

        def scan_gaps(self, *, series_identity, **kwargs):
            assert series_identity == identity
            return {"gaps": [{"start_ms": 600_000, "end_ms": 600_000}], "scanned_bars": 1}

    storage = Storage()
    dm = DataManager(DataManagerConfig())
    dm.set_storage(storage)
    dm.bar_aggregator.add_target(route[2], route[3], exchange=route[0], market_type=route[1],
                                 series_identity=identity)

    async def noop(*args, **kwargs):
        pass

    coordinator = BackfillCoordinator(
        storage=storage, bars_backfilled=noop, emit_event=noop, gap_ledger=ledger,
    )
    assert await coordinator.refresh_suppressions() == 1
    dm.set_backfill_suppression_lookup(coordinator.get_repair_suppression)
    args = (route[2], route[3], 600_000, 600_000, route[0], route[1])
    assert dm.get_backfill_suppression(*args)["ledger_status"] == "failed"
    assert dm.get_backfill_suppression(*args, series_identity=identity) is None

    requests = []
    def submit(request):
        requests.append(request)
        return request.request_id

    monkeypatch.setattr(coordinator, "request", submit)
    async def skip_reconciliation(**kwargs):
        from app.data_engine.data_manager.backfill_contracts import LedgerReconciliationReport
        return LedgerReconciliationReport()
    monkeypatch.setattr(coordinator, "reconcile_gap_ledger", skip_reconciliation)

    assert route in dm.gap_audit_series()
    assert (*route, identity) in dm.gap_audit_tail_series()
    report = await coordinator.audit_storage_series(
        [route, (*route, identity)], tail_series=[(*route, identity)], max_gaps=1,
    )
    assert report.queued == 1
    assert requests[0].metadata["series_identity"] == identity.to_dict()
    assert ledger.mark_covered_resolved(
        requests[0], coverage_start_ms=300_000, coverage_end_ms=900_000,
    ) == 0
    assert ledger.get_status(legacy)["status"] == "failed"


def test_background_audit_of_a_session_series_does_not_plan_a_1970_range() -> None:
    # The audit used to find a series' calendar by planning 0..0. Twelve Data's
    # US-equity calendar covers 2000-2045 only, so every audit of a stored
    # stock series failed with "calendar is available only from 2000-01-01".
    from app.data_engine.data_manager.backfill_coordinator import BackfillCoordinator
    from app.data_engine.history import get_history_calendar_registry
    from app.data_engine.history.models import HistoryAvailability
    from app.data_engine.history.service import HistoryAvailabilityService
    from app.exchanges.plugins.twelvedata.adapter import EXCHANGE_DATE_CALENDAR_ID
    from app.exchanges.plugins.twelvedata.plugin import TwelveDataPlugin

    TwelveDataPlugin()
    route = ("twelvedata", "stock", "AAPL:NASDAQ", "1m")
    scans = []

    class Storage:
        def scan_gaps(self, **kwargs):
            scans.append(kwargs)
            return {"gaps": [], "scanned_bars": 390}

    async def noop(*args, **kwargs):
        pass

    coordinator = BackfillCoordinator(
        storage=Storage(), bars_backfilled=noop, emit_event=noop,
        history_service=HistoryAvailabilityService(calendars=get_history_calendar_registry()),
        history_policy_resolver=lambda request: HistoryAvailability(calendar_id=EXCHANGE_DATE_CALENDAR_ID),
    )

    report = asyncio.run(coordinator.audit_storage_series([route], max_gaps=1))

    assert (report.failed, report.errors, report.scanned) == (0, [], 1)
    assert scans[0]["symbol"] == "AAPL:NASDAQ"


def test_background_audit_uses_a_calendar_the_policy_context_carries() -> None:
    # A resolver may return a context with a calendar and no availability
    # record. The audit used that calendar before it stopped planning 0..0.
    from types import SimpleNamespace

    from app.data_engine.data_manager.backfill_coordinator import BackfillCoordinator
    from app.data_engine.history import AlwaysOpenCalendar

    class Storage:
        def scan_gaps(self, **kwargs):
            return {"gaps": [], "scanned_bars": 1}

    async def noop(*args, **kwargs):
        pass

    coordinator = BackfillCoordinator(
        storage=Storage(), bars_backfilled=noop, emit_event=noop,
        history_policy_resolver=lambda request: SimpleNamespace(calendar=AlwaysOpenCalendar()),
    )

    report = asyncio.run(coordinator.audit_storage_series(
        [("binance", "spot", "BTCUSDT", "1m")], repair=False,
    ))

    assert (report.scanned, report.failed, report.errors) == (1, 0, [])
