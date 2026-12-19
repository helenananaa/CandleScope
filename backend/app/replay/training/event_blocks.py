"""Compact storage of consecutive tape identities between v1 global anchors."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from itertools import groupby
from operator import itemgetter
import struct

from app.replay.models import MAX_TIMESTAMP_MS
from .errors import TrainingRunError
from .models import MAX_V2_COUNTER
from .multitrack import GLOBAL_ORDERING_VERSION, MARKET_EVENT_PHASE, TapeEventKeys, _key_digest

_MAX_LANE = 8192
_MAX_TRACKS = 8


def _checksum(track, first, times):
    # The number of timestamps determines the final source sequence.
    digest = hashlib.sha256(b"tape-global.v1\0" + struct.pack("<Q", first) + track.encode("utf-8"))
    digest.update(times)
    return digest.digest()


@dataclass(frozen=True, slots=True)
class PreparedEventBlock:
    ranges: tuple[tuple[str, int, int], ...]
    prefix: tuple[tuple, ...]
    tail: tuple
    lanes: tuple[tuple[str, int, int, bytes, bytes], ...]
    count: int

    def insert(self, connection, run_id, sequence, now_ms):
        final = sequence + self.count
        rows = [(run_id, sequence + i, GLOBAL_ORDERING_VERSION, *row, now_ms)
                for i, row in enumerate(self.prefix, 1)]
        rows.append((run_id, final, GLOBAL_ORDERING_VERSION, *self.tail, now_ms))
        connection.executemany(
            """INSERT INTO replay_training_global_event(
                run_id, global_sequence, ordering_version, actual_event_time_ms,
                event_phase, track_id, source_sequence, ordering_hash, created_at_ms
            ) VALUES (?,?,?,?,?,?,?,?,?)""", rows,
        )
        connection.executemany(
            """INSERT INTO replay_training_global_event_block(
                run_id, global_sequence, track_id, first_source_sequence,
                last_source_sequence, times, digest
            ) VALUES (?,?,?,?,?,?,?)""",
            ((run_id, final, *lane) for lane in self.lanes),
        )
        return self.count


def prepare_event_block(events: TapeEventKeys, market_count: int) -> PreparedEventBlock | None:
    """Only pack the proven market suffix. Account events remain SQL join targets."""
    start = len(events) - market_count
    if (not 0 <= start < len(events) or market_count > _MAX_TRACKS * _MAX_LANE
            or GLOBAL_ORDERING_VERSION != "replay.global-order.v1"):
        return None
    ranges, lanes = {}, {}
    prior = None
    for index, key in enumerate(events.keys):
        at, phase, track, seq = key
        if prior is not None and key <= prior:
            return None
        prior = key
        bounds = ranges.get(track)
        if index < start:
            if bounds is not None and seq <= bounds[1]:
                return None
        else:
            if (phase != MARKET_EVENT_PHASE or type(phase) is not int
                    or type(seq) is not int or not 1 <= seq <= MAX_V2_COUNTER
                    or type(at) is not int or not 0 <= at <= MAX_TIMESTAMP_MS
                    or type(track) is not str):
                return None
            if bounds is None:
                if len(lanes) >= _MAX_TRACKS:
                    return None
                lanes[track] = []
            elif track not in lanes or seq != bounds[1] + 1 or seq - bounds[0] >= _MAX_LANE:
                return None
            if index + 1 < len(events):
                lanes[track].append(at)
        if bounds is None:
            ranges[track] = [seq, seq]
        else:
            bounds[1] = seq
    packed = []
    for track, times in lanes.items():
        if times:
            first = ranges[track][0]
            payload = struct.pack(f"<{len(times)}Q", *times)
            packed.append((track, first, first + len(times) - 1, payload, _checksum(track, first, payload)))
    last = events.keys[-1]
    return PreparedEventBlock(
        tuple((track, low, high) for track, (low, high) in ranges.items()),
        tuple((*key, _key_digest(*key)) for key in events.keys[:start]),
        (*last, _key_digest(*last)), tuple(packed), len(events),
    )


def _corrupt():
    return TrainingRunError(
        "GLOBAL_EVENT_BLOCK_CORRUPT", "invalid global tape event block", status_code=503,
    )


def _decode(track, first, last, times, checksum):
    if (type(track) is not str or type(first) is not int or type(last) is not int
            or not 1 <= first <= last <= MAX_V2_COUNTER or last - first >= _MAX_LANE
            or type(times) is not bytes or len(times) != 8 * (last - first + 1)
            or _checksum(track, first, times) != checksum):
        raise _corrupt()
    values = struct.unpack(f"<{last - first + 1}Q", times)
    if values[-1] > MAX_TIMESTAMP_MS or any(b < a for a, b in zip(values, values[1:])):
        raise _corrupt()
    return values


def overlapping_market_keys(connection, run_id, track, low, high):
    # The index ends in last_source_sequence. Even a retry of a very old
    # event can only overlap a lane ending fewer than 8192 positions later.
    for first, last, times, checksum in connection.execute(
        """SELECT first_source_sequence, last_source_sequence, times, digest
           FROM replay_training_global_event_block
           WHERE run_id=? AND track_id=? AND last_source_sequence BETWEEN ? AND ?
             AND first_source_sequence<=?""",
        (run_id, track, low, high + _MAX_LANE - 1, high),
    ):
        values = _decode(track, first, last, times, checksum)
        for seq in range(max(first, low), min(last, high) + 1):
            yield values[seq - first], MARKET_EVENT_PHASE, track, seq


_FIELDS = ("global_sequence", "ordering_version", "actual_event_time_ms",
           "event_phase", "track_id", "source_sequence", "ordering_hash")


def iter_global_events(connection, run_id):
    """Expand one bounded group at a time from one consistent SQLite read."""
    rows = connection.execute(
        """SELECT e.global_sequence, e.ordering_version, e.actual_event_time_ms,
                  e.event_phase, e.track_id, e.source_sequence, e.ordering_hash,
                  b.track_id, b.first_source_sequence, b.last_source_sequence, b.times, b.digest
           FROM replay_training_global_event AS e
           LEFT JOIN replay_training_global_event_block AS b
             ON e.run_id=b.run_id AND e.global_sequence=b.global_sequence
           WHERE e.run_id=? ORDER BY e.global_sequence""",
        (run_id,),
    )
    sequence, previous = 0, None
    for final, group in groupby(rows, key=itemgetter(0)):
        keys = []
        for row in group:
            if row[7] is not None:
                track, first, last, times, digest = row[7:]
                values = _decode(track, first, last, times, digest)
                keys.extend((at, MARKET_EVENT_PHASE, track, seq) for seq, at in enumerate(values, first))
        if sequence + len(keys) + 1 != final:
            raise _corrupt()
        if keys:
            keys.sort()
            if (row[1] != GLOBAL_ORDERING_VERSION or keys[-1] >= row[2:6]
                    or (previous is not None and keys[0] <= previous)):
                raise _corrupt()
            for key in keys:
                sequence += 1
                yield dict(zip(_FIELDS, (sequence, GLOBAL_ORDERING_VERSION, *key, _key_digest(*key))))
        yield dict(zip(_FIELDS, row[:7]))
        sequence, previous = final, row[2:6]
