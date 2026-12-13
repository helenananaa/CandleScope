from __future__ import annotations

import asyncio
import logging
import threading
from datetime import datetime, timezone
from types import SimpleNamespace

import app.data_engine.data_manager.backfill_coordinator as coordinator_module
from app.core.bounded_executor import ExecutorBusyError
from app.data_engine.data_manager.backfill_coordinator import (
    BackfillCoordinator,
    RepairRequest,
)
from app.data_engine.history import (
    AlwaysOpenCalendar,
    BoundaryReason,
    BoundaryState,
    CalendarRegistry,
    HistoryAvailability,
    HistoryAvailabilityService,
    HistoryBoundaryRepository,
    HistorySeriesKey,
    SessionCalendar,
    TimeBound,
)
from app.data_engine.storage.gap_ledger import GapLedger
from app.exchanges import (
    HistoryAvailabilityPolicy,
    HistoryEmptyPageSemantics,
)


async def _ignore(*args, **kwargs) -> None:
    return None


def _request(
    start_ms: int,
    end_ms: int,
    *,
    request_id: str,
    reason: str = "visible_load_more",
) -> RepairRequest:
    return RepairRequest(
        symbol="BTCUSDT",
        interval="1m",
        start_ms=start_ms,
        end_ms=end_ms,
        exchange="binance",
        market_type="spot",
        reason=reason,
        request_id=request_id,
    )


def _report(
    *,
    source_complete: bool = False,
    retryable: bool = False,
    exhausted_before_ms: int | None = None,
):
    return SimpleNamespace(
        status="completed",
        errors=[],
        reconcile_result=SimpleNamespace(
            bars_written=0,
            custom_bars_written=0,
        ),
        fetch_results=[SimpleNamespace(
            source_complete=source_complete,
            retryable=retryable,
            exhausted_before_ms=exhausted_before_ms,
        )],
    )


class _Storage:
    def __init__(
        self,
        *,
        earliest_ms: int | None = None,
        rows: list[dict] | None = None,
    ) -> None:
        self.earliest_ms = earliest_ms
        self.rows = list(rows or [])

    def get_bounds(self, *args, **kwargs) -> dict:
        return {
            "earliest_open_time": self.earliest_ms,
            "latest_open_time": self.earliest_ms,
            "total_count": int(self.earliest_ms is not None),
        }

    def query_bars(self, **kwargs) -> list[dict]:
        start_ms = int(kwargs["start_ms"])
        end_ms = int(kwargs["end_ms"])
        return [
            row
            for row in self.rows
            if start_ms <= int(row["open_time"]) <= end_ms
        ]


class _Engine:
    def __init__(self, report) -> None:
        self.report = report
        self.calls: list[dict] = []

    async def run(self, **kwargs):
        self.calls.append(kwargs)
        return self.report


def _context(
    *,
    availability: HistoryAvailability,
    calendar,
    semantics: HistoryEmptyPageSemantics,
):
    policy = HistoryAvailabilityPolicy(
        empty_page_semantics=semantics,
        calendar_id=calendar.calendar_id,
    )
    return SimpleNamespace(
        availability=availability,
        calendar=calendar,
        policy=policy,
        empty_page_semantics=semantics,
    )


def test_coordinator_clamps_request_before_engine_execution() -> None:
    async def _run() -> None:
        calendar = AlwaysOpenCalendar()
        service = HistoryAvailabilityService()
        context = _context(
            availability=HistoryAvailability(
                upstream_start=TimeBound(60_000, BoundaryReason.UPSTREAM_START),
                calendar_id=calendar.calendar_id,
            ),
            calendar=calendar,
            semantics=HistoryEmptyPageSemantics.AUTHORITATIVE_RANGE_EMPTY,
        )
        engine = _Engine(_report())
        coordinator = BackfillCoordinator(
            storage=_Storage(),
            bars_backfilled=_ignore,
            emit_event=_ignore,
            engine=engine,
            loop=asyncio.get_running_loop(),
            base_delay_seconds=0,
            history_service=service,
            history_policy_resolver=lambda request: context,
        )

        await coordinator.request_and_wait(_request(0, 120_000, request_id="clamp"))

        assert len(engine.calls) == 3
        assert {
            (call["range_start_ms"], call["range_end_ms"])
            for call in engine.calls
        } == {(60_000, 120_000)}

    asyncio.run(_run())


def test_coordinator_does_not_request_a_closed_session() -> None:
    async def _run() -> None:
        calendar = SessionCalendar(
            calendar_id="test.weekday",
            timezone_name="UTC",
            weekly_sessions={0: [("09:00", "10:00")]},
        )
        calendars = CalendarRegistry()
        calendars.register(calendar.calendar_id, calendar)
        service = HistoryAvailabilityService(calendars=calendars)
        context = _context(
            availability=HistoryAvailability(calendar_id=calendar.calendar_id),
            calendar=calendar,
            semantics=HistoryEmptyPageSemantics.AUTHORITATIVE_RANGE_EMPTY,
        )
        engine = _Engine(_report())
        coordinator = BackfillCoordinator(
            storage=_Storage(),
            bars_backfilled=_ignore,
            emit_event=_ignore,
            engine=engine,
            loop=asyncio.get_running_loop(),
            history_service=service,
            history_policy_resolver=lambda request: context,
        )
        sunday_ms = int(
            datetime(2026, 7, 19, 9, tzinfo=timezone.utc).timestamp() * 1000
        )

        outcome = await coordinator.request_and_wait(
            _request(sunday_ms, sunday_ms, request_id="closed")
        )

        assert engine.calls == []
        assert outcome.terminal_reason == BoundaryReason.MARKET_CLOSED.value
        assert outcome.retryable is False
        assert outcome.verified_contiguous is True

    asyncio.run(_run())


def test_authoritative_empty_range_confirms_after_repeated_attempt_evidence(
    tmp_path,
) -> None:
    async def _run() -> None:
        calendar = AlwaysOpenCalendar()
        repository = HistoryBoundaryRepository(tmp_path / "history.sqlite3")
        service = HistoryAvailabilityService(boundaries=repository)
        context = _context(
            availability=HistoryAvailability(
                calendar_id=calendar.calendar_id,
                revision="cap-v1",
            ),
            calendar=calendar,
            semantics=HistoryEmptyPageSemantics.AUTHORITATIVE_RANGE_EMPTY,
        )
        engine = _Engine(_report(source_complete=True))
        coordinator = BackfillCoordinator(
            storage=_Storage(earliest_ms=120_000),
            bars_backfilled=_ignore,
            emit_event=_ignore,
            engine=engine,
            loop=asyncio.get_running_loop(),
            base_delay_seconds=0,
            history_service=service,
            history_policy_resolver=lambda request: context,
        )

        first = await coordinator.request_and_wait(
            _request(0, 60_000, request_id="evidence-1")
        )
        confirmed = service.get_boundary(
            HistorySeriesKey("binance", "spot", "BTCUSDT", "kline", "1m"),
            "left",
            include_stale=True,
        )
        second = await coordinator.request_and_wait(
            _request(0, 60_000, request_id="evidence-2")
        )
        third = await coordinator.request_and_wait(
            _request(0, 60_000, request_id="already-exhausted")
        )

        assert first.terminal_reason == "provider_exhausted"
        assert confirmed is not None
        assert confirmed.bound.state is BoundaryState.CONFIRMED
        assert confirmed.bound.value_ms == 120_000
        assert second.terminal_reason == BoundaryReason.SOURCE_EXHAUSTED.value
        assert third.terminal_reason == BoundaryReason.SOURCE_EXHAUSTED.value
        assert len(engine.calls) == 2

    asyncio.run(_run())


def test_boundary_evidence_is_written_off_the_loop_and_seen_by_the_next_plan(
    tmp_path,
    monkeypatch,
) -> None:
    writers: list[threading.Thread] = []

    async def _run() -> None:
        loop_thread = threading.current_thread()
        calendar = AlwaysOpenCalendar()
        repository = HistoryBoundaryRepository(tmp_path / "history.sqlite3")
        upsert = repository.upsert

        def _recording_upsert(*args, **kwargs):
            writers.append(threading.current_thread())
            return upsert(*args, **kwargs)

        monkeypatch.setattr(repository, "upsert", _recording_upsert)
        service = HistoryAvailabilityService(boundaries=repository)
        context = _context(
            availability=HistoryAvailability(
                calendar_id=calendar.calendar_id,
                revision="cap-v1",
            ),
            calendar=calendar,
            semantics=HistoryEmptyPageSemantics.AUTHORITATIVE_RANGE_EMPTY,
        )
        engine = _Engine(_report(source_complete=True))
        coordinator = BackfillCoordinator(
            storage=_Storage(earliest_ms=120_000),
            bars_backfilled=_ignore,
            emit_event=_ignore,
            engine=engine,
            loop=asyncio.get_running_loop(),
            base_delay_seconds=0,
            history_service=service,
            history_policy_resolver=lambda request: context,
        )

        first = await coordinator.request_and_wait(
            _request(0, 60_000, request_id="off-loop-evidence")
        )
        second = await coordinator.request_and_wait(
            _request(0, 60_000, request_id="off-loop-planned")
        )

        # Two candidate writes and the promotion, each on a storage thread.
        assert len(writers) == 3
        assert loop_thread not in writers
        assert all(thread.name.startswith("storage") for thread in writers)
        assert first.terminal_reason == "provider_exhausted"
        # The next plan, read on the loop, already sees the promoted boundary.
        assert second.terminal_reason == BoundaryReason.SOURCE_EXHAUSTED.value
        assert len(engine.calls) == 2

    asyncio.run(_run())


def test_busy_storage_executor_defers_boundary_evidence(
    tmp_path,
    monkeypatch,
    caplog,
) -> None:
    calendar = AlwaysOpenCalendar()
    service = HistoryAvailabilityService(
        boundaries=HistoryBoundaryRepository(tmp_path / "history.sqlite3")
    )
    context = _context(
        availability=HistoryAvailability(calendar_id=calendar.calendar_id),
        calendar=calendar,
        semantics=HistoryEmptyPageSemantics.TERMINAL_EXHAUSTION,
    )
    run_storage = coordinator_module.run_storage

    async def _busy_for_boundaries(func, *args, **kwargs):
        if func == service.record_boundary:
            raise ExecutorBusyError("storage")
        return await run_storage(func, *args, **kwargs)

    monkeypatch.setattr(coordinator_module, "run_storage", _busy_for_boundaries)

    async def _run():
        coordinator = BackfillCoordinator(
            storage=_Storage(earliest_ms=120_000),
            bars_backfilled=_ignore,
            emit_event=_ignore,
            engine=_Engine(_report(source_complete=True)),
            loop=asyncio.get_running_loop(),
            base_delay_seconds=0,
            history_service=service,
            history_policy_resolver=lambda request: context,
        )
        return await coordinator.request_and_wait(
            _request(0, 60_000, request_id="busy")
        )

    with caplog.at_level(logging.WARNING, logger=coordinator_module.logger.name):
        outcome = asyncio.run(_run())

    assert outcome.terminal_reason is None
    assert outcome.retryable is True
    assert service.get_boundary(
        HistorySeriesKey("binance", "spot", "BTCUSDT", "kline", "1m"),
        "left",
        include_stale=True,
    ) is None
    assert "storage executor is busy" in caplog.text
    assert "evidence rejected" not in caplog.text


def test_terminal_empty_semantics_confirms_on_first_evidence(tmp_path) -> None:
    async def _run() -> None:
        calendar = AlwaysOpenCalendar()
        service = HistoryAvailabilityService(
            boundaries=HistoryBoundaryRepository(tmp_path / "history.sqlite3")
        )
        context = _context(
            availability=HistoryAvailability(
                calendar_id=calendar.calendar_id,
                revision="terminal-v1",
            ),
            calendar=calendar,
            semantics=HistoryEmptyPageSemantics.TERMINAL_EXHAUSTION,
        )
        ledger = GapLedger(tmp_path / "gaps.sqlite3")
        engine = _Engine(_report(source_complete=True))
        coordinator = BackfillCoordinator(
            storage=_Storage(earliest_ms=120_000),
            bars_backfilled=_ignore,
            emit_event=_ignore,
            engine=engine,
            loop=asyncio.get_running_loop(),
            gap_ledger=ledger,
            history_service=service,
            history_policy_resolver=lambda request: context,
        )

        request = _request(0, 60_000, request_id="terminal")
        outcome = await coordinator.request_and_wait(request)
        boundary = service.get_boundary(
            HistorySeriesKey("binance", "spot", "BTCUSDT", "kline", "1m"),
            "left",
            include_stale=True,
        )

        assert outcome.terminal_reason == "provider_exhausted"
        assert outcome.verified_contiguous is False
        assert outcome.retryable is False
        assert len(engine.calls) == 1
        assert ledger.get_status(request)["status"] == "source_empty"
        assert ledger.get_status(request)["next_retry_at"] is not None
        assert boundary is not None
        assert boundary.bound.state is BoundaryState.CONFIRMED

    asyncio.run(_run())


def test_retryable_empty_result_never_persists_a_boundary(tmp_path) -> None:
    async def _run() -> None:
        calendar = AlwaysOpenCalendar()
        service = HistoryAvailabilityService(
            boundaries=HistoryBoundaryRepository(tmp_path / "history.sqlite3")
        )
        context = _context(
            availability=HistoryAvailability(calendar_id=calendar.calendar_id),
            calendar=calendar,
            semantics=HistoryEmptyPageSemantics.TERMINAL_EXHAUSTION,
        )
        coordinator = BackfillCoordinator(
            storage=_Storage(earliest_ms=120_000),
            bars_backfilled=_ignore,
            emit_event=_ignore,
            engine=_Engine(_report(source_complete=True, retryable=True)),
            loop=asyncio.get_running_loop(),
            history_service=service,
            history_policy_resolver=lambda request: context,
        )

        outcome = await coordinator.request_and_wait(
            _request(0, 60_000, request_id="retryable")
        )

        assert outcome.retryable is True
        assert outcome.terminal_reason is None
        assert service.get_boundary(
            HistorySeriesKey("binance", "spot", "BTCUSDT", "kline", "1m"),
            "left",
            include_stale=True,
        ) is None

    asyncio.run(_run())


def test_range_verification_ignores_expected_session_closures() -> None:
    async def _run() -> None:
        monday_ms = int(
            datetime(2026, 7, 20, 9, tzinfo=timezone.utc).timestamp() * 1000
        )
        tuesday_ms = int(
            datetime(2026, 7, 21, 9, tzinfo=timezone.utc).timestamp() * 1000
        )
        calendar = SessionCalendar(
            calendar_id="test.two-days",
            timezone_name="UTC",
            weekly_sessions={
                0: [("09:00", "10:00")],
                1: [("09:00", "10:00")],
            },
        )
        context = _context(
            availability=HistoryAvailability(calendar_id=calendar.calendar_id),
            calendar=calendar,
            semantics=HistoryEmptyPageSemantics.AUTHORITATIVE_RANGE_EMPTY,
        )
        coordinator = BackfillCoordinator(
            storage=_Storage(rows=[
                {"open_time": monday_ms},
                {"open_time": tuesday_ms},
            ]),
            bars_backfilled=_ignore,
            emit_event=_ignore,
        )
        request = RepairRequest(
            symbol="BTCUSDT",
            interval="1h",
            start_ms=monday_ms,
            end_ms=tuesday_ms,
            request_id="verify-sessions",
        )

        verification = await coordinator._verify_request_range(
            request,
            context=context,
        )

        assert verification == {
            "verified_contiguous": True,
            "remaining_missing_bars": 0,
            "expected_bars": 2,
            "actual_bars": 2,
        }

    asyncio.run(_run())


def test_empty_tail_does_not_confirm_left_boundary(tmp_path):
    async def run():
        calendar = AlwaysOpenCalendar()
        service = HistoryAvailabilityService(boundaries=HistoryBoundaryRepository(tmp_path / "bounds.sqlite"))
        context = _context(availability=HistoryAvailability(calendar_id=calendar.calendar_id),
                           calendar=calendar, semantics=HistoryEmptyPageSemantics.AUTHORITATIVE_RANGE_EMPTY)
        report = _report(source_complete=True)
        report.fetch_results[0].task = SimpleNamespace(start_ms=180_000, end_ms=240_000, interval="1m")
        coordinator = BackfillCoordinator(
            storage=_Storage(earliest_ms=120_000, rows=[{"open_time": 120_000}]),
            engine=_Engine(report), bars_backfilled=_ignore, emit_event=_ignore,
            history_service=service, history_policy_resolver=lambda req: context,
            max_retries=2, base_delay_seconds=0,
        )
        try:
            result = await coordinator.request_and_wait(_request(60_000, 240_000, request_id="tail"))
            assert result.terminal_reason is None
            assert service.get_boundary(HistorySeriesKey("binance", "spot", "BTCUSDT", "kline", "1m"),
                                        "left", include_stale=True) is None
        finally:
            await coordinator.shutdown()
    asyncio.run(run())


def test_sparse_write_error_cannot_verify_or_finalize_a_gap(tmp_path):
    async def run():
        report = _report()
        report.status = "partial"
        report.errors = ["write failed"]
        report.reconcile_result.write_errors = 1
        engine = _Engine(report)
        ledger = GapLedger(tmp_path / "sparse.sqlite")
        coordinator = BackfillCoordinator(storage=_Storage(), engine=engine, bars_backfilled=_ignore,
                                          emit_event=_ignore, gap_ledger=ledger,
                                          max_retries=2, base_delay_seconds=0)
        req = RepairRequest("BTCUSDT", "1m", 0, 60_000, exchange="gate",
                            metadata={"history_verification": "provider_authoritative_sparse"})
        try:
            result = await coordinator.request_and_wait(req)
            assert result.verified_contiguous is False
            assert len(engine.calls) == 2
            assert ledger.get_status(req)["status"] in {"partial", "failed"}
        finally:
            await coordinator.shutdown()
    asyncio.run(run())


def test_disjoint_verified_windows_do_not_close_intervening_ledger_gap(tmp_path):
    from app.data_engine.data_manager.backfill_contracts import RepairOutcome

    async def run():
        ledger = GapLedger(tmp_path / "windows.sqlite")
        coordinator = BackfillCoordinator(storage=_Storage(), bars_backfilled=_ignore,
                                          emit_event=_ignore, gap_ledger=ledger)
        left = _request(0, 0, request_id="left")
        right = _request(120_000, 120_000, request_id="right")
        parent = left.merged_with(right)
        hole = _request(60_000, 60_000, request_id="hole")
        for child in (left, hole, right):
            ledger.upsert_detected(child)
            ledger.mark_resolved(child, status="failed")
        ledger.upsert_detected(parent)
        try:
            await coordinator._ledger_finalize_parent(
                parent, RepairOutcome(parent, "completed", verified_contiguous=True),
            )
            assert ledger.get_status(hole)["status"] == "failed"
            assert [ledger.get_status(r)["status"] for r in (left, right)] == ["filled", "filled"]
        finally:
            await coordinator.shutdown()
    asyncio.run(run())


def test_upbit_admission_and_execution_read_sparse_evidence_off_loop(tmp_path, monkeypatch):
    from app.data_engine.storage import klines_repo, native_empty_seconds, empty_coverage

    monkeypatch.setattr(klines_repo, "KLINES_DB_PATH", tmp_path / "klines.sqlite")
    klines_repo.init_klines_storage()
    native_empty_seconds.record("BTC/KRW", [(2000, 3000)])
    threads = []
    for module, name in [(native_empty_seconds, "read"), (empty_coverage, "version")]:
        original = getattr(module, name)

        def tracked(*args, _original=original):
            threads.append(threading.get_ident())
            return _original(*args)
        monkeypatch.setattr(module, name, tracked)

    async def run():
        calendar = native_empty_seconds.make_calendar("BTC/KRW")
        context = _context(availability=HistoryAvailability(calendar_id=calendar.calendar_id),
                           calendar=calendar, semantics=HistoryEmptyPageSemantics.UNKNOWN)
        engine = _Engine(_report())
        coordinator = BackfillCoordinator(
            storage=_Storage(rows=[{"open_time": 1000}]), engine=engine,
            bars_backfilled=_ignore, emit_event=_ignore, history_policy_resolver=lambda req: context,
            gap_ledger=GapLedger(tmp_path / "upbit.sqlite"), max_retries=1,
        )
        try:
            req = RepairRequest("BTC/KRW", "1s", 1000, 1000, exchange="upbit")
            request_id = coordinator.request(req)
            result = await coordinator.wait_for_request(request_id)
            assert result.verified_contiguous is True
            empty = RepairRequest("BTC/KRW", "1s", 2000, 3000, exchange="upbit")
            assert (await coordinator.request_and_wait(empty)).verified_contiguous is True
            assert len(engine.calls) == 1

            from app.data_engine.backfill import BackfillEngine
            detector = BackfillEngine(storage=klines_repo.AsyncKlinesRepoAdapter()).detector
            gaps = await detector.detect("BTC/KRW", intervals=["1s"], range_start_ms=1000,
                                         range_end_ms=3000, exchange="upbit")
            assert [(gap.start_ms, gap.end_ms) for gap in gaps] == [(1000, 1000)]
            assert threads and threading.get_ident() not in threads
        finally:
            await coordinator.shutdown()
    asyncio.run(run())
