"""Rollback capture and mutation commit for the replay session actor."""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Sequence

from ..canonical import canonical_sha256
from ..clock import CLOCK_SCHEMA_VERSION, ClockSnapshot, VirtualClock
from ..commands import CommandResult
from ..constants import SessionState
from ..errors import ReplayDomainError, ReplayErrorCode
from ..models import ReplayCommand
from .models import ActorMutation, _ActorRollback


class CommitMixin:
    """Candidate rollback and durable mutation commit."""

    def _capture_rollback(self) -> _ActorRollback:
        source = self._fork_current_source()
        component_state = MappingProxyType(dict(self._component_state()))
        expected_state_hash = self._compute_state_hash()
        return _ActorRollback(
            component_state=component_state,
            expected_state_hash=expected_state_hash,
            source=source,
            source_cursor=source.cursor(),
            clock=ClockSnapshot(
                schema_version=CLOCK_SCHEMA_VERSION,
                virtual_time_ms=self._clock.virtual_time_ms,
                speed=self._clock.speed,
                playing=self._clock.playing,
            ),
            state=self._state,
            status_reason=self._status_reason,
            controller_client_id=self._controller_client_id,
            controller_deadline_wall=self._controller_deadline_wall,
            revision=self._revision,
            sequence=self._sequence,
            domain_command_position=self._domain_command_position,
            command_log_offset=self._command_log_offset,
            event_chain_hash=self._event_chain_hash,
            revealed=self._revealed,
            journal_entries=tuple(
                MappingProxyType(dict(entry)) for entry in self._journal_entries
            ),
            final_state_anchor_source_sequence=(
                self._final_state_anchor_source_sequence
            ),
            final_state_anchor_bar_open_ms=self._final_state_anchor_bar_open_ms,
            terminal_deferred=self._terminal_deferred,
            shared_source_anchor=self._shared_source_anchor,
        )

    def _begin_candidate(
        self,
        *,
        capture_source_events: bool | None = None,
    ) -> None:
        if self._pending_events is not None or self._pending_source_events is not None:
            raise RuntimeError("nested replay actor mutation candidate")
        if capture_source_events is None:
            capture_source_events = self._mutation_hook is not None
        self._pending_events = []
        self._pending_history_frames = []
        self._pending_source_events = [] if capture_source_events else None

    def _restore_rollback(
        self,
        rollback: _ActorRollback,
        *,
        force_paused: bool,
    ) -> None:
        self._pending_history_frames = []
        self._pending_events = None
        self._pending_source_events = None
        snapshot_ref = rollback.source.snapshot_ref()
        if (
            type(snapshot_ref) is not type(self._snapshot_ref)
            or snapshot_ref != self._snapshot_ref
            or canonical_sha256(snapshot_ref) != self._snapshot_ref_hash
        ):
            raise ReplayDomainError(
                ReplayErrorCode.DATASET_MISMATCH,
                "rollback source changed immutable identity",
            )
        if rollback.source.cursor() != rollback.source_cursor:
            raise ReplayDomainError(
                ReplayErrorCode.DATASET_MISMATCH,
                "rollback source changed its isolated cursor",
            )
        self._invalidate_component_state()
        builder = getattr(self._reducer, '_bar_builder', None)
        prior_builder = rollback.component_state.get('bar_builder')
        if builder is not None and isinstance(prior_builder, Mapping):
            # A versioned multi interval may have selected a compact transport
            # tail. Restore the prior declared capacity before strict decoding.
            prior_capacity = prior_builder.get('max_closed_bars')
            if type(prior_capacity) is int and prior_capacity > 0:
                builder._max_closed_bars = prior_capacity
        self._reducer.restore(rollback.component_state)
        self._source = rollback.source
        should_play = (
            not force_paused
            and rollback.state is SessionState.PLAYING
            and rollback.clock.playing
        )
        self._clock = VirtualClock.from_snapshot(
            ClockSnapshot(
                schema_version=CLOCK_SCHEMA_VERSION,
                virtual_time_ms=rollback.clock.virtual_time_ms,
                speed=rollback.clock.speed,
                playing=should_play,
            ),
            monotonic=self._monotonic,
        )
        self._revision = rollback.revision
        self._sequence = rollback.sequence
        self._domain_command_position = rollback.domain_command_position
        self._command_log_offset = rollback.command_log_offset
        self._event_chain_hash = rollback.event_chain_hash
        self._shared_source_anchor = rollback.shared_source_anchor
        self._revealed = rollback.revealed
        self._journal_entries = [dict(entry) for entry in rollback.journal_entries]
        self._final_state_anchor_source_sequence = (
            rollback.final_state_anchor_source_sequence
        )
        self._final_state_anchor_bar_open_ms = rollback.final_state_anchor_bar_open_ms
        self._terminal_deferred = rollback.terminal_deferred
        self._status_reason = rollback.status_reason
        self._controller_client_id = rollback.controller_client_id
        self._controller_deadline_wall = rollback.controller_deadline_wall
        if force_paused and rollback.state is not SessionState.ENDED:
            self._state = SessionState.PAUSED
            self._pause_clock()
            self._controller_client_id = None
            self._controller_deadline_wall = None
        else:
            self._state = rollback.state
        # Validate the restored deterministic state once on the exceptional
        # path without charging every successful mutation for checkpoint
        # materialization and a duplicate state hash.
        restored_state_hash = self._compute_state_hash()
        if restored_state_hash != rollback.expected_state_hash:
            raise ReplayDomainError(
                ReplayErrorCode.DATASET_MISMATCH,
                "lightweight rollback state hash does not match captured state",
                details={
                    "expected_state_hash": rollback.expected_state_hash,
                    "actual_state_hash": restored_state_hash,
                },
            )

    async def _commit_mutation(
        self,
        *,
        kind: str,
        command: ReplayCommand | None,
        result: CommandResult | None,
        error: ReplayDomainError | None,
        checkpoint: bytes | None,
        component_state: Mapping[str, object] | None = None,
        previous_component_state: Mapping[str, object] | None = None,
        previous_journal_entries: Sequence[Mapping[str, object]] | None = None,
        state_hash: str | None = None,
    ) -> None:
        pending_events = tuple(self._pending_events or ())
        if self._mutation_hook is not None:
            events = tuple(event for event, _ in pending_events)
            source_events = tuple(self._pending_source_events or ())
            components = (
                self._component_state()
                if component_state is None
                else dict(component_state)
            )
            persisted_components = dict(components)
            persisted_components["journal"] = [
                dict(entry) for entry in self._journal_entries
            ]
            if (previous_component_state is None) != (
                previous_journal_entries is None
            ):
                raise ValueError(
                    "previous component state and journal must be provided together"
                )
            previous_persisted_components: dict[str, object] | None = None
            if previous_component_state is not None:
                assert previous_journal_entries is not None
                previous_persisted_components = dict(previous_component_state)
                previous_persisted_components["journal"] = [
                    dict(entry) for entry in previous_journal_entries
                ]
            mutation = ActorMutation(
                kind=kind,
                session_id=self.session_id,
                session_state=self._durable_state(
                    component_state=component_state,
                    state_hash=state_hash,
                ),
                checkpoint=checkpoint,
                events=events,
                source_events=source_events,
                component_state=persisted_components,
                previous_component_state=previous_persisted_components,
                command=command,
                result=result,
                error=error,
                history_frames=tuple(getattr(self, "_pending_history_frames", ()) or ()),
            )
            await self._mutation_hook(mutation)
        for event, mandatory in pending_events:
            self._publish_event(event, mandatory=mandatory)
        self._pending_history_frames = []
        self._pending_events = None
        self._pending_source_events = None

    def _durable_state(
        self,
        *,
        component_state: Mapping[str, object] | None = None,
        state_hash: str | None = None,
    ) -> dict[str, object]:
        return {
            "state": self._state.value,
            "status_reason": self._status_reason,
            "revision": self._revision,
            "event_sequence": self._sequence,
            "source_sequence": self._source.cursor().source_sequence,
            "command_log_offset": self._command_log_offset,
            "state_hash": (
                self._compute_state_hash(component_state=component_state)
                if state_hash is None
                else state_hash
            ),
            "data_epoch": self._data_epoch,
            "cursor": self._cursor_dict(),
            "revealed": self._revealed,
            "accepting": self._accepting and not self._closing,
            "degraded_reason": self._degraded_reason,
        }

    def _enter_persistence_degraded(self, error: BaseException) -> ReplayDomainError:
        self._metrics["persistence_failures"] = (
            int(self._metrics["persistence_failures"] or 0) + 1
        )
        if self.config.blind_mode:
            reason = "blind replay persistence failed"
            details: dict[str, object] = {"blind_redacted": True}
        elif isinstance(error, ReplayDomainError):
            reason = error.message
            details = dict(error.details)
        else:
            reason = f"{type(error).__name__}: {error}"
            details = {}
        self._degraded_reason = reason[:500]
        self._status_reason = "persistence_degraded"
        if self._state is not SessionState.ENDED:
            self._pause_clock()
            self._state = SessionState.PAUSED
        details["reason"] = self._degraded_reason
        return ReplayDomainError(
            ReplayErrorCode.PERSISTENCE_DEGRADED,
            "replay mutation was rolled back because persistence failed",
            details=details,
        )
