"""
L2: Time Bucket Engine — pure computation of time bucket membership.

Responsibilities:
  * Given a timestamp and target interval, compute which bucket it belongs to
  * Support multiple alignment modes (epoch, midnight, custom)
  * Detect cross-bucket scenarios (input spanning multiple buckets)
  * Provide bucket range queries

This layer is **stateless** and **pure-functional** — no side effects,
no I/O, easy to test and reason about.

Usage::

    engine = TimeBucketEngine(
        interval_ms=5_460_000,   # 91 minutes
        alignment=AlignmentMode.EPOCH,
    )
    bucket = engine.compute_bucket(1672531200000)
    start, end = engine.compute_bucket_range(bucket)

Users can replace the entire engine with a custom ``BucketCalculator``
protocol implementation for exotic bucketing schemes (session-based,
volume-based, etc.).
"""
from __future__ import annotations

import logging

from app.data_engine.interval_policy import parse_interval_spec

from .models import AlignmentMode, BucketCalculator

logger = logging.getLogger("bar_aggregator.L2_TimeBucket")

# UTC midnight anchor: 2000-01-01T00:00:00Z (ms)
_MIDNIGHT_ANCHOR_MS = 946_684_800_000

# Number of ms in one day
_DAY_MS = 86_400_000


class ScheduleBucketCalculator:
    """Adapt the shared versioned interval schedule to the live pipeline."""

    def __init__(self, spec):
        self.spec = spec

    def compute_bucket(self, timestamp_ms):
        return self.spec.floor_ms(timestamp_ms)

    def compute_bucket_range(self, bucket_start_ms):
        return bucket_start_ms, self.spec.next_ms(bucket_start_ms)


class SessionBucketCalculator:
    """Intraday buckets on a session calendar's grid (ADR-DATA-002 D7b2).

    Inside a session a bucket opens at the session open plus whole widths and
    ends at the next such open or at the session's end, as the calendar's
    history bars do: a 9:30 market's 1h bars open at 9:30, 10:30, ... and the
    last one ends at the close. A time outside every session belongs to a gap
    bucket, the UTC grid's bucket cut to the gap, so that no two buckets
    overlap. If the calendar cannot answer (outside its schedule), the UTC
    grid is used.
    """

    # How far to look for the session before and after a gap.
    _GAP_SEARCH_MS = 14 * _DAY_MS
    _MINUTE_MS = 60_000
    _REMEMBERED = 512

    def __init__(self, calendar, interval: str, width_ms: int) -> None:
        if width_ms <= 0:
            raise ValueError(f"width_ms must be positive, got {width_ms}")
        self.calendar = calendar
        self.interval = interval
        self.width_ms = int(width_ms)
        self._ranges: dict[int, int] = {}
        self._last: tuple[int, int] | None = None
        self._failures = 0

    def compute_bucket(self, timestamp_ms: int) -> int:
        at = int(timestamp_ms)
        last = self._last
        if last is not None and last[0] <= at < last[1]:
            return last[0]
        try:
            start, end = self._bucket_for(at)
        except Exception as exc:  # outside the calendar's schedule
            self._failures += 1
            if self._failures == 1:
                logger.warning("Session calendar %s cannot place %d (%s); using the UTC grid",
                               getattr(self.calendar, "calendar_id", "?"), at, exc)
            start = at - at % self.width_ms
            end = start + self.width_ms
        self._remember(start, end)
        return start

    def compute_bucket_range(self, bucket_start_ms: int) -> tuple[int, int]:
        start = int(bucket_start_ms)
        end = self._ranges.get(start)
        if end is None and self.compute_bucket(start) == start:
            end = self._ranges.get(start)
        if end is None:
            # Not a boundary of this grid (a bar stored under another grid).
            try:
                end = int(self.calendar.bucket_end_ms(start, self.interval))
            except Exception:
                end = start + self.width_ms
        return start, end

    def _bucket_for(self, at: int) -> tuple[int, int]:
        calendar, interval = self.calendar, self.interval
        open_ms = calendar.last_expected_open(at - self.width_ms + 1, at, interval)
        if open_ms is not None:
            end = int(calendar.bucket_end_ms(open_ms, interval))
            if at < end:
                return int(open_ms), end
        # Between sessions: the UTC grid's bucket, cut to the gap.
        start = at - at % self.width_ms
        end = start + self.width_ms
        before = calendar.last_expected_open(at - self._GAP_SEARCH_MS, at, "1m")
        if before is not None:
            start = max(start, int(before) + self._MINUTE_MS)
        after = calendar.first_expected_open(at, at + self._GAP_SEARCH_MS, "1m")
        if after is not None:
            end = min(end, int(after))
        return start, end

    def _remember(self, start: int, end: int) -> None:
        self._last = (start, end)
        if start not in self._ranges and len(self._ranges) >= self._REMEMBERED:
            self._ranges.pop(next(iter(self._ranges)))
        self._ranges[start] = end


class TimeBucketEngine:
    """Stateless engine that computes time bucket membership.

    Given an ``interval_ms`` and an ``AlignmentMode``, this engine
    determines which bucket any given timestamp falls into.

    All timestamps and return values are in **milliseconds**.
    """

    def __init__(
        self,
        interval_ms: int,
        alignment: AlignmentMode = AlignmentMode.EPOCH,
        epoch_ms: int = 0,
        custom_calculator: BucketCalculator | None = None,
    ) -> None:
        """
        Args:
            interval_ms:        Bucket width in milliseconds (e.g. 60_000 for 1m)
            alignment:          How bucket boundaries are aligned
            epoch_ms:           Custom alignment epoch (only for CUSTOM mode)
            custom_calculator:  User-provided calculator that overrides all logic
        """
        if interval_ms <= 0:
            raise ValueError(f"interval_ms must be positive, got {interval_ms}")

        self._interval_ms = interval_ms
        self._alignment = alignment
        self._epoch_ms = epoch_ms
        self._custom_calculator = custom_calculator

        # Pre-compute the alignment anchor based on mode
        self._anchor_ms = self._resolve_anchor()

    # ── Public API ───────────────────────────────────────────

    @property
    def interval_ms(self) -> int:
        """The bucket width in milliseconds."""
        return self._interval_ms

    @property
    def alignment(self) -> AlignmentMode:
        """The current alignment mode."""
        return self._alignment

    def compute_bucket(self, open_time_ms: int) -> int:
        """Compute the bucket_start_ms for a given timestamp.

        Args:
            open_time_ms: The timestamp (ms) to classify

        Returns:
            The start time (ms) of the bucket this timestamp belongs to

        Examples::

            # 1m interval, epoch-aligned
            engine = TimeBucketEngine(60_000)
            engine.compute_bucket(1672531230000)  # → 1672531200000

            # 91m interval
            engine = TimeBucketEngine(5_460_000)
            engine.compute_bucket(1672531200000)  # → bucket start
        """
        if self._custom_calculator is not None:
            return self._custom_calculator.compute_bucket(open_time_ms)

        # Offset from anchor, then floor-divide to bucket boundary
        offset = open_time_ms - self._anchor_ms
        bucket_index = offset // self._interval_ms
        return self._anchor_ms + bucket_index * self._interval_ms

    def compute_bucket_range(self, bucket_start_ms: int) -> tuple[int, int]:
        """Return (bucket_start_ms, bucket_end_ms) for a given bucket.

        ``bucket_end_ms`` is **exclusive** (i.e. the start of the next bucket).

        Args:
            bucket_start_ms: The start time of the bucket

        Returns:
            Tuple of (start_ms, end_ms_exclusive)
        """
        if self._custom_calculator is not None:
            return self._custom_calculator.compute_bucket_range(bucket_start_ms)

        return (bucket_start_ms, bucket_start_ms + self._interval_ms)

    def is_in_bucket(self, time_ms: int, bucket_start_ms: int) -> bool:
        """Check if a timestamp falls within a specific bucket.

        Args:
            time_ms:         The timestamp to check
            bucket_start_ms: The bucket to check against

        Returns:
            True if time_ms is in [bucket_start_ms, bucket_end_ms)
        """
        start, end = self.compute_bucket_range(bucket_start_ms)
        return start <= time_ms < end

    def next_bucket(self, bucket_start_ms: int) -> int:
        """Return the start of the next bucket after the given one."""
        if self._custom_calculator is not None:
            _, end = self._custom_calculator.compute_bucket_range(bucket_start_ms)
            return end
        return bucket_start_ms + self._interval_ms

    def prev_bucket(self, bucket_start_ms: int) -> int:
        """Return the start of the previous bucket before the given one."""
        if self._custom_calculator is not None:
            # For custom calculators, compute by going back one interval
            return self.compute_bucket(bucket_start_ms - 1)
        return bucket_start_ms - self._interval_ms

    def buckets_between(self, start_ms: int, end_ms: int) -> list[int]:
        """Return all bucket_start_ms values between start_ms and end_ms.

        Useful for backfill scenarios where you need to know all buckets
        in a time range.

        Args:
            start_ms: Start of the range (inclusive)
            end_ms:   End of the range (inclusive)

        Returns:
            Sorted list of bucket_start_ms values
        """
        first_bucket = self.compute_bucket(start_ms)
        result: list[int] = []
        current = first_bucket
        while current <= end_ms:
            result.append(current)
            current = self.next_bucket(current)
        return result

    def is_last_component(
        self,
        input_open_time_ms: int,
        input_close_time_ms: int,
        bucket_start_ms: int,
    ) -> bool:
        """Check if a source bar is the LAST component of a bucket.

        Used by CompositeCloseFinalizer to determine if a custom-interval
        bar should be closed when the last component bar's is_closed=True.

        A source bar is the "last component" if its close_time_ms is ≥
        bucket_end_ms - 1 (allowing for the typical ms offset in close times).

        Args:
            input_open_time_ms:  Open time of the source bar
            input_close_time_ms: Close time of the source bar
            bucket_start_ms:     The bucket being checked

        Returns:
            True if this is the last component of the bucket
        """
        _, bucket_end_ms = self.compute_bucket_range(bucket_start_ms)
        # Close time is usually bucket_end - 1 (inclusive convention)
        # So we check if close_time >= bucket_end - 1
        return input_close_time_ms >= bucket_end_ms - 1

    def snapshot(self) -> dict:
        """Return a JSON-serializable snapshot of engine configuration."""
        return {
            "engine": "TimeBucketEngine",
            "interval_ms": self._interval_ms,
            "alignment": self._alignment.value,
            "epoch_ms": self._epoch_ms,
            "anchor_ms": self._anchor_ms,
            "has_custom_calculator": self._custom_calculator is not None,
        }

    # ── Internal ─────────────────────────────────────────────

    def _resolve_anchor(self) -> int:
        """Determine the alignment anchor point based on mode."""
        if self._alignment == AlignmentMode.EPOCH:
            return 0
        if self._alignment == AlignmentMode.MIDNIGHT:
            return _MIDNIGHT_ANCHOR_MS
        if self._alignment == AlignmentMode.MARKET:
            # For crypto markets that trade 24/7, MARKET ≈ MIDNIGHT.
            # For traditional markets, this could be exchange open time.
            # Users can override via CUSTOM mode or BucketCalculator.
            return _MIDNIGHT_ANCHOR_MS
        if self._alignment == AlignmentMode.CUSTOM:
            return self._epoch_ms
        if self._alignment == AlignmentMode.NONE:
            return 0
        return 0


# ═══════════════════════════════════════════════════════════════
#  MonthlyBucketCalculator — calendar-month alignment for 1M
# ═══════════════════════════════════════════════════════════════


class MonthlyBucketCalculator:
    """BucketCalculator that aligns buckets to calendar month boundaries.

    Unlike fixed-duration bucketing (30 days = 2,592,000,000 ms), this
    calculator aligns to the 1st of each month at 00:00:00 UTC.

    Supports arbitrary multi-month buckets from the shared 1970 absolute-month
    anchor.  This remains year-aligned for common divisors such as 2M/3M/6M,
    while 5M/7M/13M stay continuous across year boundaries.

    This matches Binance's native 1M kline semantics where each monthly
    candle starts at the beginning of the calendar month.

    Implements the ``BucketCalculator`` protocol.

    Args:
        months: Number of calendar months per bucket (default 1).
    """

    def __init__(self, months: int = 1) -> None:
        if months <= 0:
            raise ValueError(f"months must be positive, got {months}")
        self._months = months
        spec = parse_interval_spec(f"{months}M")
        if spec is None:  # pragma: no cover - guarded by months validation
            raise ValueError(f"invalid calendar-month interval: {months}M")
        self._spec = spec

    def compute_bucket(self, open_time_ms: int) -> int:
        """Return the start of the calendar-month bucket (UTC) containing open_time_ms.

        Multi-month buckets use the shared absolute-month anchor.
        """
        return self._spec.floor_ms(int(open_time_ms))

    def compute_bucket_range(self, bucket_start_ms: int) -> tuple[int, int]:
        """Return (bucket_start_ms, next_bucket_start_ms) for the given bucket."""
        start_ms = self._spec.floor_ms(int(bucket_start_ms))
        return (start_ms, self._spec.next_ms(start_ms))


# ═══════════════════════════════════════════════════════════════
#  WeeklyBucketCalculator — Monday-aligned bucketing for Nw
# ═══════════════════════════════════════════════════════════════

# Unix epoch (1970-01-01) is a Thursday.
# The first Monday after epoch is 1970-01-05 = 4 * 86400 * 1000 ms.
_MONDAY_EPOCH_MS = 4 * 86_400_000  # 345_600_000


class WeeklyBucketCalculator:
    """BucketCalculator that aligns weekly buckets to Monday 00:00 UTC.

    Ensures weekly candle boundaries match the standard financial and
    crypto convention (Binance 1w candles start on Monday 00:00 UTC).

    Supports multi-week buckets (e.g. '2w', '3w') by aligning to every
    Nth Monday starting from 1970-01-05 (the first Monday after epoch).

    Implements the ``BucketCalculator`` protocol.

    Args:
        weeks: Number of weeks per bucket (default 1).
    """

    def __init__(self, weeks: int = 1) -> None:
        if weeks <= 0:
            raise ValueError(f"weeks must be positive, got {weeks}")
        self._weeks = weeks
        self._bucket_ms = weeks * 7 * 86_400_000  # bucket width in ms

    def compute_bucket(self, open_time_ms: int) -> int:
        """Return the Monday-aligned bucket start (UTC ms) for the timestamp."""
        offset = open_time_ms - _MONDAY_EPOCH_MS
        bucket_index = offset // self._bucket_ms
        return _MONDAY_EPOCH_MS + bucket_index * self._bucket_ms

    def compute_bucket_range(self, bucket_start_ms: int) -> tuple[int, int]:
        """Return (bucket_start_ms, next_bucket_start_ms)."""
        return (bucket_start_ms, bucket_start_ms + self._bucket_ms)
