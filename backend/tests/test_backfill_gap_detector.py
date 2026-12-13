from __future__ import annotations

import asyncio
from datetime import datetime, timezone

from app.data_engine.backfill.config import BackfillConfig
from app.data_engine.backfill.gap_detector import GapDetector
from app.data_engine.backfill.models import GapType


def _ms(year: int, month: int, day: int) -> int:
    return int(datetime(year, month, day, tzinfo=timezone.utc).timestamp() * 1000)


class _Storage:
    def __init__(self, existing: set[int]) -> None:
        self.existing = existing

    async def get_earliest_time(self, symbol, interval, exchange=None, market_type=None):
        return min(self.existing) if self.existing else None

    async def get_latest_time(self, symbol, interval, exchange=None, market_type=None):
        return max(self.existing) if self.existing else None

    async def get_existing_open_times(
        self,
        symbol,
        interval,
        start_ms,
        end_ms,
        exchange=None,
        market_type=None,
    ):
        return {ts for ts in self.existing if start_ms <= ts <= end_ms}


def test_gap_detector_reports_fully_empty_requested_interior_range() -> None:
    async def _run() -> None:
        detector = GapDetector(
            BackfillConfig(gap_tolerance_bars=0),
            _Storage({0, 600_000}),  # Stored boundary bars at 00:00 and 00:10.
        )

        gaps = await detector.detect(
            symbol="BTC-USDT",
            intervals=["1m"],
            range_start_ms=60_000,
            range_end_ms=540_000,
            exchange="okx",
            market_type="spot",
        )

        assert len(gaps) == 1
        gap = gaps[0]
        assert gap.gap_type == GapType.INTERIOR
        assert gap.exchange == "okx"
        assert gap.market_type == "spot"
        assert gap.start_ms == 60_000
        assert gap.end_ms == 540_000
        assert gap.missing_bars == 9

    asyncio.run(_run())


def test_sparse_snapshot_counts_only_empty_spans_overlapping_each_hole(monkeypatch):
    from app.data_engine.storage import native_empty_seconds

    reads = []

    def read(symbol, start, end):
        reads.append((start, end))
        return [(10_000, 10_000)] if start <= 10_000 <= end else []

    monkeypatch.setattr(native_empty_seconds, "read", read)
    # One unknown hole on either side of a confirmed empty second.
    existing = set(range(0, 21_000, 1000)) - {1000, 10_000, 19_000}

    async def scan(tolerance):
        detector = GapDetector(BackfillConfig(gap_tolerance_bars=tolerance), _Storage(existing))
        gaps = await detector.detect(
            symbol="BTC/KRW", intervals=["1s"], range_start_ms=0,
            range_end_ms=20_000, exchange="upbit", market_type="spot",
        )
        return [(gap.start_ms, gap.end_ms, gap.missing_bars) for gap in gaps]

    assert asyncio.run(scan(0)) == [(1000, 1000, 1), (19_000, 19_000, 1)]
    assert asyncio.run(scan(1)) == []
    assert reads == [(0, 20_000), (0, 20_000)]


def test_sparse_trade_snapshot_includes_both_endpoints_of_partial_spans():
    from app.data_engine.history.native_seconds import NativeSparseSecondsCalendar

    evidence = [(0, 60_000), (180_000, 240_000), (420_000, 420_000)]
    calendar = NativeSparseSecondsCalendar("TEST", lambda *_: evidence, interval="1m")
    snapshot = calendar.snapshot(0, 420_000)
    assert snapshot.count_expected(60_000, 180_000, "1m") == 1
    assert list(snapshot.expected_opens(60_000, 180_000, "1m")) == [120_000]


def test_gap_detector_reports_single_missing_native_3m_bar() -> None:
    async def _run() -> None:
        missing_open_ms = 1_783_648_260_000
        interval_ms = 3 * 60 * 1000
        detector = GapDetector(
            BackfillConfig(gap_tolerance_bars=0),
            _Storage({
                missing_open_ms - interval_ms,
                missing_open_ms + interval_ms,
            }),
        )

        gaps = await detector.detect(
            symbol="BTCUSDT",
            intervals=["3m"],
            range_start_ms=missing_open_ms,
            range_end_ms=missing_open_ms,
            exchange="binance",
            market_type="spot",
        )

        assert len(gaps) == 1
        gap = gaps[0]
        assert gap.gap_type == GapType.INTERIOR
        assert gap.start_ms == missing_open_ms
        assert gap.end_ms == missing_open_ms
        assert gap.missing_bars == 1

    asyncio.run(_run())


def test_gap_detector_monthly_uses_calendar_open_sequence() -> None:
    async def _run() -> None:
        detector = GapDetector(
            BackfillConfig(gap_tolerance_bars=0),
            _Storage({_ms(2024, 3, 1), _ms(2024, 6, 1)}),
        )

        gaps = await detector.detect(
            symbol="BTC-USDT",
            intervals=["1M"],
            range_start_ms=_ms(2024, 1, 1),
            range_end_ms=_ms(2024, 7, 15),
            exchange="okx",
            market_type="spot",
        )

        assert [
            (gap.gap_type, gap.start_ms, gap.end_ms, gap.missing_bars)
            for gap in sorted(gaps, key=lambda gap: gap.start_ms)
        ] == [
            (GapType.HEAD, _ms(2024, 1, 1), _ms(2024, 2, 1), 2),
            (GapType.INTERIOR, _ms(2024, 4, 1), _ms(2024, 5, 1), 2),
            (GapType.TAIL, _ms(2024, 7, 1), _ms(2024, 7, 1), 1),
        ]

    asyncio.run(_run())


def test_gap_detector_empty_monthly_range_aligns_to_calendar_months() -> None:
    async def _run() -> None:
        detector = GapDetector(BackfillConfig(gap_tolerance_bars=0), _Storage(set()))

        gaps = await detector.detect(
            symbol="BTC-USDT",
            intervals=["1M"],
            range_start_ms=_ms(2024, 1, 15),
            range_end_ms=_ms(2024, 4, 15),
            exchange="okx",
            market_type="spot",
        )

        assert len(gaps) == 1
        gap = gaps[0]
        assert gap.gap_type == GapType.TAIL
        assert gap.start_ms == _ms(2024, 2, 1)
        assert gap.end_ms == _ms(2024, 4, 1)
        assert gap.missing_bars == 3

    asyncio.run(_run())


def test_gap_detector_reports_requested_range_edge_holes() -> None:
    async def _run() -> None:
        detector = GapDetector(
            BackfillConfig(gap_tolerance_bars=0),
            _Storage({0, 180_000, 240_000, 600_000}),
        )

        gaps = await detector.detect(
            symbol="BTC-USDT",
            intervals=["1m"],
            range_start_ms=60_000,
            range_end_ms=540_000,
            exchange="okx",
            market_type="spot",
        )

        assert [(gap.start_ms, gap.end_ms, gap.missing_bars) for gap in gaps] == [
            (60_000, 120_000, 2),
            (300_000, 540_000, 5),
        ]

    asyncio.run(_run())


def test_up_to_date_session_series_has_no_gaps_and_no_calendar_error() -> None:
    # Live AAPL 1m failed every scan with "calendar is available only from
    # 2000-01-01": the head and tail ranges after a stored edge are empty.
    from app.data_engine.history import get_history_calendar_registry
    from app.exchanges.plugins.twelvedata.adapter import EXCHANGE_DATE_CALENDAR_ID
    from app.exchanges.plugins.twelvedata.plugin import TwelveDataPlugin

    async def _run() -> None:
        TwelveDataPlugin()
        minute = 60_000
        close_minute = datetime(2026, 11, 25, 20, 59, tzinfo=timezone.utc)
        last = int(close_minute.timestamp() * 1000)
        detector = GapDetector(
            BackfillConfig(gap_tolerance_bars=0),
            _Storage({last - offset * minute for offset in range(5)}),
            calendar_resolver=lambda *_: EXCHANGE_DATE_CALENDAR_ID,
            calendar_registry=get_history_calendar_registry(),
        )

        gaps = await detector.detect(
            symbol="AAPL:NASDAQ",
            intervals=["1m"],
            range_start_ms=last - 4 * minute,
            range_end_ms=last,
            exchange="twelvedata",
            market_type="stock",
        )

        assert gaps == []
        assert detector.snapshot()["metrics"]["counters"].get("detect_errors", 0) == 0

    asyncio.run(_run())


def test_gap_detector_clamps_stale_tail_to_exact_requested_bar() -> None:
    async def _run() -> None:
        day_ms = 24 * 60 * 60 * 1_000
        stale_open = _ms(2026, 8, 2)
        requested_open = _ms(2026, 8, 12)
        detector = GapDetector(
            BackfillConfig(gap_tolerance_bars=0),
            _Storage({stale_open}),
        )

        gaps = await detector.detect(
            symbol="BNBUSDT",
            intervals=["1m"],
            range_start_ms=requested_open,
            range_end_ms=requested_open,
            exchange="binance",
            market_type="spot",
        )

        assert [(gap.gap_type, gap.start_ms, gap.end_ms, gap.missing_bars) for gap in gaps] == [
            (GapType.TAIL, requested_open, requested_open, 1)
        ]
        # Guard the regression's exact scale: the stale storage edge is ten
        # days away, but must not widen this caller-owned one-bar request.
        assert requested_open - stale_open == 10 * day_ms

    asyncio.run(_run())


def test_historical_head_and_empty_ranges_do_not_expand_to_storage_or_live_edge() -> None:
    async def _run() -> None:
        start, end = 1_700_014_800_000, 1_700_164_800_000
        newer = _ms(2026, 8, 12)
        for existing in ({newer}, set()):
            for live_reference in (False, True):
                detector = GapDetector(BackfillConfig(gap_tolerance_bars=0), _Storage(existing))
                if live_reference:
                    detector.update_ingestion_reference("BTCUSDT", "5m", newer)
                gaps = await detector.detect("BTCUSDT", intervals=["5m"],
                    range_start_ms=start, range_end_ms=end)
                assert [(gap.start_ms, gap.end_ms, gap.missing_bars) for gap in gaps] == [(start, end, 501)]
    asyncio.run(_run())


def test_historical_monthly_head_clamps_to_requested_calendar_end() -> None:
    async def _run() -> None:
        detector = GapDetector(BackfillConfig(gap_tolerance_bars=0), _Storage({_ms(2024, 6, 1)}))
        gaps = await detector.detect("BTCUSDT", intervals=["1M"],
            range_start_ms=_ms(2024, 1, 15), range_end_ms=_ms(2024, 3, 15))
        assert [(gap.start_ms, gap.end_ms, gap.missing_bars) for gap in gaps] == [
            (_ms(2024, 2, 1), _ms(2024, 3, 1), 2)]
    asyncio.run(_run())


def test_gap_detector_tail_range_clamp_preserves_head_and_interior_holes() -> None:
    async def _run() -> None:
        detector = GapDetector(
            BackfillConfig(gap_tolerance_bars=0),
            _Storage({120_000, 240_000}),
        )

        gaps = await detector.detect(
            symbol="BTC-USDT",
            intervals=["1m"],
            range_start_ms=0,
            range_end_ms=360_000,
            exchange="okx",
            market_type="spot",
        )

        assert [
            (gap.gap_type, gap.start_ms, gap.end_ms, gap.missing_bars)
            for gap in gaps
        ] == [
            (GapType.HEAD, 0, 60_000, 2),
            (GapType.TAIL, 300_000, 360_000, 2),
            (GapType.INTERIOR, 180_000, 180_000, 1),
        ]

    asyncio.run(_run())
