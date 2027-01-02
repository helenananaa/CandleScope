"""Deterministic, offline as-of selection shared by all numeric consumers."""
from __future__ import annotations

from bisect import bisect_right
from collections.abc import Mapping
from dataclasses import dataclass

from .program import series_value
from .rolling import evaluate, valid_sample


class InputError(ValueError):
    """Stable input reason. No source data in error messages."""


def visible_at(decision_ms: int, revealed_ms: int) -> int:
    if not all(type(t) is int and 0 <= t <= 2**53 - 1 for t in (decision_ms, revealed_ms)):
        raise InputError("INVALID_INPUT")
    return min(decision_ms, revealed_ms)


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
        calculate = series_value if window and window["version"] == 2 else evaluate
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
                values = [None if tail[t].get("status") == "withdrawn" else tail[t]["values"][spec["field"]]
                          for t in sorted(tail)]
                value = calculate(window, values)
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
class Publication:
    """For bars use the actual close and publication times, never the scheduled open as availability."""

    event_ms: int
    available_ms: int
    value: int | float | None
    revision: int = 1
    observed_ms: int | None = None
    withdrawn: bool = False


def index(events, *, max_age_ms: int, basis="publication", window=None) -> Timeline:
    """Build an ordered index from data the caller already holds. This conveys no archive authority."""
    if type(max_age_ms) is not int or not 1 <= max_age_ms <= 2**53 - 1 or basis not in ("publication", "observation"):
        raise InputError("INVALID_INPUT")
    spec = {"field": "value", "maxAgeMs": max_age_ms}
    if window is not None:
        from .program import validate_program
        from .rolling import validate_window

        spec["window"] = (validate_program(window, candles=False)
                          if isinstance(window, dict) and window.get("version") == 2 else validate_window(window))
    rows, seen = [], set()
    for row in events:
        if len(rows) == 4096 or not isinstance(row, Publication):
            raise InputError("INVALID_INPUT")
        event, at = row.event_ms, row.available_ms
        observed = row.observed_ms if row.observed_ms is not None or basis == "observation" else at
        if (not all(type(n) is int and 0 <= n < 2**53 for n in (event, at, observed, row.revision))
                or not event <= at <= observed or (event, row.revision) in seen
                or type(row.withdrawn) is not bool or (row.value is not None and (
                    not valid_sample(row.value) or row.withdrawn))):
            raise InputError("INVALID_INPUT")
        seen.add((event, row.revision))
        rows.append({"eventTimeMs": event, "availableAtMs": at, "revision": row.revision,
                     "observedAtMs": observed, "values": {"value": row.value},
                     "status": "withdrawn" if row.withdrawn else "published"})
    return Timeline.build(rows, spec, archive={"basis": basis, "startMs": 0, "throughMs": 2**53 - 1})


def align(sources: Mapping[str, Timeline], decisions, *, revealed_ms: int) -> list[dict[str, Reading]]:
    """Look up each instrument on the same clock. Preserve gaps, units of time and revision identity."""
    if (not isinstance(sources, Mapping) or not 1 <= len(sources) <= 24
            or not all(isinstance(k, str) and 1 <= len(k) <= 200 and isinstance(v, Timeline)
                       for k, v in sources.items())):
        raise InputError("INVALID_INPUT")
    visible_at(revealed_ms, revealed_ms)
    grid = []
    for decision in decisions:
        if len(grid) >= 4096:
            raise InputError("INVALID_RANGE")
        at = visible_at(decision, revealed_ms)
        if at != decision:
            raise InputError("INVALID_RANGE")
        grid.append({key: source.at(at, revealed_ms) for key, source in sources.items()})
    return grid
