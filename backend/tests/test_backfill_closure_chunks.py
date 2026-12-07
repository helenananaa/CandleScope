"""Daily backfill chunks span market closures and count expected bars (ADR-DATA-002 §7.6).

The history planner returns one fetch range per run of consecutive opens. On
a session calendar daily bars break at every weekend, and the scheduler sent
one request per range: about 110 requests for a cold 500-bar daily chart that
Alpaca serves in one page. Daily and coarser ranges separated only by closed
dates now share a chunk sized by expected bars, on calendars whose closed
dates carry no provider rows (Alpaca's XNYS calendar, exchange-date calendars;
not Twelve Data's weekday grid). Intraday stays one chunk per session: providers
return extended-hours (Alpaca) or Sunday UTC (Twelve Data forex) rows inside
an intraday closure. Alpaca's built 1h, 2h and 4h are the exception (D7a3):
they always read full pages of 30-minute bars. The engine pages a gap by its
calendar's expected opens.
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
from app.exchanges.plugins.twelvedata.adapter import EXCHANGE_DATE_CALENDAR_ID, WEEKDAY_CALENDAR_ID
from app.exchanges.plugins.twelvedata.calendar import TwelveDataUsEquityCalendar, build_provider_date_calendar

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


def test_intraday_chunks_stay_within_one_session() -> None:
    """Providers return rows in intraday closures (Alpaca extended hours), so nights split."""
    calendar = alpaca_calendar()
    # Ten regular sessions, 2024-06-03 to 2024-06-14: 390 one-minute bars each.
    request = _planned(calendar, "1m", _ms("2024-06-03T13:30:00"), _ms("2024-06-14T19:59:00"))
    chunks = _scheduler(_registry())._split_request(request)

    assert _check_tiling(calendar, request, chunks, "1m") == [390] * 10


def test_cold_500_bar_alpaca_four_hour_chart_is_one_request() -> None:
    """Alpaca's built intraday bars page across nights; one chunk per session was over 250 requests."""
    calendar = alpaca_calendar()
    end = _ms("2024-12-31T18:30:00")
    start = end
    for _ in range(499):
        start = calendar.previous_expected_open(start, "4h")
    request = _planned(calendar, "4h", start, end)
    assert len(request.metadata["history_fetch_ranges"]) > 250  # one per session; early closes hold one bar

    chunks = _scheduler(_registry())._split_request(request)
    assert _check_tiling(calendar, request, chunks, "4h") == [500]

    hourly = _planned(calendar, "1h", _ms("2024-06-03T13:30:00"), _ms("2024-06-14T19:30:00"))
    assert _check_tiling(calendar, hourly, _scheduler(_registry())._split_request(hourly), "1h") == [70]


def test_daily_bars_on_a_weekday_calendar_are_not_merged() -> None:
    """Twelve Data forex trades on Sunday UTC: its calendar does not promise empty closed dates."""
    calendar = build_provider_date_calendar(calendar_id=WEEKDAY_CALENDAR_ID)
    request = _planned(calendar, "1d", _ms("2024-06-03"), _ms("2024-06-21"),
                       exchange="twelvedata", market_type="forex")
    chunks = _scheduler(_registry(calendar))._split_request(request)

    assert _check_tiling(calendar, request, chunks, "1d") == [5, 5, 5]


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


def test_monthly_bars_chunk_by_months() -> None:
    calendar = alpaca_calendar()
    request = _planned(calendar, "1M", _ms("2021-01-01"), _ms("2023-12-01"), page_size=10)
    chunks = _scheduler(_registry())._split_request(request)

    assert _check_tiling(calendar, request, chunks, "1M") == [10, 10, 10, 6]


def test_twelve_data_daily_stock_bars_are_not_merged() -> None:
    """Its weekday provider-date grid expects holidays and serves every venue.

    A merged two-year chunk left about 19 holiday holes; the retry fetched
    each as its own request, more than Twelve Data's credit bucket allows, and
    a quota deferral does not spend a retry, so the repair never finished.
    A venue that trades on Sunday returned a row the merged window's
    validation rejected, losing its page.
    """
    calendar = TwelveDataUsEquityCalendar(calendar_id=EXCHANGE_DATE_CALENDAR_ID)
    request = _planned(calendar, "1d", _ms("2024-06-03"), _ms("2024-06-21"), exchange="twelvedata")
    chunks = _scheduler(_registry())._split_request(request)

    assert _check_tiling(calendar, request, chunks, "1d") == [5, 5, 5]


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


# ── Physical pages: the engine's planner pages a merged chunk by expected opens ──

from app.data_engine.backfill import BackfillEngine  # noqa: E402
from app.data_engine.backfill.config import BackfillConfig  # noqa: E402
from app.data_engine.backfill.gap_detector import GapDetector  # noqa: E402
from app.data_engine.backfill.models import GapInfo, GapType  # noqa: E402
from app.data_engine.backfill.planner import BackfillPlanner  # noqa: E402


class _EmptyStorage:
    async def get_earliest_time(self, *args, **kwargs):
        return None

    async def get_latest_time(self, *args, **kwargs):
        return None


def _pages(calendar, interval: str, start: int, end: int, *, exchange: str, batch: int = 1000):
    gap = GapInfo("AAPL", interval, GapType.TAIL, start, end, missing_bars=0,
                  exchange=exchange, market_type="stock", calendar=calendar)
    return BackfillPlanner(BackfillConfig(fetch_batch_size=batch)).plan([gap]).tasks


def test_physical_pages_start_and_end_on_session_opens() -> None:
    """A page edge on the UTC hour grid fell between pages around a :30 open."""
    calendar = TwelveDataUsEquityCalendar(calendar_id=EXCHANGE_DATE_CALENDAR_ID)
    start, end = _ms("2024-06-04T15:30:00"), _ms("2024-10-07T19:30:00")
    expected = list(calendar.expected_opens(start, end, "1h"))
    assert any(value % 3_600_000 for value in expected)  # opens at :30

    tasks = _pages(calendar, "1h", start, end, exchange="twelvedata", batch=100)
    paged = [value for task in tasks for value in calendar.expected_opens(task.start_ms, task.end_ms, "1h")]

    assert paged == expected
    assert all(task.start_ms in expected and task.end_ms in expected for task in tasks)
    assert [task.estimated_bars for task in tasks] == [100] * (len(expected) // 100) + [len(expected) % 100]


def test_a_merged_daily_chunk_is_one_page_of_expected_opens() -> None:
    """1,000 daily bars span about 1,450 calendar days: two pages on the wall grid."""
    calendar = alpaca_calendar()
    end = _ms("2024-12-31")
    start = end
    for _ in range(999):
        start = calendar.previous_expected_open(start, "1d")

    tasks = _pages(calendar, "1d", start, end, exchange="alpaca")

    assert [(task.start_ms, task.end_ms, task.estimated_bars) for task in tasks] == [(start, end, 1000)]


def test_detected_and_refresh_gaps_carry_the_market_schedule() -> None:
    calendar = alpaca_calendar()
    detector = GapDetector(BackfillConfig(gap_tolerance_bars=0), _EmptyStorage(),
                           calendar_resolver=lambda *_: calendar)
    gaps = asyncio.run(detector.detect(
        symbol="AAPL", intervals=["1d"], range_start_ms=_ms("2024-06-03"),
        range_end_ms=_ms("2024-06-14"), exchange="alpaca", market_type="stock",
    ))
    assert gaps and all(gap.calendar is calendar for gap in gaps)

    engine = BackfillEngine.__new__(BackfillEngine)
    engine._detector = detector
    engine._cfg = BackfillConfig()
    refresh = engine._trusted_finality_refresh_gaps(
        symbol="AAPL", intervals=["1d"], range_start_ms=_ms("2024-06-03"),
        range_end_ms=_ms("2024-06-14"), exchange="alpaca", market_type="stock",
    )
    assert [gap.calendar for gap in refresh] == [calendar]

    # An always-open series keeps paging on the interval grid.
    crypto = GapDetector(BackfillConfig(gap_tolerance_bars=0), _EmptyStorage())
    gaps = asyncio.run(crypto.detect(
        symbol="BTCUSDT", intervals=["1d"], range_start_ms=_ms("2024-06-03"),
        range_end_ms=_ms("2024-06-14"), exchange="binance", market_type="spot",
    ))
    assert gaps and all(gap.calendar is None for gap in gaps)
