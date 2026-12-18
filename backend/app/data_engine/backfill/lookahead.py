"""One-turn lookahead for large, empty USD-M history windows.

Only an actual repair can turn raw responses into source observations.
This module never writes a bar, marks a range covered or advances a cursor.
"""

from __future__ import annotations

import asyncio
import logging
import time
from contextlib import ExitStack, nullcontext
from contextvars import ContextVar, copy_context
from dataclasses import replace

from app.data_engine.ingestion.models import StagedHistoryPage
from app.data_engine.ingestion.transport import TransportError, TransportLayer
from app.data_engine.memory_budget import MemoryBudgetExceeded, retained_size
from app.data_engine.storage.revisions import StaleAcquisition, acquisition_delete_floor
from app.exchanges.public_admission import PublicDemand, TrafficClass, public_demand
from app.exchanges.rate_limits import RateLimitDeferred

from .fetch_stream import PAGE_BYTES_PER_ROW, stream_grid

logger = logging.getLogger("backfill.lookahead")

# Fresh scheduler tasks do not inherit the preceding acquisition.
current_turn: ContextVar[ColdTurn | None] = ContextVar("cold_turn", default=None)
_MAX_ROWS = 1024
_MAX_PAGES = 2


def _room_for_preview(fetcher):
    """Leave room for the real plan while raw pages await their consumer."""
    from .mixed_plan import PLAN_BYTES, WORK_BYTES

    usage = fetcher.memory_budget.snapshot()
    owner = usage["owners"]["history-backfill"]
    # Also allow for a final native page still being written on this turn.
    needed = PLAN_BYTES + WORK_BYTES + 2 * (_MAX_ROWS * PAGE_BYTES_PER_ROW + 64 * 1024)
    return all(
        entry["limit_bytes"] - entry["reserved_bytes"] - entry.get("estimated_bytes", 0) >= needed
        for entry in (owner, usage)
    )


class ColdTurn:
    def __init__(self, incoming, successor):
        self.incoming = incoming
        self.successor = successor
        self.prepare = None
        self.outgoing = None
        self.peer = None
        self.pages = {}
        self.binding = None

    async def receive(self, engine, plan):
        incoming = self.incoming
        if incoming is None:
            return
        if (
            engine is not incoming.engine
            or not incoming.matches(engine.fetcher)
            or not plan.mixed_binding
            or not plan.metadata.get("mixed_cold_candidates")
        ):
            await incoming.close()
            return
        # Wait only for the preview's keys. Slow in-flight pages must
        # not hold up unrelated siblings in the consuming batch.
        await incoming.ready.wait()
        plan.mixed_binding.validate()
        self.pages = incoming.reads
        self.binding = plan.mixed_binding
        # An in-flight preview is part of the batch that consumes it. Keep
        # its endpoint counts, without waiting for slow pages or copying the
        # previous acquisition, demand, or chain of turns.
        if not incoming.job.done():
            return incoming.sibling_gates

    async def take(self, fetcher, task):
        owner = self.incoming
        read = self.pages.pop(task.task_key, None)
        if read is None and self.outgoing is not None and self.outgoing.edge is task:
            owner = self.outgoing
            await owner.ready.wait()
            read = owner.shared
        if read is None:
            return None
        (entry,) = await asyncio.gather(read, return_exceptions=True)
        if entry is None or isinstance(entry, BaseException):
            return None
        if owner.closed or not owner.matches(fetcher) or not self.binding:
            return None
        self.binding.validate()
        original, messages = entry
        request = fetcher._pagination_policy(task).first_request(
            task,
            batch_size=fetcher._cfg.fetch_batch_size,
            now_ms=int(time.time() * 1000),
        )
        if (
            request.descriptor != original.descriptor
            or request.limit > fetcher._cfg.fetch_max_total_bars
            or original.limit > fetcher._cfg.fetch_batch_size
        ):
            return None
        if (request.start_ms, request.end_ms, request.limit) != (
            original.start_ms,
            original.end_ms,
            original.limit,
        ):
            # Two disjoint, adjacent tasks can own separate slices of one
            # physical minute page. Never journal the other turn's slice here.
            if (
                task.interval != "1m"
                or not original.start_ms <= request.start_ms <= request.end_ms <= original.end_ms
                or (request.end_ms - request.start_ms) != (request.limit - 1) * 60_000
            ):
                return None
            offset = (request.start_ms - original.start_ms) // 60_000
            messages = messages[offset : offset + request.limit]
            if len(messages) != request.limit or messages[0].payload["timestamp"] != request.start_ms:
                return None
            fetcher.metrics.inc("lookahead_slices")
        from app.exchanges.ccxt_ext.fork_kline import prepare_source_messages

        await prepare_source_messages(
            messages, request.descriptor, watermark=original.staged_page.watermark, history_projection=True
        )
        if not all(message.payload["_source_receipt"]["status"] == "selected" for message in messages):
            return None
        fetcher.metrics.inc("lookahead_hits")
        return messages

    def offer(self, engine, plan):
        transport = engine.fetcher._transport
        if (
            self.prepare is None
            or self.outgoing is not None
            or not engine._cfg.mixed_history_lookahead
            or not plan.mixed_binding
            or not plan.metadata.get("mixed_cold_candidates")
            or not isinstance(transport, TransportLayer)
            or not transport.config.ccxt_fork_kline_enabled
            or engine.fetcher._custom_rate_limiter is not None
            or not engine.fetcher.memory_budget
        ):
            return
        gap = plan.gaps[0]
        next_up = self.successor(gap.start_ms)
        if next_up is None or not _room_for_preview(engine.fetcher):
            return
        peer, proposal, live = next_up
        floor = acquisition_delete_floor(None)
        if floor is None or peer.request.metadata.get("acquisition_revision") != floor:
            return
        self.binding = plan.mixed_binding
        self.peer = peer
        edge = next(
            (
                task
                for task in plan.tasks
                if task.interval == "1m" and task.start_ms == gap.start_ms and task.task_key not in self.pages
            ),
            None,
        )
        self.outgoing = _ReadAhead(engine, floor, live, edge)
        # Keep this fetch's sibling gates and original deletion floor, never
        # the incoming turn (which would link all earlier turns together).
        context = copy_context()
        context.run(current_turn.set, None)
        self.outgoing.job = asyncio.create_task(
            self.outgoing.load(gap, peer.request, proposal, self.prepare),
            name="cold-history-lookahead",
            context=context,
        )

    async def finish(self, next_task):
        if self.outgoing is not None:
            if next_task is None:
                await self.outgoing.close()
            else:
                self.peer.read_ahead = self.outgoing
                next_task.add_done_callback(self.outgoing.release)
        if self.incoming is not None:
            self.pages.clear()
            await self.incoming.close()


class _ReadAhead:
    def __init__(self, engine, floor, live, edge):
        from .fetcher import _SIBLING_GATES

        self.sibling_gates = _SIBLING_GATES.get()
        self.edge = edge
        self.shared = None
        self.engine = engine
        self.fetcher = engine.fetcher
        self.transport = self.fetcher._transport
        self.storage = engine._storage
        self.floor = floor
        self.live = live
        self.lease = ExitStack()
        self.closed = False
        self.ready = asyncio.Event()
        self.reads = {}

    def matches(self, fetcher):
        return (
            self.engine.fetcher is fetcher is self.fetcher
            and self.engine._storage is self.storage
            and self.transport is fetcher._transport
            and self.engine._cfg.mixed_history_lookahead
            and self.transport.config.ccxt_fork_kline_enabled
            and self.floor == acquisition_delete_floor(None)
        )

    def release(self, _owner):
        # Also covers cancellation before the consuming coroutine starts.
        if self.closed:
            return
        self.closed = True
        if not self.job.done():
            self.job.cancel()
            self.job.add_done_callback(self._released)
        else:
            self._released(self.job)

    def _released(self, job):
        self.ready.set()
        self.reads.clear()
        self.shared = None
        self.lease.close()
        if not job.cancelled() and job.exception() is not None:
            logger.error("History lookahead failed", exc_info=job.exception())

    async def close(self):
        self.release(None)
        if not self.job.done():
            await asyncio.gather(self.job, return_exceptions=True)

    async def load(self, gap, peer, proposal, prepare):
        from .mixed_plan import build_mixed_backfill_plan

        try:
            plan = None
            for request in (proposal, peer):
                if request is None:
                    continue
                if not self.live():
                    return
                prepared = prepare(request)
                if (
                    prepared.request is None
                    or prepared.request.start_ms != request.start_ms
                    or prepared.request.end_ms != request.end_ms
                    or prepared.plan is not None
                    and len(prepared.plan.fetch_ranges) != 1
                ):
                    continue
                forecast = replace(
                    gap,
                    start_ms=request.start_ms,
                    end_ms=request.end_ms,
                    missing_bars=request.metadata["interval_work_plan"]["effective_target_bars"],
                )
                plan = await build_mixed_backfill_plan(
                    self.engine,
                    [forecast],
                    prepared.request.metadata,
                    {},
                    cold_group=request is proposal,
                    preview=True,
                )
                if plan is not None:
                    break
            if (
                plan is None
                or not plan.tasks
                or not self.live()
                or not self.engine._cfg.mixed_history_lookahead
            ):
                return
            plan.mixed_binding.validate()
            selected = {}
            rows = 0
            size = min(self.fetcher._cfg.fetch_batch_size, self.fetcher._cfg.fetch_max_total_bars)
            seam = next(
                (
                    task
                    for task in plan.tasks
                    if task.interval == "1m"
                    and self.edge is not None
                    and task.end_ms + 60_000 == self.edge.start_ms
                ),
                None,
            )
            if seam is not None:
                count = (self.edge.end_ms - seam.start_ms) // 60_000 + 1
                if count <= min(size, _MAX_ROWS):
                    selected[seam.task_key] = replace(seam, end_ms=self.edge.end_ms, estimated_bars=count)
                    rows = count
            for task in plan.tasks:
                if len(selected) >= min(_MAX_PAGES, self.fetcher._global_fetch_concurrency()):
                    break
                if task is seam or (task.interval == "1m" and task.start_ms == request.start_ms):
                    continue
                grid = stream_grid(task, size)
                if grid is not None and rows + grid[1] <= _MAX_ROWS and grid[1] <= size:
                    selected[task.task_key] = task
                    rows += grid[1]
            if not selected:
                return
            self.lease.enter_context(
                self.fetcher.memory_budget.reserve(
                    "history-backfill",
                    rows * PAGE_BYTES_PER_ROW + 64 * 1024,
                )
            )
            with public_demand(
                PublicDemand(TrafficClass.BACKGROUND, purpose="history_lookahead", defer=True)
            ):
                async with asyncio.TaskGroup() as jobs:
                    self.reads = {key: jobs.create_task(self.read(task)) for key, task in selected.items()}
                    if seam is not None:
                        self.shared = self.reads.get(seam.task_key)
                    self.ready.set()
        except (MemoryBudgetExceeded, StaleAcquisition):
            return
        finally:
            self.ready.set()

    async def read(self, task):
        fetcher = self.fetcher
        size = fetcher._cfg.fetch_batch_size
        grid = stream_grid(task, size)
        if grid is None or grid[1] > min(size, fetcher._cfg.fetch_max_total_bars):
            return None
        width, rows = grid
        request = fetcher._pagination_policy(task).first_request(
            task,
            batch_size=size,
            now_ms=int(time.time() * 1000),
        )
        if request.limit != rows or not self.transport.manages_physical_admission(request):
            return None
        request.history_projection = True
        request.staged_page = StagedHistoryPage()
        pipeline = fetcher._pipeline_page(task)
        gate = nullcontext() if pipeline or fetcher._route_before_gate(task) else fetcher._sibling_gate(task)
        try:
            # The lookahead already owns its full memory reservation.
            async with gate, (fetcher._preparations if pipeline else fetcher._semaphore):
                if not self.live() or not self.matches(fetcher):
                    return None
                fetcher.metrics.inc("lookahead_requests")
                messages = await fetcher._request_page(task, request, pipeline=pipeline)
        except (RateLimitDeferred, TransportError):
            # No speculative retry or absence proof. The admitted repair will
            # check the physical bucket/circuit again before requesting data.
            return None
        if (
            request.staged_page.watermark is None
            or not messages
            or len(messages) != request.limit
            or any(m.payload.get("timestamp") != request.start_ms + i * width for i, m in enumerate(messages))
            or retained_size((messages,))[0] > request.limit * PAGE_BYTES_PER_ROW + 32 * 1024
        ):
            return None
        return request, messages
