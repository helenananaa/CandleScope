"""Recovery of a replay session actor from persisted state."""

from __future__ import annotations

from collections.abc import Mapping

from ..sources.trade_source import TradeReplaySource, trade_read_worker
from ..checkpoints import CheckpointError
from ..commands import parse_command
from ..constants import SessionState
from ..errors import ReplayDomainError, ReplayErrorCode
from ..events import ReplayEventBuffer
from ..models import ReplayCommand, validate_counter
from .models import ActorRecoveryTarget


class RecoveryMixin:
    """Bootstrap and recovery of the persisted mutation tail."""

    def _load_trade_checkpoint(self):
        # Only build and verify a fresh cursor here. The actor still owns
        # reducer restoration, its clock, and publication of the new state.
        payload = self._checkpoint_codec.decode(self._restore_checkpoint)
        if not self._checkpoint_matches_actor(payload):
            raise ValueError("checkpoint identity/version does not match actor")
        source, _ = self._source_at_sequence(
            validate_counter(payload["source_sequence"], field_name="source_sequence"),
            expected_chain=self._require_digest(payload["event_chain_hash"], "event_chain_hash"),
            shared_anchor=payload.get("shared_source_anchor"),
        )
        source.peek()
        return payload, source

    async def _bootstrap(self) -> None:
        self._invalidate_component_state()
        self._reducer.reset()
        if self._restore_checkpoint is not None:
            try:
                if type(self._source) is TradeReplaySource:
                    payload, source = await trade_read_worker("trade_restore", self._load_trade_checkpoint)
                else:
                    payload = self._checkpoint_codec.decode(self._restore_checkpoint)
                    source = None
                self._restore_payload(payload, restore_public_position=True, source_override=source)
            except (
                CheckpointError,
                ReplayDomainError,
                TypeError,
                ValueError,
                KeyError,
            ) as exc:
                raise ReplayDomainError(
                    ReplayErrorCode.DATASET_MISMATCH,
                    "replay checkpoint restore failed",
                    details={"reason": str(exc)},
                ) from exc
            self._restore_checkpoint_ring()
            self._last_checkpoint_source_sequence = (
                self._source.cursor().source_sequence
            )
            self._last_checkpoint_virtual_ms = self._clock.virtual_time_ms
            if self._recovery_target is not None:
                await self._recover_persisted_tail(self._recovery_target)
        else:
            short_first_page = False
            if type(self._source) is TradeReplaySource and not self._source.buffered_count:
                short_first_page = self._source.shorten_first_page()
                await self._source.prepare_page()
            first = self._source.peek()
            if first is None:
                raise ReplayDomainError(
                    ReplayErrorCode.DATASET_INCOMPLETE,
                    "replay source is empty",
                )
            if self._event_time_ms(first) < self._initial_virtual_time_ms:
                raise ReplayDomainError(
                    ReplayErrorCode.DATASET_MISMATCH,
                    "first replay event precedes initial virtual time",
                )
            self._state = SessionState.PAUSED
            self._create_checkpoint(initial=True)
            if short_first_page:
                # The rest of the page is read once the mailbox goes quiet.
                self._schedule_idle_page_read()
        if self._state is not SessionState.ENDED and type(self._source) is TradeReplaySource:
            await self._source.prepare_page()
        if self._state is SessionState.ENDED or (
            self._source.exhausted() and not self._terminal_deferred
        ):
            self._state = SessionState.ENDED
        else:
            self._state = SessionState.PAUSED
        self._clock.pause()
        if self._recovery_target is None:
            self._emit_status("initialized", mandatory=True)
        else:
            self._status_reason = "recovered_after_restart"

    async def _recover_persisted_tail(self, target: ActorRecoveryTarget) -> None:
        expected_source = self._source.cursor().source_sequence + 1
        expected_command = self._command_log_offset + 1
        self._recovering_tail = True
        try:
            for record in target.mutations:
                kind = record.get("kind")
                if kind == "command":
                    expected_command = await self._recover_command_mutation(
                        record,
                        expected_command=expected_command,
                    )
                    expected_source = self._source.cursor().source_sequence + 1
                    continue
                if kind == "internal_state":
                    expected_command, expected_source = (
                        self._recover_internal_state_mutation(record)
                    )
                    continue
                expected_source = await self._recover_source_mutation(
                    record,
                    expected_source=expected_source,
                )
        finally:
            self._recovering_tail = False
            # Recovery has no surviving stream subscriber. Its first frame is
            # an authoritative full snapshot, so a pre-crash hidden-prefix
            # transport anchor must not leak into the next live command.
            self._final_state_anchor_source_sequence = None
            self._final_state_anchor_bar_open_ms = None
        self._revision = target.revision
        self._sequence = target.event_sequence
        self._command_log_offset = target.command_log_offset
        self._events = ReplayEventBuffer(
            max_events=self._event_buffer_size,
            initial_sequence=self._sequence,
        )
        self._controller_client_id = None
        self._controller_deadline_wall = None
        self._clock.pause()
        if self._state is not SessionState.ENDED:
            self._state = (
                SessionState.ENDED
                if self._source.exhausted() and not self._terminal_deferred
                else SessionState.PAUSED
            )
        if self._compute_state_hash() != target.state_hash:
            raise ReplayDomainError(
                ReplayErrorCode.DATASET_MISMATCH,
                "recovered replay state hash does not match durable session state",
                details={
                    "expected_state_hash": target.state_hash,
                    "actual_state_hash": self._compute_state_hash(),
                },
            )
        self._status_reason = "recovered_after_restart"

    def _recover_internal_state_mutation(
        self,
        record: Mapping[str, object],
    ) -> tuple[int, int]:
        if set(record) != {
            "kind",
            "mutation_kind",
            "checkpoint",
            "state_hash",
        }:
            raise ReplayDomainError(
                ReplayErrorCode.DATASET_MISMATCH,
                "persisted replay internal mutation fields are incompatible",
            )
        mutation_kind = record["mutation_kind"]
        checkpoint = record["checkpoint"]
        if not isinstance(mutation_kind, str) or not mutation_kind:
            raise ReplayDomainError(
                ReplayErrorCode.DATASET_MISMATCH,
                "persisted replay internal mutation kind is invalid",
            )
        if not isinstance(checkpoint, bytes):
            raise ReplayDomainError(
                ReplayErrorCode.DATASET_MISMATCH,
                "persisted replay internal checkpoint is invalid",
            )
        try:
            payload = self._checkpoint_codec.decode(checkpoint)
            if not self._checkpoint_matches_actor(payload):
                raise ReplayDomainError(
                    ReplayErrorCode.DATASET_MISMATCH,
                    "persisted replay internal checkpoint identity changed",
                )
            self._restore_payload(payload, restore_public_position=True)
        except (CheckpointError, TypeError, ValueError, KeyError) as exc:
            raise ReplayDomainError(
                ReplayErrorCode.DATASET_MISMATCH,
                "persisted replay internal checkpoint restore failed",
            ) from exc
        expected_state_hash = self._require_digest(
            record["state_hash"], "internal mutation state_hash"
        )
        if self._compute_state_hash() != expected_state_hash:
            raise ReplayDomainError(
                ReplayErrorCode.DATASET_MISMATCH,
                "persisted replay internal mutation state hash does not match",
            )
        return (
            self._command_log_offset + 1,
            self._source.cursor().source_sequence + 1,
        )

    async def _recover_command_mutation(
        self,
        record: Mapping[str, object],
        *,
        expected_command: int,
    ) -> int:
        if set(record) != {
            "kind",
            "command",
            "accepted",
            "command_log_offset",
            "cursor",
            "state_hash",
        }:
            raise ReplayDomainError(
                ReplayErrorCode.DATASET_MISMATCH,
                "persisted replay command tail fields are incompatible",
            )
        offset = validate_counter(
            record["command_log_offset"],
            field_name="recovery command_log_offset",
        )
        if offset != expected_command:
            raise ReplayDomainError(
                ReplayErrorCode.DATASET_MISMATCH,
                "persisted replay command tail is not contiguous",
                details={"expected": expected_command, "actual": offset},
            )
        command_payload = record["command"]
        accepted = record["accepted"]
        if not isinstance(command_payload, Mapping) or not isinstance(accepted, bool):
            raise ReplayDomainError(
                ReplayErrorCode.DATASET_MISMATCH,
                "persisted replay command tail is invalid",
            )
        command = ReplayCommand.from_persisted_dict(command_payload)
        if accepted:
            if command.expected_revision != self._revision:
                raise ReplayDomainError(
                    ReplayErrorCode.DATASET_MISMATCH,
                    "recovered replay command revision does not match",
                )
            self._begin_candidate(capture_source_events=False)
            try:
                await self._execute_command(command, parse_command(command))
            finally:
                self._pending_events = None
                self._pending_source_events = None
        else:
            cursor = record["cursor"]
            if not isinstance(cursor, Mapping) or cursor != {
                **self._cursor_dict(), "virtual_time_ms": cursor.get("virtual_time_ms")
            }:
                raise ReplayDomainError(
                    ReplayErrorCode.DATASET_MISMATCH,
                    "rejected replay command cursor does not match the recovered source",
                )
            # Wall time may have advanced without consuming another event.
            self._clock.advance_to(cursor["virtual_time_ms"])
        self._command_log_offset = offset
        if self._compute_state_hash() != record["state_hash"]:
            raise ReplayDomainError(
                ReplayErrorCode.DATASET_MISMATCH,
                "recovered replay command-tail state hash does not match",
                details={"command_log_offset": offset},
            )
        return expected_command + 1

    async def _recover_source_mutation(
        self,
        record: Mapping[str, object],
        *,
        expected_source: int,
    ) -> int:
        if record.get("kind") != "source_event" or set(record) != {
            "kind",
            "source_sequence",
            "event",
            "state_hash",
        }:
            raise ReplayDomainError(
                ReplayErrorCode.DATASET_MISMATCH,
                "persisted replay mutation tail fields are incompatible",
            )
        sequence = validate_counter(
            record["source_sequence"], field_name="recovery source_sequence"
        )
        if sequence != expected_source:
            raise ReplayDomainError(
                ReplayErrorCode.DATASET_MISMATCH,
                "persisted replay source tail is not contiguous",
                details={"expected": expected_source, "actual": sequence},
            )
        event = self._source.peek()
        persisted_event = record["event"]
        if event is None or not isinstance(persisted_event, Mapping):
            raise ReplayDomainError(
                ReplayErrorCode.DATASET_MISMATCH,
                "persisted replay source tail exceeds the immutable dataset",
            )
        if self._event_payload(event) != dict(persisted_event):
            raise ReplayDomainError(
                ReplayErrorCode.DATASET_MISMATCH,
                "persisted replay source event does not match immutable dataset",
                details={"source_sequence": sequence},
            )
        _, recovered_state_hash, _ = await self._apply_source_event_candidate(
            publish=False,
            materialize_state=True,
        )
        if self._source.cursor().source_sequence != sequence:
            raise ReplayDomainError(
                ReplayErrorCode.DATASET_MISMATCH,
                "recovered replay source cursor drifted",
            )
        if recovered_state_hash != record["state_hash"]:
            raise ReplayDomainError(
                ReplayErrorCode.DATASET_MISMATCH,
                "recovered replay source-tail state hash does not match",
                details={"source_sequence": sequence},
            )
        return expected_source + 1
