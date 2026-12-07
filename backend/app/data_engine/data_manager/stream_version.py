"""Bounded, full-series snapshot/stream watermarks (wire protocol v1).

Sequence counts accepted publication attempts; barrier counts non-replaceable
facts. Forming updates may be coalesced, but a lost close/correction cannot be
hidden by a later forming update. This is a delivery clock, not source rank.
"""
from __future__ import annotations

from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import asdict, dataclass
import threading
from typing import Any, Callable
import uuid

from app.data_engine.history.calendar import latest_closed_expected_open_ms
from app.data_engine.interval_policy import parse_interval_spec
from .models import DataEvent, DataEventType, SeriesKey


# The series' trading calendar (``TradingCalendar``), or None when unknown.
CalendarResolver = Callable[[SeriesKey], Any]


# How late a delayed source may deliver a bar it can read before clients
# treat the missing close as a gap (the SIP correction, ADR-DATA-002 D7b1).
DELAYED_CLOSE_GRACE_MS = 120_000


def _previous_session_open_ms(calendar: Any, event: DataEvent, start: int) -> int | None:
    """The calendar open before ``start`` that clients may expect closed; None proves nothing.

    A bar off the calendar's grid (an out-of-session row) gets no predecessor.
    A closed bar names its calendar predecessor: coverage extends with it.
    A forming bar tells clients which closed bar they should already hold. On
    a delayed source (a calendar with ``available_at_ms``, Alpaca's IEX bars
    final only once SIP can be read) that is the newest open readable a grace
    period ago, so a correction that stalls shows as a gap.
    """
    interval = event.key.interval
    try:
        if calendar.first_expected_open(start, start, interval) != start:
            return None
        previous = calendar.previous_expected_open(start, interval)
        if previous is None or int(previous) >= start:
            return None
        previous = int(previous)
        available_at = getattr(calendar, "available_at_ms", None)
        # Browsers read a bar as closed from its event type (stream_klines.py).
        forming = event.event_type in (DataEventType.BAR_CREATED, DataEventType.BAR_UPDATED)
        if forming and callable(available_at):
            delivered_by = event.timestamp_ms - DELAYED_CLOSE_GRACE_MS
            lag = int(available_at(previous, interval)) - previous
            if previous + lag > delivered_by:
                # Start where a bar with the same lag became readable, not one open at a time.
                previous = latest_closed_expected_open_ms(calendar, delivered_by, interval, delivered_by - lag)
    except ValueError:
        # Outside the calendar's known schedule.
        return None
    return None if previous is None else int(previous)


@dataclass
class _Cursor:
    generation: int
    sequence: int = 0
    barrier: int = 0
    pending: int = 0
    observed_at_ms: int = 0
    corrections: int = 0


class StreamVersionClock:
    def __init__(self, capacity: int = 4096) -> None:
        self.epoch = uuid.uuid4().hex
        self._capacity = max(1, capacity)
        self._generation = 0
        self._entries: OrderedDict[SeriesKey, _Cursor] = OrderedDict()
        self._mutations: dict[SeriesKey, int] = {}
        self._lock = threading.RLock()
        self._calendar_for: CalendarResolver | None = None

    def set_calendar_resolver(self, resolver: CalendarResolver | None) -> None:
        """Where a session series' previous expected open comes from."""
        self._calendar_for = resolver

    def _previous_open_ms(self, event: DataEvent, start: int) -> int | None:
        """The backend calendar's predecessor of a bar, which clients use as coverage proof."""
        key = event.key
        spec = parse_interval_spec(key.interval)
        if spec is None:
            return None
        if key.asset_class == "crypto" and key.session_variant == "continuous":
            return spec.previous_ms(start)
        resolver = self._calendar_for
        calendar = resolver(key) if resolver is not None else None
        if calendar is None:
            return None
        # Closures, holidays and early closes come from the series' calendar.
        return _previous_session_open_ms(calendar, event, start)

    def _entry(self, key: SeriesKey) -> _Cursor:
        cursor = self._entries.get(key)
        if cursor is None:
            self._generation += 1
            cursor = _Cursor(self._generation)
            self._entries[key] = cursor
        self._entries.move_to_end(key)
        while len(self._entries) > self._capacity:
            self._entries.popitem(last=False)
        return cursor

    def invalidate(self, key: SeriesKey) -> None:
        with self._lock:
            self._entries.pop(key, None)

    def clear(self) -> None:
        with self._lock:
            self.epoch = uuid.uuid4().hex
            self._entries.clear()

    @contextmanager
    def durable_publication(self, key: SeriesKey):
        # SQLite becomes readable before its event is accepted by the bus.
        # Keep this fence separate from the evictable delivery cursor.
        with self._lock:
            self._mutations[key] = self._mutations.get(key, 0) + 1
        try:
            yield
        except BaseException:
            # The commit may have succeeded before publication failed. Force
            # a new generation rather than certifying new rows under the old one.
            self.invalidate(key)
            raise
        finally:
            with self._lock:
                remaining = self._mutations[key] - 1
                if remaining:
                    self._mutations[key] = remaining
                else:
                    del self._mutations[key]

    def snapshot(self, key: SeriesKey) -> dict:
        with self._lock:
            cursor = self._entry(key)
            return {"protocol": 1, "epoch": self.epoch,
                    "generation": cursor.generation, "sequence": cursor.sequence,
                    "barrier": cursor.barrier, "series": asdict(key),
                    "observed_at_ms": cursor.observed_at_ms,
                    "stable": cursor.pending == 0 and key not in self._mutations}

    def begin(self, event: DataEvent) -> tuple[SeriesKey, _Cursor] | None:
        if event.event_type not in {
            DataEventType.BAR_CREATED, DataEventType.BAR_UPDATED,
            DataEventType.BAR_CLOSED, DataEventType.BAR_AMENDED,
            DataEventType.BACKFILL_COMPLETED,
            DataEventType.SOURCE_GAP, DataEventType.SOURCE_GAP_RESOLVED,
        }:
            return None
        # The calendar lookup reads plugin capabilities: keep it outside the lock.
        previous = (self._previous_open_ms(event, int(event.bar.time * 1000))
                    if event.bar is not None else None)
        with self._lock:
            cursor = self._entry(event.key)
            cursor.sequence += 1
            if event.event_type != DataEventType.BAR_UPDATED:
                cursor.barrier += 1
            cursor.pending += 1
            if event.event_type == DataEventType.BAR_AMENDED:
                cursor.corrections += 1
            # Backfill content is fenced by canonical SQLite writes, not the
            # number of duplicate/chunk completion notifications. AMENDED also
            # covers the explicitly supported cache-only manual input path.
            if event.bar is not None:
                cursor.observed_at_ms = event.timestamp_ms
            version = self.snapshot(event.key)
            version.pop("stable")
            event.detail = {**event.detail, "stream_version": version}
            if event.bar is not None:
                start = int(event.bar.time * 1000)
                event.detail["affected_range"] = {"from_ms": start, "to_ms": start}
                event.detail["previous_open_ms"] = previous
            else:
                detail = event.detail
                start = detail.get("range_start_ms", detail.get("request_start_ms"))
                end = detail.get("range_end_ms", detail.get("request_end_ms"))
                if start is None and isinstance(detail.get("earliest"), (int, float)):
                    start = int(detail["earliest"] * 1000)
                if end is None and isinstance(detail.get("latest"), (int, float)):
                    end = int(detail["latest"] * 1000)
                event.detail["affected_range"] = {"from_ms": start, "to_ms": end}
                if start is not None and end is not None:
                    event.detail.setdefault("range_start_ms", start)
                    event.detail.setdefault("range_end_ms", end)
            return event.key, cursor

    def finish(self, ticket: tuple[SeriesKey, _Cursor] | None) -> None:
        if ticket is not None:
            with self._lock:
                ticket[1].pending -= 1

    def finish_snapshot(self, key: SeriesKey, before: dict, *, final_only: bool = False) -> dict:
        after = self.snapshot(key)
        same_barrier = all(before[name] == after[name] for name in ("epoch", "generation", "barrier"))
        stable = before["stable"] and after["stable"] and same_barrier and (final_only or before == after)
        return {**before, "stable": stable}

    def correction_cursor(self, key: SeriesKey) -> tuple[str, int, int]:
        """Internal correction fence; ordinary forming/appends do not reset it."""
        with self._lock:
            cursor = self._entry(key)
            return self.epoch,cursor.generation,cursor.corrections

    @contextmanager
    def correction_guard(self, key: SeriesKey, expected):
        with self._lock:
            if self.correction_cursor(key) != expected:
                from app.data_engine.storage.revisions import StaleAcquisition
                raise StaleAcquisition('source correction delivery changed during acquisition')
            yield
