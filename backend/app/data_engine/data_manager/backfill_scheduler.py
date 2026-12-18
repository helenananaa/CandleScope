"""Backfill scheduling, demand leases, dispatch fairness and cancellation.

Execution, durable ledger transitions and delivery are injected callbacks.
This owner does not read storage, mutate caches, or import the coordinator.
"""
from __future__ import annotations

import asyncio
import contextvars
import heapq
import logging
import sys
import time
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field, replace
from typing import Any

from app.data_engine.history.calendar import (
    AlwaysOpenCalendar,
    CalendarRegistry,
    TradingCalendar,
    get_history_calendar_registry,
)
from app.data_engine.history.models import BoundaryReason
from app.data_engine.interval_policy import (
    IntervalAlignment,
    IntervalSpec,
    is_monthly_interval,
    parse_interval_ms,
    parse_interval_spec,
)
from app.data_engine.interval_resolution import IntervalPurpose, IntervalResolutionError, IntervalResolver
from app.data_engine.interval_work_plan import IntervalWorkPlan, build_interval_work_plan
from app.data_engine.kline_quality import repair_requires_trusted_finality, reuses_bybit_gap_inputs
from app.data_engine.series_identity import identity_from_metadata
from app.exchanges.public_admission import (
    PublicDemand, TrafficClass, get_public_admission, public_demand,
)
from app.exchanges.rate_limits import RateLimitDeferred
from .symbol_history.pieces import MAX_PIECE_BARS
from .backfill_contracts import (
    RepairOutcome,
    RepairRequest,
    RepairRetryDeferred,
    _merge_derived_repair_targets,
    repair_status_value,
)

logger = logging.getLogger("data_manager.backfill_scheduler")


_BACKGROUND_BACKFILL_REASONS = frozenset({
    "active_history_hydration",
    "related_interval_warmup",
    "full_subscription_warmup",
    "startup_gap_scan",
    "background_gap_audit",
})

# Demand that directly gates the chart's current visible state.  When the
# configured scheduler is deliberately single-lane, one such request may use
# a tightly bounded reserve lane while that lane is occupied by speculative or
# maintenance work.  This avoids turning low concurrency into head-of-line
# blocking without reopening the old unbounded/multi-background burst.
_INTERACTIVE_BACKFILL_REASONS = frozenset({
    "initial_history",
    "visible_load_more",
    "visible_range_gap",
    "visible_seed_gap",
    "tail_gap",
})
_MAINTENANCE_BACKFILL_REASONS = (
    # Durable delivery recovery may retry old series for much longer than an
    # interactive gap fetch. Keep its normal priority, but let a visible chart
    # use the bounded reserve while that recovery occupies the single lane.
    _BACKGROUND_BACKFILL_REASONS | frozenset({"price_daily_open", "bar_delivery_recovery", "latest_refresh"})
)

_SCHEDULER_OUTCOME_HISTORY_LIMIT = 256
# ``RepairRetryDeferred.reason``: a chunk waiting out its own retry backoff.
_RETRY_BACKOFF_REASON = "repair_retry"
_PROBE_RECHECK_SECONDS = 0.25
_PERSISTENT_INTEREST_LIMIT = 64
_INTEREST_METADATA_KEYS = (
    "app_id", "workspace_id", "window_id", "cell_id", "demand_owner_id",
    "demand_scope", "demand_generation", "focus_scope", "subscription_tier",
)


@dataclass(slots=True)
class _SeriesState:
    active: str | None = None
    pending: list[str] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class _DeferredSeriesLane:
    """A deferred chunk protects quota only while it can actually dispatch.

    A sibling occupying this lane may need metadata on the same endpoint.
    Retaining quota priority over that dependency would prevent the sibling
    from finishing and therefore prevent the protected chunk from dispatching.
    This is an availability view, not a reservation or an extra quota ledger.
    """

    series: dict[tuple[str, ...], _SeriesState]
    key: tuple[str, ...]
    capacity_available: Callable[[], bool]
    keys: frozenset[str] = frozenset()

    def available(self) -> bool:
        state = self.series.get(self.key)
        return (state is None or state.active is None) and self.capacity_available()


@dataclass(slots=True)
class _FetchChunk:
    chunk_id: str
    parent_id: str
    request: RepairRequest
    sequence: int
    queue_sequence: int = 0
    eligible_at_monotonic: float = 0.0
    retry_at_ms: int | None = None
    defer_reason: str | None = None
    rate_limit_bucket: str | None = None
    defer_count: int = 0
    public_demand: PublicDemand | None = None
    dispatch_bypasses: int = 0
    read_ahead: Any = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class _SchedulingInterest:
    priority: int
    reason: str
    requester: str
    metadata: dict[str, Any]
    api_latest: bool = False
    start_ms: int | None = None
    end_ms: int | None = None

    @classmethod
    def from_request(cls, request: RepairRequest) -> _SchedulingInterest:
        return cls(int(request.priority or 100), request.reason, request.requester,
                   {key: request.metadata[key] for key in _INTEREST_METADATA_KEYS
                    if key in request.metadata},
                   bool(request.metadata.get("_api_latest_interest")) or (
                       "latest_refresh" in request.reason.split("+")
                       and request.requester == "klines_latest"),
                   request.start_ms, request.end_ms)

    def overlaps_chunk(self, request: RepairRequest) -> bool:
        return (self.start_ms is None or request.end_ms is None or self.start_ms <= request.end_ms) and (
            self.end_ms is None or request.start_ms is None or self.end_ms >= request.start_ms)


@dataclass(frozen=True, slots=True)
class _DemandLease:
    owner_id: str
    scope: str | None = None
    generation: int | None = None
    scheduling: _SchedulingInterest | None = None


@dataclass(slots=True)
class _RequestState:
    request: RepairRequest
    future: asyncio.Future[RepairOutcome]
    chunk_ids: list[str]
    completed: int = 0
    attempts: int = 0
    bars_loaded: int = 0
    outcomes: list[RepairOutcome] = field(default_factory=list)
    failed: RepairOutcome | None = None
    stale: bool = False
    demand_leases: dict[str, _DemandLease] = field(default_factory=dict)
    persistent_interest: bool = False
    persistent_scheduling: list[_SchedulingInterest] = field(default_factory=list)
    cancel_requested: bool = False
    cancel_reason: str | None = None
    progress_revision: int = 0
    last_dispatch_sequence: int = 0
    last_reread_turn: int = 0

    @property
    def total(self) -> int:
        return len(self.chunk_ids)

    @property
    def pending_count(self) -> int:
        return max(0, self.total - self.completed - (1 if self.failed else 0))


@dataclass(slots=True)
class _TokenBucket:
    """Local scheduler dispatch bucket, separate from exchange REST quotas."""

    key: str
    capacity: int = 60
    refill_per_second: float = 60.0
    tokens: float = 60.0
    updated_at: float = field(default_factory=time.monotonic)
    cooldown_until_ms: int = 0

    def try_acquire(self, now_ms: int, cost: int = 1) -> bool:
        if now_ms < self.cooldown_until_ms:
            return False
        now = time.monotonic()
        elapsed = max(0.0, now - self.updated_at)
        self.tokens = min(self.capacity, self.tokens + elapsed * self.refill_per_second)
        self.updated_at = now
        if self.tokens < cost:
            return False
        self.tokens -= cost
        return True

    def next_available_delay(self, now_ms: int, cost: int = 1) -> float:
        if now_ms < self.cooldown_until_ms:
            return max(0.01, (self.cooldown_until_ms - now_ms) / 1000)
        if self.tokens >= cost:
            return 0.01
        if self.refill_per_second <= 0:
            return 1.0
        return max(0.01, (cost - self.tokens) / self.refill_per_second)

    def snapshot(self) -> dict[str, Any]:
        return {
            "scope": "scheduler_dispatch",
            "tokens": round(self.tokens, 2),
            "capacity": self.capacity,
            "refill_per_second": self.refill_per_second,
            "cooldown_until_ms": self.cooldown_until_ms,
        }


def _take_opens(
    start_ms: int,
    end_ms: int,
    limit: int,
    *,
    spec: IntervalSpec,
    width_ms: int,
    monthly: bool,
) -> tuple[int, int]:
    """Up to ``limit`` consecutive opens of one planned range from ``start_ms``.

    A planned range is a run of consecutive opens (``open_segments``), so
    they are one interval apart. Returns how many were taken and the last one.
    """
    if not monthly and not spec.timezone:
        take = min(limit, (end_ms - start_ms) // width_ms + 1)
        return take, start_ms + (take - 1) * width_ms
    last, take = start_ms, 1
    while take < limit:
        following = spec.next_ms(last)
        if following > end_ms:
            break
        last, take = following, take + 1
    return take, last


class BackfillScheduler:
    """Priority scheduler used behind BackfillCoordinator's public API."""

    def __init__(
        self,
        *,
        execute: Callable[[RepairRequest], Awaitable[RepairOutcome]],
        future_for: Callable[[RepairRequest], asyncio.Future[RepairOutcome]],
        complete: Callable[[RepairRequest, RepairOutcome], None],
        finalize: Callable[[RepairRequest, RepairOutcome], Awaitable[None]],
        on_queued: Callable[[RepairRequest], None],
        on_progress: Callable[[RepairRequest, dict[str, Any]], None] | None = None,
        on_verified_page: Callable[[RepairRequest], None] | None = None,
        max_concurrency: int = 4,
        chunk_bars: int = 1000,
        calendars: CalendarRegistry | None = None,
    ) -> None:
        self._execute = execute
        self._future_for = future_for
        self._complete = complete
        self._finalize = finalize
        self._on_queued = on_queued
        self._on_progress = on_progress
        self._on_verified_page = on_verified_page
        self._max_concurrency = max(1, max_concurrency)
        self._chunk_bars = max(1, chunk_bars)
        self._interval_resolver = IntervalResolver()
        self._calendars = calendars if calendars is not None else get_history_calendar_registry()

        self._series: dict[tuple[str, ...], _SeriesState] = {}
        self._requests: dict[str, _RequestState] = {}
        self._chunks: dict[str, _FetchChunk] = {}
        self._ready: list[tuple[int, int, int, str]] = []
        self._tasks: dict[str, asyncio.Task] = {}
        self._buckets: dict[str, _TokenBucket] = {}
        self._coverage: dict[tuple[str, ...], list[dict[str, int]]] = {}
        self._outcomes: dict[str, RepairOutcome] = {}
        self._max_retained_outcomes = _SCHEDULER_OUTCOME_HISTORY_LIMIT
        self._seq = 0
        self._shutdown = False
        self._drain_timer: asyncio.TimerHandle | None = None
        self._next_drain_at: float | None = None
        self._last_foreground_activity_at = 0.0
        self._active_foreground_chunks: set[str] = set()
        self._active_background_chunks: set[str] = set()
        self._last_dispatch_owner: dict[tuple[int, bool], str] = {}

        self.submitted = 0
        self.deduped = 0
        self.merged = 0
        self.rate_limited_skips = 0
        self.exchange_rate_limit_deferrals = 0
        self.priority_promotions = 0
        self.cancelled_pending = 0
        self.cancelled_after_chunk = 0
        self.background_dispatches = 0
        self.foreground_reserve_dispatches = 0
        self.covered_chunks_skipped = 0
        self.fairness_rotations = 0
        self.max_dispatch_bypass = 8
        self.aged_dispatches = 0
        self.retry_lane_skips = 0

    def submit(self, request: RepairRequest) -> tuple[str, asyncio.Future[RepairOutcome]]:
        if self._shutdown:
            raise RuntimeError("BackfillCoordinator is shut down")
        if repair_requires_trusted_finality(
            request.metadata,
            reason=request.reason,
        ):
            # Normalize legacy reason-only demand into the durable merge-safe
            # contract before any covering/dedupe decision is made.
            request.metadata["requires_trusted_finality"] = True

        self.submitted += 1
        if not self._is_background(request):
            self._last_foreground_activity_at = time.monotonic()
        series_key = request.series_key
        series = self._series.setdefault(series_key, _SeriesState())

        active_state = self._requests.get(series.active or "")
        if (
            active_state is not None
            and not active_state.stale
            and not active_state.cancel_requested
            and self._can_coalesce(active_state.request, request)
            and self._can_accept_persistent_interest(active_state, request)
            and self._covers_remaining(active_state, request)
            and not self._requires_stronger_finality(
                active_state.request,
                request,
            )
        ):
            self._merge_request_interest(active_state, request)
            self.deduped += 1
            # A background parent can become foreground demand here.  That
            # changes the global background-slot admission decision even when
            # this exact series is already active, so re-evaluate the queue.
            self._drain()
            return active_state.request.request_id, active_state.future

        for request_id in list(series.pending):
            state = self._requests.get(request_id)
            if state is None or state.stale:
                continue
            if (
                self._can_accept_persistent_interest(state, request)
                and self._can_coalesce(state.request, request)
                and self._covers_remaining(state, request)
            ):
                stronger_finality = self._requires_stronger_finality(
                    state.request,
                    request,
                )
                if stronger_finality and state.completed > 0:
                    # Completed chunks ran under the weaker contract and no
                    # longer exist to upgrade in place.  Keep this ordinary
                    # parent and enqueue a full authoritative successor.
                    continue
                upgraded_finality = self._merge_request_interest(state, request)
                if upgraded_finality:
                    # Persist the stronger contract for crash recovery.  The
                    # original queued ledger snapshot predates this upgrade.
                    self._on_queued(state.request)
                    self._publish_progress(
                        state,
                        status="trusted_finality_upgraded",
                    )
                self.deduped += 1
                # Pending background work may have just been promoted to
                # foreground demand.  It is now runnable in a spare slot and
                # must not wait for an unrelated active chunk to finish.
                self._drain()
                return state.request.request_id, state.future
            if state.completed == 0 and self._can_accept_persistent_interest(state, request) and self._should_merge(state.request, request):
                state.request = state.request.merged_with(request)
                incoming_leases = self._demand_leases_from_request(request)
                state.demand_leases.update(incoming_leases)
                if not incoming_leases:
                    self._remember_persistent_interest(state, request)
                state.request.metadata["_api_latest_interest"] = self._api_latest_interest(state)
                self._replace_pending_chunks(state)
                self._restore_remaining_interest(state)
                self._on_queued(state.request)
                self._publish_progress(state, status="merged")
                self.merged += 1
                # _replace_pending_chunks rebuilds the ready work.  A merge
                # may occur while the only active task is stalled upstream,
                # so explicitly wake the scheduler for the replacement.
                self._drain()
                return state.request.request_id, state.future

        future = self._future_for(request)
        demand_leases = self._demand_leases_from_request(request)
        state = _RequestState(
            request=request,
            future=future,
            chunk_ids=[],
            demand_leases=demand_leases,
            persistent_interest=not bool(demand_leases),
            persistent_scheduling=([] if demand_leases else [_SchedulingInterest.from_request(request)]),
            last_dispatch_sequence=max((other.last_dispatch_sequence
                for other in self._requests.values()
                if self._same_fairness_owner(other.request, request)), default=0),
        )
        self._requests[request.request_id] = state
        series.pending.append(request.request_id)
        self._on_queued(request)
        self._replace_pending_chunks(state)
        self._publish_progress(state, status="queued")
        self._drain()
        return request.request_id, future

    def _merge_request_interest(
        self,
        state: _RequestState,
        request: RepairRequest,
    ) -> bool:
        self._merge_derived_targets_into_state(state, request)
        incoming_leases = self._demand_leases_from_request(request)
        state.demand_leases.update(incoming_leases)
        if not incoming_leases:
            self._remember_persistent_interest(state, request)
        state.request.metadata["_api_latest_interest"] = self._api_latest_interest(state)
        current_requires_trusted_finality = repair_requires_trusted_finality(
            state.request.metadata,
            reason=state.request.reason,
        )
        incoming_requires_trusted_finality = repair_requires_trusted_finality(
            request.metadata,
            reason=request.reason,
        )
        requires_trusted_finality = (
            current_requires_trusted_finality
            or incoming_requires_trusted_finality
        )
        upgraded_finality = (
            incoming_requires_trusted_finality
            and not current_requires_trusted_finality
        )
        if requires_trusted_finality:
            state.request.metadata["requires_trusted_finality"] = True
        previous_priority = int(state.request.priority or 100)
        for chunk_id in state.chunk_ids:
            chunk = self._chunks.get(chunk_id)
            if chunk is not None and requires_trusted_finality:
                chunk.request.metadata["requires_trusted_finality"] = True
        self._restore_remaining_interest(state)
        if int(state.request.priority or 100) < previous_priority:
            self.priority_promotions += 1
            self._publish_progress(state, status="priority_promoted")
        return upgraded_finality

    @staticmethod
    def _persistent_interests_with(state: _RequestState, request: RepairRequest) -> list[_SchedulingInterest]:
        incoming = _SchedulingInterest.from_request(request)
        remaining = list(state.persistent_scheduling)
        # Keep priority attached to the range that requested it. Only overlapping
        # interests with exactly the same scheduling contract may compact.
        while True:
            retained = []
            merged = False
            for previous in remaining:
                same = (previous.priority, previous.reason, previous.requester, previous.metadata, previous.api_latest) == (
                    incoming.priority, incoming.reason, incoming.requester, incoming.metadata, incoming.api_latest)
                touches = (previous.start_ms is None or incoming.end_ms is None or previous.start_ms <= incoming.end_ms + 1) and (
                    previous.end_ms is None or incoming.start_ms is None or previous.end_ms + 1 >= incoming.start_ms)
                if same and touches:
                    incoming = replace(incoming,
                        start_ms=min(previous.start_ms, incoming.start_ms) if previous.start_ms is not None and incoming.start_ms is not None else None,
                        end_ms=max(previous.end_ms, incoming.end_ms) if previous.end_ms is not None and incoming.end_ms is not None else None)
                    merged = True
                else:
                    retained.append(previous)
            remaining = retained
            if not merged:
                return [*remaining, incoming]

    @classmethod
    def _can_accept_persistent_interest(cls, state: _RequestState, request: RepairRequest) -> bool:
        # At capacity keep a new independently queued parent. Never discard a
        # request or broaden foreground rank just to reduce scheduler metadata.
        return bool(cls._demand_leases_from_request(request)) or len(cls._persistent_interests_with(state, request)) <= _PERSISTENT_INTEREST_LIMIT

    @classmethod
    def _remember_persistent_interest(cls, state: _RequestState, request: RepairRequest) -> None:
        interests = cls._persistent_interests_with(state, request)
        assert len(interests) <= _PERSISTENT_INTEREST_LIMIT
        state.persistent_interest = True
        state.persistent_scheduling = interests

    @staticmethod
    def _api_latest_interest(state: _RequestState) -> bool:
        return any(item.api_latest for item in state.persistent_scheduling) or any(
            lease.scheduling and lease.scheduling.api_latest for lease in state.demand_leases.values()
        )

    def _restore_remaining_interest(self, state: _RequestState) -> None:
        interests = [lease.scheduling for lease in state.demand_leases.values()
                     if lease.scheduling is not None]
        interests.extend(state.persistent_scheduling)
        if not interests:
            return
        previous_priority = int(state.request.priority or 100)
        self._apply_scheduling_interest(state.request, interests)
        promoted = int(state.request.priority or 100) < previous_priority
        pending = {key for key in state.chunk_ids if key in self._chunks and key not in self._tasks}
        self._ready = [entry for entry in self._ready if entry[3] not in pending]
        heapq.heapify(self._ready)
        chunk_ids = state.chunk_ids
        if promoted and self._newest_first(state.request):
            # _split_request already reversed a tail or seed, whereas a
            # background audit may still be chronological. Promote by open.
            chunk_ids = sorted((key for key in chunk_ids if key in self._chunks),
                               key=lambda key: self._chunks[key].request.start_ms, reverse=True)
        for chunk_id in chunk_ids:
            chunk = self._chunks.get(chunk_id)
            if chunk is None:
                continue
            self._apply_scheduling_interest(chunk.request, [item for item in interests if item.overlaps_chunk(chunk.request)])
            if chunk_id in self._tasks:
                if chunk.public_demand is not None:
                    chunk.public_demand.traffic_class = (
                        TrafficClass.BACKGROUND if self._is_background(chunk.request)
                        else TrafficClass.INTERACTIVE
                    )
                    chunk.public_demand.purpose = chunk.request.reason
                self._active_foreground_chunks.discard(chunk_id)
                self._active_background_chunks.discard(chunk_id)
                (self._active_background_chunks if self._is_background(chunk.request)
                 else self._active_foreground_chunks).add(chunk_id)
            else:
                if chunk.public_demand is not None:
                    get_public_admission().forget(chunk.public_demand)
                    chunk.public_demand = None
                self._push_ready(chunk, preserve_sequence=not promoted)
        self._publish_progress(state, status="interest_changed")
        self._drain()

    @staticmethod
    def _apply_scheduling_interest(request: RepairRequest, interests: list[_SchedulingInterest]) -> None:
        # A coalesced parent's envelope may contain chunks outside every live
        # observer. Keep that planned work, but do not lend it foreground rank.
        if not interests:
            interests = [_SchedulingInterest(100, "background_gap_audit", "shared_history", {})]
        winner = min(interests, key=lambda item: item.priority)
        request.priority = winner.priority
        request.reason = "+".join(dict.fromkeys(part for item in interests for part in item.reason.split("+") if part))
        requesters = {item.requester for item in interests}
        request.requester = next(iter(requesters)) if len(requesters) == 1 else "mixed"
        for key in _INTEREST_METADATA_KEYS:
            request.metadata.pop(key, None)
        request.metadata.update(winner.metadata)
        request.metadata["_api_latest_interest"] = any(item.api_latest for item in interests)
        # Keep bounded purpose provenance after coalescing. Consumers must not
        # infer that an unknown/mixed repair is an ordinary read or refresh.
        request.metadata["requester_kinds"] = (
            sorted(requesters) if len(requesters) <= 32 and all(isinstance(value, str) and len(value) <= 128 for value in requesters)
            else ["unknown"]
        )

    @staticmethod
    def _demand_leases_from_request(
        request: RepairRequest,
    ) -> dict[str, _DemandLease]:
        metadata = request.metadata or {}
        owner_id = str(metadata.get("demand_owner_id") or "").strip()
        if not owner_id:
            return {}
        scope_raw = metadata.get("demand_scope")
        scope = str(scope_raw).strip() if scope_raw is not None else None
        generation_raw = metadata.get("demand_generation")
        try:
            generation = int(generation_raw) if generation_raw is not None else None
        except (TypeError, ValueError):
            generation = None
        lease = _DemandLease(
            owner_id=owner_id,
            scope=scope or None,
            generation=generation,
            scheduling=_SchedulingInterest.from_request(request),
        )
        return {owner_id: lease}

    @staticmethod
    def _requires_stronger_finality(
        current: RepairRequest,
        incoming: RepairRequest,
    ) -> bool:
        """Return whether an active ordinary repair cannot satisfy incoming."""
        return (
            repair_requires_trusted_finality(
                incoming.metadata,
                reason=incoming.reason,
            )
            and not repair_requires_trusted_finality(
                current.metadata,
                reason=current.reason,
            )
        )

    def _merge_derived_targets_into_state(
        self,
        state: _RequestState,
        request: RepairRequest,
    ) -> None:
        targets = _merge_derived_repair_targets(
            state.request.metadata.get("derived_repair_targets"),
            request.metadata.get("derived_repair_targets"),
        )
        if not targets:
            return
        state.request.metadata["derived_repair_targets"] = targets
        # Active chunks carry their own metadata copy.  Update it in place so
        # a late deduped custom consumer is present on the completion emitted
        # by work that is already running.
        for chunk_id in state.chunk_ids:
            chunk = self._chunks.get(chunk_id)
            if chunk is not None:
                chunk.request.metadata["derived_repair_targets"] = [
                    dict(target) for target in targets
                ]

    def update_piece_priority(self, request_id: str, owner_id: str, reason: str, priority: int) -> None:
        """Rerank only the planner lease, preserving other consumers and cooldowns."""
        state = self._requests.get(request_id)
        if state is None or state.stale or state.cancel_requested:
            return
        lease = state.demand_leases.get(owner_id)
        if lease is None or lease.scheduling is None:
            return
        state.demand_leases[owner_id] = replace(
            lease, scheduling=replace(lease.scheduling, reason=reason, priority=priority))
        self._restore_remaining_interest(state)

    def acquire_demand(
        self,
        request_id: str,
        *,
        owner_id: str,
        scope: str | None = None,
        generation: int | None = None,
    ) -> bool:
        state = self._requests.get(request_id)
        normalized_owner = str(owner_id or "").strip()
        if state is None or state.stale or not normalized_owner:
            return False
        previous = state.demand_leases.get(normalized_owner)
        state.demand_leases[normalized_owner] = _DemandLease(
            owner_id=normalized_owner,
            scope=str(scope).strip() if scope is not None and str(scope).strip() else None,
            generation=int(generation) if generation is not None else None,
            scheduling=(previous.scheduling if previous else _SchedulingInterest.from_request(state.request)),
        )
        self._publish_progress(state, status="demand_acquired")
        return True

    async def release_demand(
        self,
        request_id: str,
        *,
        owner_id: str,
        cancel_if_unobserved: bool,
        reason: str = "demand_released",
    ) -> bool:
        state = self._requests.get(request_id)
        if state is None:
            return False
        state.demand_leases.pop(str(owner_id or "").strip(), None)
        self._restore_remaining_interest(state)
        if (
            state.demand_leases
            or state.persistent_interest
            or not cancel_if_unobserved
        ):
            self._publish_progress(state, status="demand_released")
            return False
        return await self._request_cancel(state, reason=reason)

    async def supersede_scope(self, scope: str, generation: int) -> int:
        normalized_scope = str(scope or "").strip()
        if not normalized_scope:
            return 0
        superseded = 0
        pending_finalizers: list[
            tuple[_RequestState, RepairOutcome, _SeriesState | None]
        ] = []
        for state in list(self._requests.values()):
            old_owners = [
                owner_id
                for owner_id, lease in state.demand_leases.items()
                if lease.scope == normalized_scope
                and lease.generation is not None
                and lease.generation < int(generation)
            ]
            if not old_owners:
                continue
            for owner_id in old_owners:
                state.demand_leases.pop(owner_id, None)
            self._restore_remaining_interest(state)
            if not state.demand_leases and not state.persistent_interest:
                started, final, series = self._begin_request_cancel(
                    state,
                    reason=f"scope_superseded:{normalized_scope}:{generation}",
                )
                if started:
                    superseded += 1
                if final is not None:
                    pending_finalizers.append((state, final, series))
        if pending_finalizers:
            await asyncio.gather(*(
                self._finish_pending_cancellation(state, final, series)
                for state, final, series in pending_finalizers
            ))
        return superseded

    async def revoke_owner(self, owner_id: str, *, reason: str) -> int:
        normalized_owner = str(owner_id or "").strip()
        if not normalized_owner:
            return 0
        revoked = 0
        pending_finalizers: list[
            tuple[_RequestState, RepairOutcome, _SeriesState | None]
        ] = []
        for state in list(self._requests.values()):
            if normalized_owner not in state.demand_leases:
                continue
            state.demand_leases.pop(normalized_owner, None)
            self._restore_remaining_interest(state)
            revoked += 1
            if not state.demand_leases and not state.persistent_interest:
                _started, final, series = self._begin_request_cancel(
                    state,
                    reason=reason,
                )
                if final is not None:
                    pending_finalizers.append((state, final, series))
            else:
                self._publish_progress(state, status="demand_revoked")
        if pending_finalizers:
            await asyncio.gather(*(
                self._finish_pending_cancellation(state, final, series)
                for state, final, series in pending_finalizers
            ))
        return revoked

    async def _request_cancel(self, state: _RequestState, *, reason: str) -> bool:
        started, final, series = self._begin_request_cancel(state, reason=reason)
        if final is not None:
            await self._finish_pending_cancellation(state, final, series)
        return started

    def _begin_request_cancel(
        self,
        state: _RequestState,
        *,
        reason: str,
    ) -> tuple[bool, RepairOutcome | None, _SeriesState | None]:
        """Synchronously revoke scheduler ownership before durable finalization."""
        if state.cancel_requested or state.future.done():
            return False, None, None
        state.cancel_requested = True
        state.cancel_reason = reason
        self._discard_remaining_chunks(state)
        series = self._series.get(state.request.series_key)
        is_active = bool(series is not None and series.active == state.request.request_id)
        if is_active:
            self.cancelled_after_chunk += 1
            self._publish_progress(state, status="cancelling_after_chunk")
            return True, None, series

        if series is not None and state.request.request_id in series.pending:
            series.pending.remove(state.request.request_id)
        self.cancelled_pending += 1
        final = self._cancelled_outcome(state)
        return True, final, series

    async def _finish_pending_cancellation(
        self,
        state: _RequestState,
        final: RepairOutcome,
        series: _SeriesState | None,
    ) -> None:
        """Durably finalize a cancellation after all target states are inert."""
        try:
            try:
                await self._finalize(state.request, final)
            except Exception:
                logger.exception(
                    "Backfill cancellation finalization failed for %s",
                    state.request.request_id,
                )
        finally:
            # Cancellation of the caller is allowed to interrupt durable
            # finalization, but it must never leave a stale scheduler state or
            # unresolved shared future behind.
            self._retain_outcome(state.request.request_id, final)
            self._complete(state.request, final)
            self._publish_progress(state, status="cancelled", terminal=True)
            self._requests.pop(state.request.request_id, None)
            series_key = state.request.series_key
            if (
                series is not None
                and self._series.get(series_key) is series
                and not series.pending
                and series.active is None
            ):
                self._series.pop(series_key, None)
            self._drain()

    @staticmethod
    def _cancelled_outcome(state: _RequestState) -> RepairOutcome:
        return RepairOutcome(
            request=state.request,
            status="cancelled",
            attempts=state.attempts,
            bars_loaded=state.bars_loaded,
            verified_contiguous=False,
            error=state.cancel_reason or "demand_released",
            terminal_reason="demand_released",
            retryable=True,
        )

    def _publish_progress(
        self,
        state: _RequestState,
        *,
        status: str,
        terminal: bool = False,
        details: dict[str, Any] | None = None,
    ) -> None:
        callback = self._on_progress
        if callback is None:
            return
        payload: dict[str, Any] = {
            "request_id": state.request.request_id,
            "revision": state.progress_revision,
            "status": status,
            "terminal": bool(terminal),
            "completed_chunks": state.completed,
            "total_chunks": state.total,
            "pending_chunks": state.pending_count,
            "bars_loaded": state.bars_loaded,
            "priority": state.request.priority,
            "demand_count": len(state.demand_leases),
            "persistent_interest": state.persistent_interest,
            "cancel_requested": state.cancel_requested,
            "updated_at_ms": int(time.time() * 1000),
        }
        if details:
            payload.update(details)
        callback(state.request, payload)

    async def shutdown(self) -> None:
        self._shutdown = True
        self._cancel_drain_timer()
        # A just-dispatched owner can be cancelled before _run_chunk starts.
        # Its done callback requests cancellation, but shutdown must drain it.
        unclaimed = [chunk.read_ahead for chunk in self._chunks.values() if chunk.read_ahead is not None]
        for task in list(self._tasks.values()):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks.values(), return_exceptions=True)
        for read in unclaimed:
            await read.close()

        for state in list(self._requests.values()):
            if state.future.done():
                continue
            outcome = RepairOutcome(
                request=state.request,
                status="failed",
                error="cancelled",
            )
            state.future.set_result(outcome)

        self._ready.clear()
        self._chunks.clear()
        self._requests.clear()
        self._series.clear()
        self._tasks.clear()
        get_public_admission().refresh()

    def snapshot(self) -> dict[str, Any]:
        active: list[dict[str, Any]] = []
        pending: list[dict[str, Any]] = []
        now_monotonic = time.monotonic()
        for series_key, series in self._series.items():
            series_label = ":".join(series_key)
            if series.active:
                state = self._requests.get(series.active)
                if state is not None:
                    active.append(self._state_snapshot(series_label, state, active=True))
            for request_id in series.pending:
                state = self._requests.get(request_id)
                if state is not None and not state.stale:
                    pending.append(self._state_snapshot(series_label, state, active=False))

        deferred = [
            {
                "chunk_id": chunk.chunk_id,
                "request_id": chunk.parent_id,
                "series": ":".join(chunk.request.series_key),
                "priority": chunk.request.priority,
                "sequence": chunk.sequence,
                "retry_at_ms": chunk.retry_at_ms,
                "retry_in_ms": max(
                    0,
                    int((chunk.eligible_at_monotonic - now_monotonic) * 1000),
                ),
                "reason": chunk.defer_reason,
                "bucket_key": chunk.rate_limit_bucket,
                "defer_count": chunk.defer_count,
                "fairness_owner": self._fairness_owner(chunk.request),
            }
            for chunk in self._chunks.values()
            if chunk.eligible_at_monotonic > now_monotonic
        ]

        return {
            "submitted": self.submitted,
            "deduped": self.deduped,
            "merged": self.merged,
            "priority_promotions": self.priority_promotions,
            "cancelled_pending": self.cancelled_pending,
            "cancelled_after_chunk": self.cancelled_after_chunk,
            "background_dispatches": self.background_dispatches,
            "foreground_reserve_dispatches": self.foreground_reserve_dispatches,
            "covered_chunks_skipped": self.covered_chunks_skipped,
            "fairness_rotations": self.fairness_rotations,
            "aged_dispatches": self.aged_dispatches,
            "retry_lane_skips": self.retry_lane_skips,
            "max_dispatch_bypass": self.max_dispatch_bypass,
            "running_background_chunks": self._running_background_count(),
            "active": active,
            "pending": pending,
            "ready_chunks": len(self._ready),
            "running_chunks": len(self._tasks),
            "max_concurrency": self._max_concurrency,
            "next_drain_in_ms": self._next_drain_in_ms(),
            "rate_limited_skips": self.rate_limited_skips,
            "exchange_rate_limit_deferrals": self.exchange_rate_limit_deferrals,
            "deferred_chunks": len(deferred),
            "deferred": sorted(
                deferred,
                key=lambda item: (int(item["retry_at_ms"] or 0), item["chunk_id"]),
            ),
            "buckets": {
                key: bucket.snapshot()
                for key, bucket in sorted(self._buckets.items())
            },
            "scheduler_buckets": {
                key: bucket.snapshot()
                for key, bucket in sorted(self._buckets.items())
            },
            "coverage": {
                ":".join(series): {"covered_ranges": ranges, "missing_ranges": []}
                for series, ranges in sorted(self._coverage.items())
            },
            "recent_outcomes": {
                request_id: self._outcome_snapshot(outcome)
                for request_id, outcome in list(self._outcomes.items())[-20:]
            },
        }

    def _replace_pending_chunks(self, state: _RequestState) -> None:
        replaced_chunk_ids = set(state.chunk_ids)
        for chunk_id in replaced_chunk_ids:
            self._chunks.pop(chunk_id, None)
        if replaced_chunk_ids:
            self._ready = [
                item for item in self._ready if item[3] not in replaced_chunk_ids
            ]
            heapq.heapify(self._ready)
        state.chunk_ids = []
        state.completed = 0
        state.failed = None
        state.outcomes = []
        state.attempts = 0
        state.bars_loaded = 0

        for chunk in self._split_request(state.request):
            self._chunks[chunk.chunk_id] = chunk
            state.chunk_ids.append(chunk.chunk_id)
            self._push_ready(chunk)

    def _split_request(self, request: RepairRequest) -> list[_FetchChunk]:
        interval_ms = parse_interval_ms(request.interval) or 60_000
        work_plan = self._source_aware_chunk_plan(request, self._chunk_bars)
        target_chunk_bars = max(1, int(work_plan.effective_target_bars or 1))
        windows = self._session_windows(request, target_chunk_bars)
        if windows is None:
            windows = self._wall_clock_windows(request, interval_ms, target_chunk_bars)
        chunks: list[_FetchChunk] = []
        for sequence, (start, chunk_end, actual_target_bars) in enumerate(windows):
            chunk_work_plan = self._source_aware_chunk_plan(
                request,
                actual_target_bars,
                source_row_budget=work_plan.source_row_budget,
            )
            chunk_request = RepairRequest(
                symbol=request.symbol,
                interval=request.interval,
                start_ms=start,
                end_ms=chunk_end,
                exchange=request.exchange,
                market_type=request.market_type,
                reason=request.reason,
                priority=request.priority,
                requester=request.requester,
                wait_policy=request.wait_policy,
                metadata={
                    **request.metadata,
                    **chunk_work_plan.to_metadata(),
                    "parent_request_id": request.request_id,
                    "chunk_sequence": sequence,
                    "ledger_range": {
                        "start_ms": int(request.start_ms),
                        "end_ms": int(request.end_ms),
                    },
                },
                request_id=request.request_id,
                _native_progress=(request._native_progress.subset(start, chunk_end)
                                  if request._native_progress is not None else None),
            )
            chunks.append(_FetchChunk(
                chunk_id=f"{request.request_id}:{sequence}",
                parent_id=request.request_id,
                request=chunk_request,
                sequence=sequence,
            ))
        if self._newest_first(request):
            return list(reversed(chunks))
        return chunks

    def _wall_clock_windows(
        self,
        request: RepairRequest,
        interval_ms: int,
        target_chunk_bars: int,
    ) -> list[tuple[int, int, int]]:
        """One run of chunks per planned range, each ``target_chunk_bars`` buckets wide."""
        spec = parse_interval_spec(request.interval)
        windows: list[tuple[int, int, int]] = []
        for planned_start, planned_end in self._planned_ranges(request):
            start = planned_start
            while start <= planned_end:
                if spec is not None and spec.timezone:
                    # Local midnights may be 23 or 25 hours apart.
                    count, last = _take_opens(
                        start, planned_end, target_chunk_bars,
                        spec=spec, width_ms=interval_ms, monthly=False,
                    )
                    windows.append((start, last, count))
                    start = spec.next_ms(last)
                else:
                    chunk_end = min(planned_end, start + (target_chunk_bars - 1) * interval_ms)
                    windows.append((start, chunk_end, (chunk_end - start) // interval_ms + 1))
                    start = chunk_end + interval_ms
        return windows

    def _session_windows(
        self,
        request: RepairRequest,
        target_chunk_bars: int,
    ) -> list[tuple[int, int, int]] | None:
        """Chunks of ``target_chunk_bars`` expected bars that may span market closures.

        The history planner returns one fetch range per run of consecutive
        opens, so on a session calendar daily bars break at every weekend.
        One chunk per range sent a request per week: about 110 for a cold
        500-bar daily chart. Ranges separated only by closures (no expected
        open between them) form one span here, and chunks count expected bars,
        not wall time. A gap with an expected open (a hole between merged
        requests' ranges, say) still splits the work. Intraday bars keep one
        chunk per session (see ``_closure_calendar``).

        Each chunk is still verified against every expected open inside it
        (``BackfillExecution._verify_request_range``), so closures inside a
        chunk do not weaken the continuity check. Returns ``None`` where the
        wall-clock split applies: no market-schedule calendar, or a calendar
        that fails.
        """
        calendar = self._closure_calendar(request)
        spec = parse_interval_spec(request.interval)
        width_ms = parse_interval_ms(request.interval)
        if calendar is None or spec is None or not width_ms or width_ms <= 0:
            return None
        planned = self._planned_ranges(request)
        try:
            spans = self._closure_spans(planned, calendar, request.interval)
        except Exception:
            logger.debug(
                "Closure merging fell back to per-range chunks for %s@%s",
                request.symbol, request.interval, exc_info=True,
            )
            return None
        monthly = is_monthly_interval(request.interval)
        windows: list[tuple[int, int, int]] = []
        for span in spans:
            # Windows tile the span without a gap, so no open is left out
            # even if a range does not start on the interval grid.
            window_start, bars = span[0][0], 0
            for range_start, range_end in span:
                cursor = range_start
                while cursor <= range_end:
                    take, last = _take_opens(
                        cursor, range_end, target_chunk_bars - bars,
                        spec=spec, width_ms=width_ms, monthly=monthly,
                    )
                    bars += take
                    if bars >= target_chunk_bars:
                        windows.append((window_start, last, bars))
                        window_start, bars = last + 1, 0
                    cursor = spec.next_ms(last) if monthly else last + width_ms
            span_end = span[-1][1]
            if bars:
                windows.append((window_start, span_end, bars))
            elif windows[-1][1] < span_end:
                windows[-1] = (windows[-1][0], span_end, windows[-1][2])
        return windows

    def _closure_calendar(self, request: RepairRequest) -> TradingCalendar | None:
        """The market schedule the planner used, if its closures can be merged over.

        Daily and coarser bars, on a calendar whose closed dates carry no
        provider rows (``closed_dates_have_no_rows``). A window across an
        intraday closure receives rows the host does not expect there (Alpaca
        extended hours, Twelve Data forex on Sunday UTC); those are filtered or
        fail bar validation, which can end paging early or discard the page.
        So intraday bars merge only where the calendar says its provider pages
        across those closures safely (``spans_intraday_closures``: Alpaca's
        built 1h, 2h and 4h). Always-open calendars have no closures; their
        subclasses (native sparse seconds, trade candles) skip learned-empty
        buckets that a provider still pays wall time for.
        """
        width_ms = parse_interval_ms(request.interval)
        intraday = not is_monthly_interval(request.interval) and (width_ms is None or width_ms < 86_400_000)
        calendar_id = request.metadata.get("history_calendar_id")
        if not isinstance(calendar_id, str) or not calendar_id:
            return None
        try:
            calendar = self._calendars.get(calendar_id)
        except Exception:
            logger.debug("History calendar %s is unavailable", calendar_id, exc_info=True)
            return None
        if calendar is None or isinstance(calendar, AlwaysOpenCalendar):
            return None
        if intraday:
            spans = getattr(calendar, "spans_intraday_closures", None)
            return calendar if callable(spans) and spans(request.interval) is True else None
        if getattr(calendar, "closed_dates_have_no_rows", False) is not True:
            return None
        return calendar

    @staticmethod
    def _closure_spans(
        planned: list[tuple[int, int]],
        calendar: TradingCalendar,
        interval: str,
    ) -> list[list[tuple[int, int]]]:
        spans: list[list[tuple[int, int]]] = []
        for start, end in planned:
            if spans:
                previous_end = spans[-1][-1][1]
                if (
                    previous_end + 1 <= start - 1
                    and calendar.first_expected_open(previous_end + 1, start - 1, interval) is None
                ):
                    spans[-1].append((start, end))
                    continue
            spans.append([(start, end)])
        return spans

    def _source_aware_chunk_plan(
        self,
        request: RepairRequest,
        requested_target_bars: int,
        *,
        source_row_budget: int | None = None,
    ) -> IntervalWorkPlan:
        budget = self._chunk_bars if source_row_budget is None else source_row_budget
        local_budget = budget
        page_size = request.metadata.get("history_page_size")
        if request.metadata.get("symbol_history_served") == "derive":
            # The source piece has already committed. Group its local folds
            # instead of paying one ledger/verification cycle per candle when
            # a venue's REST page is small. Physical fetches still use the
            # provider's own paging and admission if inputs changed meanwhile.
            if source_row_budget is None:
                budget = min(MAX_PIECE_BARS, self._chunk_bars * 4)
        elif isinstance(page_size, int) and not isinstance(page_size, bool) and page_size > 0:
            budget = min(budget, page_size)
        try:
            route = self._interval_resolver.resolve(
                exchange=request.exchange,
                market_type=request.market_type,
                interval=request.interval,
                purpose=IntervalPurpose.HISTORY,
            )
            requested = max(1, int(requested_target_bars))
            plan = build_interval_work_plan(route, requested, budget)
            if (budget < local_budget and plan.derived and plan.base_interval == "1m"
                    and request.exchange == "okx" and request.market_type in {"spot", "futures"}
                    and request.metadata.get("history_calendar_id") == "crypto.24x7.utc"
                    and request.metadata.get("bounded_history_batch_contract") is None
                    and request.metadata.get("required_history_composition") is None
                    and ((identity := identity_from_metadata(request.exchange, request.metadata)) is None
                         or identity.is_legacy_default_for(request.exchange))
                    and self._is_interactive(request)
                    and route.spec.alignment is IntervalAlignment.FIXED_EPOCH and not route.spec.phase_ms
                    and request.start_ms % route.spec.nominal_ms == request.end_ms % route.spec.nominal_ms == 0):
                # An aligned custom gap fetches exactly N full target buckets.
                # The three lookaround buckets are local reconstruction work.
                # Keep both bounds: N * factor <= provider page, and the
                # padded total <= scheduler budget (89m fits 3 per OKX page).
                padded = min(local_budget, budget + plan.source_padding_bars * plan.source_factor)
                plan = build_interval_work_plan(route, requested, padded)
            if plan.effective_target_bars > 0:
                return plan
            # One derived candle can legitimately exceed the ordinary source
            # page size (for example a monthly target sourced from minutes).
            # Admit exactly one target with an explicit, finite source budget
            # instead of falling back to the old unbounded target chunk.
            minimum_budget = max(1, (plan.source_padding_bars + 1) * plan.source_factor)
            return build_interval_work_plan(route, 1, minimum_budget, plan.source_padding_bars)
        except Exception:
            logger.debug(
                "Source-aware chunk planning fell back to native sizing for %s@%s",
                request.symbol,
                request.interval,
                exc_info=True,
            )
            requested = max(1, int(requested_target_bars))
            effective = min(requested, max(1, budget))
            return IntervalWorkPlan(
                requested_target_bars=requested,
                effective_target_bars=effective,
                base_interval=request.interval,
                source_factor=1,
                source_padding_bars=0,
                planned_source_rows=effective,
                source_row_budget=budget,
                budget_limited=effective < requested,
                derived=False,
            )

    @staticmethod
    def _planned_ranges(request: RepairRequest) -> list[tuple[int, int]]:
        raw_ranges = request.metadata.get("history_fetch_ranges")
        if not isinstance(raw_ranges, list):
            return [(int(request.start_ms), int(request.end_ms))]
        ranges: list[tuple[int, int]] = []
        for raw in raw_ranges:
            if not isinstance(raw, dict):
                continue
            try:
                start_ms = max(int(request.start_ms), int(raw["start_ms"]))
                end_ms = min(int(request.end_ms), int(raw["end_ms"]))
            except (KeyError, TypeError, ValueError):
                continue
            if start_ms <= end_ms:
                ranges.append((start_ms, end_ms))
        if not ranges:
            return [(int(request.start_ms), int(request.end_ms))]
        # Overlapping windows would fetch the same opens twice. Adjacent
        # target opens leave no bucket between them; off-grid bounds keep
        # ordinary inclusive-range adjacency.
        spec = parse_interval_spec(request.interval)
        merged: list[tuple[int, int]] = []
        for start, end in sorted(ranges):
            if merged:
                previous = merged[-1][1]
                edge = (spec.next_ms(previous) if spec is not None
                        and spec.floor_ms(previous) == previous
                        and spec.floor_ms(start) == start else previous + 1)
                if start <= edge:
                    merged[-1] = (merged[-1][0], max(previous, end))
                    continue
            merged.append((start, end))
        return merged

    @staticmethod
    def _newest_first(request: RepairRequest) -> bool:
        reasons = {
            part.strip()
            for part in str(request.reason or "").split("+")
            if part.strip()
        }
        if "ledger_recovery" in reasons and request.metadata.get("required_history_composition"):
            return True
        return bool(reasons & {
            "initial_history",
            "active_history_hydration",
            "visible_load_more",
            "visible_range_gap",
            "visible_seed_gap",
            "tail_gap",
            "latest_refresh",
        })

    def _push_ready(
        self,
        chunk: _FetchChunk,
        *,
        preserve_sequence: bool = False,
    ) -> None:
        if not preserve_sequence or chunk.queue_sequence <= 0:
            self._seq += 1
            chunk.queue_sequence = self._seq
        heapq.heappush(
            self._ready,
            (
                int(chunk.request.priority or 100),
                int(chunk.request.metadata.get("created_at_ms", 0) or 0),
                chunk.queue_sequence,
                chunk.chunk_id,
            ),
        )

    def _pop_ready(self):
        # Public admission cannot age work that never leaves the business
        # queue. Give bypassed chunks a dispatch turn as well; the ordinary
        # eligibility, same-series, quota and concurrency checks still apply.
        aged = [item for item in self._ready
                if (chunk := self._chunks.get(item[3])) is not None
                and chunk.dispatch_bypasses >= self.max_dispatch_bypass]
        def turn(row):
            chunk = self._chunks.get(row[3])
            state = self._requests.get(chunk.parent_id) if chunk is not None else None
            return state.last_dispatch_sequence if state is not None else 0
        if aged:
            item = min(aged, key=lambda row: row[2])
        else:
            # Avoiding only the immediately previous owner alternates the
            # first two large requests forever ahead of a third/fourth chart.
            # Store one turn on the existing request owner, not another queue.
            item = min(self._ready, key=lambda row: (row[0], turn(row), row[1], row[2]))
            if item != self._ready[0]:
                self.fairness_rotations += 1
            item = self._prefer_discarded_candle(item)
        self._ready.remove(item)
        heapq.heapify(self._ready)
        return item

    def _prefer_discarded_candle(self, item: tuple[int, int, int, str]) -> tuple[int, int, int, str]:
        """Spend at most one page turn per completed chunk on a newer hole.

        The page has already won its turn. Leave aged work alone, and run
        the reread through all of the ordinary eligibility and quota checks.
        """
        chunk = self._chunks.get(item[3])
        if chunk is None or not chunk.request.metadata.get("required_history_composition"):
            return item
        page = self._requests.get(chunk.parent_id)
        series = self._series.get(chunk.request.series_key)
        if (page is None or page.completed <= page.last_reread_turn or not self._is_interactive(chunk.request)
                or series is None or series.active or len(series.pending) < 2):
            return item
        for key in series.pending:
            other = self._requests.get(key)
            if other is None or other.total != 1 or other.stale or other.cancel_requested:
                continue
            new = other.request
            if (new.start_ms <= chunk.request.end_ms or new.start_ms != new.end_ms
                    or not new.metadata.get("query_reason") or not self._is_interactive(new)
                    or not self._can_coalesce(page.request, new) or not self._covers(page.request, new)):
                continue
            for ready in self._ready:
                if ready[3] == other.chunk_ids[0]:
                    page.last_reread_turn = page.completed
                    return ready
        return item

    @staticmethod
    def _shared_gap_input(request: RepairRequest) -> tuple[tuple[str, ...], int, int] | None:
        work_plan = request.metadata.get("interval_work_plan", {})
        if (not reuses_bybit_gap_inputs(request.exchange, request.market_type, request.requester)
                or work_plan.get("base_interval") != "5m"):
            return None
        spec = parse_interval_spec(request.interval)
        if spec is None:
            return None
        series = request.series_key
        return (*series[:3], *series[4:]), request.start_ms, spec.next_ms(request.end_ms)

    def _shared_gap_input_active(self, request: RepairRequest) -> bool:
        source = self._shared_gap_input(request)
        if source is None:
            return False
        series, start, end = source
        for chunk_id in self._tasks:
            active = self._chunks.get(chunk_id)
            if active is None:
                continue
            other = self._shared_gap_input(active.request)
            if other is not None and series == other[0] and start < other[2] and other[1] < end:
                return True
        return False

    def _drain(self) -> None:
        get_public_admission().refresh()
        if self._shutdown:
            return
        if len(self._tasks) >= self._max_concurrency and not self._has_foreground_reserve():
            return
        skipped: list[tuple[int, int, int, str]] = []
        next_delay: float | None = None
        # Read once per pass: a gap audit can queue thousands of chunks, and
        # this pass changes no deferred chunk it would find.
        retrying_series = self._series_with_foreground_retry()
        try:
            # Take one eligibility snapshot. Repeatedly ranking and popping
            # every deferred candle is quadratic and can let a probe expire
            # halfway through the pass, starting an older candle first.
            now = time.monotonic()
            runnable = []
            for item in self._ready:
                chunk = self._chunks.get(item[3])
                if chunk is not None and chunk.eligible_at_monotonic > now:
                    skipped.append(item)
                    delay = chunk.eligible_at_monotonic - now
                    next_delay = delay if next_delay is None else min(next_delay, delay)
                else:
                    runnable.append(item)
            if skipped:
                self._ready = runnable
                heapq.heapify(self._ready)
            while self._ready and (len(self._tasks) < self._max_concurrency or self._has_foreground_reserve()):
                item = self._pop_ready()
                chunk = self._chunks.get(item[3])
                if chunk is None:
                    continue
                state = self._requests.get(chunk.parent_id)
                if state is None or state.stale or state.failed is not None:
                    self._chunks.pop(chunk.chunk_id, None)
                    continue
                using_foreground_reserve = len(self._tasks) >= self._max_concurrency
                if (
                    using_foreground_reserve
                    and not self._can_use_foreground_reserve(chunk.request)
                ):
                    skipped.append(item)
                    continue
                now_monotonic = time.monotonic()
                series = self._series.setdefault(chunk.request.series_key, _SeriesState())
                # Leave overlapping Bybit component work in the queue. When
                # it runs it can read the canonical inputs the first job wrote.
                if series.active is not None or self._shared_gap_input_active(chunk.request):
                    skipped.append(item)
                    continue
                if self._is_background(chunk.request) and (
                    self._running_background_count() >= 1
                    or (chunk.dispatch_bypasses < self.max_dispatch_bypass
                        and self._has_foreground_work(skipped))
                ):
                    skipped.append(item)
                    continue
                if (
                    chunk.request.series_key in retrying_series
                    and self._is_background(chunk.request)
                    and chunk.dispatch_bypasses < self.max_dispatch_bypass
                ):
                    self.retry_lane_skips += 1
                    skipped.append(item)
                    continue
                fairness_lane = (
                    int(chunk.request.priority or 100),
                    self._is_background(chunk.request),
                )
                fairness_owner = self._fairness_owner(chunk.request)
                if (
                    chunk.dispatch_bypasses < self.max_dispatch_bypass
                    and self._last_dispatch_owner.get(fairness_lane) == fairness_owner
                    and self._has_fairness_alternative(chunk, lane=fairness_lane)
                ):
                    self.fairness_rotations += 1
                    skipped.append(item)
                    continue
                bucket = self._bucket_for(chunk.request)
                now_ms = int(time.time() * 1000)
                if not bucket.try_acquire(now_ms):
                    self.rate_limited_skips += 1
                    delay = bucket.next_available_delay(now_ms)
                    next_delay = delay if next_delay is None else min(next_delay, delay)
                    skipped.append(item)
                    continue

                chunk.eligible_at_monotonic = 0.0
                chunk.retry_at_ms = None
                chunk.defer_reason = None
                chunk.rate_limit_bucket = None
                series.active = chunk.parent_id
                if chunk.parent_id in series.pending:
                    series.pending.remove(chunk.parent_id)
                # A fresh context: a drain runs wherever it is triggered (a
                # submit inside another run's acquisition scope, a finished
                # chunk's task, a timer scheduled there), and create_task would
                # copy that run's fence, computation, fetch-gate and
                # memory-lease ContextVars into this chunk. Each run acquires
                # its own; deletion permission travels in the request metadata.
                task = asyncio.create_task(
                    self._run_chunk(chunk),
                    name=(
                        "backfill-chunk:"
                        f"{chunk.request.exchange}:{chunk.request.market_type}:"
                        f"{chunk.request.symbol}@{chunk.request.interval}:"
                        f"{chunk.sequence}"
                    ),
                    context=contextvars.Context(),
                )
                self._tasks[chunk.chunk_id] = task
                aged_dispatch = chunk.dispatch_bypasses >= self.max_dispatch_bypass
                if aged_dispatch:
                    self.aged_dispatches += 1
                chunk.dispatch_bypasses = 0
                for pending in (*self._ready, *skipped):
                    waiting = self._chunks.get(pending[3])
                    if waiting is not None and waiting.eligible_at_monotonic <= now_monotonic:
                        waiting.dispatch_bypasses = (0 if aged_dispatch else
                            min(self.max_dispatch_bypass, waiting.dispatch_bypasses + 1))
                self._last_dispatch_owner[fairness_lane] = fairness_owner
                self._seq += 1
                for owner_state in self._requests.values():
                    if self._same_fairness_owner(owner_state.request, chunk.request):
                        owner_state.last_dispatch_sequence = self._seq
                if self._is_background(chunk.request):
                    self._active_background_chunks.add(chunk.chunk_id)
                    self.background_dispatches += 1
                else:
                    self._active_foreground_chunks.add(chunk.chunk_id)
                    if using_foreground_reserve:
                        self.foreground_reserve_dispatches += 1
                task.add_done_callback(
                    lambda _task, chunk_id=chunk.chunk_id: (
                        self._active_foreground_chunks.discard(chunk_id),
                        self._active_background_chunks.discard(chunk_id),
                    )
                )
        finally:
            for item in skipped:
                heapq.heappush(self._ready, item)
            if next_delay is not None and self._ready:
                self._schedule_drain(next_delay)
            elif not self._ready:
                self._cancel_drain_timer()

    @staticmethod
    def _is_background(request: RepairRequest) -> bool:
        reasons = BackfillScheduler._reasons(request)
        return bool(reasons) and reasons.issubset(_BACKGROUND_BACKFILL_REASONS)

    @staticmethod
    def _reasons(request: RepairRequest) -> set[str]:
        return {
            part.strip()
            for part in str(request.reason or "").split("+")
            if part.strip()
        }

    @classmethod
    def _is_interactive(cls, request: RepairRequest) -> bool:
        reasons = cls._reasons(request)
        if reasons & _INTERACTIVE_BACKFILL_REASONS:
            return True
        # The initial chart's bounded /latest repair is intentionally tagged
        # as an internal completion event, but it is still foreground demand.
        # Admit only that explicit API requester; generic query_latest callers
        # must not consume the single maintenance reserve.
        return (
            "latest_refresh" in reasons
            and (request.requester == "klines_latest" or bool(request.metadata.get("_api_latest_interest")))
        )

    @classmethod
    def _is_maintenance(cls, request: RepairRequest) -> bool:
        reasons = cls._reasons(request)
        return (
            bool(reasons)
            and not cls._is_interactive(request)
            and reasons.issubset(_MAINTENANCE_BACKFILL_REASONS)
        )

    def _has_foreground_reserve(self) -> bool:
        """Only a single-lane maintenance job leaves one interactive slot."""
        if self._max_concurrency != 1 or len(self._tasks) != 1:
            return False
        active_chunk_id = next(iter(self._tasks), None)
        active_chunk = self._chunks.get(active_chunk_id or "")
        return active_chunk is not None and self._is_maintenance(active_chunk.request)

    def _can_use_foreground_reserve(self, request: RepairRequest) -> bool:
        return self._is_interactive(request) and self._has_foreground_reserve()

    def _can_protect_deferred_quota(self, request: RepairRequest) -> bool:
        # The business owner already chose the running jobs. A queued chunk
        # cannot fence their physical dependencies while every slot it could
        # use is occupied, including by a different series.
        return (not self._shutdown
            and (len(self._tasks) < self._max_concurrency
                 or self._can_use_foreground_reserve(request))
            and not self._shared_gap_input_active(request)
            and (not self._is_background(request) or self._running_background_count() < 1))

    def _running_background_count(self) -> int:
        return len(self._active_background_chunks)

    @staticmethod
    def _fairness_owner(request: RepairRequest) -> str:
        """Return a stable app/window/cell owner for equal-priority rotation."""
        metadata = request.metadata or {}
        structured = [
            str(metadata.get(key) or "").strip()
            for key in ("app_id", "workspace_id", "window_id", "cell_id")
        ]
        if any(structured):
            return "/".join(value or "_" for value in structured)
        demand_scope = str(metadata.get("demand_scope") or "").strip()
        if demand_scope:
            return demand_scope
        # Separate recovered composition work from the incompatible broad
        # audit of the same symbol. Both retain ordinary recovery priority.
        if request.requester == "ledger_reconcile" and metadata.get("required_history_composition"):
            return f"ledger_reconcile:composed:{':'.join(request.series_key)}"
        return f"{request.requester}:{':'.join(request.series_key)}"

    @classmethod
    def _same_fairness_owner(cls, first: RepairRequest, second: RepairRequest) -> bool:
        return (int(first.priority or 100) == int(second.priority or 100)
            and cls._is_background(first) == cls._is_background(second)
            and cls._fairness_owner(first) == cls._fairness_owner(second))

    def _has_fairness_alternative(
        self,
        current: _FetchChunk,
        *,
        lane: tuple[int, bool],
    ) -> bool:
        current_owner = self._fairness_owner(current.request)
        now = time.monotonic()
        for item in self._ready:
            if int(item[0]) != lane[0]:
                continue
            candidate = self._chunks.get(item[3])
            if candidate is None or candidate.eligible_at_monotonic > now:
                continue
            if self._is_background(candidate.request) != lane[1]:
                continue
            state = self._requests.get(candidate.parent_id)
            if state is None or state.stale or state.failed is not None:
                continue
            series = self._series.get(candidate.request.series_key)
            if ((series is not None and series.active is not None)
                    or self._shared_gap_input_active(candidate.request)):
                continue
            if self._fairness_owner(candidate.request) != current_owner:
                return True
        return False

    def _has_foreground_active(self) -> bool:
        return bool(self._active_foreground_chunks)

    def _has_foreground_work(
        self,
        extra: Iterable[tuple[int, int, int, str]] = (),
    ) -> bool:
        if self._has_foreground_active():
            return True
        for item in (*self._ready, *tuple(extra)):
            chunk = self._chunks.get(item[3])
            if (chunk is None or self._is_background(chunk.request)
                    or chunk.eligible_at_monotonic > time.monotonic()):
                continue
            state = self._requests.get(chunk.parent_id)
            if state is not None and not state.stale and state.failed is None:
                return True
        return False

    def _series_with_foreground_retry(self) -> set[tuple[str, ...]]:
        """Return series whose foreground request waits out a retry backoff.

        A retry backoff (``RepairRetryDeferred``) hands the series lane back,
        but the request needs it again in seconds: a range that starts before
        a listing is proven empty by seeing the same empty page on two
        attempts. A background chunk that took the lane in between ran ahead
        of it for as long as it held the lane. In RC 32 that was a gap audit's
        monthly archive import (61 s, retried on family changes), so Go to
        date before the listing gave up after its 60 s budget. ``_drain``
        keeps background chunks off these series only; background work on
        other series and work that already holds a lane are unaffected, and
        the usual bypass limit still lets a background chunk through.
        """
        series: set[tuple[str, ...]] = set()
        for chunk in self._chunks.values():
            if (chunk.defer_reason != _RETRY_BACKOFF_REASON
                    or chunk.request.series_key in series
                    or self._is_background(chunk.request)):
                continue
            state = self._requests.get(chunk.parent_id)
            if (state is not None and not state.stale and state.failed is None
                    and not state.cancel_requested):
                series.add(chunk.request.series_key)
        return series

    def has_foreground_work(self) -> bool:
        """Return whether runnable/active foreground work needs execution capacity.

        Quota-deferred work protects only its shared resource through public
        admission; independent background resources remain usable.
        """

        return self._has_foreground_work()

    def composed_input_ranges(self) -> dict[tuple, list[tuple[int, int]]]:
        """Snapshot half-open inputs of active, explicitly composed chart reads.

        A sparse edge on a minute grid and a contiguous hourly interior
        describe one target. The unrequested minutes in between are not an
        invitation to backfill years of data during that read.
        """
        ranges: dict[tuple, list[tuple[int, int]]] = {}
        for state in self._requests.values():
            request = state.request
            contract = request.metadata.get("required_history_composition")
            if (not contract or state.stale or state.failed is not None or state.cancel_requested
                    or not self._is_interactive(request) or len(request.series_key) != 4):
                continue
            try:
                declaration = self._interval_resolver.history_composition_routes(
                    exchange=request.exchange, market_type=request.market_type, interval=request.interval)
            except IntervalResolutionError:
                continue
            if declaration is None or declaration[0].contract_id != contract:
                continue
            width = parse_interval_ms(request.interval)
            windows = [(start, end + width) for start, end in self._planned_ranges(request)]
            for route in declaration[1]:
                key = (*request.series_key[:3], route.canonical_interval)
                ranges.setdefault(key, []).extend(windows)
        return ranges

    def has_backfill_work(self) -> bool:
        """Return whether any runnable/deferred/running repair owns resources.

        Speculative producers use this stronger admission fence so they do not
        add network pressure behind maintenance work merely because no visible
        chart request is currently queued.
        """

        if self._tasks:
            return True
        for item in self._ready:
            chunk = self._chunks.get(item[3])
            if chunk is None or chunk.eligible_at_monotonic > time.monotonic():
                continue
            state = self._requests.get(chunk.parent_id)
            if state is not None and not state.stale and state.failed is None:
                return True
        return False

    def foreground_idle_seconds(self) -> float:
        if self.has_foreground_work():
            return 0.0
        if self._last_foreground_activity_at <= 0:
            return float("inf")
        return max(0.0, time.monotonic() - self._last_foreground_activity_at)

    def _schedule_drain(self, delay: float) -> None:
        if self._shutdown:
            return
        delay = max(float(delay), 0.01)
        loop = asyncio.get_running_loop()
        when = loop.time() + delay
        if (
            self._drain_timer is not None
            and not self._drain_timer.cancelled()
            and self._next_drain_at is not None
            and self._next_drain_at <= when
        ):
            return
        self._cancel_drain_timer()
        self._next_drain_at = when
        self._drain_timer = loop.call_later(delay, self._run_scheduled_drain)

    def _run_scheduled_drain(self) -> None:
        self._drain_timer = None
        self._next_drain_at = None
        self._drain()

    def _cancel_drain_timer(self) -> None:
        if self._drain_timer is not None and not self._drain_timer.cancelled():
            self._drain_timer.cancel()
        self._drain_timer = None
        self._next_drain_at = None

    def _next_drain_in_ms(self) -> int | None:
        if self._next_drain_at is None:
            return None
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return None
        return max(0, int((self._next_drain_at - loop.time()) * 1000))

    def _competing_chart(self, chunk: _FetchChunk) -> bool:
        """Apply the same chart priority to grouping and optional next-page reads."""
        return any(
            peer.parent_id != chunk.parent_id
            and peer.request.priority <= chunk.request.priority
            and self._is_interactive(peer.request)
            and (owner := self._requests.get(peer.parent_id)) is not None
            and not owner.stale and not owner.cancel_requested and owner.failed is None
            for peer in self._chunks.values()
        )

    def _cold_group(self, chunk: _FetchChunk) -> RepairRequest | None:
        """Offer adjacent, untouched candles from the same cold viewport.

        Keep the first candle independent. A fixed mixed cover has no
        lookaround, so its reserved three padding buckets can instead join
        contiguous older work. Only actual committed ranges retire the
        original single-candle chunks.
        """
        request = chunk.request
        metadata = request.metadata
        if (not metadata.get("required_history_composition") or chunk.defer_count
                or metadata.get("resume_cold_cover")
                or request.start_ms != request.end_ms or metadata.get("query_reason") != "query_empty"
                or metadata.get("history_calendar_id") != "crypto.24x7.utc"
                or "initial_history" not in self._reasons(request)):
            return None
        state = self._requests[chunk.parent_id]
        plan = metadata["interval_work_plan"]
        if not state.completed or plan["source_factor"] <= MAX_PIECE_BARS:
            return None
        width = parse_interval_ms(request.interval)
        if not width or request.start_ms % width:
            return None
        # A short page is latency-sensitive throughout. Count the original
        # demand, since covered siblings leave the scheduler as we progress.
        padding = plan["source_padding_bars"]
        group_size = min(4, 1 + padding)
        if state.request.end_ms - state.request.start_ms < 2 * group_size * width:
            return None
        # Dispatch fairness rotates per chunk, not per HTTP page. A group
        # can occupy nine REST turns. Keep rotations short while another
        # visible page of equal or higher priority still needs the lane.
        # A warm tail can share just one chunk with the visible page.
        # Its parent retains that rank after the visible chunk has finished.
        if self._competing_chart(chunk):
            return None
        start = request.start_ms
        now = time.monotonic()
        for offset in range(1, group_size):
            older = self._chunks.get(f"{chunk.parent_id}:{chunk.sequence - offset}")
            # A startup probe briefly holds untouched siblings. An expired
            # hold is not an actual attempt or a pending provider cooldown.
            if (older is None or older.defer_count or older.request.metadata.get("resume_cold_cover")
                    or older.eligible_at_monotonic > now
                    or older.request.priority != request.priority or older.request.reason != request.reason
                    or older.request.start_ms != start - width or older.request.end_ms != start - width):
                break
            start -= width
        if start == request.start_ms:
            return None
        count = (request.end_ms - start) // width + 1
        work = dict(plan, requested_target_bars=count, effective_target_bars=count,
                    source_padding_bars=padding - count + 1)
        return replace(request, start_ms=start, metadata={**metadata, "interval_work_plan": work})

    def _lookahead_successor(self, chunk, first):
        request = chunk.request
        width = parse_interval_ms(request.interval)
        if (not width or (request.start_ms - first) % width or request.start_ms < first
                or request.metadata.get("interval_work_plan", {}).get("source_factor", 0) <= MAX_PIECE_BARS):
            return None
        offset = (request.start_ms - first) // width + 1
        peer = self._chunks.get(f"{chunk.parent_id}:{chunk.sequence - offset}")
        if (peer is None or peer.request.end_ms != first - width
                or peer.request.start_ms != peer.request.end_ms or peer.defer_count
                or peer.request.metadata.get("resume_cold_cover")
                or peer.request.priority != request.priority or peer.request.reason != request.reason):
            return None

        def live():
            state = self._requests.get(chunk.parent_id)
            return (state is not None and state.completed and not state.cancel_requested
                    and not state.stale and state.failed is None and not self._shutdown
                    and self._chunks.get(peer.chunk_id) is peer and len(self._tasks) == 1
                    and peer.eligible_at_monotonic <= time.monotonic()
                    and not self._competing_chart(peer))

        return (peer, self._cold_group(peer), live) if live() else None

    async def _run_chunk(self, chunk: _FetchChunk) -> None:
        from app.data_engine.backfill.lookahead import ColdTurn, current_turn
        turn = None
        request = chunk.request
        if (self._max_concurrency == 1 and request.exchange == "binance" and request.market_type == "futures"
                and request.metadata.get("required_history_composition")
                and request.metadata.get("query_reason") == "query_empty"
                and "initial_history" in self._reasons(request)):
            turn = ColdTurn(chunk.read_ahead, lambda first: self._lookahead_successor(chunk, first))
            chunk.read_ahead = None
        token = current_turn.set(turn)
        verified = False
        foreground_chunk = not self._is_background(chunk.request)
        if foreground_chunk:
            self._active_foreground_chunks.add(chunk.chunk_id)
        else:
            self._active_background_chunks.add(chunk.chunk_id)
        try:
            try:
                if chunk.public_demand is None:
                    chunk.public_demand = PublicDemand(
                        TrafficClass.INTERACTIVE if foreground_chunk else TrafficClass.BACKGROUND,
                        owner=chunk.parent_id, purpose=chunk.request.reason, defer=True,
                        # Range merges reuse chunk IDs. Only this exact plan
                        # instance may retain quota priority while deferred.
                        alive=lambda: (self._chunks.get(chunk.chunk_id) is chunk
                            and (state := self._requests.get(chunk.parent_id)) is not None
                            and not state.stale and not state.cancel_requested and state.failed is None),
                    )
                get_public_admission().forget(chunk.public_demand)
                with public_demand(chunk.public_demand):
                    proposal = self._cold_group(chunk)
                    chunk.request._cold_group = proposal
                    try:
                        outcome = await self._execute(chunk.request)
                    except RateLimitDeferred:
                        # A group is a temporary copy. If native pages were
                        # committed before deferral, each original candle must
                        # resume its own grid instead of treating the partial
                        # writes as unrelated warm history.
                        if (proposal is not None and proposal.metadata.get("resume_cold_cover")
                                and self._chunks.get(chunk.chunk_id) is chunk):
                            count = proposal.metadata["interval_work_plan"]["effective_target_bars"]
                            for offset in range(count):
                                peer = self._chunks.get(f"{chunk.parent_id}:{chunk.sequence - offset}")
                                if peer is not None:
                                    peer.request.metadata["resume_cold_cover"] = True
                        raise
                    finally:
                        chunk.request._cold_group = None
                    if (proposal is not None and outcome.verified_contiguous is True
                            and outcome.request.start_ms == proposal.start_ms):
                        # Verification, progress and the coverage receipt
                        # describe the same admitted range.
                        chunk.request = outcome.request
            except RepairRetryDeferred as exc:
                chunk.request._retry_attempt = exc.attempt + 1
                await self._defer_chunk(chunk, exc)
                return
            except RateLimitDeferred as exc:
                if chunk.public_demand is not None:
                    get_public_admission().protect(
                        chunk.public_demand, exc.bucket_key,
                        resource=_DeferredSeriesLane(self._series, chunk.request.series_key,
                            lambda: self._can_protect_deferred_quota(chunk.request)),
                    )
                await self._defer_chunk(chunk, exc)
                return
            except asyncio.CancelledError:
                outcome = RepairOutcome(
                    request=chunk.request,
                    status="failed",
                    error="cancelled",
                )
            except Exception as exc:
                logger.exception("Backfill chunk failed for %s", chunk.chunk_id)
                outcome = RepairOutcome(
                    request=chunk.request,
                    status="failed",
                    error=str(exc),
                )
            await self._finish_chunk(chunk, outcome)
            verified = outcome.verified_contiguous is True and not outcome.retryable
        finally:
            current_turn.reset(token)
            if foreground_chunk or not self._is_background(chunk.request):
                self._last_foreground_activity_at = time.monotonic()
            self._active_foreground_chunks.discard(chunk.chunk_id)
            self._active_background_chunks.discard(chunk.chunk_id)
            self._tasks.pop(chunk.chunk_id, None)
            if chunk.public_demand is not None and not chunk.public_demand.alive():
                get_public_admission().forget(chunk.public_demand)
            try:
                self._drain()
            finally:
                if turn is not None:
                    peer = turn.peer
                    owner = (self._tasks.get(peer.chunk_id) if verified and peer is not None
                             and self._chunks.get(peer.chunk_id) is peer else None)
                    await turn.finish(owner)

    def _hold_older_history(self, chunk: _FetchChunk, until: float, *, pool_cooling: bool = False) -> None:
        """Give a visible edge its admission recheck before older work.

        A mixed request has one chunk per candle. Shared source pieces have
        separate request IDs. Both can otherwise occupy the same series lane
        for seconds while the newest data waits for a brief metadata probe.
        """
        request = chunk.request
        shared = request.metadata.get("symbol_history_piece")
        composed = request.metadata.get("required_history_composition")
        if not (shared or composed) or not self._is_interactive(request):
            return
        if pool_cooling and not (composed and request.metadata.get("query_reason") == "query_empty"
                                 and "initial_history" in self._reasons(request)):
            return
        now = time.monotonic()
        # If all exits are backing off, no sibling can send before the
        # earliest recovery. Leave untouched candles eligible for grouping.
        if not pool_cooling:
            until = min(until, now + _PROBE_RECHECK_SECONDS)
        retry = int(time.time() * 1000 + 1000 * (until - now))
        series = request.series_key
        for older in self._chunks.values():
            if (older.defer_count or older.eligible_at_monotonic >= until
                    or older.request.end_ms >= request.start_ms
                    or older.request.priority < request.priority):
                continue
            if older.parent_id != chunk.parent_id and not (
                not pool_cooling and shared and older.request.metadata.get("symbol_history_piece")
                and older.request.series_key == series
            ):
                continue
            older.eligible_at_monotonic = until
            older.retry_at_ms = retry
            older.defer_reason = "waiting_for_history_edge"

    async def _defer_chunk(
        self,
        chunk: _FetchChunk,
        exc: RateLimitDeferred | RepairRetryDeferred,
    ) -> None:
        """Return deferred work to the ready heap without completing it."""

        state = self._requests.get(chunk.parent_id)
        series = self._series.get(chunk.request.series_key)
        if series is not None and series.active == chunk.parent_id:
            series.active = None

        if state is None:
            self._chunks.pop(chunk.chunk_id, None)
            if series is not None and not series.pending and series.active is None:
                self._series.pop(chunk.request.series_key, None)
            return

        # Cancellation wins every race with deferral. Never let a revoked
        # request reappear when an old quota timer fires.
        if state.cancel_requested:
            self._chunks.pop(chunk.chunk_id, None)
            if series is not None and chunk.parent_id in series.pending:
                series.pending.remove(chunk.parent_id)
            await self._finish_pending_cancellation(
                state,
                self._cancelled_outcome(state),
                series,
            )
            return

        if state.stale or state.failed is not None:
            self._chunks.pop(chunk.chunk_id, None)
            return

        now_monotonic = time.monotonic()
        eligible_at = exc.retry_at_monotonic or (
            now_monotonic + exc.retry_after_seconds
        )
        eligible_at = max(now_monotonic + 0.01, eligible_at)
        retry_at_ms = exc.retry_at_ms or (
            int(time.time() * 1000)
            + max(1, int((eligible_at - now_monotonic) * 1000))
        )
        if (isinstance(exc, RateLimitDeferred) and exc.reason == "probe_in_flight"
                and (sys.platform == "emscripten" or self._is_interactive(chunk.request))):
            # The catalog probe can finish well before its fail-safe lease (30 s).
            # Visible charts recheck admission. Actual quota and server cooldown
            # deferrals keep their full deadlines.
            eligible_at = min(eligible_at, now_monotonic + _PROBE_RECHECK_SECONDS)
            retry_at_ms = min(int(retry_at_ms), int(time.time() * 1000) + int(_PROBE_RECHECK_SECONDS * 1000))
        chunk.eligible_at_monotonic = eligible_at
        chunk.retry_at_ms = int(retry_at_ms)
        chunk.defer_reason = exc.reason
        chunk.rate_limit_bucket = exc.bucket_key
        chunk.defer_count += 1
        if isinstance(exc, RateLimitDeferred):
            self.exchange_rate_limit_deferrals += 1
            if exc.reason in {"probe_in_flight", "metadata_pending", "endpoint_concurrency"}:
                self._hold_older_history(chunk, eligible_at)
            elif exc.reason == "proxy_pool_cooldown":
                self._hold_older_history(chunk, eligible_at, pool_cooling=True)
        if series is None:
            series = self._series.setdefault(
                chunk.request.series_key,
                _SeriesState(),
            )
        if chunk.parent_id not in series.pending:
            series.pending.append(chunk.parent_id)
        self._push_ready(chunk, preserve_sequence=True)
        state.progress_revision += 1
        self._publish_progress(
            state,
            status="rate_limit_deferred" if isinstance(exc, RateLimitDeferred) else "retry_wait",
            details={
                "retry_at_ms": chunk.retry_at_ms,
                "retry_in_ms": max(
                    0,
                    int((eligible_at - now_monotonic) * 1000),
                ),
                "rate_limit_bucket": chunk.rate_limit_bucket,
                "rate_limit_reason": chunk.defer_reason,
                "deferred_chunk_sequence": chunk.sequence,
                "defer_count": chunk.defer_count,
            },
        )
        self._schedule_drain(eligible_at - now_monotonic)

    async def _finish_chunk(self, chunk: _FetchChunk, outcome: RepairOutcome) -> None:
        self._chunks.pop(chunk.chunk_id, None)
        state = self._requests.get(chunk.parent_id)
        series = self._series.get(chunk.request.series_key)
        if state is None:
            if series is not None and series.active == chunk.parent_id:
                series.active = None
            if series is not None and not series.pending and series.active is None:
                self._series.pop(chunk.request.series_key, None)
            return

        skipped_covered = self._discard_chunks_covered_by_report(
            state,
            outcome,
            current_chunk_id=chunk.chunk_id,
        )
        state.completed += 1
        state.attempts += int(outcome.attempts or 0)
        state.bars_loaded += int(outcome.bars_loaded or 0)
        state.outcomes.append(outcome)
        state.progress_revision += 1
        if self._is_failed(outcome.status):
            state.failed = outcome
            self._discard_remaining_chunks(state)
        elif (
            self._newest_first(state.request)
            and self._is_left_terminal_outcome(outcome)
        ):
            # Older pages are exhausted, but a newer page may still be
            # waiting for its retry. Count skipped pages without verifying them.
            state.completed += self._discard_remaining_chunks(state, older_than=chunk.sequence)

        if state.cancel_requested:
            self._discard_remaining_chunks(state)
            state.completed = state.total

        self._publish_progress(
            state,
            status=("cancelled" if state.cancel_requested else "chunk_completed"),
            details={
                "completed_chunk_sequence": chunk.sequence,
                "completed_chunk_start_ms": chunk.request.start_ms,
                "completed_chunk_end_ms": chunk.request.end_ms,
                **({"symbol_history_source_interval": chunk.request.interval}
                   if chunk.request.metadata.get("symbol_history_piece") else {}),
                "completed_chunk_target_bars": int(
                    (
                        chunk.request.metadata.get("interval_work_plan")
                        or {}
                    ).get("effective_target_bars", 0)
                    or 0
                ),
                "completed_chunk_source_rows": int(
                    (
                        chunk.request.metadata.get("interval_work_plan")
                        or {}
                    ).get("planned_source_rows", 0)
                    or 0
                ),
                "covered_chunks_skipped": skipped_covered,
            },
        )

        # Scheduler coverage is a continuity claim, not merely evidence that
        # an HTTP/reconcile attempt returned without raising.  A partial
        # verification must stay visible to later demand and ledger recovery.
        if outcome.verified_contiguous is True:
            self._coverage.setdefault(chunk.request.series_key, []).append({
                "start_ms": chunk.request.start_ms,
                "end_ms": chunk.request.end_ms,
            })
            # A multi-page source piece can take several seconds. Signal its
            # newest verified page without releasing the parent or its leases.
            if (self._on_verified_page is not None and chunk.request.metadata.get("symbol_history_piece")
                    and state.pending_count and state.failed is None and not state.stale
                    and not state.cancel_requested and not outcome.retryable
                    and repair_status_value(outcome.status) == "completed" and not outcome.terminal_reason
                    and outcome.remaining_missing_bars == 0 and chunk.request.end_ms == state.request.end_ms):
                self._on_verified_page(chunk.request)

        if state.failed is not None or state.completed >= state.total:
            final = (
                self._cancelled_outcome(state)
                if state.cancel_requested
                else self._aggregate_outcome(state)
            )
            try:
                if self._shutdown:
                    # A cancellation raised by ``_execute`` is consumed in
                    # ``_run_chunk``.  Starting a new durable finalizer after
                    # that point would no longer be interrupted by the one
                    # shutdown cancellation and could hang shutdown forever.
                    final = RepairOutcome(
                        request=state.request,
                        status="failed",
                        report=final.report,
                        attempts=final.attempts,
                        bars_loaded=final.bars_loaded,
                        verified_contiguous=False,
                        remaining_missing_bars=final.remaining_missing_bars,
                        error="cancelled",
                        retryable=True,
                    )
                else:
                    try:
                        await self._finalize(state.request, final)
                    except asyncio.CancelledError:
                        # Scheduler shutdown may interrupt an awaited durable
                        # finalizer.  Complete the shared waiter before dropping
                        # ownership; otherwise the parent disappears from
                        # ``_requests`` and no shutdown path can resolve it.
                        final = RepairOutcome(
                            request=state.request,
                            status="failed",
                            report=final.report,
                            attempts=final.attempts,
                            bars_loaded=final.bars_loaded,
                            verified_contiguous=False,
                            remaining_missing_bars=final.remaining_missing_bars,
                            error="cancelled",
                            retryable=True,
                        )
                    except Exception as exc:
                        logger.exception(
                            "Backfill parent finalization failed for %s",
                            state.request.request_id,
                        )
                        final = RepairOutcome(
                            request=state.request,
                            status="failed",
                            report=final.report,
                            attempts=final.attempts,
                            bars_loaded=final.bars_loaded,
                            verified_contiguous=False,
                            remaining_missing_bars=final.remaining_missing_bars,
                            error=f"parent finalization failed: {exc}",
                            retryable=True,
                        )
                self._retain_outcome(state.request.request_id, final)
                self._complete(state.request, final)
                self._publish_progress(
                    state,
                    status=("cancelled" if state.cancel_requested else "completed"),
                    terminal=True,
                )
            finally:
                self._requests.pop(state.request.request_id, None)
                # The finalizing parent remains the active series owner until
                # its durable ledger state and shared result are committed.
                # Submissions during that window must dedupe to this request,
                # not start a second physical repair for the same range.
                if series is not None and series.active == chunk.parent_id:
                    series.active = None
                if series is not None and not series.pending and series.active is None:
                    self._series.pop(chunk.request.series_key, None)
        else:
            if series is not None and series.active == chunk.parent_id:
                series.active = None
            if series is not None and state.request.request_id not in series.pending:
                # Remaining chunks are already in the global queue. Keep the parent
                # visible in pending diagnostics while it waits for the next turn.
                series.pending.append(state.request.request_id)

    def _discard_chunks_covered_by_report(
        self,
        state: _RequestState,
        outcome: RepairOutcome,
        *,
        current_chunk_id: str,
    ) -> int:
        """Drop queued pages already covered by a broad archive import.

        Archive objects intentionally write beyond the planner's current
        1,000-source-row chunk.  The exact target-interval written ranges are
        durable evidence that later queued chunks no longer need another
        fetch/reconcile/materialize pass.
        """
        if self._is_failed(outcome.status) or outcome.report is None:
            return 0
        normalized = [
            value
            for raw in list(
                getattr(outcome.report, "written_ranges", None) or []
            )
            if (value := self._normalize_summary_written_range(raw)) is not None
            and value["exchange"] == state.request.exchange.lower().strip()
            and value["market_type"] == state.request.market_type.lower().strip()
            and value["symbol"] == state.request.symbol.upper().strip()
            and value["interval"] == state.request.interval
        ]
        if not normalized:
            return 0
        interval_ms = parse_interval_ms(state.request.interval) or 1
        ordered = sorted(
            (int(item["start_ms"]), int(item["end_ms"]))
            for item in normalized
        )
        merged: list[tuple[int, int]] = []
        for start_ms, end_ms in ordered:
            if not merged or start_ms > merged[-1][1] + interval_ms:
                merged.append((start_ms, end_ms))
            else:
                merged[-1] = (merged[-1][0], max(merged[-1][1], end_ms))

        removed: set[str] = set()
        for chunk_id in state.chunk_ids:
            if chunk_id == current_chunk_id or chunk_id in self._tasks:
                continue
            pending = self._chunks.get(chunk_id)
            if pending is None or pending.parent_id != state.request.request_id:
                continue
            if any(
                start_ms <= pending.request.start_ms
                and pending.request.end_ms <= end_ms
                for start_ms, end_ms in merged
            ):
                removed.add(chunk_id)
                self._chunks.pop(chunk_id, None)
        if not removed:
            return 0
        state.chunk_ids = [
            chunk_id for chunk_id in state.chunk_ids if chunk_id not in removed
        ]
        self._ready = [item for item in self._ready if item[3] not in removed]
        heapq.heapify(self._ready)
        self.covered_chunks_skipped += len(removed)
        coverage = self._coverage.setdefault(state.request.series_key, [])
        coverage.extend(
            {"start_ms": start_ms, "end_ms": end_ms}
            for start_ms, end_ms in merged
        )
        return len(removed)

    @staticmethod
    def _normalize_summary_written_range(raw: Any) -> dict[str, Any] | None:
        def _value(key: str, default: Any = None) -> Any:
            if isinstance(raw, dict):
                return raw.get(key, default)
            return getattr(raw, key, default)

        start_ms = _value("start_ms")
        end_ms = _value("end_ms")
        if start_ms is None or end_ms is None:
            return None
        return {
            "exchange": str(_value("exchange", "binance")).lower().strip(),
            "market_type": str(_value("market_type", "spot")).lower().strip(),
            "symbol": str(_value("symbol", "")).upper().strip(),
            "interval": _value("interval", ""),
            "start_ms": int(start_ms),
            "end_ms": int(end_ms),
        }

    def _retain_outcome(self, request_id: str, outcome: RepairOutcome) -> None:
        self._outcomes[request_id] = outcome
        while len(self._outcomes) > self._max_retained_outcomes:
            oldest_request_id = next(iter(self._outcomes))
            self._outcomes.pop(oldest_request_id, None)

    def _discard_remaining_chunks(
        self, state: _RequestState, *, older_than: int | None = None,
    ) -> int:
        discarded: set[str] = set()
        for chunk_id in state.chunk_ids:
            pending = self._chunks.get(chunk_id)
            if pending is None or chunk_id in self._tasks:
                continue
            if older_than is not None and pending.sequence >= older_than:
                continue
            self._chunks.pop(chunk_id)
            discarded.add(chunk_id)
        if discarded:
            self._ready = [
                item for item in self._ready if item[3] not in discarded
            ]
            heapq.heapify(self._ready)
        if older_than is None:
            state.stale = True
        return len(discarded)

    def _aggregate_outcome(self, state: _RequestState) -> RepairOutcome:
        if state.failed is not None:
            return RepairOutcome(
                request=state.request,
                status=state.failed.status,
                report=state.failed.report,
                attempts=state.attempts or state.failed.attempts,
                bars_loaded=state.bars_loaded,
                verified_contiguous=False,
                remaining_missing_bars=state.failed.remaining_missing_bars,
                error=state.failed.error,
                terminal_reason=state.failed.terminal_reason,
                exhausted_before_ms=state.failed.exhausted_before_ms,
                retryable=state.failed.retryable,
            )

        last = state.outcomes[-1] if state.outcomes else None
        all_chunks_verified = (
            len(state.outcomes) == state.total
            and not state.stale
            and all(
                outcome.verified_contiguous is True
                for outcome in state.outcomes
            )
        )
        any_chunk_failed_verification = any(
            outcome.verified_contiguous is False
            for outcome in state.outcomes
        )
        missing_values = [
            outcome.remaining_missing_bars
            for outcome in state.outcomes
            if outcome.remaining_missing_bars is not None
        ]
        return RepairOutcome(
            request=state.request,
            status=last.status if last is not None else "completed",
            report=last.report if last is not None else None,
            attempts=state.attempts,
            bars_loaded=state.bars_loaded,
            verified_contiguous=(
                True
                if all_chunks_verified
                else (False if any_chunk_failed_verification else None)
            ),
            remaining_missing_bars=(
                sum(int(value or 0) for value in missing_values)
                if missing_values
                else None
            ),
            error=None,
            terminal_reason=(
                next(
                    (
                        outcome.terminal_reason
                        for outcome in reversed(state.outcomes)
                        if outcome.terminal_reason
                    ),
                    None,
                )
            ),
            exhausted_before_ms=(
                next(
                    (
                        outcome.exhausted_before_ms
                        for outcome in reversed(state.outcomes)
                        if outcome.exhausted_before_ms is not None
                    ),
                    None,
                )
            ),
            retryable=any(outcome.retryable for outcome in state.outcomes),
        )

    def _bucket_for(self, request: RepairRequest) -> _TokenBucket:
        key = f"{request.exchange.lower().strip()}:{request.market_type.lower().strip()}"
        bucket = self._buckets.get(key)
        if bucket is None:
            bucket = _TokenBucket(key=key)
            self._buckets[key] = bucket
        return bucket

    @staticmethod
    def _is_left_terminal_outcome(outcome: RepairOutcome) -> bool:
        return (
            not outcome.retryable
            and outcome.terminal_reason in {
                "provider_exhausted",
                BoundaryReason.SOURCE_EXHAUSTED.value,
                BoundaryReason.DATA_START.value,
                BoundaryReason.LISTING.value,
                BoundaryReason.UPSTREAM_START.value,
                BoundaryReason.PROVIDER_RETENTION.value,
            }
        )

    def _state_snapshot(
        self,
        series: str,
        state: _RequestState,
        *,
        active: bool,
    ) -> dict[str, Any]:
        now_monotonic = time.monotonic()
        deferred = [
            chunk
            for chunk_id in state.chunk_ids
            if (chunk := self._chunks.get(chunk_id)) is not None
            and chunk.eligible_at_monotonic > now_monotonic
        ]
        payload = {
            "series": series,
            "request_id": state.request.request_id,
            "reason": state.request.reason,
            "priority": state.request.priority,
            "requester": state.request.requester,
            "fairness_owner": self._fairness_owner(state.request),
            "range_start_ms": state.request.start_ms,
            "range_end_ms": state.request.end_ms,
            "total_chunks": state.total,
            "completed_chunks": state.completed,
            "pending_chunks": state.pending_count,
            "active": active,
            "progress_revision": state.progress_revision,
            "demand_count": len(state.demand_leases),
            "persistent_interest": state.persistent_interest,
            "cancel_requested": state.cancel_requested,
            "deferred_chunks": len(deferred),
            "retry_at_ms": min(
                (
                    int(chunk.retry_at_ms)
                    for chunk in deferred
                    if chunk.retry_at_ms is not None
                ),
                default=None,
            ),
            "rate_limit_buckets": sorted({
                str(chunk.rate_limit_bucket)
                for chunk in deferred
                if chunk.rate_limit_bucket
            }),
        }
        metadata = state.request.metadata or {}
        for key in (
            "focus_scope",
            "subscription_tier",
            "current_interval",
            "demand_scope",
            "demand_generation",
            "interval_work_plan",
        ):
            if key in metadata:
                payload[key] = metadata[key]
        return payload

    @staticmethod
    def _outcome_snapshot(outcome: RepairOutcome) -> dict[str, Any]:
        return {
            "status": repair_status_value(outcome.status),
            "reason": outcome.request.reason,
            "priority": outcome.request.priority,
            "requester": outcome.request.requester,
            "range_start_ms": outcome.request.start_ms,
            "range_end_ms": outcome.request.end_ms,
            "attempts": outcome.attempts,
            "bars_loaded": outcome.bars_loaded,
            "verified_contiguous": outcome.verified_contiguous,
            "remaining_missing_bars": outcome.remaining_missing_bars,
            "error": outcome.error,
            "terminal_reason": outcome.terminal_reason,
            "exhausted_before_ms": outcome.exhausted_before_ms,
            "retryable": outcome.retryable,
        }

    def _covers_remaining(self, state: _RequestState, new: RepairRequest) -> bool:
        if not self._covers(state.request, new):
            return False
        # A finer source commit can invalidate a completed mixed candle
        # while this parent is still fetching older candles. A fresh query
        # reporting that single hole needs a successor. Keep broad polls
        # attached to the same page and share any still-live chunk.
        if (0 < state.completed < state.total and new.start_ms == new.end_ms
                and new.metadata.get("required_history_composition")
                and new.metadata.get("query_reason")):
            return any(
                chunk.request.start_ms <= new.start_ms <= chunk.request.end_ms
                for chunk_id in state.chunk_ids
                if (chunk := self._chunks.get(chunk_id)) is not None
            )
        return True

    @classmethod
    def _covers(cls, existing: RepairRequest, new: RepairRequest) -> bool:
        """Whether ``existing`` will fetch every open ``new`` plans, not just span them.

        A request with ``history_fetch_ranges`` fetches only those windows; a
        hole between them is not covered by its envelope.
        """
        if not (existing.start_ms <= new.start_ms and existing.end_ms >= new.end_ms):
            return False
        planned = cls._planned_ranges(existing)
        return all(any(first <= start and end <= last for first, last in planned)
                   for start, end in cls._planned_ranges(new))

    @classmethod
    def _should_merge(cls, existing: RepairRequest, new: RepairRequest) -> bool:
        # A piece's request id is its commit signal. Joining adjacent pieces
        # makes every waiter depend on the oldest page. Covering requests still
        # share their original handle through _covers above.
        if "symbol_history_piece" in existing.metadata or "symbol_history_piece" in new.metadata:
            return False
        interval_ms = parse_interval_ms(existing.interval) or 60_000
        tolerance = interval_ms * 3
        return (
            existing.series_key == new.series_key
            and cls._can_coalesce(existing, new)
            and existing.start_ms <= new.end_ms + tolerance
            and new.start_ms <= existing.end_ms + tolerance
        )

    @staticmethod
    def _can_coalesce(existing: RepairRequest, new: RepairRequest) -> bool:
        """Keep active hydration from widening or owning foreground work.

        Other background parents retain their established foreground-promotion
        behavior. ``active_history_hydration`` is a dedicated cache-fill lane:
        it may dedupe/merge only with the same lane, never with a viewport
        parent whose response latency must remain bounded to visible demand.
        """

        def _is_active_hydration(request: RepairRequest) -> bool:
            return "active_history_hydration" in {
                part.strip()
                for part in str(request.reason or "").split("+")
                if part.strip()
            }

        # Required mixed execution and optional bounded fine-source batches
        # are different contracts. A covered or merged consumer must not lose
        # either one to a parent running under another. Exact history (a
        # Workbench download of a non-default series) must not run under a
        # repair that may verify sparsely.
        contracts = (
            "required_history_composition",
            "bounded_history_batch_contract",
            "exact_history_required",
        )
        return (_is_active_hydration(existing) == _is_active_hydration(new)
                and all(existing.metadata.get(key) == new.metadata.get(key) for key in contracts))

    @staticmethod
    def _is_failed(status: Any) -> bool:
        return repair_status_value(status) == "failed"
