"""Source-event playback for the replay session actor."""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Mapping
from typing import Awaitable, Callable, Sequence

from ..sources.trade_source import TradeReplaySource
from ..constants import ReplayEventType, SessionState
from ..errors import ReplayDomainError, ReplayErrorCode
from ..models import validate_timestamp_ms
from .models import COMMAND_EVENT_LOOP_YIELD_INTERVAL, _SeekPlan


class PlaybackMixin:
    """Process source events, advance and seek the cursor, and end the session."""

    async def _process_one_due_source_after_request(self) -> None:
        """Prevent a saturated read/heartbeat mailbox from starving MAX playback."""

        if self._state is not SessionState.PLAYING or self._source.exhausted():
            return
        event = await self._peek_playback_source()
        if event is None and self._state is not SessionState.PLAYING:
            return
        if event is None:
            raise ReplayDomainError(
                ReplayErrorCode.DATASET_MISMATCH,
                "replay source returned no event before exhaustion",
            )
        if self._clock.delay_until(self._event_time_ms(event)) <= 0:
            await self._process_source_event(publish=True)
            await asyncio.sleep(0)

    async def _peek_playback_source(self) -> object | None:
        try:
            return self._source.peek()
        except ReplayDomainError as exc:
            if exc.code is not ReplayErrorCode.DATASET_PENDING:
                raise
        await self._change_data_wait_state(waiting=True)
        return None

    async def _change_data_wait_state(self, *, waiting: bool) -> None:
        # Availability changes commit no market/account event. Explicit pause
        # and controller loss clear the resume intent through status_reason.
        rollback = self._capture_rollback()
        self._begin_candidate()
        if waiting:
            self._pause_clock()
        else:
            self._clock.start()
        self._state = SessionState.PAUSED if waiting else SessionState.PLAYING
        self._revision += 1
        reason = "data_pending" if waiting else "data_ready"
        self._emit_status(reason, mandatory=True)
        components = self._component_state()
        state_hash = self._compute_state_hash()
        checkpoint = self._checkpoint_codec.encode(
            self._checkpoint_payload(component_state=components, state_hash=state_hash)
        )
        try:
            await self._commit_mutation(kind=reason, command=None, result=None, error=None,
                checkpoint=checkpoint, component_state=components, state_hash=state_hash,
                previous_component_state=rollback.component_state,
                previous_journal_entries=rollback.journal_entries)
        except asyncio.CancelledError:
            self._restore_rollback(rollback, force_paused=True)
            raise
        except Exception as exc:
            self._restore_rollback(rollback, force_paused=True)
            self._enter_persistence_degraded(exc)

    async def _process_source_event(
        self,
        *,
        publish: bool,
        publish_interactions: bool = False,
        checkpoint: bool = True,
        defer_terminal: bool = False,
    ) -> bool:
        owns_candidate = self._pending_events is None
        rollback = self._capture_rollback() if owns_candidate else None
        if owns_candidate:
            self._begin_candidate()
        try:
            (
                component_state,
                state_hash,
                published,
            ) = await self._apply_source_event_candidate(
                publish=publish,
                publish_interactions=publish_interactions,
                materialize_state=owns_candidate or publish or checkpoint,
                defer_terminal=defer_terminal,
            )
        except BaseException:
            if rollback is not None:
                self._restore_rollback(rollback, force_paused=False)
            raise
        if not owns_candidate:
            return published
        assert component_state is not None
        assert state_hash is not None
        checkpoint_blob = (
            self._checkpoint_codec.encode(
                self._checkpoint_payload(
                    component_state=component_state,
                    state_hash=state_hash,
                )
            )
            if checkpoint
            and (
                self._state is SessionState.ENDED
                or self._checkpoint_due()
                or (
                    rollback is not None
                    and self._review_checkpoint_required(
                        rollback.component_state,
                        component_state,
                    )
                )
            )
            else None
        )
        try:
            await self._commit_mutation(
                kind="source_event",
                command=None,
                result=None,
                error=None,
                checkpoint=checkpoint_blob,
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
            self._enter_persistence_degraded(exc)
            return False
        if checkpoint_blob is not None:
            self._record_checkpoint(checkpoint_blob, initial=False)
        return published

    async def _preview_final_state_batch(
        self,
        *,
        target_time_ms: int,
        max_events: int,
    ) -> tuple[object, ...]:
        source = self._fork_current_source()
        events: list[object] = []
        while len(events) < max_events:
            if type(source) is TradeReplaySource and not source.buffered_count:
                await source.prepare_page()
            event = self._peek_source_through(source, target_time_ms)
            if event is None:
                break
            event_time = self._event_time_ms(event)
            if event_time < self._clock.virtual_time_ms:
                raise ReplayDomainError(
                    ReplayErrorCode.DATASET_MISMATCH,
                    "replay source event time moved backward",
                    details={
                        "event_time_ms": event_time,
                        "virtual_time_ms": self._clock.virtual_time_ms,
                    },
                )
            consumed = source.next()
            if consumed != event:
                raise ReplayDomainError(
                    ReplayErrorCode.DATASET_MISMATCH,
                    "replay source changed during final-state interaction preview",
                )
            events.append(event)
        return tuple(events)

    async def _apply_final_state_batch(
        self,
        *,
        target_time_ms: int,
        max_events: int,
        apply_batch: Callable[
            [Sequence[object]],
            Mapping[str, object] | Awaitable[Mapping[str, object]],
        ],
    ) -> int:
        events: list[object] = []
        while len(events) < max_events:
            if type(self._source) is TradeReplaySource and not self._source.buffered_count:
                await self._source.prepare_page()
            event = self._peek_source_through(self._source, target_time_ms)
            if event is None:
                break
            event_time = self._event_time_ms(event)
            if event_time < self._clock.virtual_time_ms:
                raise ReplayDomainError(
                    ReplayErrorCode.DATASET_MISMATCH,
                    "replay source event time moved backward",
                    details={
                        "event_time_ms": event_time,
                        "virtual_time_ms": self._clock.virtual_time_ms,
                    },
                )
            consumed = self._source.next()
            if consumed != event:
                raise ReplayDomainError(
                    ReplayErrorCode.DATASET_MISMATCH,
                    "replay source changed between peek and atomic commit",
                )
            self._clock.advance_to(event_time)
            source_cursor = self._source.cursor()
            self._event_chain_hash = self._next_chain_hash(
                self._event_chain_hash,
                event,
                source_cursor.source_sequence,
            )
            self._metrics["events_processed"] = (
                int(self._metrics["events_processed"] or 0) + 1
            )
            if self._pending_source_events is not None:
                self._pending_source_events.append(self._event_payload(event))
            events.append(event)
            if len(events) % COMMAND_EVENT_LOOP_YIELD_INTERVAL == 0:
                await asyncio.sleep(0)
        if not events:
            return 0
        try:
            self._invalidate_component_state()
            projection = apply_batch(tuple(events))
            if inspect.isawaitable(projection):
                projection = await projection
            if not isinstance(projection, Mapping):
                raise TypeError("replay reducer batch projection must be an object")
        except BaseException:
            self._pause_clock()
            self._state = SessionState.ERROR
            raise
        if type(self._source) is TradeReplaySource and not self._source.buffered_count:
            await self._source.prepare_page()
        if self._source.exhausted():
            event_time = self._event_time_ms(events[-1])
            terminal_time = getattr(self._source, "terminal_time_ms", event_time)
            terminal_time = validate_timestamp_ms(
                terminal_time,
                field_name="source_terminal_time_ms",
            )
            if terminal_time < event_time:
                raise ReplayDomainError(
                    ReplayErrorCode.DATASET_MISMATCH,
                    "replay source terminal time precedes its last event",
                )
            self._clock.advance_to(terminal_time)
            await self._finalize_reducer(
                open_order_disposition="expire",
                position_disposition="keep",
            )
            self._state = SessionState.ENDED
            self._pause_clock()
            self._controller_client_id = None
            self._controller_deadline_wall = None
        return len(events)

    async def _apply_source_event_candidate(
        self,
        *,
        publish: bool,
        publish_interactions: bool = False,
        materialize_state: bool,
        defer_terminal: bool = False,
    ) -> tuple[dict[str, object] | None, str | None, bool]:
        event = self._source.peek()
        if event is None:
            raise ReplayDomainError(
                ReplayErrorCode.DATASET_MISMATCH,
                "replay source exhausted before expected event",
            )
        event_time = self._event_time_ms(event)
        if event_time < self._clock.virtual_time_ms:
            raise ReplayDomainError(
                ReplayErrorCode.DATASET_MISMATCH,
                "replay source event time moved backward",
                details={
                    "event_time_ms": event_time,
                    "virtual_time_ms": self._clock.virtual_time_ms,
                },
            )
        try:
            self._invalidate_component_state()
            projection = self._reducer.apply_source_event(event)
            if inspect.isawaitable(projection):
                projection = await projection
            if not isinstance(projection, Mapping):
                raise TypeError("replay reducer projection must be an object")
        except BaseException:
            self._pause_clock()
            self._state = SessionState.ERROR
            raise
        consumed = self._source.next()
        if consumed != event:
            raise ReplayDomainError(
                ReplayErrorCode.DATASET_MISMATCH,
                "replay source changed between peek and atomic commit",
            )
        self._clock.advance_to(event_time)
        source_cursor = self._source.cursor()
        self._event_chain_hash = self._next_chain_hash(
            self._event_chain_hash,
            event,
            source_cursor.source_sequence,
        )
        self._metrics["events_processed"] = (
            int(self._metrics["events_processed"] or 0) + 1
        )
        if self._pending_source_events is not None:
            self._pending_source_events.append(self._event_payload(event))
        end_projection: Mapping[str, object] = {}
        if type(self._source) is TradeReplaySource and not self._source.buffered_count:
            await self._source.prepare_page()
        if self._source.exhausted():
            terminal_time = self._source_terminal_time_ms(fallback=event_time)
            if terminal_time < event_time:
                raise ReplayDomainError(
                    ReplayErrorCode.DATASET_MISMATCH,
                    "replay source terminal time precedes its last event",
                )
            if defer_terminal:
                self._terminal_deferred = True
                self._state = SessionState.PAUSED
                self._pause_clock()
                self._status_reason = "terminal_deferred"
            else:
                self._clock.advance_to(terminal_time)
                end_projection = await self._finalize_reducer(
                    open_order_disposition="expire",
                    position_disposition="keep",
                )
                self._terminal_deferred = False
                self._state = SessionState.ENDED
                self._pause_clock()
                self._controller_client_id = None
                self._controller_deadline_wall = None
        immediate_delivery = self._projection_requires_immediate_delivery(projection)
        should_publish = publish or (publish_interactions and immediate_delivery)
        if not materialize_state and not should_publish:
            return None, None, False
        component_state = self._component_state()
        state_hash = self._compute_state_hash()
        if should_publish:
            if publish_interactions:
                # Earlier final-state chunks may have consumed source events
                # without publishing transport frames. A DELTA here would
                # therefore cross the client's causal source-sequence floor.
                # Publish the exact compact post-interaction state atomically.
                self._emit_final_state_projection(
                    "fast_forward_final_state_interaction",
                    mandatory=True,
                )
                # The command may continue scanning after this mandatory
                # interaction. Start the next compact suffix exactly at the
                # state the client has just observed.
                self._ensure_final_state_transport_anchor()
            else:
                self._emit(
                    ReplayEventType.DELTA,
                    {
                        "source_sequence": source_cursor.source_sequence,
                        "source_event": self._event_payload(event),
                        "projection": dict(projection),
                    },
                    mandatory=immediate_delivery,
                    state_hash=state_hash,
                )
                if self._state is SessionState.ENDED:
                    self._emit(
                        ReplayEventType.ENDED,
                        {
                            "reason": "source_exhausted",
                            "projection": dict(end_projection),
                        },
                        mandatory=True,
                        state_hash=state_hash,
                    )
        return component_state, state_hash, should_publish

    @staticmethod
    def _projection_requires_immediate_delivery(
        projection: Mapping[str, object],
    ) -> bool:
        """Never coalesce trade/account mutations that users must observe."""

        for field_name in ("orders", "fills", "warnings"):
            value = projection.get(field_name)
            if isinstance(value, (list, tuple)) and value:
                return True
        return False

    async def _advance_to(
        self,
        target_time_ms: int,
        *,
        publish: bool,
        checkpoint: bool = True,
        max_events: int | None = None,
    ) -> int:
        target = validate_timestamp_ms(target_time_ms, field_name="target_time_ms")
        if target < self._clock.virtual_time_ms:
            raise ReplayDomainError(
                ReplayErrorCode.INVALID_STATE_TRANSITION,
                "advance target cannot move backward",
            )
        consumed = 0
        while self._peek_source_through(self._source, target) is not None:
            if max_events is not None and consumed >= max_events:
                raise ReplayDomainError(
                    ReplayErrorCode.DATASET_MISMATCH,
                    "advance exceeded its preflight source-event boundary",
                    details={"limit": max_events},
                )
            await self._process_source_event(
                publish=publish,
                checkpoint=checkpoint,
            )
            consumed += 1
            if consumed % COMMAND_EVENT_LOOP_YIELD_INTERVAL == 0:
                await asyncio.sleep(0)
        if self._state is not SessionState.ENDED:
            self._clock.advance_to(target)
        return consumed

    async def _seek_to(self, plan: _SeekPlan) -> None:
        target = plan.target_time_ms
        # SEEK rewinds only market-derived state. Journal/reveal effects are
        # accepted session commands, so their ordered domain-command position
        # must remain monotonic across a view rebuild. The checkpoint hash is
        # first validated in its original historical state, then these durable
        # session-level effects are overlaid before replaying market events.
        session_domain_command_position = self._domain_command_position
        session_journal_entries = [dict(entry) for entry in self._journal_entries]
        session_revealed = self._revealed
        session_speed = self._clock.speed
        public_command_log_offset = self._command_log_offset
        self._restore_payload(
            plan.checkpoint_payload,
            restore_public_position=False,
            source_override=plan.checkpoint_source,
        )
        self._domain_command_position = session_domain_command_position
        self._journal_entries = session_journal_entries
        self._revealed = session_revealed
        self._clock.set_speed(session_speed)
        self._command_log_offset = public_command_log_offset
        consumed = 0
        if type(self._source) is TradeReplaySource and not self._source.buffered_count:
            await self._source.prepare_page()
        while consumed < plan.replay_event_count:
            event = self._source.peek()
            if event is None or self._event_time_ms(event) > target:
                raise ReplayDomainError(
                    ReplayErrorCode.DATASET_MISMATCH,
                    "seek source changed after preflight",
                    details={
                        "expected": plan.replay_event_count,
                        "actual": consumed,
                    },
                )
            await self._process_source_event(publish=False, checkpoint=False)
            consumed += 1
            self._metrics["events_replayed_for_seek"] = (
                int(self._metrics["events_replayed_for_seek"] or 0) + 1
            )
            if consumed % COMMAND_EVENT_LOOP_YIELD_INTERVAL == 0:
                await asyncio.sleep(0)
        next_event = self._source.peek()
        if next_event is not None and self._event_time_ms(next_event) <= target:
            raise ReplayDomainError(
                ReplayErrorCode.DATASET_MISMATCH,
                "seek exceeded its preflight source-event boundary",
                details={"limit": plan.replay_event_count},
            )
        if self._source.exhausted():
            self._state = SessionState.ENDED
        else:
            self._state = SessionState.PAUSED
            self._clock.advance_to(target)

    async def _mark_ended(
        self,
        *,
        reason: str,
        open_order_disposition: str = "expire",
        position_disposition: str = "keep",
        commit_command: bool = False,
    ) -> Mapping[str, object]:
        if self._state is SessionState.ENDED:
            return {}
        self._terminal_deferred = False
        projection = await self._finalize_reducer(
            open_order_disposition=open_order_disposition,
            position_disposition=position_disposition,
        )
        if commit_command:
            self._revision += 1
            if callable(getattr(self._reducer, "finalize_session", None)):
                self._domain_command_position += 1
        self._pause_clock()
        self._state = SessionState.ENDED
        self._status_reason = reason
        self._controller_client_id = None
        self._controller_deadline_wall = None
        self._emit(
            ReplayEventType.ENDED,
            {"reason": reason, "projection": dict(projection)},
            mandatory=True,
        )
        return projection

    async def _finalize_reducer(
        self,
        *,
        open_order_disposition: str,
        position_disposition: str,
    ) -> Mapping[str, object]:
        finalize = getattr(self._reducer, "finalize_session", None)
        if not callable(finalize):
            return {}
        self._invalidate_component_state()
        projection = finalize(
            open_order_disposition=open_order_disposition,
            position_disposition=position_disposition,
            virtual_time_ms=self._clock.virtual_time_ms,
        )
        if inspect.isawaitable(projection):
            projection = await projection
        if not isinstance(projection, Mapping):
            raise TypeError("replay session-end projection must be an object")
        return projection

    def _materialize_clock(self) -> None:
        if not self._clock.playing:
            return
        self._clock.materialize(cap_ms=self._next_source_boundary())

    def _pause_clock(self) -> None:
        self._clock.pause(cap_ms=self._next_source_boundary())
