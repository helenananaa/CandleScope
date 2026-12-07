"""Period-summary jumps for the replay session actor."""

from __future__ import annotations

import asyncio

from ..canonical import canonical_sha256
from ..clock import VirtualClock
from ..constants import SessionState, SourceKind
from ..errors import ReplayDomainError, ReplayErrorCode
from ..internal_commands import InternalCommandType
from .models import _ActorRollback
from .requests import _PeriodSummaryJumpRequest


class PeriodJumpMixin:
    """Jumps that apply a verified period summary instead of replaying its events."""

    async def _handle_period_summary_jump(
        self,
        request: _PeriodSummaryJumpRequest,
    ) -> None:
        if request.future.cancelled():
            return
        summary = request.summary
        rollback: _ActorRollback | None = None
        candidate_started = False
        try:
            if (
                canonical_sha256(summary.hash_material()) != summary.summary_hash
                or canonical_sha256(summary.end_component_state)
                != summary.end_component_state_hash
            ):
                raise ReplayDomainError(
                    ReplayErrorCode.DATASET_MISMATCH,
                    "period summary checksum changed after validation",
                )
            self._require_controller(request.client_instance_id)
            if request.expected_revision != self._revision:
                raise ReplayDomainError(
                    ReplayErrorCode.REVISION_CONFLICT,
                    "summary jump expected_revision does not match actor revision",
                    details={
                        "expected_revision": request.expected_revision,
                        "latest_revision": self._revision,
                        "state_hash": self._compute_state_hash(),
                    },
                )
            self._require_state(
                SessionState.PAUSED,
                InternalCommandType.FAST_FORWARD_EMPTY_ACCOUNT,
            )
            if summary.session_id != self.session_id:
                raise ReplayDomainError(
                    ReplayErrorCode.DATASET_MISMATCH,
                    "period summary belongs to a different replay session",
                )
            expected_source_kind = (
                "BAR" if self.config.source_kind is SourceKind.BAR else "AGG_TRADE"
            )
            if summary.source_kind != expected_source_kind:
                raise ReplayDomainError(
                    ReplayErrorCode.DATASET_MISMATCH,
                    "period summary source kind does not match actor",
                )
            identities = {
                "data_epoch": self._data_epoch,
                "snapshot_ref_hash": self._snapshot_ref_hash,
                "session_config_hash": self._session_config_hash,
                "execution_version": self._execution_version,
            }
            observed = {
                "data_epoch": summary.data_epoch,
                "snapshot_ref_hash": summary.snapshot_ref_hash,
                "session_config_hash": summary.session_config_hash,
                "execution_version": summary.execution_version,
            }
            if observed != identities:
                raise ReplayDomainError(
                    ReplayErrorCode.DATASET_MISMATCH,
                    "period summary immutable identity does not match actor",
                )
            if self._domain_command_position != summary.base_domain_command_position:
                raise ReplayDomainError(
                    ReplayErrorCode.INVALID_STATE_TRANSITION,
                    "period summary lineage was invalidated by a domain mutation",
                    details={
                        "summary_domain_command_position": (
                            summary.base_domain_command_position
                        ),
                        "current_domain_command_position": (
                            self._domain_command_position
                        ),
                    },
                )
            current_cursor = self._source.cursor()
            if not (
                summary.base_source_sequence
                <= current_cursor.source_sequence
                < summary.end_source_sequence
            ):
                raise ReplayDomainError(
                    ReplayErrorCode.INVALID_STATE_TRANSITION,
                    "period summary does not advance the current source cursor",
                    details={
                        "base_source_sequence": summary.base_source_sequence,
                        "current_source_sequence": current_cursor.source_sequence,
                        "end_source_sequence": summary.end_source_sequence,
                    },
                )
            if self._clock.virtual_time_ms >= summary.end_virtual_time_ms:
                raise ReplayDomainError(
                    ReplayErrorCode.INVALID_STATE_TRANSITION,
                    "period summary end time is not ahead of the current clock",
                )
            if current_cursor.source_sequence == summary.base_source_sequence:
                if self._event_chain_hash != summary.base_event_chain_hash:
                    raise ReplayDomainError(
                        ReplayErrorCode.DATASET_MISMATCH,
                        "period summary base event chain does not match actor",
                    )
                if (
                    canonical_sha256(self._component_state())
                    != summary.base_component_state_hash
                ):
                    raise ReplayDomainError(
                        ReplayErrorCode.DATASET_MISMATCH,
                        "period summary base component state does not match actor",
                    )
            if self._has_active_trading_path():
                raise ReplayDomainError(
                    ReplayErrorCode.INVALID_STATE_TRANSITION,
                    "period summary cannot skip an active trading path",
                )

            fast_position = getattr(self._source, "fork_at_sequence", None)
            if not callable(fast_position):
                raise ReplayDomainError(
                    ReplayErrorCode.DATASET_MISMATCH,
                    "replay source cannot position a period summary cursor",
                )
            try:
                positioned = fast_position(
                    summary.end_source_sequence,
                    last_event_time_ms=summary.end_source_cursor["last_event_time_ms"],
                )
            except ReplayDomainError:
                raise
            except Exception as exc:
                raise ReplayDomainError(
                    ReplayErrorCode.DATASET_MISMATCH,
                    "replay source rejected the period summary cursor",
                ) from exc
            self._validate_positioned_source(
                positioned,
                summary.end_source_cursor,
            )
            next_event = positioned.peek()
            if (
                next_event is not None
                and self._event_time_ms(next_event) < summary.end_virtual_time_ms
            ):
                raise ReplayDomainError(
                    ReplayErrorCode.DATASET_MISMATCH,
                    "period summary skipped beyond an unconsumed source event",
                )

            rollback = self._capture_rollback()
            self._begin_candidate(capture_source_events=False)
            candidate_started = True
            speed = self._clock.speed
            self._invalidate_component_state()
            self._reducer.restore(summary.end_component_state)
            self._source = positioned
            self._event_chain_hash = summary.end_event_chain_hash
            self._clock = VirtualClock(
                initial_time_ms=summary.end_virtual_time_ms,
                speed=speed,
                monotonic=self._monotonic,
            )
            self._state = SessionState.PAUSED
            self._revision += 1
            self._emit_reset_snapshot(
                "fast_forward_summary_jump",
                mandatory=True,
            )
            component_state = self._component_state()
            if canonical_sha256(component_state) != summary.end_component_state_hash:
                raise ReplayDomainError(
                    ReplayErrorCode.DATASET_MISMATCH,
                    "period summary restored component state changed",
                )
            state_hash = self._compute_state_hash()
            checkpoint = self._checkpoint_codec.encode(
                self._checkpoint_payload(
                    component_state=component_state,
                    state_hash=state_hash,
                )
            )
            try:
                await self._commit_mutation(
                    kind="summary_jump",
                    command=None,
                    result=None,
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
                raise self._enter_persistence_degraded(exc) from exc
            self._record_checkpoint(checkpoint, initial=False)
            skipped = summary.end_source_sequence - current_cursor.source_sequence
            self._metrics["period_summary_jumps"] = (
                int(self._metrics["period_summary_jumps"] or 0) + 1
            )
            self._metrics["period_summary_skipped_events"] = (
                int(self._metrics["period_summary_skipped_events"] or 0) + skipped
            )
            if not request.future.done():
                request.future.set_result(
                    {
                        "summary_id": summary.summary_id,
                        "summary_hash": summary.summary_hash,
                        "skipped_source_events": skipped,
                        "snapshot": self._public_snapshot_value(),
                        "authority": self._summary_authority_value(),
                    }
                )
        except BaseException as exc:
            if (
                candidate_started
                and rollback is not None
                and self._pending_events is not None
            ):
                self._restore_rollback(rollback, force_paused=False)
            if not request.future.done():
                request.future.set_exception(exc)

    def _summary_authority_value(self) -> dict[str, object]:
        cursor = self._source.cursor()
        component_state = self._component_state()
        return {
            "schema_version": "replay.summary-authority.v1",
            "session_id": self.session_id,
            "data_epoch": self._data_epoch,
            "snapshot_ref_hash": self._snapshot_ref_hash,
            "session_config_hash": self._session_config_hash,
            "execution_version": self._execution_version,
            "virtual_time_ms": self._clock.virtual_time_ms,
            "source_cursor": {
                "source_sequence": cursor.source_sequence,
                "last_event_time_ms": cursor.last_event_time_ms,
                "last_base_bar_open_ms": cursor.last_base_bar_open_ms,
                "at_end": cursor.at_end,
            },
            "event_chain_hash": self._event_chain_hash,
            "component_state_hash": canonical_sha256(component_state),
            "domain_command_position": self._domain_command_position,
            "has_active_trading_path": self._has_active_trading_path(),
            "has_trading_state": self._reducer.has_trading_state(),
            "state_hash": self._compute_state_hash(),
            "revision": self._revision,
        }
