"""Deterministic, offline as-of selection shared by all numeric consumers."""
from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass

from candlescope_plugin_sdk.unified.rolling import evaluate

from .contract import InputError, visible_at


@dataclass(frozen=True, slots=True)
class Reading:
    state: str
    value: float | int | None = None
    event_ms: int | None = None
    revision: int | None = None


@dataclass(frozen=True, slots=True)
class Timeline:
    """One immutable change index. A rewind is another search, never a cache mutation."""

    starts: tuple[int, ...]
    changes: tuple[Reading, ...]
    max_age_ms: int
    start_ms: int
    through_ms: int

    @classmethod
    def build(cls, rows: list, spec: dict, *, archive: dict | None = None) -> Timeline:
        observed = archive is not None and archive["basis"] == "observation"

        def visible(row):
            return max(row["availableAtMs"], row["observedAtMs"]) if observed else row["availableAtMs"]

        starts, changes = [], []
        newest = (-1, -1)
        window = spec.get("window")
        tail = {}
        for row in sorted(rows, key=visible):
            key = (row["eventTimeMs"], row["revision"])
            # A delayed receipt of v1 cannot supersede v2. A correction of
            # yesterday's event cannot displace a more recent period either.
            if window:
                event, revision = key
                if event in tail and tail[event]["revision"] >= revision:
                    continue
                tail[event] = row
                if len(tail) > window["length"]:
                    oldest = min(tail)
                    del tail[oldest]
                    if oldest == event:
                        continue
                newest = max(newest, key)
                latest = tail[newest[0]]
                value = evaluate(window, [None if tail[t].get("status") == "withdrawn"
                                           else tail[t]["values"][spec["field"]] for t in sorted(tail)])
            else:
                if key <= newest:
                    continue
                newest = key
                latest = row
                value = row["values"][spec["field"]]
            state = "withdrawn" if latest.get("status") == "withdrawn" else (
                "missing" if value is None else "value"
            )
            starts.append(visible(row))
            changes.append(Reading(state, value, *newest))
        return cls(
            tuple(starts), tuple(changes), spec["maxAgeMs"],
            archive["startMs"] if archive else 0,
            archive["throughMs"] if archive else 2**53 - 1,
        )

    def require_coverage(self, start: int, end: int) -> None:
        if not self.start_ms <= start <= end <= self.through_ms:
            raise InputError("NO_COVERAGE")

    def at(self, decision_ms: int, revealed_ms: int) -> Reading:
        point = visible_at(decision_ms, revealed_ms)
        self.require_coverage(point, point)
        index = bisect_right(self.starts, point) - 1
        if index < 0:
            return Reading("unreleased")
        current = self.changes[index]
        assert current.event_ms is not None  # Only the synthetic "unreleased" state has no event.
        if point - current.event_ms >= self.max_age_ms:
            return Reading("expired", None, current.event_ms, current.revision)
        return current


@dataclass(frozen=True, slots=True)
class FrozenSignal:
    """Only this offline index and its receipt enter the trusted backtest host."""

    snapshot_id: str
    receipt: dict
    timeline: Timeline | None
