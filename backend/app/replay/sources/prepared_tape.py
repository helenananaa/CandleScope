"""Command-local validated tape blocks sharing immutable reader pages only."""

import asyncio
import logging
import time
from bisect import bisect_right
from contextlib import contextmanager
from dataclasses import dataclass
from operator import itemgetter
from threading import Event

from ..errors import ReplayDomainError
from .trade_source import PendingTradePage, TradeReplaySource, trade_read_worker
from .trade_reader import _ResidentTrades, _TRADE_FIELDS


logger = logging.getLogger(__name__)

# A mark window produces one or two actor phases, as the run's review rule
# says. Bound both the number of staged snapshots and the estimated number of
# trades, even on a very fast machine. The size bound below still assumes two.
MAX_MARK_WINDOWS = 8
_MAX_CANDIDATES = 96
_PLAN_TRADES = 9216
_TARGET_BATCH_SECONDS = 0.30
# Once SQLite starts a batch, a pause must await its commit or rollback.
# Track this non-interruptible segment separately from candidate preparation.
_TARGET_WRITE_SECONDS = 0.090


class TapeReadAhead:
    """Stagger page crossings across one ordered advance, one reader at a time."""

    def __init__(self):
        self._active: asyncio.Task[None] | None = None
        self._decode_ready = Event()
        self._decode_ready.set()
        self.window_limit = 3
        self._plans = {}

    def take_plans(self):
        plans, self._plans = self._plans, {}
        return plans

    @contextmanager
    def risk_window(self):
        """The serialized writer never waits for speculative page decoding."""
        self._decode_ready.clear()
        try:
            yield
        finally:
            self._decode_ready.set()

    async def drain(self):
        self._plans.clear()
        active = self._active
        if active is None:
            return
        try:
            # Another cursor may already be awaiting this exact page. A
            # cancelled advance must not cancel the actor's demand read.
            await asyncio.shield(active)
        except asyncio.CancelledError:
            await asyncio.gather(active, return_exceptions=True)
            raise
        finally:
            self._active = None

    def schedule(self, service, slices, through):
        if self._active is not None:
            if not self._active.done():
                return
            self._active.result()
            self._active = None
        # Prioritize the nearest page end in virtual time. Trade densities
        # differ across markets, and a short jump may not cross any page.
        candidates = []
        for sid, part in slices.items():
            end = part.end
            remaining = end.buffered_count
            if (end._loaded_exhausted or end._prefetched is not None
                    or not 0 < remaining <= min(8192, end._reader.page_rows // 2)):
                continue
            last = end._page[-1].trade_time_ms + end._time_offset_ms
            if last <= through:
                candidates.append((last, sid, end))
        if not candidates:
            return
        _, sid, end = min(candidates)
        # Only the unpublished endpoint gets the slot. A rollback restores
        # the original source without it. The worker never touches an actor.
        source = end.fork()
        pending = PendingTradePage()
        end._prefetched = pending
        self._active = pending.task = asyncio.create_task(self._read(service, sid, source, pending))

    async def _read(self, service, sid, source, pending):
        try:
            async with service._lease_handle(sid):
                pending.page = await trade_read_worker(
                    "trade_read_ahead", lambda: source._read_page(read_ahead=True, decode_ready=self._decode_ready)
                )
        except ReplayDomainError as error:
            # An unread future page must not reject an earlier valid batch.
            # Keep the empty slot until demand so a broken page is not polled
            # on every mark. On demand prepare_page retries the strict read.
            logger.debug("Trade page read-ahead deferred to demand (%s)", error.code.value)
        finally:
            pending.task = None


@dataclass(frozen=True)
class PreparedTapeSlice:
    trades: tuple | _ResidentTrades
    start: TradeReplaySource
    end: TradeReplaySource
    revision: int
    target: int
    fold: object | None = None

    def validate(self, actor, target):
        source = actor._source
        if (type(source) is not TradeReplaySource
                or source._reader is not self.start._reader
                or source._blind_mode != self.start._blind_mode
                or source._time_offset_ms != self.start._time_offset_ms
                or source.snapshot_ref() != self.start.snapshot_ref()
                or source.cursor() != self.start.cursor()
                or actor._revision != self.revision or target != self.target):
            raise ValueError("prepared tape basis changed")


@dataclass(frozen=True)
class PreparedTapeBlock:
    trades: tuple | _ResidentTrades
    offsets: tuple
    sources: tuple
    next_time: int | None

    def position(self, count):
        if not 0 <= count <= len(self.trades):
            raise ValueError("prepared tape position outside block")
        index = bisect_right(self.offsets, count) - 1
        source = self.sources[index].fork()
        delta = count - self.offsets[index]
        if delta:
            source._page_index += delta
            actual = source._page[source._page_index - 1]
            public = self.trades[count - 1]
            source._source_sequence += delta
            source._last_actual = actual.cursor
            source._last_public_time_ms = public.trade_time_ms
            source._last_public_agg_trade_id = public.agg_trade_id
            source._peeked_public = None
        return source

    def slice(self, first, last, revision, target):
        if not 0 <= first <= last <= len(self.trades):
            raise ValueError("prepared tape slice outside block")
        next_time = (self.trades[last].trade_time_ms
                     if last < len(self.trades) else self.next_time)
        if ((last and self.trades[last - 1].trade_time_ms > target)
                or next_time is None or next_time <= target):
            raise ValueError("prepared tape slice must end at a complete nonterminal cohort")
        return PreparedTapeSlice(
            self.trades[first:last], self.position(first), self.position(last),
            revision, target,
        )


def plan(actor, target, maximum):
    if type(actor._source) is not TradeReplaySource:
        return None
    return _plan(actor._source.fork(), target, maximum, actor._revision, actor._cursor_dict())


@dataclass(frozen=True, slots=True)
class ResidentPlan:
    """Private, one-command lookahead over a single immutable market page."""

    block: PreparedTapeBlock
    times: tuple
    prices: tuple
    revision: int
    clock: int

    def match(self, actor, target, maximum):
        source = actor._source
        start = self.block.sources[0]
        if (actor._revision != self.revision or actor._clock.virtual_time_ms != self.clock
                or source._reader is not start._reader or source._page is not start._page
                or source._page_index != start._page_index or source.cursor() != start.cursor()
                or source.actual_cursor != start.actual_cursor
                or source._time_offset_ms != start._time_offset_ms
                or source._blind_mode != start._blind_mode
                or source._first_actual_trade_id != start._first_actual_trade_id
                or source._prefetched is not start._prefetched):
            return None
        if len(self.times) < maximum and self.block.next_time <= target:
            return None
        count = bisect_right(self.times, target, hi=min(maximum, len(self.times)))
        following = self.times[count] if count < len(self.times) else self.block.next_time
        block = PreparedTapeBlock(self.block.trades[:count], (0,), (start,), following) if count else None
        return dict(revision=self.revision, cursor=actor._cursor_dict(), event_count=count,
                    last_event_time_ms=self.times[count - 1] if count else None,
                    event_times_ms=self.times[:count], event_prices=self.prices[:count],
                    has_more_before_target=following <= target, max_events=maximum, prepared_tape=block)


def _plan_resident(lanes, through):
    plans = {}
    scanned = 0
    for sid, start, revision, clock, count in lanes:
        if scanned >= 2048:
            # This is a worker, but building trade objects holds the GIL.
            # Give the event loop a turn between large market lanes.
            time.sleep(0.0001)
            scanned = 0
        # Always leave one resident trade for _plan's lookahead. No archive
        # read, lease, account access or cursor publication on this worker.
        try:
            plan = _plan(start, through, count, revision, None)
        except (ReplayDomainError, ValueError):
            # An invalid future row must fail on demand, not an earlier commit.
            # Blind public ID rebasing can also reject an invalid raw ID.
            continue
        block = plan["prepared_tape"]
        if block is not None:
            scanned += len(block.trades)
            plans[sid] = ResidentPlan(block, plan["event_times_ms"], plan["event_prices"], revision, clock)
    return plans


def next_window_limit(windows, counts, elapsed, *, write_elapsed=0):
    """Target a short command barrier, bounded by 16 phases and total work."""
    per_window = max(1, (sum(counts) + windows - 1) // windows)
    by_time = int(_TARGET_BATCH_SECONDS * windows / max(0.001, elapsed))
    by_size = _MAX_CANDIDATES // (2 * len(counts))
    by_write = int(_TARGET_WRITE_SECONDS * windows / max(0.001, write_elapsed))
    return max(1, min(MAX_MARK_WINDOWS, by_size, _PLAN_TRADES // per_window, by_time, by_write))


class TapePipeline:
    """Start at the end of the last phase, never wait inside SQLite."""

    def __init__(self, ahead, slices, through, windows, counts, limits, started, *, stop_event=None):
        self.ahead = ahead
        self.through = through
        self.windows = windows
        self.counts = counts
        self.limits = limits
        self.started = started
        self.write_started = None
        self.stop_event = stop_event
        self.ends = [(sid, part.end.fork(), part.revision + 1, part.target) for sid, part in slices.items()]
        self.loop = asyncio.get_running_loop()
        self.task = None
        self.closed = False
        self.limit = ahead.window_limit

    def ready(self):
        # The writer may retry after SQLITE_BUSY. Only the first signal
        # starts work, and even that result is discarded after rollback.
        now = time.perf_counter()
        writing = now - self.write_started if self.write_started is not None else 0
        self.loop.call_soon_threadsafe(self._start, now - self.started, writing)

    def _start(self, elapsed, writing):
        if (self.closed or self.task is not None
                or (self.stop_event is not None and self.stop_event.is_set())):
            return
        self.limit = next_window_limit(self.windows, self.counts.values(), elapsed, write_elapsed=writing)
        if self.ahead._active is not None:
            return
        lanes = []
        remaining = _PLAN_TRADES
        for sid, source, revision, clock in self.ends:
            wanted = (self.counts[sid] * self.limit + self.windows - 1) // self.windows
            count = min(wanted, source.buffered_count - 1, self.limits[sid], remaining)
            if count > 0 and source._prefetched is None:
                lanes.append((sid, source, revision, clock, count))
                remaining -= count
        if lanes:
            self.task = asyncio.create_task(trade_read_worker(
                "trade_resident_plan", _plan_resident, lanes, self.through,
            ))

    async def finish(self, committed):
        self.closed = True
        plans = {}
        if self.task is not None:
            try:
                plans = await asyncio.shield(self.task)
            except asyncio.CancelledError:
                await asyncio.gather(self.task, return_exceptions=True)
                raise
        if committed:
            self.ahead.window_limit = self.limit
            self.ahead._plans = plans


async def plan_async(actor, target, maximum, resident_plan=None):
    if resident_plan is not None:
        plan = resident_plan.match(actor, target, maximum)
        if plan is not None:
            return plan
    source = actor._source.fork()
    args = source, target, maximum, actor._revision, actor._cursor_dict()
    # Small, resident plans stay local. Large scans and any further page
    # transitions use an independent cursor, never the mutable actor.
    probe = min(1024, source.buffered_count)
    if maximum >= probe and (not probe or
            source._page[source._page_index + probe - 1].trade_time_ms + source._time_offset_ms <= target):
        return await trade_read_worker("trade_plan", _plan, *args)
    return _plan(*args)


_TIME = itemgetter(_TRADE_FIELDS.index("trade_time_ms"))
_PRICE = itemgetter(_TRADE_FIELDS.index("price"))


def _resident_prefix(source, target, maximum, revision, cursor):
    # A sealed resident page already proved every timestamp, identity and ID
    # during decode. Check its junction with this fork and keep the next row
    # on the same page. Rebased/blind sources still use the public mapper.
    rows = source._page.rows
    first = source._page_index
    last = bisect_right(rows, target, first, min(first + maximum, len(rows)), key=_TIME)
    if first == last or last == len(rows):
        return None
    source._validate_next(source._page[first], source.actual_cursor)
    trades = source._page[first:last]
    following = _TIME(rows[last])
    return dict(
        revision=revision, cursor=cursor, event_count=len(trades),
        last_event_time_ms=_TIME(rows[last - 1]),
        event_times_ms=tuple(map(_TIME, trades.rows)), event_prices=tuple(map(_PRICE, trades.rows)),
        has_more_before_target=following <= target, max_events=maximum,
        prepared_tape=PreparedTapeBlock(trades, (0,), (source,), following),
    )


def _plan(source, target, maximum, revision, cursor):
    maximum = min(maximum, 8192)
    if (type(source._page) is _ResidentTrades and not source._blind_mode
            and not source._time_offset_ms and maximum > 0):
        prefix = _resident_prefix(source, target, maximum, revision, cursor)
        if prefix is not None:
            return prefix
    trades, offsets, sources = [], [], []
    while len(trades) < maximum and (event := source.peek()) is not None:
        if event.trade_time_ms > target:
            break
        # Save one independent cursor per immutable page, after public identity
        # initialization. Any prefix position can then be derived without reads.
        if not sources or sources[-1]._page is not source._page:
            offsets.append(len(trades))
            sources.append(source.fork())
        trades.extend(source._take_page_through(target, maximum - len(trades)))
    following = source.peek()
    block = None
    if trades:
        # A lookahead exactly across a page boundary has already validated
        # the next page. Keep its position so endpoint publication won't
        # synchronously fetch it again to check for end of input.
        if following is not None and sources[-1]._page is not source._page:
            offsets.append(len(trades))
            sources.append(source.fork())
        block = PreparedTapeBlock(
            tuple(trades), tuple(offsets), tuple(sources),
            None if following is None else following.trade_time_ms,
        )
    return dict(
        revision=revision, cursor=cursor,
        event_count=len(trades),
        last_event_time_ms=trades[-1].trade_time_ms if trades else None,
        event_times_ms=tuple(e.trade_time_ms for e in trades),
        event_prices=tuple(e.price for e in trades),
        has_more_before_target=following is not None and following.trade_time_ms <= target,
        max_events=maximum, prepared_tape=block,
    )
