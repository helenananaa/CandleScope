"""Direct references to immutable pieces of a bounded tape review window."""

import hashlib
import json
from dataclasses import dataclass

from ..canonical import canonical_json_bytes
from .errors import TrainingRunError


_FRAME = "_shared_frame"
_HEDGE = "_hedge_history_internal"
_COMMON = ("orders", "fills", "markers", "liquidations", "books",
           _HEDGE, "_account_history_internal", "_book_history_internal")
_LANE = ("position", "account", "open_orders")
_BINDINGS = ("binding", "track_bindings")


def _digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _restore_mark(result, phase):
    if "portfolio" in result["domain"]:
        raise ValueError("ambiguous portfolio")
    result["domain"] = {**result["domain"], "portfolio": phase["domain"]["portfolio"]}
    tracks = []
    for track, saved in zip(result["tracks"], phase["tracks"], strict=True):
        if track["track_id"] != saved["track_id"] or any(k in track for k in _LANE):
            raise ValueError("shared frame changed track identity")
        tracks.append({**track, **{k: saved[k] for k in _LANE}})
    result["tracks"] = tracks


def _expand(compact, base, phase=None):
    if _FRAME in base or compact["run_id"] != base["run_id"]:
        raise ValueError("invalid shared frame base")
    result = dict(compact)
    ref = result.pop(_FRAME)
    for key in _COMMON:
        if key == _HEDGE and ref["version"] == 2:
            continue
        if key in compact:
            raise ValueError("ambiguous shared frame")
        result[key] = base[key]
    if ref["version"] == 1:
        _restore_mark(result, base)
        return result

    if set(compact["rules"]) != {"effective_cursor"}:
        raise ValueError("ambiguous shared rules")
    result["rules"] = {**base["rules"], **compact["rules"]}
    if phase is not None:
        # Two direct sources: the full rules/binding frame, and the raw
        # mark frame. Never resolve another reference or traverse a chain.
        expected = {k: ref[k] for k in ("version", "sequence", "digest")}
        if (phase["run_id"] != compact["run_id"] or _HEDGE in result
                or (phase is not base and phase.get(_FRAME) != expected)):
            raise ValueError("invalid shared mark")
        _restore_mark(result, phase)
    dynamic = (phase if phase is not None else compact)[_HEDGE]
    if phase is not base and any(key in dynamic for key in _BINDINGS):
        raise ValueError("ambiguous hedge binding")
    result[_HEDGE] = {**dynamic, **{key: base[_HEDGE][key] for key in _BINDINGS}}
    return result


def _compact_mark(projection, compact):
    compact["domain"] = {k: v for k, v in projection["domain"].items() if k != "portfolio"}
    compact["tracks"] = [{k: v for k, v in track.items() if k not in _LANE}
                         for track in projection["tracks"]]


def share_frame(projection, wire, previous, row):
    """Legacy single-window sharing, also used outside stable rule windows."""
    if not previous or _FRAME in previous or len(projection["tracks"]) < 2:
        return None
    compact = {k: v for k, v in projection.items() if k not in _COMMON}
    _compact_mark(projection, compact)
    compact[_FRAME] = {"version": 1, "sequence": row["timeline_sequence"],
                       "digest": _digest(row["projection_json"])}
    try:
        expanded = _expand(compact, previous)
    except (KeyError, TypeError, ValueError):
        return None
    if canonical_json_bytes(expanded) != wire:
        return None
    return canonical_json_bytes(compact).decode("utf-8")


@dataclass(slots=True)
class TapeFrameWindow:
    """One writer attempt. A full base and at most one pending mark frame."""

    base: dict | None = None
    reference: dict | None = None
    mark: dict | None = None
    mark_reference: dict | None = None

    def encode(self, projection, wire, sequence, *, share_mark):
        # A frame is a fresh SQL projection, already validated and encoded
        # by the recorder. Keep only a bounded, detached basis for this batch.
        if (len(wire) > 2 * 1024 * 1024 or not isinstance(projection.get(_HEDGE), dict)
                or not all(k in projection[_HEDGE] for k in _BINDINGS)):
            self.mark = self.mark_reference = None
            return None
        if self.base is not None:
            phase = self.mark if share_mark else None
            if phase is not None and ([t["track_id"] for t in phase["tracks"]]
                                      != [t["track_id"] for t in projection["tracks"]]):
                phase = None
            compact = {k: v for k, v in projection.items() if k not in _COMMON}
            compact["rules"] = {"effective_cursor": projection["rules"]["effective_cursor"]}
            compact[_FRAME] = self.reference
            if phase is not None:
                _compact_mark(projection, compact)
                compact[_FRAME] = {**self.reference, "mark": self.mark_reference}
            else:
                compact[_HEDGE] = {k: v for k, v in projection[_HEDGE].items() if k not in _BINDINGS}
            expanded = _expand(compact, self.base, phase)
            # Mark/account changes, marker edits, altered bindings or policy
            # changes must not reuse another phase, even for equal numeric values.
            if canonical_json_bytes(expanded) == wire:
                saved = canonical_json_bytes(compact)
                if len(saved) < len(wire):
                    if phase is None:
                        self.mark = json.loads(saved)
                        self.mark_reference = {"sequence": sequence, "digest": hashlib.sha256(saved).hexdigest()}
                    else:
                        self.mark = self.mark_reference = None
                    return saved.decode("utf-8")
        self.base = self.mark = json.loads(wire)
        digest = hashlib.sha256(wire).hexdigest()
        self.mark_reference = {"sequence": sequence, "digest": digest}
        self.reference = {"version": 2, **self.mark_reference}
        return None


def _read_verified(connection, run_id, ref, before):
    if (type(ref["sequence"]) is not int or ref["sequence"] < 1
            or (before is not None and ref["sequence"] >= before)):
        raise ValueError("invalid shared frame sequence")
    row = connection.execute(
        "SELECT projection_json FROM replay_review_timeline_event WHERE run_id=? AND timeline_sequence=?",
        (run_id, ref["sequence"]),
    ).fetchone()
    if row is None or _digest(row[0]) != ref["digest"]:
        raise ValueError("missing or altered shared frame")
    return json.loads(row[0])


def restore_frame(connection, run_id, projection, *, sequence=None):
    if _FRAME not in projection:
        return projection
    try:
        ref = projection[_FRAME]
        if (not isinstance(ref, dict) or type(ref["version"]) is not int
                or ref["version"] not in (1, 2) or projection["run_id"] != run_id):
            raise ValueError("invalid shared frame reference")
        has_mark = ref["version"] == 2 and "mark" in ref
        if set(ref) != ({"version", "sequence", "digest"} | ({"mark"} if has_mark else set())):
            raise ValueError("unexpected shared frame fields")
        base = _read_verified(connection, run_id, ref, sequence)
        phase = None
        if has_mark:
            mark = ref["mark"]
            if (not isinstance(mark, dict) or set(mark) != {"sequence", "digest"}
                    or type(mark["sequence"]) is not int or mark["sequence"] < ref["sequence"]):
                raise ValueError("invalid shared mark reference")
            if mark["sequence"] == ref["sequence"] and mark["digest"] == ref["digest"]:
                phase = base
            else:
                phase = _read_verified(connection, run_id, mark, sequence)
        return _expand(projection, base, phase)
    except (KeyError, TypeError, ValueError, OverflowError, RecursionError) as exc:
        raise TrainingRunError("REVIEW_PROJECTION_CORRUPT", "shared review frame is invalid",
                               status_code=503) from exc
