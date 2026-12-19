"""Checkpoints and state hashing for the replay session actor."""

from __future__ import annotations

import time
from collections.abc import Mapping

from ..canonical import _canonical_object_sha256, canonical_sha256
from ..checkpoints import CheckpointError, CheckpointRing
from ..clock import VirtualClock
from ..constants import REPLAY_CORE_VERSION, SessionState
from ..errors import ReplayDomainError, ReplayErrorCode
from ..events import ReplayEventBuffer
from ..models import validate_counter, validate_identifier, validate_timestamp_ms
from ..sources.bar_source import PagedBarReplaySource
from ..sources.base import ReplayMarketSource
from .models import (
    ACTOR_STATE_HASH_SCHEMA_VERSION,
    ACTOR_CHECKPOINT_STATE_SCHEMA_VERSION,
    SHARED_ACTOR_CHECKPOINT_STATE_SCHEMA_VERSION,
    LEGACY_ACTOR_CHECKPOINT_STATE_SCHEMA_VERSION,
    MAX_JOURNAL_ENTRIES,
)


class CheckpointingMixin:
    """Checkpoint ring, checkpoint restore and the actor state hash."""

    def _create_checkpoint(self, *, initial: bool) -> bytes:
        started = time.perf_counter()
        payload = self._checkpoint_payload()
        encoded = self._checkpoint_codec.encode(payload)
        self._record_checkpoint(encoded, initial=initial, started=started)
        return encoded

    def _record_checkpoint(
        self,
        encoded: bytes,
        *,
        initial: bool,
        started: float | None = None,
        committed_result=None,
    ) -> None:
        if started is None:
            started = time.perf_counter()
        cursor = self._cursor() if committed_result is None else committed_result.cursor
        self._checkpoints.add(
            encoded,
            virtual_time_ms=cursor.virtual_time_ms,
            source_sequence=cursor.source_sequence,
            state_hash=self._compute_state_hash() if committed_result is None else committed_result.state_hash,
            initial=initial,
        )
        self._last_checkpoint_source_sequence = cursor.source_sequence
        self._last_checkpoint_virtual_ms = cursor.virtual_time_ms
        elapsed_ms = (time.perf_counter() - started) * 1_000
        self._checkpoint_latency.add(elapsed_ms)
        self._metrics["checkpoints_created"] = (
            int(self._metrics["checkpoints_created"] or 0) + 1
        )
        self._metrics["checkpoint_bytes"] = int(
            self._metrics["checkpoint_bytes"] or 0
        ) + len(encoded)

    def _restore_checkpoint_ring(self) -> None:
        selected = self._restore_checkpoint
        assert selected is not None
        candidates = list(reversed(self._retained_checkpoints))
        if all(encoded != selected for encoded, _is_initial in candidates):
            candidates.append((selected, False))

        valid: list[tuple[bytes, bool, int, int, str]] = []
        seen: set[bytes] = set()
        for encoded, marked_initial in candidates:
            if encoded in seen:
                continue
            seen.add(encoded)
            try:
                payload = self._checkpoint_codec.decode(encoded)
                if not self._checkpoint_matches_actor(payload):
                    continue
                virtual_time_ms = validate_timestamp_ms(
                    payload["virtual_time_ms"],
                    field_name="retained checkpoint virtual_time_ms",
                )
                source_sequence = validate_counter(
                    payload["source_sequence"],
                    field_name="retained checkpoint source_sequence",
                )
                state_hash = self._require_digest(
                    payload["state_hash"],
                    "retained checkpoint state_hash",
                )
            except (
                CheckpointError,
                ReplayDomainError,
                TypeError,
                ValueError,
                KeyError,
            ):
                continue
            valid.append(
                (
                    encoded,
                    marked_initial,
                    virtual_time_ms,
                    source_sequence,
                    state_hash,
                )
            )

        initial_index = next(
            (index for index, item in enumerate(valid) if item[1]),
            None,
        )
        if initial_index is None:
            initial_index = next(
                (index for index, item in enumerate(valid) if item[0] == selected),
                None,
            )
        if initial_index is None:
            raise ReplayDomainError(
                ReplayErrorCode.DATASET_MISMATCH,
                "restored replay checkpoint is absent from the retained ring",
            )

        self._checkpoints = CheckpointRing(max_recent=self._max_recent_checkpoints)
        initial = valid[initial_index]
        self._checkpoints.add(
            initial[0],
            virtual_time_ms=initial[2],
            source_sequence=initial[3],
            state_hash=initial[4],
            initial=True,
        )
        for index, item in enumerate(valid):
            if index == initial_index:
                continue
            self._checkpoints.add(
                item[0],
                virtual_time_ms=item[2],
                source_sequence=item[3],
                state_hash=item[4],
                initial=False,
            )

    def _checkpoint_due(self, *, previous_cursor=None) -> bool:
        cursor = self._source.cursor()
        previous_sequence = (self._last_checkpoint_source_sequence if previous_cursor is None
                             else previous_cursor.source_sequence)
        previous_time = (self._last_checkpoint_virtual_ms if previous_cursor is None
                         else previous_cursor.virtual_time_ms)
        return (
            cursor.source_sequence - previous_sequence
            >= self._checkpoint_event_interval
            or self._clock.virtual_time_ms - previous_time
            >= self._checkpoint_virtual_ms
        )

    @staticmethod
    def _review_checkpoint_required(
        before: Mapping[str, object],
        after: Mapping[str, object],
    ) -> bool:
        """Persist automatic domain transitions without checkpointing market ticks."""

        def append_only_tail(value: object) -> dict[str, object]:
            if not isinstance(value, (list, tuple)):
                return {"count": 0, "tail": None}
            return {
                "count": len(value),
                "tail": None if not value else value[-1],
            }

        def material(state: Mapping[str, object]) -> dict[str, object]:
            position = state.get("position")
            position_material: dict[str, object] = {}
            if isinstance(position, Mapping):
                for field in (
                    "side",
                    "quantity",
                    "entry_price",
                    "realized_pnl",
                ):
                    if field in position:
                        position_material[field] = position[field]
            ledger = state.get("ledger")
            ledger_material = (
                {
                    "tail_hash": ledger.get("tail_hash"),
                    "next_entry": ledger.get("next_entry"),
                }
                if isinstance(ledger, Mapping)
                else {}
            )
            return {
                "orders": state.get("orders", ()),
                "fills": append_only_tail(state.get("fills")),
                "ledger": ledger_material,
                "journal": append_only_tail(state.get("journal")),
                "position": position_material,
            }

        return canonical_sha256(material(before)) != canonical_sha256(material(after))

    def _maybe_checkpoint(self) -> None:
        if self._checkpoint_due():
            self._create_checkpoint(initial=False)

    def _checkpoint_payload(
        self,
        *,
        component_state: Mapping[str, object] | None = None,
        state_hash: str | None = None,
    ) -> dict[str, object]:
        components = (
            self._component_state()
            if component_state is None
            else dict(component_state)
        )
        resolved_state_hash = (
            self._compute_state_hash(component_state=component_state)
            if state_hash is None
            else state_hash
        )
        cursor = self._cursor()
        source_cursor = self._source.cursor()
        return {
            "schema_version": SHARED_ACTOR_CHECKPOINT_STATE_SCHEMA_VERSION if self._shared_source_anchor else ACTOR_CHECKPOINT_STATE_SCHEMA_VERSION,
            **({"shared_source_anchor": dict(self._shared_source_anchor)} if self._shared_source_anchor else {}),
            "core_version": REPLAY_CORE_VERSION,
            "execution_version": self._execution_version,
            "data_epoch": self._data_epoch,
            "snapshot_ref_hash": self._snapshot_ref_hash,
            "session_config_hash": self._session_config_hash,
            "session_state": self._state.value,
            "terminal_deferred": self._terminal_deferred,
            "virtual_time_ms": cursor.virtual_time_ms,
            "source_sequence": cursor.source_sequence,
            "source_cursor": {
                "source_sequence": source_cursor.source_sequence,
                "last_event_time_ms": source_cursor.last_event_time_ms,
                "last_base_bar_open_ms": source_cursor.last_base_bar_open_ms,
                "at_end": source_cursor.at_end,
            },
            "clock_speed": self._clock.speed,
            "revision": self._revision,
            "event_sequence": self._sequence,
            "domain_command_position": self._domain_command_position,
            "command_log_offset": self._command_log_offset,
            "event_chain_hash": self._event_chain_hash,
            "revealed": self._revealed,
            "journal_entries": [dict(entry) for entry in self._journal_entries],
            "component_state": components,
            "state_hash": resolved_state_hash,
        }

    def _restore_payload(
        self,
        payload: Mapping[str, object],
        *,
        restore_public_position: bool,
        source_override: ReplayMarketSource | None = None,
    ) -> None:
        required = {
            "schema_version",
            "core_version",
            "execution_version",
            "data_epoch",
            "snapshot_ref_hash",
            "session_config_hash",
            "session_state",
            "virtual_time_ms",
            "source_sequence",
            "source_cursor",
            "clock_speed",
            "revision",
            "event_sequence",
            "domain_command_position",
            "command_log_offset",
            "event_chain_hash",
            "revealed",
            "journal_entries",
            "component_state",
            "state_hash",
        }
        payload_fields = set(payload)
        schema_version = payload.get("schema_version")
        expected_fields = (
            required
            if schema_version == LEGACY_ACTOR_CHECKPOINT_STATE_SCHEMA_VERSION
            else {*required, "terminal_deferred"}
            if schema_version == ACTOR_CHECKPOINT_STATE_SCHEMA_VERSION
            else {*required, "terminal_deferred", "shared_source_anchor"}
            if schema_version == SHARED_ACTOR_CHECKPOINT_STATE_SCHEMA_VERSION
            else None
        )
        if expected_fields is None or payload_fields != expected_fields:
            raise ValueError("actor checkpoint fields are incompatible")
        if not self._checkpoint_matches_actor(payload):
            raise ReplayDomainError(
                ReplayErrorCode.DATASET_MISMATCH,
                "checkpoint identity/version does not match actor",
            )
        source_sequence = validate_counter(
            payload["source_sequence"],
            field_name="source_sequence",
        )
        revision = validate_counter(payload["revision"], field_name="revision")
        event_sequence = validate_counter(
            payload["event_sequence"],
            field_name="event_sequence",
        )
        domain_command_position = validate_counter(
            payload["domain_command_position"],
            field_name="domain_command_position",
        )
        command_log_offset = validate_counter(
            payload["command_log_offset"],
            field_name="command_log_offset",
        )
        revealed = payload["revealed"]
        if not isinstance(revealed, bool):
            raise TypeError("revealed must be a boolean")
        raw_journal = payload["journal_entries"]
        if not isinstance(raw_journal, list) or len(raw_journal) > MAX_JOURNAL_ENTRIES:
            raise ValueError("journal_entries is invalid or exceeds its bound")
        journal_entries: list[dict[str, object]] = []
        for raw_entry in raw_journal:
            if not isinstance(raw_entry, Mapping) or set(raw_entry) != {
                "entry_id",
                "virtual_time_ms",
                "text",
            }:
                raise ValueError("journal entry fields are incompatible")
            entry_id = validate_identifier(raw_entry["entry_id"], field_name="entry_id")
            entry_time = validate_timestamp_ms(
                raw_entry["virtual_time_ms"], field_name="journal virtual_time_ms"
            )
            text = raw_entry["text"]
            if not isinstance(text, str) or not text or len(text) > 4_000:
                raise ValueError("journal entry text is invalid")
            journal_entries.append(
                {
                    "entry_id": entry_id,
                    "virtual_time_ms": entry_time,
                    "text": text,
                }
            )
        try:
            stored_state = SessionState(payload["session_state"])
        except (TypeError, ValueError) as exc:
            raise ValueError("session_state is invalid") from exc
        if stored_state in {SessionState.INITIALIZING, SessionState.ERROR}:
            raise ValueError("session_state is not checkpoint-restorable")
        terminal_deferred = (
            False
            if schema_version == LEGACY_ACTOR_CHECKPOINT_STATE_SCHEMA_VERSION
            else payload["terminal_deferred"]
        )
        if not isinstance(terminal_deferred, bool):
            raise TypeError("terminal_deferred must be a boolean")
        expected_chain = self._require_digest(
            payload["event_chain_hash"],
            "event_chain_hash",
        )
        if source_override is None:
            source, chain = self._source_at_sequence(
                source_sequence,
                expected_chain=expected_chain,
                shared_anchor=payload.get("shared_source_anchor"),
            )
        else:
            source = source_override
            chain = expected_chain
            if canonical_sha256(source.snapshot_ref()) != self._snapshot_ref_hash:
                raise ReplayDomainError(
                    ReplayErrorCode.DATASET_MISMATCH,
                    "rollback source changed immutable identity",
                )
        if chain != expected_chain:
            raise ReplayDomainError(
                ReplayErrorCode.DATASET_MISMATCH,
                "checkpoint source chain does not match immutable dataset",
            )
        source_cursor_payload = payload["source_cursor"]
        source_cursor_fields = {
            "source_sequence",
            "last_event_time_ms",
            "last_base_bar_open_ms",
            "at_end",
        }
        if (
            not isinstance(source_cursor_payload, Mapping)
            or set(source_cursor_payload) != source_cursor_fields
        ):
            raise ValueError("source_cursor fields are incompatible")
        cursor_source_sequence = validate_counter(
            source_cursor_payload["source_sequence"],
            field_name="source_cursor.source_sequence",
        )
        if cursor_source_sequence != source_sequence:
            raise ReplayDomainError(
                ReplayErrorCode.DATASET_MISMATCH,
                "checkpoint source cursor sequence is inconsistent",
            )

        def optional_timestamp(value: object, field_name: str) -> int | None:
            if value is None:
                return None
            return validate_timestamp_ms(value, field_name=field_name)

        cursor_at_end = source_cursor_payload["at_end"]
        if not isinstance(cursor_at_end, bool):
            raise TypeError("source_cursor.at_end must be a boolean")
        normalized_source_cursor = {
            "source_sequence": cursor_source_sequence,
            "last_event_time_ms": optional_timestamp(
                source_cursor_payload["last_event_time_ms"],
                "source_cursor.last_event_time_ms",
            ),
            "last_base_bar_open_ms": optional_timestamp(
                source_cursor_payload["last_base_bar_open_ms"],
                "source_cursor.last_base_bar_open_ms",
            ),
            "at_end": cursor_at_end,
        }
        actual_source_cursor = source.cursor()
        if normalized_source_cursor != {
            "source_sequence": actual_source_cursor.source_sequence,
            "last_event_time_ms": actual_source_cursor.last_event_time_ms,
            "last_base_bar_open_ms": actual_source_cursor.last_base_bar_open_ms,
            "at_end": actual_source_cursor.at_end,
        }:
            raise ReplayDomainError(
                ReplayErrorCode.DATASET_MISMATCH,
                "checkpoint source cursor does not match immutable dataset",
            )
        virtual_time = validate_timestamp_ms(
            payload["virtual_time_ms"],
            field_name="virtual_time_ms",
        )
        if any(
            int(entry["virtual_time_ms"]) > virtual_time for entry in journal_entries
        ):
            raise ReplayDomainError(
                ReplayErrorCode.DATASET_MISMATCH,
                "checkpoint journal contains an entry from the future",
            )
        if (
            actual_source_cursor.last_event_time_ms is not None
            and actual_source_cursor.last_event_time_ms > virtual_time
        ):
            raise ReplayDomainError(
                ReplayErrorCode.DATASET_MISMATCH,
                "checkpoint virtual clock precedes its source cursor",
            )
        try:
            next_event = source.peek()
        except ReplayDomainError as exc:
            if exc.code is not ReplayErrorCode.DATASET_PENDING:
                raise
            next_close = source.next_close_time_ms() if isinstance(source, PagedBarReplaySource) else None
            if next_close is not None:
                if virtual_time >= next_close:
                    raise ReplayDomainError(
                        ReplayErrorCode.DATASET_MISMATCH,
                        "pending checkpoint clock reached an unpublished BAR close",
                    ) from exc
            elif virtual_time != (actual_source_cursor.last_event_time_ms or self._initial_virtual_time_ms):
                raise ReplayDomainError(ReplayErrorCode.DATASET_MISMATCH,
                    "pending checkpoint clock must remain at its last committed source event") from exc
            next_event = None
        if next_event is not None and self._event_time_ms(next_event) < virtual_time:
            raise ReplayDomainError(
                ReplayErrorCode.DATASET_MISMATCH,
                "checkpoint virtual clock passed an unconsumed source event",
            )
        if source.exhausted() and stored_state is not SessionState.ENDED and not (
            stored_state is SessionState.PAUSED and terminal_deferred
        ):
            raise ReplayDomainError(
                ReplayErrorCode.DATASET_MISMATCH,
                "exhausted checkpoint source is not marked ENDED",
            )
        if terminal_deferred and (
            stored_state is not SessionState.PAUSED or not source.exhausted()
        ):
            raise ReplayDomainError(
                ReplayErrorCode.DATASET_MISMATCH,
                "deferred terminal checkpoint is not paused at source exhaustion",
            )
        component_state = payload["component_state"]
        if not isinstance(component_state, Mapping):
            raise TypeError("component_state must be an object")
        self._invalidate_component_state()
        self._reducer.restore(component_state)
        self._source = source
        self._terminal_deferred = terminal_deferred
        self._event_chain_hash = expected_chain
        self._shared_source_anchor = payload.get("shared_source_anchor")
        self._clock = VirtualClock(
            initial_time_ms=virtual_time,
            speed=payload["clock_speed"],  # type: ignore[arg-type]
            monotonic=self._monotonic,
        )
        self._state = (
            SessionState.ENDED
            if stored_state is SessionState.ENDED
            or (source.exhausted() and not terminal_deferred)
            else SessionState.PAUSED
        )
        self._domain_command_position = domain_command_position
        self._command_log_offset = command_log_offset
        self._revealed = revealed
        self._journal_entries = journal_entries
        if restore_public_position:
            self._revision = revision
            self._sequence = event_sequence
            self._events = ReplayEventBuffer(
                max_events=self._event_buffer_size,
                initial_sequence=self._sequence,
            )
        expected_state_hash = self._require_digest(payload["state_hash"], "state_hash")
        actual_state_hash = self._compute_state_hash()
        if actual_state_hash != expected_state_hash:
            raise ReplayDomainError(
                ReplayErrorCode.DATASET_MISMATCH,
                "checkpoint state hash does not match restored state",
                details={
                    "expected_state_hash": expected_state_hash,
                    "actual_state_hash": actual_state_hash,
                },
            )

    def _checkpoint_matches_actor(self, payload: Mapping[str, object]) -> bool:
        return (
            payload.get("schema_version")
            in {
                ACTOR_CHECKPOINT_STATE_SCHEMA_VERSION,
                SHARED_ACTOR_CHECKPOINT_STATE_SCHEMA_VERSION,
                LEGACY_ACTOR_CHECKPOINT_STATE_SCHEMA_VERSION,
            }
            and payload.get("core_version") == REPLAY_CORE_VERSION
            and payload.get("execution_version") == self._execution_version
            and payload.get("data_epoch") == self._data_epoch
            and payload.get("snapshot_ref_hash") == self._snapshot_ref_hash
            and payload.get("session_config_hash") == self._session_config_hash
        )

    def _invalidate_component_state(self) -> None:
        self._component_state_cache = None
        self._component_state_encoding_cache = None
        self._component_state_revision += 1
        self._state_hash_cache_key = None
        self._state_hash_cache = None

    def _component_state(self) -> dict[str, object]:
        cached = self._component_state_cache
        if cached is None:
            provider = getattr(self._reducer, "_owned_snapshot_with_encoding", None)
            if callable(provider):
                snapshot, encoded = provider()
                if encoded is not None and not isinstance(encoded, bytes):
                    raise TypeError("owned snapshot encoding must be bytes")
                cached = dict(snapshot)
                self._component_state_encoding_cache = encoded
            else:
                cached = dict(self._reducer.snapshot())
            self._component_state_cache = cached
            self._metrics["component_snapshot_materializations"] = (
                int(self._metrics["component_snapshot_materializations"] or 0) + 1
            )
        return dict(cached)

    def _has_active_trading_path(self) -> bool:
        """Revalidate path dependencies inside the single-writer boundary."""

        provider = getattr(self._reducer, "has_active_trading_path", None)
        if callable(provider):
            active = provider()
            if type(active) is not bool:
                raise TypeError("active trading state must be boolean")
            return active
        state = self._component_state()
        terminal = {"FILLED", "CANCELED", "REJECTED", "EXPIRED"}
        orders = state.get("orders")
        if isinstance(orders, (list, tuple)) and any(
            isinstance(order, Mapping) and order.get("status") not in terminal
            for order in orders
        ):
            return True
        position = state.get("position")
        if not isinstance(position, Mapping):
            return False
        if position.get("position_mode") == "HEDGE":
            return any(
                isinstance(position.get(leg), Mapping)
                and position[leg].get("quantity") not in {None, "0", 0}
                for leg in ("long", "short")
            )
        return position.get("quantity") not in {None, "0", 0}

    def _compute_state_hash(
        self,
        *,
        component_state: Mapping[str, object] | None = None,
    ) -> str:
        cursor = self._cursor()
        cache_key = (
            self._component_state_revision,
            cursor.virtual_time_ms,
            cursor.source_sequence,
            cursor.last_base_bar_open_ms,
            cursor.last_trade_time_ms,
            cursor.last_agg_trade_id,
            cursor.at_end,
            self._event_chain_hash,
            self._domain_command_position,
            self._revealed,
        )
        if (
            component_state is None
            and self._state_hash_cache_key == cache_key
            and self._state_hash_cache is not None
        ):
            return self._state_hash_cache
        components = (
            self._component_state()
            if component_state is None
            else dict(component_state)
        )
        material = self._state_hash_material(components, cursor=cursor)
        if component_state is None and self._component_state_encoding_cache is not None:
            state_hash = _canonical_object_sha256(
                material, encoded_fields={"components": self._component_state_encoding_cache}
            )
        else:
            state_hash = canonical_sha256(material)
        if component_state is None:
            self._state_hash_cache_key = cache_key
            self._state_hash_cache = state_hash
        return state_hash

    def _state_hash_material(self, components, *, cursor=None):
        cursor = self._cursor() if cursor is None else cursor
        return {
            "schema_version": ACTOR_STATE_HASH_SCHEMA_VERSION,
            "core_version": REPLAY_CORE_VERSION,
            "execution_version": self._execution_version,
            "data_epoch": self._data_epoch,
            "snapshot_ref_hash": self._snapshot_ref_hash,
            "session_config_hash": self._session_config_hash,
            "cursor": {
                "virtual_time_ms": cursor.virtual_time_ms,
                "source_sequence": cursor.source_sequence,
                "last_base_bar_open_ms": cursor.last_base_bar_open_ms,
                "last_trade_time_ms": cursor.last_trade_time_ms,
                "last_agg_trade_id": cursor.last_agg_trade_id,
                "at_end": cursor.at_end,
            },
            "event_chain_hash": self._event_chain_hash,
            "domain_command_position": self._domain_command_position,
            "blind_audit": {
                "blind_mode": self.config.blind_mode,
                "revealed": self._revealed,
            },
            "components": components,
        }
