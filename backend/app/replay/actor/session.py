"""The replay session actor: public API, request loop, lifecycle and controller lease."""

from __future__ import annotations

import asyncio
import math
import time
from collections import deque
from collections.abc import Mapping
from typing import Awaitable, Callable, Sequence

from ..canonical import canonical_sha256
from ..timing import current_timing, use_timing
from ..multi_commit import MutationGroup
from ..checkpoints import CheckpointCodec, CheckpointRing
from ..clock import VirtualClock
from ..commands import CommandHistory, CommandResult
from ..constants import CommandType, SessionState
from ..errors import ReplayDomainError, ReplayErrorCode
from ..internal_commands import InternalCommandType
from ..events import ReplayEventBuffer
from ..models import (
    ReplayCommand,
    ReplayEvent,
    ReplaySessionConfig,
    validate_counter,
    validate_identifier,
    validate_timestamp_ms,
)
from ..period_summary import ReplayPeriodSummary
from ..projection import ProjectionBatch, ProjectionCoalescer
from ..sources.base import ReplayMarketSource
from ..sources.trade_source import TradeReplaySource
from .models import (
    MIN_TASK_EXIT_GRACE_SECONDS,
    MAX_SOURCE_GOAL_SCAN_EVENTS,
    ReplayReducer,
    NullReplayReducer,
    ActorSnapshot,
    ActorMutation,
    ActorRecoveryTarget,
    ActorStreamSubscription,
    _SubscriberState,
)
from .requests import (
    _CommandRequest,
    _HeartbeatRequest,
    _SnapshotRequest,
    _PublicSnapshotRequest,
    _ReportRequest,
    _CheckpointRequest,
    _DurableStateRequest,
    _SummaryAuthorityRequest,
    _PeriodSummaryJumpRequest,
    _SourceChunkPlanRequest,
    _SourceGoalScanRequest,
    _SourceEventsPageRequest,
    _SubscribeRequest,
    _UnsubscribeRequest,
    _ShutdownRequest,
    _ActorRequest,
    _consume_abandoned_future,
    _LatencyWindow,
)
from .recovery import RecoveryMixin
from .period_jump import PeriodJumpMixin
from .command_execution import CommandExecutionMixin
from .playback import PlaybackMixin
from .source_planning import SourcePlanningMixin
from .commit import CommitMixin
from .checkpointing import CheckpointingMixin
from .snapshots import SnapshotMixin
from .streaming import StreamingMixin

# How long the mailbox must stay empty before the page after a short first
# page is read on a worker, so the read does not compete with the select and
# the chart requests that follow it. Matches the idle WAL checkpoint delay.
IDLE_PAGE_READ_DELAY_SECONDS = 0.75


class ReplaySessionActor(
    RecoveryMixin,
    PeriodJumpMixin,
    CommandExecutionMixin,
    PlaybackMixin,
    SourcePlanningMixin,
    CommitMixin,
    CheckpointingMixin,
    SnapshotMixin,
    StreamingMixin,
):
    """Own all mutable replay-domain state in one bounded asyncio actor."""

    def __init__(
        self,
        *,
        session_id: str,
        config: ReplaySessionConfig,
        source_factory: Callable[[], ReplayMarketSource],
        initial_virtual_time_ms: int,
        command_queue_size: int,
        event_buffer_size: int,
        max_emit_fps: int,
        controller_ttl_seconds: float,
        checkpoint_event_interval: int,
        checkpoint_virtual_ms: int,
        reducer: ReplayReducer | None = None,
        max_command_records: int = 4_096,
        max_recent_checkpoints: int = 32,
        restore_checkpoint: bytes | None = None,
        retained_checkpoints: Sequence[tuple[bytes, bool]] = (),
        monotonic: Callable[[], float] = time.monotonic,
        flush_hook: Callable[[], Awaitable[None]] | None = None,
        checkpoint_hook: Callable[[bytes], Awaitable[None]] | None = None,
        mutation_hook: Callable[[ActorMutation], Awaitable[None]] | None = None,
        recovery_target: ActorRecoveryTarget | None = None,
        prepared_cache_path: str | None = None,
        durable_command_lookup: Callable[[ReplayCommand], Awaitable[CommandResult | None]] | None = None,
    ) -> None:
        self.session_id = validate_identifier(session_id, field_name="session_id")
        if not isinstance(config, ReplaySessionConfig):
            raise TypeError("config must be ReplaySessionConfig")
        if not callable(source_factory):
            raise TypeError("source_factory must be callable")
        self.config = config
        self._source_factory = source_factory
        self._initial_virtual_time_ms = validate_timestamp_ms(
            initial_virtual_time_ms,
            field_name="initial_virtual_time_ms",
        )
        self._queue_size = self._positive_int(command_queue_size, "command_queue_size")
        self._event_buffer_size = self._positive_int(
            event_buffer_size,
            "event_buffer_size",
        )
        # A command can never stage more source events than the already
        # configured resumable-event budget.  This keeps reducer work,
        # candidate projections, and rollback memory deterministically bounded.
        self._max_atomic_command_source_events = self._event_buffer_size
        self._max_emit_fps = self._positive_int(max_emit_fps, "max_emit_fps")
        if (
            isinstance(controller_ttl_seconds, bool)
            or not isinstance(controller_ttl_seconds, (int, float))
            or not math.isfinite(float(controller_ttl_seconds))
            or float(controller_ttl_seconds) <= 0
        ):
            raise ValueError("controller_ttl_seconds must be positive and finite")
        self._controller_ttl_seconds = float(controller_ttl_seconds)
        self._checkpoint_event_interval = self._positive_int(
            checkpoint_event_interval,
            "checkpoint_event_interval",
        )
        self._checkpoint_virtual_ms = self._positive_int(
            checkpoint_virtual_ms,
            "checkpoint_virtual_ms",
        )
        self._monotonic = monotonic
        self._flush_hook = flush_hook
        self._checkpoint_hook = checkpoint_hook
        self._mutation_hook = mutation_hook
        self._durable_command_lookup = durable_command_lookup
        if durable_command_lookup is not None and mutation_hook is None:
            raise ValueError("durable command lookup requires durable mutations")
        self._prepared_cache_path = prepared_cache_path
        if recovery_target is not None and restore_checkpoint is None:
            raise ValueError("recovery_target requires restore_checkpoint")
        self._recovery_target = recovery_target
        self._recovering_tail = False
        self._restore_checkpoint = (
            bytes(restore_checkpoint) if restore_checkpoint else None
        )
        self._retained_checkpoints = tuple(
            (bytes(encoded), bool(is_initial))
            for encoded, is_initial in retained_checkpoints
        )
        self._reducer: ReplayReducer = reducer or NullReplayReducer()
        # Reducer snapshots are detached, immutable-by-contract component
        # states.  The actor is the sole reducer writer, so repeated state
        # hashes/checkpoints for one actor state can safely reuse the same
        # materialization until a reducer mutation explicitly invalidates it.
        self._component_state_cache: dict[str, object] | None = None
        self._component_state_encoding_cache: bytes | None = None
        self._component_state_revision = 0
        self._state_hash_cache_key: tuple[object, ...] | None = None
        self._state_hash_cache: str | None = None

        self._queue: asyncio.Queue[_ActorRequest] = asyncio.Queue(
            maxsize=self._queue_size
        )
        self._events = ReplayEventBuffer(max_events=self._event_buffer_size)
        self._coalescer = ProjectionCoalescer(
            max_fps=self._max_emit_fps,
            max_pending_events=self._event_buffer_size,
        )
        self._projection_buffer: deque[ProjectionBatch] = deque(
            maxlen=self._event_buffer_size,
        )
        self._projection_buffer_domain_events = 0
        self._command_history = CommandHistory(max_records=max_command_records)
        self._checkpoint_codec = CheckpointCodec()
        self._max_recent_checkpoints = self._positive_int(
            max_recent_checkpoints,
            "max_recent_checkpoints",
        )
        self._checkpoints = CheckpointRing(max_recent=self._max_recent_checkpoints)

        self._source = self._new_source()
        self._snapshot_ref = self._source.snapshot_ref()
        self._data_epoch = self._extract_data_epoch(self._snapshot_ref)
        self._snapshot_ref_hash = canonical_sha256(self._snapshot_ref)
        self._session_config_hash = canonical_sha256(config)
        self._execution_version = config.execution_model.value
        self._clock = VirtualClock(
            initial_time_ms=self._initial_virtual_time_ms,
            monotonic=self._monotonic,
        )
        self._state = SessionState.INITIALIZING
        self._revision = 0
        self._sequence = 0
        self._domain_command_position = 0
        self._command_log_offset = 0
        self._event_chain_hash = self._initial_chain_hash()
        self._shared_source_anchor = None
        self._status_reason = "initializing"
        self._revealed = False
        self._journal_entries: list[dict[str, object]] = []
        self._final_state_anchor_source_sequence: int | None = None
        self._final_state_anchor_bar_open_ms: int | None = None
        # Training's ordered input lane may consume the immutable source tail
        # before mark/funding/simulation inputs at the dataset horizon have
        # been applied.  This state is explicit and checkpointed so an actor
        # can remain tradeable and restartable until the coordinator drains
        # those later phases and finalizes the session.
        self._terminal_deferred = False
        self._controller_client_id: str | None = None
        self._controller_deadline_wall: float | None = None
        self._last_checkpoint_source_sequence = 0
        self._last_checkpoint_virtual_ms = self._initial_virtual_time_ms
        self._task: asyncio.Task[None] | None = None
        # Idle read of the page after a short first page. The loop time at
        # which it may start moves with every request; the task is drained
        # before the actor exits.
        self._idle_page_at: float | None = None
        self._background_page: asyncio.Task[None] | None = None
        self._ready = asyncio.Event()
        self._startup_error: BaseException | None = None
        self._accepting = False
        self._closing = False
        self._closed = False
        self._exit_requested = False
        self._shutdown_request: _ShutdownRequest | None = None
        self._last_snapshot: ActorSnapshot | None = None
        self._degraded_reason: str | None = None
        self._pending_events: list[tuple[ReplayEvent, bool]] | None = None
        self._pending_source_events: list[Mapping[str, object]] | None = None
        self._subscribers: dict[int, _SubscriberState] = {}
        self._next_subscriber_token = 1
        # Transport cleanup has to remain actor-owned even when the bounded
        # business mailbox is saturated.  These structures form a coalescing
        # control inbox: at most one cleanup is retained per active subscriber,
        # and only the actor task removes entries from ``_subscribers``.
        self._unsubscribe_completions: dict[int, asyncio.Future[None]] = {}
        self._deferred_unsubscribes: set[int] = set()

        self._command_ack_latency = _LatencyWindow()
        self._pause_latency = _LatencyWindow()
        self._checkpoint_latency = _LatencyWindow()
        self._metrics: dict[str, int | float | str | None] = {
            "commands_submitted": 0,
            "commands_accepted": 0,
            "commands_rejected": 0,
            "command_queue_overflows": 0,
            "command_queue_high_water": 0,
            "events_processed": 0,
            "events_replayed_for_seek": 0,
            "controller_expirations": 0,
            "controller_takeovers": 0,
            "projection_buffer_evictions": 0,
            "projection_buffer_evicted_domain_events": 0,
            "projection_buffer_oversize_drops": 0,
            "checkpoints_created": 0,
            "checkpoint_bytes": 0,
            "shutdown_attempts": 0,
            "shutdown_timeouts": 0,
            "shutdown_failures": 0,
            "last_shutdown_error": None,
            "runtime_failures": 0,
            "last_runtime_error_type": None,
            "last_runtime_error_message": None,
            "persistence_failures": 0,
            "subscriber_high_water": 0,
            "subscriber_overflows": 0,
            "subscriber_opens": 0,
            "subscriber_closes": 0,
            "subscriber_cleanup_deferrals": 0,
            "component_snapshot_materializations": 0,
            "command_source_event_limit": self._max_atomic_command_source_events,
            "command_preflight_events": 0,
            "command_resource_rejections": 0,
            "period_summary_jumps": 0,
            "period_summary_skipped_events": 0,
        }

    @property
    def task(self) -> asyncio.Task[None] | None:
        return self._task

    async def start(self) -> None:
        if self._task is not None:
            await self._ready.wait()
            if self._startup_error is not None:
                raise self._startup_error
            return
        self._task = asyncio.create_task(
            self._run(),
            name=f"replay-actor-{self.session_id}",
        )
        await self._ready.wait()
        if self._startup_error is not None:
            await self._task
            raise self._startup_error

    async def submit(self, command: ReplayCommand, *, _group: MutationGroup | None = None) -> CommandResult:
        if not isinstance(command, ReplayCommand):
            raise TypeError("command must be ReplayCommand")
        self._ensure_accepting()
        if self._degraded_reason is not None:
            raise ReplayDomainError(
                ReplayErrorCode.PERSISTENCE_DEGRADED,
                "replay session persistence is degraded",
                details={"reason": self._degraded_reason},
            )
        loop = asyncio.get_running_loop()
        request = _CommandRequest(
            command=command,
            future=loop.create_future(),
            enqueued_wall=self._read_wall(),
            timing=current_timing.get(),
            group=_group,
        )
        self._metrics["commands_submitted"] = (
            int(self._metrics["commands_submitted"] or 0) + 1
        )
        self._offer_request(request)
        return await request.future

    async def heartbeat(self, client_instance_id: str) -> None:
        self._ensure_accepting()
        client = validate_identifier(
            client_instance_id,
            field_name="client_instance_id",
        )
        loop = asyncio.get_running_loop()
        request = _HeartbeatRequest(client, loop.create_future())
        self._offer_request(request)
        await request.future

    async def snapshot(self) -> ActorSnapshot:
        if self._closed:
            return self.current_snapshot()
        if self._task is None:
            raise RuntimeError("replay actor has not started")
        loop = asyncio.get_running_loop()
        request = _SnapshotRequest(loop.create_future())
        self._offer_request(request)
        return await request.future

    async def public_snapshot(self) -> dict[str, object]:
        if self._closed:
            return self._public_snapshot_value()
        if self._task is None:
            raise RuntimeError("replay actor has not started")
        loop = asyncio.get_running_loop()
        request = _PublicSnapshotRequest(loop.create_future())
        self._offer_request(request)
        return await request.future

    async def report(self) -> Mapping[str, object]:
        if self._closed:
            return self._report_value()
        if self._task is None:
            raise RuntimeError("replay actor has not started")
        loop = asyncio.get_running_loop()
        request = _ReportRequest(loop.create_future())
        self._offer_request(request)
        return await request.future

    async def checkpoint(self) -> bytes:
        if self._closed:
            blob = self.latest_checkpoint_blob()
            if blob is None:
                raise RuntimeError("closed replay actor has no checkpoint")
            return blob
        if self._task is None:
            raise RuntimeError("replay actor has not started")
        loop = asyncio.get_running_loop()
        request = _CheckpointRequest(loop.create_future())
        self._offer_request(request)
        return await request.future

    async def durable_state(self) -> dict[str, object]:
        """Return the persistence cursor from inside the actor mailbox."""

        if self._closed:
            return self._durable_state()
        if self._task is None:
            raise RuntimeError("replay actor has not started")
        loop = asyncio.get_running_loop()
        request = _DurableStateRequest(loop.create_future())
        self._offer_request(request)
        return await request.future

    async def summary_authority(self) -> dict[str, object]:
        """Return only hashes/cursors needed to select a trusted summary."""

        if self._closed:
            return self._summary_authority_value()
        if self._task is None:
            raise RuntimeError("replay actor has not started")
        loop = asyncio.get_running_loop()
        request = _SummaryAuthorityRequest(loop.create_future())
        self._offer_request(request)
        return await request.future

    async def apply_period_summary(
        self,
        summary: ReplayPeriodSummary,
        *,
        client_instance_id: str,
        expected_revision: int,
    ) -> dict[str, object]:
        """Atomically restore one exact derived summary inside the mailbox."""

        if not isinstance(summary, ReplayPeriodSummary):
            raise TypeError("summary must be ReplayPeriodSummary")
        self._ensure_accepting()
        if self._degraded_reason is not None:
            raise ReplayDomainError(
                ReplayErrorCode.PERSISTENCE_DEGRADED,
                "replay session persistence is degraded",
                details={"reason": self._degraded_reason},
            )
        client = validate_identifier(
            client_instance_id,
            field_name="client_instance_id",
        )
        revision = validate_counter(expected_revision, field_name="expected_revision")
        loop = asyncio.get_running_loop()
        request = _PeriodSummaryJumpRequest(
            summary=summary,
            client_instance_id=client,
            expected_revision=revision,
            future=loop.create_future(),
        )
        self._offer_request(request)
        # A caller cancellation must not cancel a summary mutation that may
        # already be committing.  Durable advance intent reconciles its result.
        try:
            return await asyncio.shield(request.future)
        except asyncio.CancelledError:
            request.future.add_done_callback(_consume_abandoned_future)
            raise

    async def source_chunk_plan(
        self,
        *,
        target_time_ms: int,
        max_events: int,
        screen_interactions: bool = False,
        preserve_valuation: bool = False,
        indexed: bool = False,
        prepare_tape: bool = False,
        resident_plan=None,
    ) -> dict[str, object]:
        """Plan one bounded immutable-source chunk from inside the mailbox."""

        self._ensure_accepting()
        target = validate_timestamp_ms(target_time_ms, field_name="target_time_ms")
        maximum = self._positive_int(max_events, "max_events")
        maximum = min(maximum, self._max_atomic_command_source_events)
        loop = asyncio.get_running_loop()
        request = _SourceChunkPlanRequest(
            target_time_ms=target,
            max_events=maximum,
            future=loop.create_future(),
            screen_interactions=screen_interactions,
            preserve_valuation=preserve_valuation,
            indexed=indexed,
            prepare_tape=prepare_tape,
            resident_plan=resident_plan,
        )
        self._offer_request(request)
        return await request.future

    async def scan_source_goal(self, *, max_events: int) -> dict[str, object]:
        """Scan one immutable-source goal without mutating the live cursor."""

        self._ensure_accepting()
        maximum = self._positive_int(max_events, "max_events")
        if maximum > MAX_SOURCE_GOAL_SCAN_EVENTS:
            raise ValueError(
                f"max_events cannot exceed {MAX_SOURCE_GOAL_SCAN_EVENTS}"
            )
        loop = asyncio.get_running_loop()
        request = _SourceGoalScanRequest(
            max_events=maximum,
            future=loop.create_future(),
        )
        self._offer_request(request)
        return await request.future

    async def source_events_page(
        self,
        *,
        after_sequence: int,
        limit: int,
    ) -> dict[str, object]:
        """Read one bounded page from the revealed immutable source prefix."""

        self._ensure_accepting()
        after = validate_counter(after_sequence, field_name="after_sequence")
        maximum = min(self._positive_int(limit, "limit"), 1_000)
        loop = asyncio.get_running_loop()
        request = _SourceEventsPageRequest(
            after_sequence=after,
            limit=maximum,
            future=loop.create_future(),
        )
        self._offer_request(request)
        return await request.future

    async def subscribe(
        self,
        *,
        after_sequence: int | None,
        max_pending: int,
    ) -> ActorStreamSubscription:
        self._ensure_accepting()
        if after_sequence is not None:
            validate_counter(after_sequence, field_name="after_sequence")
        pending = self._positive_int(max_pending, "max_pending")
        loop = asyncio.get_running_loop()
        request = _SubscribeRequest(
            after_sequence=after_sequence,
            max_pending=pending,
            future=loop.create_future(),
        )
        self._offer_request(request)
        try:
            # Keep caller cancellation from cancelling the ownership future.
            # If the actor already published a token, cancellation must enqueue
            # its cleanup before it can escape this method.
            return await asyncio.shield(request.future)
        except asyncio.CancelledError:
            if request.future.done():
                if not request.future.cancelled():
                    try:
                        subscription = request.future.result()
                    except BaseException:
                        pass
                    else:
                        self._request_unsubscribe(subscription.token)
            else:
                # The synchronous mailbox handler observes this tombstone before
                # allocating a subscriber token.
                request.future.cancel()
            raise

    async def unsubscribe(self, token: int) -> None:
        completion = self.request_unsubscribe(token)
        if completion is not None:
            # The cleanup remains owned by the actor if this waiter is cancelled.
            await asyncio.shield(completion)

    def request_unsubscribe(self, token: int) -> asyncio.Future[None] | None:
        """Synchronously transfer cleanup ownership to the actor control inbox."""

        if self._closed:
            return None
        if self._task is None:
            raise RuntimeError("replay actor has not started")
        normalized = validate_counter(token, field_name="subscriber token")
        return self._request_unsubscribe(normalized)

    def current_snapshot(self) -> ActorSnapshot:
        if self._last_snapshot is not None:
            return self._last_snapshot
        return self._snapshot_value(materialize=False)

    async def shutdown(
        self,
        *,
        step_timeout: float = 5.0,
        force_pause_reason: bool = False,
    ) -> None:
        if (
            isinstance(step_timeout, bool)
            or not isinstance(step_timeout, (int, float))
            or not math.isfinite(float(step_timeout))
            or float(step_timeout) <= 0
        ):
            raise ValueError("step_timeout must be positive and finite")
        if not isinstance(force_pause_reason, bool):
            raise TypeError("force_pause_reason must be a bool")
        if self._task is None:
            self._closed = True
            self._accepting = False
            return
        if self._closed:
            return
        timeout = float(step_timeout)
        request = self._shutdown_request
        if request is None:
            self._accepting = False
            self._closing = True
            self._metrics["shutdown_attempts"] = (
                int(self._metrics["shutdown_attempts"] or 0) + 1
            )
            loop = asyncio.get_running_loop()
            request = _ShutdownRequest(
                loop.create_future(),
                timeout,
                force_pause_reason,
            )
            self._shutdown_request = request
            try:
                await asyncio.wait_for(self._queue.put(request), timeout=timeout)
            except TimeoutError as exc:
                self._metrics["shutdown_timeouts"] = (
                    int(self._metrics["shutdown_timeouts"] or 0) + 1
                )
                await self._cancel_actor_task(timeout)
                raise ReplayDomainError(
                    ReplayErrorCode.PERSISTENCE_DEGRADED,
                    "replay actor shutdown enqueue timed out",
                ) from exc
            self._record_queue_high_water()
        elif force_pause_reason:
            request.force_pause_reason = True
        error: BaseException | None = None
        try:
            # The actor may first finish one atomic event, then independently
            # time-bound flush and checkpoint persistence.
            await asyncio.wait_for(
                asyncio.shield(request.future),
                timeout=timeout * 3 + MIN_TASK_EXIT_GRACE_SECONDS,
            )
        except TimeoutError:
            self._metrics["shutdown_timeouts"] = (
                int(self._metrics["shutdown_timeouts"] or 0) + 1
            )
            error = ReplayDomainError(
                ReplayErrorCode.PERSISTENCE_DEGRADED,
                "replay actor did not reach a shutdown barrier in time",
            )
            if not request.future.done():
                request.future.cancel()
            await self._cancel_actor_task(timeout)
        except BaseException as exc:
            error = exc
        if not self._task.done():
            try:
                # A completed shutdown barrier still needs one scheduler turn
                # for _run to leave its loop and finalize the task.  Windows
                # timer granularity can exceed a very small persistence-step
                # budget, so give task teardown a separate bounded grace.
                await asyncio.wait_for(
                    asyncio.shield(self._task),
                    timeout=max(timeout, MIN_TASK_EXIT_GRACE_SECONDS),
                )
            except TimeoutError:
                self._metrics["shutdown_timeouts"] = (
                    int(self._metrics["shutdown_timeouts"] or 0) + 1
                )
                if error is None:
                    error = ReplayDomainError(
                        ReplayErrorCode.PERSISTENCE_DEGRADED,
                        "replay actor task did not exit in time",
                    )
                await self._cancel_actor_task(timeout)
        if error is not None:
            raise error

    def latest_checkpoint_blob(self) -> bytes | None:
        records = self._checkpoints.records()
        return records[-1].encoded if records else None

    def event_buffer_after(self, sequence: int) -> tuple[ReplayEvent, ...] | None:
        return self._events.after(sequence)

    def projections(self) -> tuple[ProjectionBatch, ...]:
        return tuple(self._projection_buffer)

    def has_active_subscribers(self) -> bool:
        """Return whether this event-loop-confined actor has a live stream owner."""

        return bool(self._subscribers)

    def diagnostics(self) -> dict[str, object]:
        projection = self._coalescer.diagnostics()
        return {
            **self._metrics,
            "state": self._state.value,
            "revision": self._revision,
            "sequence": self._sequence,
            "queue_size": self._queue.qsize(),
            "queue_capacity": self._queue_size,
            "events": self._events.diagnostics(),
            "projection": projection,
            "projection_coalesced": projection["ordinary_coalesced"],
            "projection_buffer_size": len(self._projection_buffer),
            "projection_buffer_domain_events": self._projection_buffer_domain_events,
            "projection_buffer_capacity_events": self._event_buffer_size,
            "checkpoints": self._checkpoints.diagnostics(),
            "command_history": self._command_history.diagnostics(),
            "command_ack_latency_ms": self._command_ack_latency.snapshot(),
            "pause_latency_ms": self._pause_latency.snapshot(),
            "checkpoint_latency_ms": self._checkpoint_latency.snapshot(),
            "task_done": bool(self._task is not None and self._task.done()),
            "accepting": self._accepting,
            "closing": self._closing,
            "closed": self._closed,
            "status_reason": self._status_reason,
            "degraded_reason": self._degraded_reason,
            "subscribers": len(self._subscribers),
            "pending_unsubscribes": len(self._unsubscribe_completions),
        }

    async def _run(self) -> None:
        try:
            await self._bootstrap()
            self._accepting = True
            self._ready.set()
            while not self._exit_requested:
                self._drain_deferred_unsubscribes()
                await self._expire_controller_if_needed()
                self._flush_due_projections()
                request = self._take_ready_request()
                if request is not None:
                    await self._handle_request(request)
                    await self._process_one_due_source_after_request()
                    continue
                if self._state is SessionState.PAUSED and self._status_reason == "data_pending":
                    try:
                        self._source.peek()
                    except ReplayDomainError as exc:
                        if exc.code is not ReplayErrorCode.DATASET_PENDING:
                            raise
                        request = await self._wait_for_request(self._minimum_timeout(0.25, self._lease_delay()))
                        if request is not None:
                            await self._handle_request(request)
                        continue
                    await self._change_data_wait_state(waiting=False)
                if self._state is SessionState.PLAYING:
                    if self._source.exhausted():
                        await self._mark_ended(reason="source_exhausted")
                        continue
                    event = await self._peek_playback_source()
                    if event is None and self._state is not SessionState.PLAYING:
                        continue
                    if event is None:
                        raise ReplayDomainError(
                            ReplayErrorCode.DATASET_MISMATCH,
                            "replay source returned no event before exhaustion",
                        )
                    event_time = self._event_time_ms(event)
                    delay = self._clock.delay_until(event_time)
                    lease_delay = self._lease_delay()
                    if delay <= 0:
                        await self._process_source_event(publish=True)
                        await asyncio.sleep(0)
                        continue
                    timeout = self._minimum_timeout(
                        delay,
                        lease_delay,
                        self._projection_flush_delay(),
                    )
                    request = await self._wait_for_request(timeout)
                    if request is not None:
                        await self._handle_request(request)
                    continue
                request = await self._wait_for_request(
                    self._minimum_timeout(
                        self._lease_delay(),
                        self._projection_flush_delay(),
                        self._idle_page_delay(),
                    )
                )
                if request is not None:
                    await self._handle_request(request)
                else:
                    self._start_idle_page_read()
        except asyncio.CancelledError:
            self._state = SessionState.ERROR
            self._accepting = False
            self._last_snapshot = self._snapshot_value(materialize=False)
            self._ready.set()
            self._fail_pending(RuntimeError("replay actor task was cancelled"))
            raise
        except BaseException as exc:
            started = self._ready.is_set()
            self._state = SessionState.ERROR
            self._accepting = False
            self._startup_error = exc if not started else None
            if started:
                self._metrics["runtime_failures"] = (
                    int(self._metrics["runtime_failures"] or 0) + 1
                )
                self._metrics["last_runtime_error_type"] = type(exc).__name__[:200]
                self._metrics["last_runtime_error_message"] = str(exc)[:500]
            self._last_snapshot = self._snapshot_value(materialize=False)
            self._ready.set()
            self._fail_pending(exc)
        finally:
            self._accepting = False
            self._closing = False
            self._closed = True
            self._drain_deferred_unsubscribes()
            # Read-only requests do not require ``accepting`` and can therefore
            # enter behind the shutdown barrier.  Once that barrier requests
            # loop exit, no later mailbox item will be handled; fail the tail
            # synchronously so callers cannot wait forever after a clean stop.
            self._fail_pending(
                RuntimeError("replay actor closed before queued request completed")
            )
            for subscriber in self._subscribers.values():
                subscriber.overflow.set()
            self._subscribers.clear()
            for completion in self._unsubscribe_completions.values():
                if not completion.done():
                    completion.set_result(None)
            self._unsubscribe_completions.clear()
            self._deferred_unsubscribes.clear()
            self._ready.set()
            self._last_snapshot = self._snapshot_value(materialize=False)
            # The service releases the dataset pin after this task ends; the
            # worker must not read the archive after that.
            background, self._background_page = self._background_page, None
            if background is not None:
                await asyncio.gather(background, return_exceptions=True)

    def _schedule_idle_page_read(self) -> None:
        self._idle_page_at = (
            asyncio.get_running_loop().time() + IDLE_PAGE_READ_DELAY_SECONDS
        )

    def _idle_page_delay(self) -> float | None:
        if self._idle_page_at is None:
            return None
        return max(0.0, self._idle_page_at - asyncio.get_running_loop().time())

    def _start_idle_page_read(self) -> None:
        if self._idle_page_delay() != 0.0:
            return
        self._idle_page_at = None
        if self._state is SessionState.PAUSED and type(self._source) is TradeReplaySource:
            self._background_page = self._source.read_next_page_in_background()

    async def _handle_request(self, request: _ActorRequest) -> None:
        if self._idle_page_at is not None:
            self._schedule_idle_page_read()
        try:
            if isinstance(request, _CommandRequest):
                if request.timing is not None:
                    request.timing.add("actor_queue", (self._read_wall() - request.enqueued_wall) * 1000)
                with use_timing(request.timing):
                    await self._handle_command_request(request)
            elif isinstance(request, _HeartbeatRequest):
                self._handle_heartbeat_request(request)
            elif isinstance(request, _SnapshotRequest):
                self._materialize_clock()
                snapshot = self._snapshot_value(materialize=False)
                self._last_snapshot = snapshot
                if not request.future.done():
                    request.future.set_result(snapshot)
            elif isinstance(request, _PublicSnapshotRequest):
                self._materialize_clock()
                if not request.future.done():
                    request.future.set_result(self._public_snapshot_value())
            elif isinstance(request, _ReportRequest):
                if not request.future.done():
                    request.future.set_result(self._report_value())
            elif isinstance(request, _CheckpointRequest):
                if not request.future.done():
                    request.future.set_result(self._create_checkpoint(initial=False))
            elif isinstance(request, _DurableStateRequest):
                self._materialize_clock()
                if not request.future.done():
                    request.future.set_result(self._durable_state())
            elif isinstance(request, _SummaryAuthorityRequest):
                self._materialize_clock()
                if not request.future.done():
                    request.future.set_result(self._summary_authority_value())
            elif isinstance(request, _PeriodSummaryJumpRequest):
                await self._handle_period_summary_jump(request)
            elif isinstance(request, _SourceChunkPlanRequest):
                if request.indexed:
                    result = await self._prepare_indexed_source(request.target_time_ms)
                    if not request.future.done():
                        request.future.set_result(result)
                    return
                if not request.future.done():
                    result = await self._source_chunk_plan(
                        target_time_ms=request.target_time_ms,
                        max_events=request.max_events,
                        screen_interactions=request.screen_interactions,
                        preserve_valuation=request.preserve_valuation,
                        prepare_tape=request.prepare_tape,
                        resident_plan=request.resident_plan,
                    )
                    if not request.future.done():
                        request.future.set_result(result)
            elif isinstance(request, _SourceGoalScanRequest):
                result = await self._scan_source_goal(
                    max_events=request.max_events,
                    cancelled=request.future.cancelled,
                )
                if not request.future.done():
                    request.future.set_result(result)
            elif isinstance(request, _SourceEventsPageRequest):
                if not request.future.done():
                    result = await self._source_events_page(
                        after_sequence=request.after_sequence,
                        limit=request.limit,
                    )
                    if not request.future.done():
                        request.future.set_result(result)
            elif isinstance(request, _SubscribeRequest):
                self._handle_subscribe_request(request)
            elif isinstance(request, _UnsubscribeRequest):
                self._handle_unsubscribe_request(request)
            else:
                await self._handle_shutdown_request(request)
        except ReplayDomainError as exc:
            if not isinstance(request, (_SourceEventsPageRequest, _SourceChunkPlanRequest, _SourceGoalScanRequest)):
                raise
            # The request has already left the queue. A failed preflight
            # must wake its caller even when the actor fails closed below.
            if not request.future.done():
                request.future.set_exception(exc)
            if not isinstance(request, _SourceEventsPageRequest) and exc.code is not ReplayErrorCode.DATASET_PENDING:
                raise
        except asyncio.CancelledError:
            if isinstance(request, (_SourceChunkPlanRequest, _SourceGoalScanRequest, _SourceEventsPageRequest)):
                request.future.cancel()
            raise
        finally:
            # Controller requests are serialized through the actor.  A valid
            # atomic command can itself take longer than the lease TTL, which
            # means a heartbeat queued by the live client cannot be handled
            # until that command finishes.  Treat completion of that in-flight
            # owner request as fresh liveness so the next loop iteration does
            # not expire the controller before it can drain the heartbeat.
            if isinstance(request, (_CommandRequest, _PeriodSummaryJumpRequest)):
                self._renew_controller_lease_if_owned(
                    request.command.client_instance_id
                    if isinstance(request, _CommandRequest)
                    else request.client_instance_id
                )
            self._queue.task_done()

    def _handle_heartbeat_request(self, request: _HeartbeatRequest) -> None:
        try:
            # END_SESSION atomically releases the controller before publishing
            # replay.ended. A heartbeat already queued by the former owner must
            # not race that terminal event and tear down its WebSocket sender.
            # A client may explicitly reacquire after END_SESSION for the
            # remaining terminal mutations (journal/reveal). Renew only that
            # proven owner; former owners and stale viewers remain harmless
            # terminal no-ops with no lease or revision side effect.
            if self._state is SessionState.ENDED:
                if self._controller_client_id == request.client_instance_id:
                    self._controller_deadline_wall = (
                        self._read_wall() + self._controller_ttl_seconds
                    )
                if not request.future.done():
                    request.future.set_result(None)
                return
            self._require_controller(request.client_instance_id)
            self._controller_deadline_wall = (
                self._read_wall() + self._controller_ttl_seconds
            )
            if not request.future.done():
                request.future.set_result(None)
        except ReplayDomainError as exc:
            if not request.future.done():
                request.future.set_exception(exc)

    async def _handle_shutdown_request(self, request: _ShutdownRequest) -> None:
        if self._state is SessionState.ENDED:
            # Every transition into ENDED is acknowledged only after its command
            # or source-event mutation has atomically persisted the terminal
            # state. Reaper eviction is therefore a resource barrier, not a new
            # domain mutation. Rewriting the same (potentially large) checkpoint
            # here can race the report handoff and turn a durable terminal actor
            # into ERROR solely because eviction persistence timed out.
            if not request.future.done():
                request.future.set_result(None)
            self._publish_projection_batches(
                self._coalescer.flush(wall_time=self._read_wall())
            )
            self._last_snapshot = self._snapshot_value(materialize=False)
            self._exit_requested = True
            return
        errors: list[str] = []
        try:
            rollback = self._capture_rollback()
        except BaseException as exc:
            self._state = SessionState.ERROR
            self._metrics["shutdown_failures"] = (
                int(self._metrics["shutdown_failures"] or 0) + 1
            )
            self._metrics["last_shutdown_error"] = str(exc)[:500]
            self._last_snapshot = self._snapshot_value(materialize=False)
            self._exit_requested = True
            if not request.future.done():
                request.future.set_exception(exc)
            return
        self._begin_candidate()
        if self._state is SessionState.PLAYING or (
            request.force_pause_reason and self._state is SessionState.PAUSED
        ):
            if self._state is SessionState.PLAYING:
                self._pause_clock()
                self._state = SessionState.PAUSED
            self._revision += 1
            self._emit_status("shutdown_pause", mandatory=True)
        if self._flush_hook is not None:
            try:
                await asyncio.wait_for(self._flush_hook(), timeout=request.step_timeout)
            except TimeoutError:
                self._metrics["shutdown_timeouts"] = (
                    int(self._metrics["shutdown_timeouts"] or 0) + 1
                )
                errors.append("flush timeout")
            except Exception as exc:
                errors.append(f"flush failed: {exc}")
        checkpoint: bytes | None = None
        try:
            checkpoint = self._checkpoint_codec.encode(self._checkpoint_payload())
        except Exception as exc:
            errors.append(f"checkpoint encode failed: {exc}")
        mutation_committed = False
        if not errors and checkpoint is not None:
            try:
                await asyncio.wait_for(
                    self._commit_mutation(
                        kind="shutdown",
                        command=None,
                        result=None,
                        error=None,
                        checkpoint=checkpoint,
                        previous_component_state=rollback.component_state,
                        previous_journal_entries=rollback.journal_entries,
                    ),
                    timeout=request.step_timeout,
                )
                mutation_committed = True
            except TimeoutError:
                self._metrics["shutdown_timeouts"] = (
                    int(self._metrics["shutdown_timeouts"] or 0) + 1
                )
                errors.append("state persistence timeout")
            except Exception as exc:
                errors.append(f"state persistence failed: {exc}")
        if not errors and checkpoint is not None and self._checkpoint_hook is not None:
            try:
                await asyncio.wait_for(
                    self._checkpoint_hook(checkpoint),
                    timeout=request.step_timeout,
                )
            except TimeoutError:
                self._metrics["shutdown_timeouts"] = (
                    int(self._metrics["shutdown_timeouts"] or 0) + 1
                )
                errors.append("checkpoint timeout")
            except Exception as exc:
                errors.append(f"checkpoint failed: {exc}")
        if not errors and checkpoint is not None:
            self._record_checkpoint(checkpoint, initial=False)
        if errors:
            if not mutation_committed:
                self._restore_rollback(rollback, force_paused=True)
            else:
                self._pending_events = None
                self._pending_source_events = None
            self._state = SessionState.ERROR
            self._metrics["shutdown_failures"] = (
                int(self._metrics["shutdown_failures"] or 0) + 1
            )
            self._metrics["last_shutdown_error"] = "; ".join(errors)[:500]
            self._emit_status("shutdown_error", mandatory=True)
            error = ReplayDomainError(
                ReplayErrorCode.PERSISTENCE_DEGRADED,
                "replay actor shutdown failed",
                details={"errors": tuple(errors)},
            )
            if not request.future.done():
                request.future.set_exception(error)
        elif not request.future.done():
            request.future.set_result(None)
        self._publish_projection_batches(
            self._coalescer.flush(wall_time=self._read_wall())
        )
        self._last_snapshot = self._snapshot_value(materialize=False)
        self._exit_requested = True

    async def _expire_controller_if_needed(self) -> None:
        deadline = self._controller_deadline_wall
        if deadline is None or self._read_wall() < deadline:
            return
        rollback = self._capture_rollback()
        self._begin_candidate()
        self._controller_client_id = None
        self._controller_deadline_wall = None
        self._revision += 1
        self._metrics["controller_expirations"] = (
            int(self._metrics["controller_expirations"] or 0) + 1
        )
        if self._state is SessionState.PLAYING and self.config.pause_on_controller_loss:
            self._pause_clock()
            self._state = SessionState.PAUSED
        self._emit_status("controller_expired", mandatory=True)
        component_state = self._component_state()
        state_hash = self._compute_state_hash()
        checkpoint = self._checkpoint_codec.encode(
            self._checkpoint_payload(component_state=component_state, state_hash=state_hash)
        )
        try:
            await self._commit_mutation(
                kind="controller_expired",
                state_hash=state_hash,
                command=None,
                result=None,
                error=None,
                checkpoint=checkpoint,
                component_state=component_state,
                previous_component_state=rollback.component_state,
                previous_journal_entries=rollback.journal_entries,
            )
        except asyncio.CancelledError:
            self._restore_rollback(rollback, force_paused=True)
            raise
        except Exception as exc:
            self._restore_rollback(rollback, force_paused=True)
            self._enter_persistence_degraded(exc)

    def _acquire_controller(self, client_id: str, *, takeover: bool) -> None:
        existing = self._controller_client_id
        if existing is not None and existing != client_id and not takeover:
            raise ReplayDomainError(
                ReplayErrorCode.CONTROLLER_CONFLICT,
                "another client owns the replay controller lease",
                details={"controller_client_id": existing},
            )
        if existing is not None and existing != client_id:
            self._metrics["controller_takeovers"] = (
                int(self._metrics["controller_takeovers"] or 0) + 1
            )
        self._controller_client_id = client_id
        self._controller_deadline_wall = (
            self._read_wall() + self._controller_ttl_seconds
        )

    def _renew_controller_lease_if_owned(self, client_id: str) -> None:
        if self._controller_client_id == client_id:
            self._controller_deadline_wall = (
                self._read_wall() + self._controller_ttl_seconds
            )

    def _require_controller(self, client_id: str) -> None:
        if self._controller_client_id != client_id:
            raise ReplayDomainError(
                ReplayErrorCode.CONTROLLER_CONFLICT,
                "client does not own the replay controller lease",
                details={"controller_client_id": self._controller_client_id},
            )

    def _require_state(
        self,
        required: SessionState,
        command_type: CommandType | InternalCommandType,
    ) -> None:
        if self._state is not required:
            self._invalid_transition(command_type)

    def _invalid_transition(
        self,
        command_type: CommandType | InternalCommandType,
    ) -> None:
        raise ReplayDomainError(
            ReplayErrorCode.INVALID_STATE_TRANSITION,
            f"command {command_type.value} is invalid while session is {self._state.value}",
            details={"state": self._state.value, "command": command_type.value},
        )

    def _take_ready_request(self) -> _ActorRequest | None:
        try:
            return self._queue.get_nowait()
        except asyncio.QueueEmpty:
            return None

    async def _wait_for_request(self, timeout: float | None) -> _ActorRequest | None:
        if timeout is None:
            return await self._queue.get()
        if timeout <= 0:
            return None
        try:
            return await asyncio.wait_for(self._queue.get(), timeout=timeout)
        except TimeoutError:
            return None

    def _offer_request(self, request: _ActorRequest) -> None:
        try:
            self._queue.put_nowait(request)
        except asyncio.QueueFull as exc:
            self._metrics["command_queue_overflows"] = (
                int(self._metrics["command_queue_overflows"] or 0) + 1
            )
            raise ReplayDomainError(
                ReplayErrorCode.SCAN_LIMIT_EXCEEDED,
                "replay actor command queue capacity exceeded",
                details={"queue_capacity": self._queue_size},
            ) from exc
        self._record_queue_high_water()

    def _record_queue_high_water(self) -> None:
        self._metrics["command_queue_high_water"] = max(
            int(self._metrics["command_queue_high_water"] or 0),
            self._queue.qsize(),
        )

    def _lease_delay(self) -> float | None:
        if self._controller_deadline_wall is None:
            return None
        return max(0.0, self._controller_deadline_wall - self._read_wall())

    def _projection_flush_delay(self) -> float | None:
        return self._coalescer.next_flush_delay(wall_time=self._read_wall())

    def _flush_due_projections(self) -> None:
        self._publish_projection_batches(
            self._coalescer.flush_due(wall_time=self._read_wall())
        )

    @staticmethod
    def _minimum_timeout(*values: float | None) -> float | None:
        available = [value for value in values if value is not None]
        return None if not available else min(available)

    def _ensure_accepting(self) -> None:
        if self._task is None or not self._accepting or self._closing or self._closed:
            raise ReplayDomainError(
                ReplayErrorCode.INVALID_STATE_TRANSITION,
                "replay actor is not accepting requests",
            )

    async def _cancel_actor_task(self, timeout: float) -> None:
        task = self._task
        if task is None or task.done():
            return
        task.cancel()
        done, _ = await asyncio.wait({task}, timeout=timeout)
        if task not in done:
            self._metrics["shutdown_timeouts"] = (
                int(self._metrics["shutdown_timeouts"] or 0) + 1
            )
            self._metrics["last_shutdown_error"] = (
                "actor task ignored cancellation after shutdown timeout"
            )
            return
        try:
            task.result()
        except asyncio.CancelledError:
            pass
        except BaseException:
            # _run already records ERROR and fails every queued request.
            pass

    def _fail_pending(self, error: BaseException) -> None:
        while True:
            try:
                request = self._queue.get_nowait()
            except asyncio.QueueEmpty:
                return
            if isinstance(request, _UnsubscribeRequest):
                # Actor finalization clears every subscriber, so queued cleanup
                # succeeds even when ordinary request futures fail closed.
                self._complete_unsubscribe(request.token)
                self._queue.task_done()
                continue
            future = request.future
            if not future.done():
                future.set_exception(error)
            self._queue.task_done()

    def _read_wall(self) -> float:
        value = self._monotonic()
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise TypeError("monotonic clock must return a number")
        wall = float(value)
        if not math.isfinite(wall):
            raise ValueError("monotonic clock must return a finite number")
        return wall

    @staticmethod
    def _positive_int(value: object, field_name: str) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ValueError(f"{field_name} must be a positive integer")
        return value
