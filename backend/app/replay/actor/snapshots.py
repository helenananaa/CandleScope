"""Snapshot and report values of the replay session actor."""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType

from ..commands import CommandResult
from ..constants import REPLAY_PROTOCOL
from ..models import ReplayCursor
from .models import ActorSnapshot


class SnapshotMixin:
    """Command results and snapshot, cursor and report values."""

    def _command_result(
        self,
        command_id: str,
        data: Mapping[str, object],
    ) -> CommandResult:
        return CommandResult(
            command_id=command_id,
            revision=self._revision,
            sequence=self._sequence,
            state=self._state,
            state_hash=self._compute_state_hash(),
            cursor=self._cursor(),
            data=data,
        )

    def _snapshot_value(
        self,
        *,
        materialize: bool,
        component_state: Mapping[str, object] | None = None,
    ) -> ActorSnapshot:
        if materialize:
            self._materialize_clock()
        return ActorSnapshot(
            session_id=self.session_id,
            state=self._state,
            revision=self._revision,
            sequence=self._sequence,
            cursor=self._cursor(),
            state_hash=self._compute_state_hash(component_state=component_state),
            data_epoch=self._data_epoch,
            controller_client_id=self._controller_client_id,
            speed=self._clock.speed,
            checkpoint_count=len(self._checkpoints.records()),
        )

    def _cursor(self) -> ReplayCursor:
        source_cursor = self._source.cursor()
        return ReplayCursor(
            virtual_time_ms=self._clock.virtual_time_ms,
            source_sequence=source_cursor.source_sequence,
            last_base_bar_open_ms=source_cursor.last_base_bar_open_ms,
            last_trade_time_ms=source_cursor.last_trade_time_ms,
            last_agg_trade_id=source_cursor.last_agg_trade_id,
            at_end=source_cursor.at_end,
        )

    def _cursor_dict(self) -> dict[str, object]:
        cursor = self._cursor()
        return {
            "virtual_time_ms": cursor.virtual_time_ms,
            "source_sequence": cursor.source_sequence,
            "last_base_bar_open_ms": cursor.last_base_bar_open_ms,
            "last_trade_time_ms": cursor.last_trade_time_ms,
            "last_agg_trade_id": cursor.last_agg_trade_id,
            "at_end": cursor.at_end,
        }

    def _public_snapshot_value(self) -> dict[str, object]:
        component_state = self._component_state()
        # The component cache and state-hash cache share the same mutation
        # revision.  Passing a copied component mapping here deliberately
        # bypassed that cache and re-hashed the complete candle window for
        # every HTTP/WS snapshot request.
        snapshot = self._snapshot_value(materialize=False)
        public_config = self.config.to_dict()
        if self.config.blind_mode and not self._revealed:
            # The authoritative seed selects the hidden catalog window and is
            # therefore private until an irreversible reveal.  The actor still
            # persists and recovers the real config; only the public projection
            # uses the stable numeric redaction required by replay.v1 parsers.
            public_config["random_seed"] = 0
        return {
            "protocol": REPLAY_PROTOCOL,
            **snapshot.to_dict(),
            "status_reason": self._status_reason,
            "config": public_config,
            "components": component_state,
            "journal": [dict(entry) for entry in self._journal_entries],
            "revealed": self._revealed,
            "degraded_reason": self._degraded_reason,
        }

    def _report_value(self) -> Mapping[str, object]:
        build_report = getattr(self._reducer, "build_report", None)
        if not callable(build_report):
            return MappingProxyType({})
        build_from_snapshot = getattr(
            self._reducer,
            "build_report_from_snapshot",
            None,
        )
        report = (
            build_from_snapshot(self._component_state())
            if callable(build_from_snapshot)
            else build_report()
        )
        to_dict = getattr(report, "to_dict", None)
        if not callable(to_dict):
            raise TypeError("replay reducer report must provide to_dict()")
        payload = to_dict()
        if not isinstance(payload, Mapping):
            raise TypeError("replay reducer report payload must be an object")
        return MappingProxyType(dict(payload))
