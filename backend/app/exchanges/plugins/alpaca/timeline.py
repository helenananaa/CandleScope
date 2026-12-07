"""Where Alpaca's bars sit in time, and when CandleScope can read them.

Intraday bars open on UTC timestamps, as CandleScope's do; only regular-session
bars on the XNYS grid are kept. Daily bars are labelled by Alpaca at New York
midnight and by CandleScope at 00:00 UTC of the trading date (ADR-DATA-002 §7.6).

The free plan cannot query the latest 15 minutes of SIP data, so a bar can be
read once it ended ``SIP_DELAY_MS`` ago. A daily bar also takes extended-hours
volume until 20:00 New York, so it is read only after the following New York
midnight. Alpaca's calendar says so (``available_at_ms``), and the host's
right edges, the requests and the normalizer all go by it.

CandleScope builds 1h, 2h and 4h bars from regular-session 30-minute bars, so
they follow the 9:30 session grid, and 1w and 1M bars from daily bars, so they
carry the trading-date labels of the other stock sources (D7a3). Alpaca's own
hourly bars are cut on the clock hour and take extended-hours trades.
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from functools import lru_cache

from app.data_engine.history.calendar import latest_closed_expected_open_ms
from app.data_engine.history.us_equity_calendar import (
    NEW_YORK,
    UsEquityCalendar,
    uses_trading_dates,
)
from app.data_engine.interval_policy import parse_interval_ms, parse_interval_spec


ALPACA_CALENDAR_ID = "alpaca.us-equity.sip.utc"
SIP_DELAY_MS = 16 * 60_000
HISTORY_START = date(2016, 1, 1)
HISTORY_START_MS = int(datetime.combine(HISTORY_START, time.min, timezone.utc).timestamp() * 1000)
INTRADAY_INTERVALS = ("1m", "5m", "15m", "30m", "1h", "2h", "4h")
DAILY_INTERVALS = ("1d", "1w", "1M")
INTERVALS = (*INTRADAY_INTERVALS, *DAILY_INTERVALS)
# The intervals Alpaca serves as they are.
TIMEFRAMES = {"1m": "1Min", "5m": "5Min", "15m": "15Min", "30m": "30Min", "1d": "1Day"}
# The intervals CandleScope builds, and the interval each is built from.
BUILT_FROM = {"1h": "30m", "2h": "30m", "4h": "30m", "1w": "1d", "1M": "1d"}
# Live from IEX minute bars: 1m–30m (D7b1), 1h–4h (D7b2, on the session grid,
# which the host aggregator follows for session calendars).
LIVE_INTERVALS = ("1m", "5m", "15m", "30m", "1h", "2h", "4h")


def _utc_date(value_ms: int) -> date:
    return datetime.fromtimestamp(int(value_ms) / 1000, tz=timezone.utc).date()


def _utc_midnight_ms(value: date) -> int:
    return int(datetime.combine(value, time.min, timezone.utc).timestamp() * 1000)


def new_york_midnight_ms(value: date) -> int:
    return int(datetime.combine(value, time.min, NEW_YORK).timestamp() * 1000)


class AlpacaSipCalendar(UsEquityCalendar):
    """XNYS sessions (the host calendar) read through the delayed SIP feed."""

    def __init__(self) -> None:
        super().__init__(calendar_id=ALPACA_CALENDAR_ID)

    def spans_intraday_closures(self, interval: str) -> bool:
        """Whether backfill may fetch one window across intraday closures (BackfillScheduler).

        Only the built intraday intervals: they always ask for a full page of
        30-minute bars, which cannot hold only the extended-hours rows that
        the protocol drops, and a page Alpaca cut short without a whole bar
        fails rather than reading as empty. A native interval's page may be
        small (the host's batch or remaining budget), so its windows stay
        within one session.
        """
        return interval in BUILT_FROM and not uses_trading_dates(interval)

    def available_at_ms(self, open_ms: int, interval: str) -> int:
        end_ms = self.bucket_end_ms(open_ms, interval)
        if uses_trading_dates(interval):
            # After the New York midnight that ends the bucket's last date.
            end_ms = new_york_midnight_ms(_utc_date(end_ms - 1) + timedelta(days=1))
        return end_ms + SIP_DELAY_MS


@lru_cache(maxsize=1)
def calendar() -> AlpacaSipCalendar:
    return AlpacaSipCalendar()


def require_interval(interval: str) -> str:
    if interval not in INTERVALS:
        raise ValueError(f"unsupported Alpaca interval: {interval!r}")
    return interval


def base_interval(interval: str) -> str:
    """The interval whose Alpaca bars are fetched for ``interval`` bars."""
    return BUILT_FROM.get(require_interval(interval), interval)


def bucket_open_ms(interval: str, base_open_ms: int) -> int:
    """The open of the built ``interval`` bar that holds the base bar opening at ``base_open_ms``."""
    if uses_trading_dates(interval):
        return parse_interval_spec(interval).floor_ms(int(base_open_ms))
    width_ms = parse_interval_ms(interval)
    open_ms = calendar().last_expected_open(int(base_open_ms) - width_ms + 1, int(base_open_ms), interval)
    if open_ms is None:
        raise ValueError(f"no {interval} bar holds the base bar at {base_open_ms}")
    return open_ms


def last_readable_open_ms(interval: str, now_ms: int) -> int | None:
    """The latest open, in CandleScope's labels, whose bar can be read at ``now_ms``."""
    return latest_closed_expected_open_ms(calendar(), int(now_ms), require_interval(interval))


def is_final(interval: str, open_ms: int, received_at_ms: int) -> bool:
    return calendar().available_at_ms(open_ms, require_interval(interval)) <= int(received_at_ms)


def provider_window(
    interval: str,
    start_ms: int | None,
    end_ms: int | None,
    *,
    now_ms: int,
) -> tuple[int, int] | None:
    """Alpaca's inclusive ``start``/``end`` for the bars labelled in [start_ms, end_ms].

    The end stops at the last readable bar. None when no readable bar can be in range.
    """
    start = HISTORY_START_MS if start_ms is None else max(int(start_ms), HISTORY_START_MS)
    end = last_readable_open_ms(interval, now_ms)
    if end is None:
        return None
    if end_ms is not None:
        end = min(end, int(end_ms))
    if start > end:
        return None
    base = base_interval(interval)
    if base != interval:
        # The base bars of the built bars that open in range.
        sessions = calendar()
        first = sessions.first_expected_open(start, end, interval)
        last = sessions.last_expected_open(start, end, interval)
        if first is None or last is None:
            return None
        start, end = first, sessions.bucket_end_ms(last, interval) - 1
    if base != "1d":
        return start, end
    first = _utc_date(start)
    if _utc_midnight_ms(first) != start:
        first += timedelta(days=1)
    last = _utc_date(end)
    if first > last:
        return None
    return new_york_midnight_ms(first), new_york_midnight_ms(last)


def rfc3339(value_ms: int) -> str:
    stamp = datetime.fromtimestamp(int(value_ms) / 1000, timezone.utc)
    return stamp.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def parse_timestamp_ms(value: object) -> int:
    text = str(value or "").strip()
    if not text:
        raise ValueError("missing Alpaca bar timestamp")
    parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("Alpaca bar timestamp has no offset")
    return int(parsed.timestamp() * 1000)


def bar_open_ms(interval: str, timestamp: object) -> int | None:
    """CandleScope's open for one Alpaca bar, or None when it is not a regular-session bar."""
    if interval not in TIMEFRAMES:
        raise ValueError(f"Alpaca does not serve {interval!r} bars")
    provider_ms = parse_timestamp_ms(timestamp)
    sessions = calendar()
    if interval == "1d":
        local = datetime.fromtimestamp(provider_ms / 1000, tz=timezone.utc).astimezone(NEW_YORK)
        if local.time() != time.min:
            raise ValueError("Alpaca daily bar does not open at New York midnight")
        open_ms = _utc_midnight_ms(local.date())
        return open_ms if sessions.is_trading_date(open_ms) else None
    try:
        expected = sessions.first_expected_open(provider_ms, provider_ms, interval)
    except ValueError:
        # Outside the calendar's schedule.
        return None
    return provider_ms if expected == provider_ms else None


def bar_close_ms(interval: str, open_ms: int) -> int:
    sessions = calendar()
    if require_interval(interval) == "1d":
        end = sessions.cash_session_end_ms(open_ms)
        if end is None:
            raise ValueError("Alpaca daily bar is not on a trading date")
        return end - 1
    return sessions.bucket_end_ms(open_ms, interval) - 1


__all__ = [
    "ALPACA_CALENDAR_ID",
    "AlpacaSipCalendar",
    "BUILT_FROM",
    "DAILY_INTERVALS",
    "HISTORY_START_MS",
    "INTERVALS",
    "INTRADAY_INTERVALS",
    "LIVE_INTERVALS",
    "SIP_DELAY_MS",
    "TIMEFRAMES",
    "bar_close_ms",
    "bar_open_ms",
    "base_interval",
    "bucket_open_ms",
    "calendar",
    "is_final",
    "last_readable_open_ms",
    "new_york_midnight_ms",
    "parse_timestamp_ms",
    "provider_window",
    "rfc3339",
]
