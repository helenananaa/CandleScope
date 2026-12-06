"""US equities on NYSE trading days (ADR-DATA-002 D7a1).

Intraday bars follow XNYS regular sessions: 09:30-16:00 New York, with the
early closes and holidays of ``exchange_calendars`` XNYS. Daily, weekly and
monthly bars follow XNYS trading dates and open at 00:00 UTC of the date, as
imported exchange-date data does (D2e, D2i).

A provider registers this calendar under its own id (Alpaca:
``alpaca.us-equity.sip.utc``). The XNYS schedule helpers here are shared with
Twelve Data's own US-equity calendar, which keeps its provider calendar ids.
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from functools import lru_cache
from zoneinfo import ZoneInfo

from app.data_engine.history.calendar import SessionCalendar
from app.data_engine.history.exchange_date_calendar import ExchangeDateCalendar
from app.data_engine.interval_policy import (
    compute_bucket_end_ms,
    is_monthly_interval,
    parse_interval_ms,
)


NEW_YORK = ZoneInfo("America/New_York")
SCHEDULE_START = date(2000, 1, 1)
SCHEDULE_END = date(2045, 12, 31)
REGULAR_US_SESSION = ((time(9, 30), time(16, 0)),)
INTRADAY_START_MS = int(datetime.combine(SCHEDULE_START, time.min, NEW_YORK).timestamp() * 1000)
_DAY_MS = 86_400_000

SessionWindows = tuple[tuple[time, time], ...]


def _local_time(value: object) -> time:
    timestamp = value.to_pydatetime()  # pandas Timestamp from exchange_calendars
    if timestamp.tzinfo is None:
        raise ValueError("exchange calendar timestamp must be timezone-aware")
    return timestamp.astimezone(NEW_YORK).time().replace(tzinfo=None)


@lru_cache(maxsize=1)
def xnys_schedule() -> tuple[dict[date, SessionWindows], tuple[date, ...], tuple[date, ...]]:
    """XNYS from ``SCHEDULE_START`` to ``SCHEDULE_END``.

    Returns the session windows of dates that differ from the regular session
    (early closes), the weekday holidays, and every trading date.
    """
    import exchange_calendars as xcals
    import pandas as pd

    calendar = xcals.get_calendar(
        "XNYS",
        start=SCHEDULE_START.isoformat(),
        end=SCHEDULE_END.isoformat(),
        side="left",
    )
    rows = {index.date(): row for index, row in calendar.schedule.iterrows()}
    overrides: dict[date, SessionWindows] = {}
    holidays: list[date] = []
    current = SCHEDULE_START
    while current <= SCHEDULE_END:
        if current.weekday() < 5:
            row = rows.get(current)
            if row is None:
                holidays.append(current)
            else:
                windows: list[tuple[time, time]] = []
                open_time = _local_time(row["open"])
                close_time = _local_time(row["close"])
                break_start = row.get("break_start")
                break_end = row.get("break_end")
                if break_start is not None and bool(pd.isna(break_start)):
                    break_start = None
                if break_end is not None and bool(pd.isna(break_end)):
                    break_end = None
                if break_start is not None and break_end is not None:
                    windows.append((open_time, _local_time(break_start)))
                    windows.append((_local_time(break_end), close_time))
                else:
                    windows.append((open_time, close_time))
                normalised = tuple(windows)
                if normalised != REGULAR_US_SESSION:
                    overrides[current] = normalised
        current += timedelta(days=1)
    return overrides, tuple(holidays), tuple(sorted(rows))


def clip_intraday_range(start_ms: int, end_ms: int) -> tuple[int, int] | None:
    start_date = datetime.fromtimestamp(int(start_ms) / 1000, tz=timezone.utc).astimezone(NEW_YORK).date()
    end_date = datetime.fromtimestamp(int(end_ms) / 1000, tz=timezone.utc).astimezone(NEW_YORK).date()
    if end_date < SCHEDULE_START or start_date > SCHEDULE_END:
        return None
    clipped_start = int(start_ms)
    clipped_end = int(end_ms)
    if start_date < SCHEDULE_START:
        clipped_start = INTRADAY_START_MS
    if end_date > SCHEDULE_END:
        clipped_end = int(
            datetime(
                SCHEDULE_END.year, SCHEDULE_END.month, SCHEDULE_END.day, 23, 59, 59,
                tzinfo=NEW_YORK,
            ).astimezone(timezone.utc).timestamp()
            * 1000
        )
    if clipped_start > clipped_end:
        return None
    return clipped_start, clipped_end


def require_intraday_schedule(start_ms: int, end_ms: int, *, label: str = "US-equity") -> None:
    if int(start_ms) > int(end_ms):
        # Empty, as on every other calendar: the range after a stored edge
        # that already reaches the live edge. Clipping would report it as
        # outside the schedule.
        return
    clipped = clip_intraday_range(start_ms, end_ms)
    if clipped is None or clipped != (int(start_ms), int(end_ms)):
        raise ValueError(
            f"{label} intraday calendar is available only "
            f"from {SCHEDULE_START.isoformat()} through {SCHEDULE_END.isoformat()}"
        )


def uses_trading_dates(interval: str) -> bool:
    """Daily and coarser bars are labelled by date, not by session time."""
    width_ms = parse_interval_ms(interval)
    return is_monthly_interval(interval) or (width_ms is not None and width_ms >= _DAY_MS)


class UsEquityCalendar(SessionCalendar):
    """XNYS regular sessions intraday, XNYS trading dates daily and coarser."""

    # A provider serves no daily or coarser row dated on a date this calendar
    # marks closed, so backfill may fetch one window across such closures
    # (BackfillScheduler._session_windows). Intraday closures do not qualify:
    # providers return extended-hours or 24x5 rows there.
    closed_dates_have_no_rows = True

    def __init__(self, *, calendar_id: str) -> None:
        import exchange_calendars as xcals

        overrides, holidays, sessions = xnys_schedule()
        super().__init__(
            calendar_id=calendar_id,
            timezone_name="America/New_York",
            weekly_sessions={weekday: REGULAR_US_SESSION for weekday in range(5)},
            overrides=overrides,
            holidays=holidays,
        )
        self._dates = ExchangeDateCalendar(
            calendar_id=f"{calendar_id}.dates",
            sessions=sessions,
            known_through=SCHEDULE_END,
            source=f"exchange_calendars {xcals.__version__} XNYS",
        )

    def expected_opens(self, start_ms: int, end_ms: int, interval: str):
        if uses_trading_dates(interval):
            return self._dates.expected_opens(start_ms, end_ms, interval)
        require_intraday_schedule(start_ms, end_ms)
        return super().expected_opens(start_ms, end_ms, interval)

    # Intraday opens are the plain session grid, so one boundary is found
    # without emitting every minute of a ten-year neighbour search.
    def first_expected_open(self, start_ms: int, end_ms: int, interval: str) -> int | None:
        if uses_trading_dates(interval):
            return self._dates.first_expected_open(start_ms, end_ms, interval)
        require_intraday_schedule(start_ms, end_ms)
        return self._first_grid_open(start_ms, end_ms, interval)

    def last_expected_open(self, start_ms: int, end_ms: int, interval: str) -> int | None:
        if uses_trading_dates(interval):
            return self._dates.last_expected_open(start_ms, end_ms, interval)
        require_intraday_schedule(start_ms, end_ms)
        return self._last_grid_open(start_ms, end_ms, interval)

    def next_expected_open(self, open_ms: int, interval: str) -> int | None:
        if uses_trading_dates(interval):
            return self._dates.next_expected_open(open_ms, interval)
        return super().next_expected_open(open_ms, interval)

    def previous_expected_open(self, open_ms: int, interval: str) -> int | None:
        if uses_trading_dates(interval):
            return self._dates.previous_expected_open(open_ms, interval)
        return super().previous_expected_open(open_ms, interval)

    def open_segments(self, start_ms: int, end_ms: int, interval: str):
        if uses_trading_dates(interval):
            return self._dates.open_segments(start_ms, end_ms, interval)
        return super().open_segments(start_ms, end_ms, interval)

    def schedule_start_ms(self, interval: str) -> int:
        return 0 if uses_trading_dates(interval) else INTRADAY_START_MS

    def bucket_end_ms(self, open_ms: int, interval: str) -> int:
        if uses_trading_dates(interval):
            return self._dates.bucket_end_ms(open_ms, interval)
        open_date = datetime.fromtimestamp(int(open_ms) / 1000, tz=timezone.utc).astimezone(NEW_YORK).date()
        if open_date < SCHEDULE_START or open_date > SCHEDULE_END:
            width_ms = parse_interval_ms(interval)
            if width_ms is None:
                return super().bucket_end_ms(open_ms, interval)
            return compute_bucket_end_ms(int(open_ms), width_ms, interval=interval)
        return super().bucket_end_ms(open_ms, interval)

    def is_trading_date(self, open_ms: int) -> bool:
        """Whether ``open_ms`` is 00:00 UTC of an XNYS trading date."""
        return self._dates.is_session_open(open_ms, "1d")

    def cash_session_end_ms(self, open_ms: int) -> int | None:
        """The exclusive UTC end of the regular session on a daily bar's date.

        Daily bars open at 00:00 UTC of their trading date, so the session is
        looked up by that UTC date, not by the New York date of the timestamp.
        """
        open_date = datetime.fromtimestamp(int(open_ms) / 1000, tz=timezone.utc).date()
        windows = self._windows_for_date(open_date)
        if not windows:
            return None
        last = windows[-1]
        end_date = open_date + timedelta(days=1) if last.crosses_midnight else open_date
        return self._to_utc_ms(end_date, last.end)


__all__ = [
    "INTRADAY_START_MS",
    "NEW_YORK",
    "REGULAR_US_SESSION",
    "SCHEDULE_END",
    "SCHEDULE_START",
    "UsEquityCalendar",
    "clip_intraday_range",
    "require_intraday_schedule",
    "uses_trading_dates",
    "xnys_schedule",
]
