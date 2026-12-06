from __future__ import annotations

from datetime import datetime, timedelta, timezone

from app.data_engine.history import AlwaysOpenCalendar, SessionCalendar
from app.data_engine.history.us_equity_calendar import (
    INTRADAY_START_MS as _INTRADAY_START_MS,
    NEW_YORK as _NEW_YORK,
    REGULAR_US_SESSION as _REGULAR_US_SESSION,
    SCHEDULE_END as _SCHEDULE_END,
    SCHEDULE_START as _SCHEDULE_START,
    require_intraday_schedule,
    uses_trading_dates,
    xnys_schedule,
)
from app.data_engine.interval_policy import (
    compute_bucket_end_ms,
    is_monthly_interval,
    parse_interval_ms,
)


class TwelveDataProviderDateCalendar(SessionCalendar):
    """Weekday provider dates whose monthly bars retain month-start labels."""

    _calendar_grid = AlwaysOpenCalendar()

    def expected_opens(self, start_ms: int, end_ms: int, interval: str):
        if is_monthly_interval(interval):
            return self._calendar_grid.expected_opens(start_ms, end_ms, interval)
        return super().expected_opens(start_ms, end_ms, interval)

    # Other than monthly, opens are the plain session grid, so one boundary is
    # found without emitting every open of a ten-year neighbour search.
    def first_expected_open(self, start_ms: int, end_ms: int, interval: str) -> int | None:
        if is_monthly_interval(interval):
            return self._calendar_grid.first_expected_open(start_ms, end_ms, interval)
        return self._first_grid_open(start_ms, end_ms, interval)

    def last_expected_open(self, start_ms: int, end_ms: int, interval: str) -> int | None:
        if is_monthly_interval(interval):
            return self._calendar_grid.last_expected_open(start_ms, end_ms, interval)
        return self._last_grid_open(start_ms, end_ms, interval)


class TwelveDataUsEquityCalendar(SessionCalendar):
    """XNYS intraday sessions combined with Twelve Data's coarse date labels.

    Twelve Data returns intraday US-equity bars on exchange sessions but labels
    daily and coarser rows with provider calendar dates.  One hybrid calendar
    keeps both contracts behind the single capability calendar id.
    """

    # Not ``closed_dates_have_no_rows``: daily and coarser rows follow a weekday
    # provider-date grid shared by every Twelve Data venue. It expects rows on
    # exchange holidays, which the provider leaves empty, and a venue that
    # trades on Sunday returns rows on dates it marks closed. Backfill keeps
    # one window per run of weekdays (BackfillScheduler._session_windows).

    def __init__(self, *, calendar_id: str) -> None:
        overrides, holidays, _sessions = xnys_schedule()
        super().__init__(
            calendar_id=calendar_id,
            timezone_name="America/New_York",
            weekly_sessions={weekday: _REGULAR_US_SESSION for weekday in range(5)},
            overrides=overrides,
            holidays=holidays,
        )
        self._provider_dates = TwelveDataProviderDateCalendar(
            calendar_id=f"{calendar_id}.provider-dates",
            timezone_name="UTC",
            weekly_sessions={
                weekday: (("00:00", "23:59:59"),)
                for weekday in range(5)
            },
        )

    @staticmethod
    def _uses_provider_dates(interval: str) -> bool:
        return uses_trading_dates(interval)

    def expected_opens(self, start_ms: int, end_ms: int, interval: str):
        if self._uses_provider_dates(interval):
            return self._provider_dates.expected_opens(start_ms, end_ms, interval)
        _require_intraday_schedule(start_ms, end_ms)
        return super().expected_opens(start_ms, end_ms, interval)

    # Intraday opens are the plain session grid, so one boundary is found
    # without emitting every minute of a ten-year neighbour search.
    def first_expected_open(self, start_ms: int, end_ms: int, interval: str) -> int | None:
        if self._uses_provider_dates(interval):
            return self._provider_dates.first_expected_open(start_ms, end_ms, interval)
        _require_intraday_schedule(start_ms, end_ms)
        return self._first_grid_open(start_ms, end_ms, interval)

    def last_expected_open(self, start_ms: int, end_ms: int, interval: str) -> int | None:
        if self._uses_provider_dates(interval):
            return self._provider_dates.last_expected_open(start_ms, end_ms, interval)
        _require_intraday_schedule(start_ms, end_ms)
        return self._last_grid_open(start_ms, end_ms, interval)

    def schedule_start_ms(self, interval: str) -> int:
        return 0 if self._uses_provider_dates(interval) else _INTRADAY_START_MS

    def bucket_end_ms(self, open_ms: int, interval: str) -> int:
        if self._uses_provider_dates(interval):
            return self._provider_dates.bucket_end_ms(open_ms, interval)
        open_date = datetime.fromtimestamp(
            int(open_ms) / 1000,
            tz=timezone.utc,
        ).astimezone(_NEW_YORK).date()
        if open_date < _SCHEDULE_START or open_date > _SCHEDULE_END:
            width_ms = parse_interval_ms(interval)
            if width_ms is None:
                return super().bucket_end_ms(open_ms, interval)
            return compute_bucket_end_ms(int(open_ms), width_ms, interval=interval)
        return super().bucket_end_ms(open_ms, interval)

    def cash_session_end_ms(self, open_ms: int) -> int | None:
        """Return the exclusive UTC end of the cash session for a provider date.

        Daily Twelve Data rows are labeled at UTC midnight of the venue
        calendar date, so the session lookup must use that UTC date rather
        than the New York civil date of the timestamp.
        """
        open_date = datetime.fromtimestamp(
            int(open_ms) / 1000,
            tz=timezone.utc,
        ).date()
        windows = self._windows_for_date(open_date)
        if not windows:
            return None
        last = windows[-1]
        end_date = open_date + timedelta(days=1) if last.crosses_midnight else open_date
        return self._to_utc_ms(end_date, last.end)


def _require_intraday_schedule(start_ms: int, end_ms: int) -> None:
    require_intraday_schedule(start_ms, end_ms, label="Twelve Data US-equity")


def build_provider_date_calendar(*, calendar_id: str) -> TwelveDataProviderDateCalendar:
    return TwelveDataProviderDateCalendar(
        calendar_id=calendar_id,
        timezone_name="UTC",
        weekly_sessions={
            weekday: (("00:00", "23:59:59"),)
            for weekday in range(5)
        },
    )


__all__ = [
    "TwelveDataProviderDateCalendar",
    "TwelveDataUsEquityCalendar",
    "build_provider_date_calendar",
]
