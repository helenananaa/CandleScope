"""Read-only boundary for public, wall-time-indexed inputs in a training chart."""
from __future__ import annotations

from dataclasses import dataclass

from .errors import TrainingRunError


@dataclass(frozen=True, slots=True)
class ReleaseWindow:
    run_id: str
    session_id: str
    track_id: str
    data_epoch: str
    exchange: str
    market_type: str
    symbol: str
    cursor_ms: int
    source_sequence: int

    async def check(self, training, *, first_open_ms: int, last_open_ms: int) -> tuple[int, int]:
        """Validate against the committed track, never the last client-side preview."""
        b = await training.store.history_binding(session_id=self.session_id, track_id=self.track_id)
        if (b["run_id"] != self.run_id or b["session_id"] != self.session_id or b["track_id"] != self.track_id
                or b["exchange"] != self.exchange or b["market_type"] != self.market_type
                or b["symbol"] != self.symbol or b.get("degraded_reason") is not None
                or b["subscription_tier"] not in ("WARM", "FULL")):
            raise TrainingRunError("HISTORY_SOURCE_IDENTITY_DRIFT", "training track is unavailable")
        if (b["session_data_epoch"] != self.data_epoch or b["track_dataset_epoch"] != self.data_epoch
                or (self.session_id == b["primary_adapter_session_id"] and b["run_dataset_epoch"] != self.data_epoch)):
            raise TrainingRunError("HISTORY_DATA_EPOCH_MISMATCH", "training data has changed")
        if (last_open_ms > self.cursor_ms or self.cursor_ms > b["virtual_time_ms"]
                or self.source_sequence > b["source_sequence"]):
            raise TrainingRunError("HISTORY_BOUNDARY_AHEAD", "outside the revealed range")
        # Training retains its shifted timeline even after a deliberate reveal.
        # Only the public clock owner can supply the UTC translation.
        offset = 0
        if b["time_disclosure_policy"] != "NONE":
            if b.get("revealed") is not True:
                raise TrainingRunError("HISTORY_CLOCK_HIDDEN", "release dates require an unmasked timeline")
            projection = await training.public_times(self.run_id, timeline_ms=(self.cursor_ms,))
            if projection["policy"] != "NONE":
                raise TrainingRunError("HISTORY_CLOCK_HIDDEN", "time is still masked")
            offset = projection["items"][0]["public_time"]["timeline_ms"] - self.cursor_ms
        policy = b["history_policy"]
        if (policy["visible_history_lookback"]["mode"] != "ALL_AVAILABLE"
                and first_open_ms + offset < policy["actual_visible_history_start_ms"]):
            raise TrainingRunError("HISTORY_BOUNDARY_AHEAD", "outside the revealed range")
        return b["revision"], offset
