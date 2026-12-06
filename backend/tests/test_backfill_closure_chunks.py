"""Backfill chunks span market closures and count expected bars (ADR-DATA-002 §7.6).

The history planner returns one fetch range per run of consecutive opens. On
a session calendar daily bars break at every weekend, and the scheduler sent
one request per range: about 110 requests for a cold 500-bar daily chart that
Alpaca serves in one page. Ranges separated only by closures now share a
chunk, and chunks count expected bars instead of wall time (1,000 wall
minutes hold only 390 one-minute bars of a US session).
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone

from app.data_engine.data_manager.backfill_contracts import RepairOutcome, RepairRequest
from app.data_engine.data_manager.backfill_scheduler import BackfillScheduler
from app.data_engine.history.calendar import AlwaysOpenCalendar, CalendarRegistry
from app.data_engine.history.planner import HistoryRequestPlanner
from app.data_engine.history.models import HistoryRequest, HistorySeriesKey
from app.exchanges.plugins.alpaca.identity import identity_for_venue
from app.exchanges.plugins.alpaca.timeline import ALPACA_CALENDAR_ID, calendar as alpaca_calendar
from app.exchanges.plugins.twelvedata.adapter import EXCHANGE_DATE_CALENDAR_ID
from app.exchanges.plugins.twelvedata.calendar import TwelveDataUsEquityCalendar

DAY = 86_400_000
MINUTE = 60_000
STOCK = identity_for_venue("xnas").to_dict()


def _ms(value: str) -> int:
    return int(datetime.fromisoformat(value).replace(tzinfo=timezone.utc).timestamp() * 1000)


class _SparseCalendar(AlwaysOpenCalendar):
    """Stands in for native sparse seconds / trade candles: learned-empty buckets."""

    def __init__(self, empty: set[int]) -> None:
        super().__init__("test.sparse")
        self._empty = empty

    def expected_opens(self, start_ms, end_ms, interval):
        return (value for value in super().expected_opens(start_ms, end_ms, interval)
                if value not in self._empty)


def _registry(*extra) -> CalendarRegistry:
    registry = CalendarRegistry()
    registry.register(ALPACA_CALENDAR_ID, alpaca_calendar())
    registry.register(EXCHANGE_DATE_CALENDAR_ID, TwelveDataUsEquityCalendar(calendar_id=EXCHANGE_DATE_CALENDAR_ID))
    for calendar in extra:
        registry.register(calendar.calendar_id, calendar)
    return registry


def _scheduler(registry: CalendarRegistry, execute=None, *, chunk_bars: int = 1000) -> BackfillScheduler:
    futures: dict[str, asyncio.Future] = {}

    def future_for(req):
        return futures.setdefault(req.request_id, asyncio.get_running_loop().create_future())

    def complete(req, result):
        future = future_for(req)
        if not future.done():
            future.set_result(result)

    async def finalize(*_):
        pass

    async def never(_req):  # pragma: no cover - only _split_request is used
        raise AssertionError

    return BackfillScheduler(
        execute=execute or never, future_for=future_for, complete=complete, finalize=finalize,
        on_queued=lambda _: None, max_concurrency=1, chunk_bars=chunk_bars, calendars=registry,
    )


def _planned(calendar, interval: str, start: int, end: int, *, page_size: int = 10_000,
             exchange: str = "alpaca", market_type: str = "stock", name: str = "parent") -> RepairRequest:
    """A request as BackfillHistoryPlanner.prepare hands it to the scheduler."""
    plan = HistoryRequestPlanner(calendar).plan(
        HistoryRequest(
            series=HistorySeriesKey(exchange, market_type, "AAPL", "kline", interval),
            interval=interval, start_ms=start, end_ms=end,
        ),
        now_ms=_ms("2025-06-01T00:00:00"),
    )
    assert plan.has_fetch_work
    return RepairRequest(
        "AAPL", interval, plan.fetch_ranges[0].start_ms, plan.fetch_ranges[-1].end_ms,
        exchange=exchange, market_type=market_type, reason="initial_history", request_id=name,
        metadata={
            "series_identity": STOCK,
            "history_fetch_ranges": [
                {"start_ms": item.start_ms, "end_ms": item.end_ms} for item in plan.fetch_ranges
            ],
            "history_page_size": page_size,
            "history_calendar_id": plan.calendar_id,
        },
    )


def _chunk_opens(calendar, chunks, interval: str) -> list[list[int]]:
    return [list(calendar.expected_opens(item.request.start_ms, item.request.end_ms, interval))
            for item in sorted(chunks, key=lambda chunk: chunk.request.start_ms)]


def _check_tiling(calendar, request: RepairRequest, chunks, interval: str) -> list[int]:
    """Chunks hold every planned open once, and each reports its own bar count."""
    per_chunk = _chunk_opens(calendar, chunks, interval)
    flat = [value for opens in per_chunk for value in opens]
    assert flat == list(calendar.expected_opens(request.start_ms, request.end_ms, interval))
    for chunk, opens in zip(sorted(chunks, key=lambda item: item.request.start_ms), per_chunk):
        assert chunk.request.metadata["interval_work_plan"]["requested_target_bars"] == len(opens)
    return [len(opens) for opens in per_chunk]


def test_cold_500_bar_daily_chart_is_one_request() -> None:
    calendar = alpaca_calendar()
    end = _ms("2024-12-31")
    start = end
    for _ in range(499):
        start = calendar.previous_expected_open(start, "1d")
    request = _planned(calendar, "1d", start, end)
    assert len(request.metadata["history_fetch_ranges"]) > 100  # one per trading week

    calls: list[RepairRequest] = []

    async def run() -> None:
        async def execute(req):
            calls.append(req)
            return RepairOutcome(req, "completed", verified_contiguous=True)

        scheduler = _scheduler(_registry(), execute)
        try:
            _, done = scheduler.submit(request)
            await asyncio.wait_for(done, 2)
        finally:
            await scheduler.shutdown()

    asyncio.run(run())
    assert [(item.start_ms, item.end_ms) for item in calls] == [(start, end)]
    assert calls[0].metadata["interval_work_plan"]["requested_target_bars"] == 500


def test_intraday_chunks_count_session_bars_across_nights() -> None:
    calendar = alpaca_calendar()
    # Ten regular sessions, 2024-06-03 to 2024-06-14: 3,900 one-minute bars.
    request = _planned(calendar, "1m", _ms("2024-06-03T13:30:00"), _ms("2024-06-14T19:59:00"))
    chunks = _scheduler(_registry())._split_request(request)

    assert _check_tiling(calendar, request, chunks, "1m") == [1000, 1000, 1000, 900]


def test_page_size_caps_the_bars_in_a_chunk() -> None:
    calendar = alpaca_calendar()
    request = _planned(calendar, "1d", _ms("2024-01-02"), _ms("2024-12-31"), page_size=100)
    chunks = _scheduler(_registry())._split_request(request)

    assert _check_tiling(calendar, request, chunks, "1d") == [100, 100, 52]


def test_a_gap_with_an_expected_open_is_not_merged() -> None:
    calendar = alpaca_calendar()
    request = _planned(calendar, "1d", _ms("2024-06-03"), _ms("2024-06-14"))
    # Wednesday 2024-06-05 is already stored: the work skips it.
    request.metadata["history_fetch_ranges"] = [
        {"start_ms": _ms("2024-06-03"), "end_ms": _ms("2024-06-04")},
        {"start_ms": _ms("2024-06-06"), "end_ms": _ms("2024-06-14")},
    ]
    chunks = _scheduler(_registry())._split_request(request)
    opens = _chunk_opens(calendar, chunks, "1d")

    assert len(chunks) == 2
    assert _ms("2024-06-05") not in [value for item in opens for value in item]
    # The second range still spans its weekend in one chunk.
    assert len(opens[1]) == 7


def test_monthly_bars_merge_and_chunk_by_months() -> None:
    calendar = TwelveDataUsEquityCalendar(calendar_id=EXCHANGE_DATE_CALENDAR_ID)
    request = _planned(calendar, "1M", _ms("2021-01-01"), _ms("2023-12-01"),
                       exchange="twelvedata", page_size=10)
    chunks = _scheduler(_registry())._split_request(request)

    assert _check_tiling(calendar, request, chunks, "1M") == [10, 10, 10, 6]


def test_sparse_and_always_open_calendars_keep_one_chunk_per_range() -> None:
    sparse = _SparseCalendar({5 * MINUTE, 6 * MINUTE})
    for calendar_id in ("test.sparse", "crypto.24x7.utc", "unknown.calendar"):
        request = RepairRequest(
            "BTCUSDT", "1m", 0, 9 * MINUTE, market_type="spot", reason="initial_history",
            metadata={
                "history_fetch_ranges": [
                    {"start_ms": 0, "end_ms": 4 * MINUTE},
                    {"start_ms": 7 * MINUTE, "end_ms": 9 * MINUTE},
                ],
                "history_calendar_id": calendar_id,
            },
        )
        chunks = _scheduler(_registry(sparse))._split_request(request)

        assert sorted((item.request.start_ms, item.request.end_ms) for item in chunks) == [
            (0, 4 * MINUTE), (7 * MINUTE, 9 * MINUTE),
        ], calendar_id
