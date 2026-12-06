"""Live bars of session markets follow the session calendar's grid (ADR-DATA-002 D7b2)."""
from __future__ import annotations

from datetime import datetime, timezone

from app.data_engine.bar_aggregator import BarAggregator
from app.data_engine.bar_aggregator.time_bucket import SessionBucketCalculator
from app.data_engine.history.calendar import AlwaysOpenCalendar, SessionCalendar
from app.data_engine.series_identity import KlineSeriesIdentity

HOUR = 3_600_000


def _ms(value: str) -> int:
    return int(datetime.fromisoformat(value).replace(tzinfo=timezone.utc).timestamp() * 1000)


def _new_york() -> SessionCalendar:
    # 9:30–16:00 on weekdays, a 13:00 close on 2025-07-03, closed on 2025-07-04.
    return SessionCalendar(
        calendar_id="test.new-york",
        timezone_name="America/New_York",
        weekly_sessions={day: [("09:30", "16:00")] for day in range(5)},
        overrides={"2025-07-03": [("09:30", "13:00")]},
        holidays=["2025-07-04"],
    )


def _buckets(calculator: SessionBucketCalculator, day: str) -> list[tuple[str, str]]:
    """Every bucket met in 11:00–22:00 UTC on ``day``, as (start, end) UTC clock times."""
    seen: dict[int, int] = {}
    for minute in range(11 * 60, 22 * 60):
        at = _ms(f"{day}T{minute // 60:02d}:{minute % 60:02d}:00")
        start = calculator.compute_bucket(at)
        bucket_start, end = calculator.compute_bucket_range(start)
        assert bucket_start == start and start <= at < end
        seen[start] = end
    clock = lambda value: datetime.fromtimestamp(value / 1000, timezone.utc).strftime("%H:%M")
    return [(clock(start), clock(end)) for start, end in sorted(seen.items())]


def test_hourly_buckets_open_at_the_session_open_and_end_at_the_close() -> None:
    hourly = SessionBucketCalculator(_new_york(), "1h", HOUR)
    # Summer (EDT): the session is 13:30–20:00 UTC.
    assert _buckets(hourly, "2025-06-02") == [
        ("11:00", "12:00"), ("12:00", "13:00"), ("13:00", "13:30"),
        ("13:30", "14:30"), ("14:30", "15:30"), ("15:30", "16:30"), ("16:30", "17:30"),
        ("17:30", "18:30"), ("18:30", "19:30"), ("19:30", "20:00"),
        ("20:00", "21:00"), ("21:00", "22:00"),
    ]
    # Winter (EST): 14:30–21:00 UTC, the same local grid.
    assert ("14:30", "15:30") in _buckets(hourly, "2025-01-06")
    assert ("20:30", "21:00") in _buckets(hourly, "2025-01-06")
    # An early close cuts the last bar there.
    assert ("16:30", "17:00") in _buckets(hourly, "2025-07-03")


def test_two_and_four_hour_buckets_keep_their_local_grid_across_daylight_saving() -> None:
    two = SessionBucketCalculator(_new_york(), "2h", 2 * HOUR)
    four = SessionBucketCalculator(_new_york(), "4h", 4 * HOUR)
    summer, winter = _buckets(two, "2025-06-02"), _buckets(two, "2025-01-06")
    assert [b for b in summer if "13:30" <= b[0] < "20:00"] == [
        ("13:30", "15:30"), ("15:30", "17:30"), ("17:30", "19:30"), ("19:30", "20:00")]
    assert [b for b in winter if "14:30" <= b[0] < "21:00"] == [
        ("14:30", "16:30"), ("16:30", "18:30"), ("18:30", "20:30"), ("20:30", "21:00")]
    assert [b for b in _buckets(four, "2025-06-02") if "13:30" <= b[0] < "20:00"] == [
        ("13:30", "17:30"), ("17:30", "20:00")]


def test_buckets_between_sessions_never_overlap_a_session_bucket() -> None:
    hourly = SessionBucketCalculator(_new_york(), "1h", HOUR)
    friday_close, monday_open = _ms("2025-06-06T20:00:00"), _ms("2025-06-09T13:30:00")
    bounds = []
    at = friday_close - HOUR
    while at < monday_open + HOUR:
        start, end = hourly.compute_bucket_range(hourly.compute_bucket(at))
        if not bounds or bounds[-1] != (start, end):
            bounds.append((start, end))
        at += 5 * 60_000
    # Contiguous, non-overlapping, and the session buckets keep their edges.
    assert all(previous[1] == following[0] for previous, following in zip(bounds, bounds[1:]))
    assert (_ms("2025-06-06T19:30:00"), friday_close) in bounds
    assert (_ms("2025-06-09T13:00:00"), monday_open) in bounds
    assert (monday_open, monday_open + HOUR) in bounds


def test_a_holiday_is_one_long_gap() -> None:
    hourly = SessionBucketCalculator(_new_york(), "1h", HOUR)
    # 2025-07-04 is closed: noon there is a plain UTC hour inside the gap.
    noon = _ms("2025-07-04T16:00:00")
    assert hourly.compute_bucket_range(hourly.compute_bucket(noon)) == (noon, noon + HOUR)


def test_a_start_off_the_grid_ends_where_the_calendar_ends_it() -> None:
    hourly = SessionBucketCalculator(_new_york(), "1h", HOUR)
    # A bar stored at 14:00 UTC under another grid.
    start = _ms("2025-06-02T14:00:00")
    assert hourly.compute_bucket_range(start) == (start, start + HOUR)


def test_a_calendar_that_cannot_answer_falls_back_to_the_utc_grid() -> None:
    class Broken:
        calendar_id = "broken"

        def last_expected_open(self, *args):
            raise ValueError("outside the schedule")

        def bucket_end_ms(self, *args):
            raise ValueError("outside the schedule")

    hourly = SessionBucketCalculator(Broken(), "1h", HOUR)
    at = _ms("2040-01-02T14:45:00")
    assert hourly.compute_bucket_range(hourly.compute_bucket(at)) == (at - 45 * 60_000, at + 15 * 60_000)


# ── Which pipelines follow a session calendar ────────────────


STOCK = KlineSeriesIdentity(provider_id="stocks", venue="xnys", asset_class="stock", session_variant="regular")


def _calculator(aggregator: BarAggregator, interval: str, exchange: str, identity) -> object:
    pipeline = aggregator._pipelines[aggregator._pipeline_key(interval, exchange, identity)]
    return pipeline.time_bucket._custom_calculator


def test_session_series_pipelines_use_the_calendar_others_keep_the_utc_grid() -> None:
    calls = []
    calendars = {"stocks": _new_york(), "crypto": AlwaysOpenCalendar("test.always")}

    def resolver(symbol, interval, exchange, market_type, identity):
        calls.append((symbol, interval, exchange, market_type))
        return calendars[exchange]

    aggregator = BarAggregator(calendar_resolver=resolver)
    for interval in ("5m", "1h", "4h", "1d"):
        aggregator.add_target("AAPL", interval, exchange="stocks", market_type="stock", series_identity=STOCK)
    assert isinstance(_calculator(aggregator, "1h", "stocks", STOCK), SessionBucketCalculator)
    assert isinstance(_calculator(aggregator, "4h", "stocks", STOCK), SessionBucketCalculator)
    assert isinstance(_calculator(aggregator, "5m", "stocks", STOCK), SessionBucketCalculator)
    # Daily and coarser bars keep their own (trading-date) buckets.
    assert not isinstance(_calculator(aggregator, "1d", "stocks", STOCK), SessionBucketCalculator)
    # A continuously traded series, and the exchange's default series, keep the UTC grid.
    perpetual = KlineSeriesIdentity(provider_id="crypto", venue="perp", asset_class="crypto")
    aggregator.add_target("BTC", "1h", exchange="crypto", market_type="spot", series_identity=perpetual)
    assert _calculator(aggregator, "1h", "crypto", perpetual) is None
    aggregator.add_target("BTCUSDT", "1h", exchange="binance", market_type="spot")
    assert _calculator(aggregator, "1h", "binance", None) is None
    assert ("BTCUSDT", "1h", "binance", "spot") not in calls
    # One pipeline per interval and series: the second symbol shares it.
    aggregator.add_target("MSFT", "1h", exchange="stocks", market_type="stock", series_identity=STOCK)
    assert [call for call in calls if call[0] == "MSFT"] == []


def test_a_failing_resolver_leaves_the_utc_grid() -> None:
    def resolver(*args):
        raise RuntimeError("catalog not ready")

    aggregator = BarAggregator(calendar_resolver=resolver)
    aggregator.add_target("AAPL", "1h", exchange="stocks", market_type="stock", series_identity=STOCK)
    assert _calculator(aggregator, "1h", "stocks", STOCK) is None


def test_phased_intervals_keep_their_own_grid() -> None:
    aggregator = BarAggregator(calendar_resolver=lambda *args: _new_york())
    aggregator.add_target("AAPL", "1h~a1~1800000", exchange="stocks", market_type="stock", series_identity=STOCK)
    assert not isinstance(_calculator(aggregator, "1h~a1~1800000", "stocks", STOCK), SessionBucketCalculator)
