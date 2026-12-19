"""Optional, connection-local compression of consecutive tape reset frames."""

from collections.abc import Mapping
from dataclasses import dataclass

from app.replay.constants import ReplayEventType
from app.replay.projection import ProjectionBatch


_MIN_SAVED_BARS = 16


@dataclass(frozen=True, slots=True)
class _Prefix:
    session_id: str
    epoch: str
    sequence: int
    state_hash: str
    offset: int
    rows: tuple


def _prefix(batch: ProjectionBatch) -> _Prefix | None:
    event = batch.latest_event
    if batch.event_count != 1 or event.type is not ReplayEventType.SNAPSHOT or event.data.get("reset") is not True:
        return None
    snapshot = event.data.get("snapshot")
    if not isinstance(snapshot, Mapping) or snapshot.get("status_reason") != "tape_cohort_batch_complete":
        return None
    components = snapshot.get("components")
    builder = components.get("bar_builder") if isinstance(components, Mapping) else None
    if not isinstance(builder, Mapping) or builder.get("schema_version") != "replay-trade-bar-builder-state.v1":
        return None
    nested, projection = builder.get("bar_builder"), builder.get("public_projection")
    if not isinstance(nested, Mapping) or not isinstance(projection, Mapping):
        return None
    rows, bars = nested.get("closed_bars"), projection.get("bars")
    offset = nested.get("closed_prefix_count")
    if (not isinstance(rows, tuple) or not isinstance(bars, tuple)
            or type(offset) is not int or offset < 0 or len(rows) < _MIN_SAVED_BARS
            or nested.get("closed_count") != offset + len(rows)
            or len(bars) not in (len(rows), len(rows) + 1)
            or any(x is not y for x, y in zip(rows, bars))):
        return None
    return _Prefix(event.session_id, event.data_epoch, event.sequence, event.state_hash, offset, rows)


class TapeSnapshotEncoder:
    """Never coalesce or skip an event. Retain one immutable closed window."""

    def __init__(self):
        self._previous: _Prefix | None = None

    def encode(self, batch: ProjectionBatch) -> dict:
        previous = self._previous
        current = self._previous = _prefix(batch)
        if (previous is None or current is None
                or current.sequence != previous.sequence + 1
                or current.session_id != previous.session_id or current.epoch != previous.epoch):
            return batch.to_wire_dict()
        drop = current.offset - previous.offset
        keep = len(previous.rows) - drop
        if drop < 0 or keep < _MIN_SAVED_BARS or keep > len(current.rows):
            return batch.to_wire_dict()
        # Immutable display objects are shared by the trade builder. A
        # different object at any retained index forces a full new baseline.
        if any(x is not y for x, y in zip(previous.rows[drop:], current.rows)):
            return batch.to_wire_dict()
        # Trim before materializing JSON. The other fields, including the
        # forming bar, ledger, cursor and account, are always sent in full.
        event = batch.latest_event
        snapshot = event.data["snapshot"]
        components = snapshot["components"]
        builder = components["bar_builder"]
        nested = builder["bar_builder"]
        projection = builder["public_projection"]
        tail = {
            **builder,
            "bar_builder": {**nested, "closed_bars": current.rows[keep:]},
            "public_projection": {**projection, "bars": projection["bars"][len(current.rows):]},
        }
        updated = {**snapshot, "components": {**components, "bar_builder": tail}}
        frame = event.wire_envelope({**event.data, "snapshot": updated})
        return {
            "encoding": "replay.tape-bars.v1",
            "base_sequence": previous.sequence,
            "base_state_hash": previous.state_hash,
            "event": frame,
        }
