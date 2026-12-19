"""Command handling for the replay session actor."""

from __future__ import annotations

import asyncio
import inspect
import time
from collections.abc import Mapping
from hashlib import sha256

from ..canonical import canonical_sha256, _canonical_object_bytes
from ..timing import timed_to_thread, record_timing
from ..multi_commit import MutationGroup
from ..commands import CommandResult, ParsedCommand, parse_command
from ..constants import CommandType, ReplayEventType, SessionState, SourceKind
from ..errors import ReplayDomainError, ReplayErrorCode
from ..internal_commands import InternalCommandType
from ..models import MAX_TIMESTAMP_MS, ReplayCommand, validate_counter
from .models import MAX_JOURNAL_ENTRIES, COMMAND_EVENT_LOOP_YIELD_INTERVAL, _ActorRollback
from .requests import _CommandRequest


class CommandExecutionMixin:
    """Validate and execute replay commands inside one candidate mutation."""

    async def _handle_command_request(self, request: _CommandRequest) -> None:
        if getattr(request.group, "phases", None):
            from ..multi_actor_batch import handle_batch
            await handle_batch(self, request)
            return
        command = request.command
        rollback: _ActorRollback | None = None
        try:
            try:
                replayed = self._command_history.replay(command)
                if replayed is None and self._durable_command_lookup is not None and request.group is None:
                    # Lookup inside the serialized actor as well: a request may
                    # have queued before an earlier command committed/evicted.
                    # Coordinator groups already loaded all IDs together and
                    # recheck uniqueness at their atomic writer barrier.
                    replayed = await self._durable_command_lookup(command)
            except ReplayDomainError as exc:
                self._metrics["commands_rejected"] = (
                    int(self._metrics["commands_rejected"] or 0) + 1
                )
                if not request.future.done():
                    request.future.set_exception(exc)
                return
            if replayed is not None:
                if not request.future.done():
                    request.future.set_result(replayed)
                return
            capacity_reserved = False
            rollback: _ActorRollback | None = None
            try:
                if self._durable_command_lookup is not None:
                    self._command_history.reserve_cached_record()
                self._command_history.ensure_capacity()
                capacity_reserved = True
                rollback = self._capture_rollback()
                self._begin_candidate(capture_source_events=False)
                parsed = parse_command(command)
                if command.expected_revision != self._revision:
                    raise ReplayDomainError(
                        ReplayErrorCode.REVISION_CONFLICT,
                        "command expected_revision does not match actor revision",
                        details={
                            "expected_revision": command.expected_revision,
                            "latest_revision": self._revision,
                            "state_hash": self._compute_state_hash(),
                        },
                    )
                result = await self._execute_command(command, parsed, _group=request.group)
            except ReplayDomainError as exc:
                terminal_actor_error = self._state is SessionState.ERROR
                if rollback is not None:
                    self._restore_rollback(rollback, force_paused=False)
                    if terminal_actor_error:
                        self._state = SessionState.ERROR
                        self._pause_clock()
                if request.group is not None:
                    # A rejected group candidate aborts the complete group.
                    # It must not persist an independent rejection or turn an
                    # optimistic controller/version conflict into a disk error.
                    if not request.future.done():
                        request.future.set_exception(exc)
                    return
                if capacity_reserved:
                    self._command_log_offset += 1
                    try:
                        await self._commit_mutation(
                            kind="command",
                            command=command,
                            result=None,
                            error=exc,
                            checkpoint=None,
                            previous_component_state=(
                                None if rollback is None else rollback.component_state
                            ),
                            previous_journal_entries=(
                                None if rollback is None else rollback.journal_entries
                            ),
                        )
                    except asyncio.CancelledError:
                        if rollback is not None:
                            self._restore_rollback(rollback, force_paused=True)
                        raise
                    except Exception as persistence_exc:
                        if rollback is not None:
                            self._restore_rollback(rollback, force_paused=True)
                        degraded = self._enter_persistence_degraded(persistence_exc)
                        if not request.future.done():
                            request.future.set_exception(degraded)
                        return
                    self._command_history.record_failure(command, exc)
                self._metrics["commands_rejected"] = (
                    int(self._metrics["commands_rejected"] or 0) + 1
                )
                if not request.future.done():
                    request.future.set_exception(exc)
                return
            self._command_log_offset += 1
            component_state = self._component_state()
            # _execute_command has already produced the authoritative final
            # state hash for its CommandResult.  Reuse it for the checkpoint
            # and durable row instead of hashing the same retained bar window
            # again through two explicit component-state call sites.
            state_hash = result.state_hash
            encoding_started = time.perf_counter()
            checkpoint = self._checkpoint_codec.encode(
                self._checkpoint_payload(
                    component_state=component_state,
                    state_hash=state_hash,
                ),
                **({"compress_small": True} if command.type is InternalCommandType.MULTI_SHARED_INDEXED_INTERVAL else {}),
            )
            if command.type is InternalCommandType.MULTI_SHARED_INDEXED_INTERVAL:
                record_timing("multi_checkpoint_encode", encoding_started)
            try:
                await self._commit_mutation(
                    kind="command",
                    command=command,
                    result=result,
                    error=None,
                    checkpoint=checkpoint,
                    component_state=component_state,
                    previous_component_state=rollback.component_state,
                    previous_journal_entries=rollback.journal_entries,
                    state_hash=state_hash,
                )
            except asyncio.CancelledError:
                assert rollback is not None
                self._restore_rollback(rollback, force_paused=True)
                raise
            except Exception as exc:
                assert rollback is not None
                self._restore_rollback(rollback, force_paused=True)
                if request.group is not None and isinstance(exc, ReplayDomainError):
                    if not request.future.done():
                        request.future.set_exception(exc)
                    return
                degraded = self._enter_persistence_degraded(exc)
                if not request.future.done():
                    request.future.set_exception(degraded)
                return
            self._command_history.record_success(command, result)
            self._metrics["commands_accepted"] = (
                int(self._metrics["commands_accepted"] or 0) + 1
            )
            # A successful SEEK establishes a new checkpoint cadence origin.
            # Its persisted checkpoint must enter the in-memory ring even when
            # the rewound cursor is below the previous high-water marks.
            if (
                command.type is CommandType.SEEK_TO
                or self._state is SessionState.ENDED
                or self._checkpoint_due()
            ):
                self._record_checkpoint(checkpoint, initial=False)
            if not request.future.done():
                request.future.set_result(result)
        except asyncio.CancelledError:
            if not request.future.done():
                request.future.cancel()
            raise
        except BaseException as exc:
            try:
                if (command.type is InternalCommandType.MULTI_SHARED_INDEXED_INTERVAL
                        and rollback is not None and self._pending_events is not None):
                    self._restore_rollback(rollback, force_paused=False)
            finally:
                # A failed rollback must not strand the coordinator and all
                # other actors at their commit barrier.
                if not request.future.done():
                    request.future.set_exception(exc)
            raise
        finally:
            elapsed_ms = max(0.0, (self._read_wall() - request.enqueued_wall) * 1_000)
            self._command_ack_latency.add(elapsed_ms)
            if command.type is CommandType.PAUSE:
                self._pause_latency.add(elapsed_ms)

    async def _execute_command(
        self,
        command: ReplayCommand,
        parsed: ParsedCommand,
        *, _group: MutationGroup | None = None,
    ) -> CommandResult:
        command_type = parsed.type
        if self._state is SessionState.ENDED and command_type not in {
            CommandType.ACQUIRE_CONTROLLER,
            CommandType.ADD_JOURNAL_NOTE,
            CommandType.REVEAL_HISTORY,
            InternalCommandType.REVEAL_HISTORY_AUTHORIZED,
        }:
            raise ReplayDomainError(
                ReplayErrorCode.SESSION_ENDED,
                "replay session has ended",
            )
        if self._state is SessionState.ERROR:
            raise ReplayDomainError(
                ReplayErrorCode.INVALID_STATE_TRANSITION,
                "replay session is in ERROR state",
            )
        if command_type is CommandType.ACQUIRE_CONTROLLER:
            self._acquire_controller(
                command.client_instance_id,
                takeover=bool(parsed.values["takeover"]),
            )
            self._revision += 1
            self._emit_status("controller_acquired", mandatory=True)
            return self._command_result(
                command.command_id, {"controller": command.client_instance_id}
            )
        self._require_controller(command.client_instance_id)
        if command_type is CommandType.RELEASE_CONTROLLER:
            self._revision += 1
            if (
                self._state is SessionState.PLAYING
                and self.config.pause_on_controller_loss
            ):
                self._pause_clock()
                self._state = SessionState.PAUSED
            self._controller_client_id = None
            self._controller_deadline_wall = None
            self._emit_status("controller_released", mandatory=True)
            return self._command_result(command.command_id, {"controller": None})
        if command_type is CommandType.PLAY:
            self._require_state(SessionState.PAUSED, command_type)
            if self._source.exhausted():
                raise ReplayDomainError(
                    ReplayErrorCode.SESSION_ENDED, "replay source is exhausted"
                )
            ready = getattr(self._source, "ready", None)
            if ready is not None and not ready():
                raise ReplayDomainError(ReplayErrorCode.DATASET_PENDING, "Historical data is still being prepared")
            self._revision += 1
            self._state = SessionState.PLAYING
            if not self._recovering_tail:
                self._clock.start()
            self._emit_status("play", mandatory=True)
            return self._command_result(command.command_id, {})
        if command_type is CommandType.PAUSE:
            if not (self._state is SessionState.PAUSED and self._status_reason == "data_pending"):
                self._require_state(SessionState.PLAYING, command_type)
            self._revision += 1
            self._pause_clock()
            self._state = SessionState.PAUSED
            self._emit_status("pause", mandatory=True)
            return self._command_result(command.command_id, {})
        if command_type is CommandType.SET_SPEED:
            if self._state not in {SessionState.PAUSED, SessionState.PLAYING}:
                self._invalid_transition(command_type)
            self._revision += 1
            self._clock.set_speed(
                parsed.values["speed"],  # type: ignore[arg-type]
                cap_ms=self._next_source_boundary(),
            )
            self._emit_status("speed_changed", mandatory=True)
            return self._command_result(
                command.command_id, {"speed": self._clock.speed}
            )
        if command_type in {
            CommandType.STEP,
            InternalCommandType.STEP_DEFER_TERMINAL,
        }:
            self._require_state(SessionState.PAUSED, command_type)
            defer_terminal = command_type is InternalCommandType.STEP_DEFER_TERMINAL
            if defer_terminal and self.config.source_kind is not SourceKind.AGG_TRADE:
                raise ReplayDomainError(
                    ReplayErrorCode.UNSUPPORTED_SOURCE,
                    "deferred terminal stepping requires aggregate-trade history",
                )
            count = int(parsed.values["count"])
            await self._preflight_event_count(count)
            self._revision += 1
            consumed = 0
            for _ in range(count):
                await self._process_source_event(
                    publish=True,
                    checkpoint=False,
                    defer_terminal=defer_terminal,
                )
                consumed += 1
                if consumed % COMMAND_EVENT_LOOP_YIELD_INTERVAL == 0:
                    await asyncio.sleep(0)
            if self._terminal_deferred:
                self._emit_status("terminal_deferred", mandatory=True)
            elif self._state is not SessionState.ENDED:
                self._emit_status("step_complete", mandatory=True)
            return self._command_result(
                command.command_id,
                {
                    "consumed": consumed,
                    **(
                        {"terminal_deferred": True}
                        if self._terminal_deferred
                        else {}
                    ),
                },
            )
        if command_type is InternalCommandType.FINALIZE_DEFERRED_TERMINAL:
            self._require_state(SessionState.PAUSED, command_type)
            if not self._terminal_deferred or not self._source.exhausted():
                raise ReplayDomainError(
                    ReplayErrorCode.INVALID_STATE_TRANSITION,
                    "replay source has no deferred terminal to finalize",
                )
            terminal_time = self._source_terminal_time_ms()
            if terminal_time < self._clock.virtual_time_ms:
                raise ReplayDomainError(
                    ReplayErrorCode.DATASET_MISMATCH,
                    "deferred replay clock passed its immutable terminal",
                )
            self._clock.advance_to(terminal_time)
            self._terminal_deferred = False
            end_projection = await self._mark_ended(
                reason="source_exhausted",
                open_order_disposition="expire",
                position_disposition="keep",
                commit_command=True,
            )
            return self._command_result(
                command.command_id,
                {
                    "session_end": end_projection,
                    "terminal_deferred": False,
                },
            )
        if command_type is InternalCommandType.FAST_FORWARD_EMPTY_ACCOUNT:
            self._require_state(SessionState.PAUSED, command_type)
            if self._has_active_trading_path():
                raise ReplayDomainError(
                    ReplayErrorCode.INVALID_STATE_TRANSITION,
                    "optimized fast-forward requires an account without trading state",
                )
            count = self._positive_int(parsed.values["count"], "count")
            tail_events = validate_counter(
                parsed.values["tail_events"], field_name="tail_events"
            )
            await self._preflight_event_count(count)
            self._revision += 1
            consumed = 0
            coalesced = count - tail_events
            for index in range(count):
                await self._process_source_event(
                    publish=index >= coalesced,
                    checkpoint=False,
                )
                consumed += 1
                if coalesced > 0 and tail_events > 0 and consumed == coalesced:
                    # Hidden prefix events do not reserve transport sequences.
                    # Publish one commit-gated atomic cursor reset before the
                    # visible tail so its first DELTA advances both source and
                    # transport authority by exactly one.
                    self._emit_reset_snapshot(
                        "fast_forward_coalesced_prefix",
                        mandatory=True,
                    )
                if consumed % COMMAND_EVENT_LOOP_YIELD_INTERVAL == 0:
                    await asyncio.sleep(0)
            if self._has_active_trading_path():
                raise ReplayDomainError(
                    ReplayErrorCode.INVALID_STATE_TRANSITION,
                    "optimized fast-forward created unexpected trading state",
                )
            # The optimized path changes only projection delivery. One reset
            # snapshot makes the client converge to the same exact reducer,
            # cursor, event-chain, and component state as the STEP reference.
            self._emit_reset_snapshot("fast_forward_complete", mandatory=True)
            return self._command_result(
                command.command_id,
                {
                    "consumed": consumed,
                    "coalesced_projection_events": coalesced,
                    "tail_events_published": tail_events,
                    "reference_semantics": "ORDERED_SOURCE_EVENT_REDUCER_V1",
                },
            )
        if command_type in {InternalCommandType.INDEXED_INTERVAL, InternalCommandType.SHARED_INDEXED_INTERVAL, InternalCommandType.MULTI_SHARED_INDEXED_INTERVAL}:
            self._require_state(SessionState.PAUSED, command_type)
            index = getattr(self, "_prepared_bar_interval", None)
            shared = command_type in {InternalCommandType.SHARED_INDEXED_INTERVAL, InternalCommandType.MULTI_SHARED_INDEXED_INTERVAL}
            if index is not None and bool(getattr(index, "shared", False)) != shared:
                index = None
                self._prepared_bar_interval = None
            target = int(parsed.values["target_virtual_time_ms"])
            if index is None or not index.compatible(self._source, self._reducer._bar_builder, self._event_chain_hash):
                # Recovery may replay a committed command from an older valid
                # checkpoint. Rebuild the derived index from its frozen source.
                await self._prepare_indexed_source(target, shared=shared)
                index = getattr(self, "_prepared_bar_interval", None)
                if index is None or bool(getattr(index, "shared", False)) != shared or not index.compatible(self._source, self._reducer._bar_builder, self._event_chain_hash):
                    raise ReplayDomainError(ReplayErrorCode.INVALID_STATE_TRANSITION, "indexed interval is not prepared")
            start = self._source.cursor().source_sequence - index.start
            end = index.end_for_time(target)
            if end <= start or end-start != parsed.values["max_events"] or index.safe_end(self._reducer, start, end) != end:
                raise ReplayDomainError(ReplayErrorCode.INVALID_STATE_TRANSITION, "indexed interval no longer matches its safe range")
            self._ensure_final_state_transport_anchor()
            if command_type is InternalCommandType.MULTI_SHARED_INDEXED_INTERVAL:
                # v1 multi-interval checkpoints carry the immutable source
                # anchor plus a small transport tail. Full revealed chart
                # history remains available through the shared history query.
                # This explicit capacity is persisted and restored with the
                # builder; it is not a loss of immutable historical market data.
                def apply_multi():
                    builder = index.builder_at(end, tail_limit=parsed.values["transport_tail_bars"])
                    index.apply(self._reducer, start, end, builder=builder)
                group = _group
                if group is not None and group.batched_builders and group.commands.get(self.session_id) == command:
                    await group.prepare(self.session_id, apply_multi)
                else:
                    await timed_to_thread("multi_builder", apply_multi)
            else:
                index.apply(self._reducer, start, end)
            self._source = self._source.fork_at_sequence(
                index.start+end, last_event_time_ms=index.times[end-1]
            )
            self._clock.advance_to(target)
            self._event_chain_hash = index.chains[end]
            if shared:
                self._shared_source_anchor = {
                    "schema": "shared-source-anchor.v1",
                    "source_sequence": self._source.cursor().source_sequence,
                    "last_event_time_ms": self._source.cursor().last_event_time_ms,
                    "event_chain_hash": self._event_chain_hash,
                    "snapshot_ref_hash": self._snapshot_ref_hash,
                }
            self._revision += end-start
            self._invalidate_component_state()
            components = self._component_state()
            state_hash = self._compute_state_hash()
            self._pending_history_frames = [{
                "indexed": {"index": index, "start": start, "end": end},
                "state": self._durable_state(component_state=components, state_hash=state_hash),
                "components": {**components, "journal": [dict(e) for e in self._journal_entries]},
                "checkpoint_base": self._checkpoint_payload(component_state={}, state_hash=state_hash),
                "checkpoint_cursor": self._source.cursor(),
                "event_chain_hash": self._event_chain_hash,
            }]
            self._metrics["indexed_skipped_events"] = int(self._metrics.get("indexed_skipped_events", 0)) + end-start
            if command_type is InternalCommandType.MULTI_SHARED_INDEXED_INTERVAL and not self._subscribers:
                # Nobody consumes this actor's chart tail. Keep a sequenced
                # resync marker instead of encoding invisible Decimal columns.
                # A later subscriber must load the complete current snapshot;
                # financial events and review/checkpoint history stay intact.
                self._status_reason = "indexed_interval_complete"
                self._emit(ReplayEventType.RESYNC_REQUIRED,
                           {"reset": True, "reason": "unobserved_indexed_interval"}, mandatory=True)
                self._final_state_anchor_source_sequence = None
                self._final_state_anchor_bar_open_ms = None
            else:
                self._emit_final_state_projection("indexed_interval_complete", mandatory=True)
            return self._command_result(command.command_id, {
                "consumed": end-start, "target_reached": True,
                "target_virtual_time_ms": target, "snapshot_published": True,
                "reference_semantics": ("MULTI_SHARED_MARKET_INTERVAL_V1" if command_type is InternalCommandType.MULTI_SHARED_INDEXED_INTERVAL else "SHARED_MARKET_INTERVAL_V1") if shared else "INDEXED_BAR_INTERVAL_V1",
            })
        if command_type in {InternalCommandType.FAST_FORWARD_FINAL_STATE, InternalCommandType.RECORDED_INTERVAL}:
            self._require_state(SessionState.PAUSED, command_type)
            target = int(parsed.values["target_virtual_time_ms"])
            if target < self._clock.virtual_time_ms:
                raise ReplayDomainError(
                    ReplayErrorCode.INVALID_STATE_TRANSITION,
                    "final-state target cannot move backward",
                )
            maximum = self._positive_int(parsed.values["max_events"], "max_events")
            self._enforce_command_source_event_limit(maximum)
            require_empty_account = bool(parsed.values["require_empty_account"])
            snapshot_only = bool(parsed.values["snapshot_only"])
            if snapshot_only and target != self._clock.virtual_time_ms:
                raise ReplayDomainError(
                    ReplayErrorCode.INVALID_STATE_TRANSITION,
                    "snapshot-only final-state command must target the current cursor",
                )
            if require_empty_account and self._has_active_trading_path():
                raise ReplayDomainError(
                    ReplayErrorCode.INVALID_STATE_TRANSITION,
                    "empty-account final-state advance found active trading state",
                )
            self._ensure_final_state_transport_anchor()
            self._revision += 1
            if snapshot_only:
                self._emit_final_state_projection(
                    "fast_forward_final_state_cancelled",
                    mandatory=True,
                )
                return self._command_result(
                    command.command_id,
                    {
                        "consumed": 0,
                        "target_virtual_time_ms": target,
                        "target_reached": True,
                        "coalesced_projection_events": 0,
                        "published_projection_events": 0,
                        "batch_reducer_events": 0,
                        "require_empty_account": require_empty_account,
                        "snapshot_published": True,
                        "reference_semantics": ("ORDERED_SOURCE_EVENT_REDUCER_V1"),
                    },
                )
            consumed = 0
            published_projection_events = 0
            batch_apply = getattr(
                self._reducer,
                "apply_source_events_final_state",
                None,
            )
            batch_support = getattr(
                self._reducer,
                "supports_final_state_batch",
                None,
            )
            batch_preflight = getattr(
                self._reducer,
                "can_apply_source_events_final_state",
                None,
            )
            safe_prefix = getattr(
                self._reducer,
                "final_state_safe_prefix_length",
                None,
            )
            use_batch = callable(batch_apply) and (
                require_empty_account
                or (callable(batch_support) and bool(batch_support()))
            )
            batch_limit = maximum
            stop_after_interaction = False
            if (
                not use_batch
                and callable(batch_apply)
                and (callable(safe_prefix) or callable(batch_preflight))
            ):
                preview = await self._preview_final_state_batch(
                    target_time_ms=target,
                    max_events=maximum,
                )
                if preview:
                    if callable(safe_prefix):
                        prefix_result = safe_prefix(preview)
                        if inspect.isawaitable(prefix_result):
                            prefix_result = await prefix_result
                        if (
                            isinstance(prefix_result, bool)
                            or not isinstance(prefix_result, int)
                            or prefix_result < 0
                            or prefix_result > len(preview)
                        ):
                            raise TypeError(
                                "replay reducer final-state safe prefix is invalid"
                            )
                        if prefix_result > 0:
                            use_batch = True
                            batch_limit = prefix_result
                        else:
                            # Commit the interaction event by itself. The
                            # training coordinator can then run account risk
                            # before scanning the following prefix.
                            stop_after_interaction = True
                    else:
                        preflight_result = batch_preflight(preview)
                        if inspect.isawaitable(preflight_result):
                            preflight_result = await preflight_result
                        use_batch = bool(preflight_result)
            batch_reducer_events = 0
            if command_type is InternalCommandType.RECORDED_INTERVAL:
                preview = await self._preview_final_state_batch(
                    target_time_ms=target, max_events=maximum
                )
                if (
                    not preview
                    or len(preview) > 32
                    or not callable(safe_prefix)
                    or safe_prefix(preview) != len(preview)
                ):
                    raise ReplayDomainError(
                        ReplayErrorCode.INVALID_STATE_TRANSITION,
                        "recorded interval is not interaction-free",
                    )
                self._pending_history_frames = []
                checkpoint_base = self._checkpoint_payload(
                    component_state={}, state_hash=self._compute_state_hash()
                )
                capture = getattr(self._reducer, "_capture_recorded_frame", None)
                for frame_index, _source_event in enumerate(preview):
                    if consumed:
                        self._revision += 1
                    await self._apply_source_event_candidate(
                        publish=False, materialize_state=False
                    )
                    captured = (
                        capture()
                        if callable(capture) and frame_index < len(preview) - 1
                        else None
                    )
                    materialize = None
                    if captured is None:
                        components = self._component_state()
                        frame_hash = self._compute_state_hash()
                    else:
                        components, full_snapshot = captured
                        material = self._state_hash_material({})

                        def materialize(snapshot=full_snapshot, base=material):
                            full, encoded = snapshot()
                            value = {**base, "components": full}
                            digest = (
                                "sha256:"
                                + sha256(
                                    _canonical_object_bytes(
                                        value, encoded_fields={"components": encoded}
                                    )
                                ).hexdigest()
                                if encoded is not None
                                else canonical_sha256(value)
                            )
                            return full, digest

                        # This transaction-local reference is not a full state
                        # hash. Public curve reads expose it separately.
                        frame_hash = "interval-state:" + self._event_chain_hash
                    self._pending_history_frames.append(
                        {
                            "state": self._durable_state(
                                component_state=components, state_hash=frame_hash
                            ),
                            "components": {
                                **components,
                                "journal": [dict(e) for e in self._journal_entries],
                            },
                            "checkpoint_base": checkpoint_base,
                            "checkpoint_cursor": self._source.cursor(),
                            "event_chain_hash": self._event_chain_hash,
                            "materialize_components": materialize,
                        }
                    )
                    consumed += 1
                    await asyncio.sleep(0)
            elif use_batch:
                consumed = await self._apply_final_state_batch(
                    target_time_ms=target,
                    max_events=batch_limit,
                    apply_batch=batch_apply,
                )
                batch_reducer_events = consumed
            else:
                event_limit = 1 if stop_after_interaction else maximum
                while consumed < event_limit:
                    if self._peek_source_through(self._source, target) is None:
                        break
                    _, _, published = await self._apply_source_event_candidate(
                        publish=False,
                        publish_interactions=True,
                        materialize_state=False,
                    )
                    consumed += 1
                    if published:
                        published_projection_events += 1
                    if consumed % COMMAND_EVENT_LOOP_YIELD_INTERVAL == 0:
                        await asyncio.sleep(0)
            target_reached = (
                self._state is SessionState.ENDED
                or self._peek_source_through(self._source, target) is None
            )
            if target_reached and self._state is not SessionState.ENDED:
                self._clock.advance_to(target)
            if require_empty_account and self._has_active_trading_path():
                raise ReplayDomainError(
                    ReplayErrorCode.INVALID_STATE_TRANSITION,
                    "empty-account final-state advance created trading state",
                )
            if target_reached:
                self._emit_final_state_projection(
                    "fast_forward_final_state_complete",
                    mandatory=True,
                )
            return self._command_result(
                command.command_id,
                {
                    "consumed": consumed,
                    "target_virtual_time_ms": target,
                    "target_reached": target_reached,
                    "coalesced_projection_events": (
                        consumed - published_projection_events
                    ),
                    "published_projection_events": published_projection_events,
                    "batch_reducer_events": batch_reducer_events,
                    "require_empty_account": require_empty_account,
                    "snapshot_published": target_reached,
                    "reference_semantics": "ORDERED_SOURCE_EVENT_REDUCER_V1",
                },
            )
        if command_type is CommandType.ADVANCE_BY:
            self._require_state(SessionState.PAUSED, command_type)
            delta_ms = int(parsed.values["ms"])
            target = self._clock.virtual_time_ms + delta_ms
            if target > MAX_TIMESTAMP_MS:
                raise ReplayDomainError(
                    ReplayErrorCode.INVALID_STATE_TRANSITION,
                    "advance target exceeds timestamp range",
                )
            prepared = getattr(_group, "prepared_tape", {}).get(self.session_id)
            if prepared is not None:
                prepared.validate(self, target)
                expected_count = len(prepared.trades)
                if expected_count > self._max_atomic_command_source_events:
                    self._reject_command_resource_limit(requested=expected_count, operation="advance_by")
            else:
                expected_count = await self._preflight_advance_target(target)
            self._revision += 1
            deferred = bool(getattr(_group, "defer_tape_projections", False))
            if getattr(_group, "tape_summary", False):
                from ..trade_summary import advance

                consumed = await advance(self, target, expected_count, prepared=prepared)
            else:
                consumed = await self._advance_to(
                    target,
                    publish=not deferred,
                    checkpoint=False,
                    max_events=expected_count,
                )
            if consumed != expected_count:
                raise ReplayDomainError(
                    ReplayErrorCode.DATASET_MISMATCH,
                    "replay source changed after advance preflight",
                    details={"expected": expected_count, "actual": consumed},
                )
            if self._state is not SessionState.ENDED and not deferred:
                self._emit_status("advance_complete", mandatory=True)
            return self._command_result(
                command.command_id,
                {"consumed": consumed, "target_virtual_time_ms": target},
            )
        if command_type is CommandType.SEEK_TO:
            self._require_state(SessionState.PAUSED, command_type)
            if self._reducer.has_trading_state():
                raise ReplayDomainError(
                    ReplayErrorCode.SEEK_REQUIRES_FORK_OR_RESET,
                    "seek requires fork or reset after trading state changes",
                )
            target = int(parsed.values["virtual_time_ms"])
            plan = await self._preflight_seek_target(target)
            await self._seek_to(plan)
            self._revision += 1
            self._emit_reset_snapshot("seek_complete", mandatory=True)
            return self._command_result(
                command.command_id,
                {"target_virtual_time_ms": target},
            )
        if command_type in {
            CommandType.PLACE_ORDER,
            CommandType.REPLACE_ORDER,
            CommandType.CANCEL_ORDER,
            CommandType.CANCEL_ORDERS,
            CommandType.CLOSE_POSITION,
            CommandType.EXECUTE_POSITION_INTENT,
            CommandType.SET_POSITION_PROTECTION,
            CommandType.SET_POSITION_LEVERAGE,
            InternalCommandType.ADJUST_CAPITAL,
            InternalCommandType.EXECUTE_HISTORICAL_BOOK_CLOSE,
            InternalCommandType.EXECUTE_REVEALED_REFERENCE_CLOSE,
        }:
            if self._state not in {SessionState.PAUSED, SessionState.PLAYING}:
                self._invalid_transition(command_type)
            apply_command = getattr(self._reducer, "apply_command", None)
            if not callable(apply_command):
                raise ReplayDomainError(
                    ReplayErrorCode.UNSUPPORTED_EXECUTION_MODEL,
                    "replay reducer does not provide paper trading",
                )
            self._invalidate_component_state()
            projection = apply_command(
                command_type,
                parsed.values,
                command_id=command.command_id,
                source_sequence=self._source.cursor().source_sequence,
                virtual_time_ms=self._clock.virtual_time_ms,
            )
            if inspect.isawaitable(projection):
                projection = await projection
            if not isinstance(projection, Mapping):
                raise TypeError("replay command reducer projection must be an object")
            self._revision += 1
            self._domain_command_position += 1
            self._emit(
                ReplayEventType.ORDER,
                {
                    "command_type": command_type.value,
                    "projection": dict(projection),
                },
                mandatory=True,
            )
            return self._command_result(command.command_id, dict(projection))
        if command_type is CommandType.ADD_JOURNAL_NOTE:
            if len(self._journal_entries) >= MAX_JOURNAL_ENTRIES:
                raise ReplayDomainError(
                    ReplayErrorCode.SCAN_LIMIT_EXCEEDED,
                    "replay journal entry limit exceeded",
                    details={"limit": MAX_JOURNAL_ENTRIES},
                )
            entry = {
                "entry_id": command.command_id,
                "virtual_time_ms": self._clock.virtual_time_ms,
                "text": str(parsed.values["text"]),
            }
            self._journal_entries.append(entry)
            self._revision += 1
            self._domain_command_position += 1
            self._emit(ReplayEventType.JOURNAL, entry, mandatory=True)
            return self._command_result(command.command_id, {"journal_entry": entry})
        if command_type in {
            CommandType.REVEAL_HISTORY,
            InternalCommandType.REVEAL_HISTORY_AUTHORIZED,
        }:
            if command_type is CommandType.REVEAL_HISTORY:
                self._require_state(SessionState.ENDED, command_type)
            elif self._state not in {
                SessionState.PAUSED,
                SessionState.PLAYING,
                SessionState.ENDED,
            }:
                self._invalid_transition(command_type)
            if self._revealed:
                raise ReplayDomainError(
                    ReplayErrorCode.INVALID_STATE_TRANSITION,
                    "replay history has already been revealed",
                )
            self._revealed = True
            self._revision += 1
            self._domain_command_position += 1
            self._emit_status("history_revealed", mandatory=True)
            return self._command_result(command.command_id, {"revealed": True})
        if command_type is CommandType.END_SESSION:
            if self._state not in {SessionState.PAUSED, SessionState.PLAYING}:
                self._invalid_transition(command_type)
            end_projection = await self._mark_ended(
                reason="command",
                open_order_disposition=str(parsed.values["open_order_disposition"]),
                position_disposition=str(parsed.values["position_disposition"]),
                commit_command=True,
            )
            return self._command_result(
                command.command_id,
                {"session_end": end_projection},
            )
        raise ReplayDomainError(
            ReplayErrorCode.INVALID_STATE_TRANSITION,
            f"unsupported actor command {command_type.value}",
        )
