"""Compact transport of owned MarketEvent snapshots to a spawn worker.

No global pickle reducer is installed. Unsupported objects retain their original
pickle behavior; the worker always receives the original tuple/MarketEvent API.

Columnar marshal data is SHA-256 checked before decoding. Owned flat trades
can use bounded substreams after proving no shared mutable identities. Other
objects retain one graph, including repeated events and payloads.
"""
import gc
import hashlib
import io
import marshal
import mmap
import os
import struct
import sys
import threading

from app.core.config import getenv
from app.market_dataset.snapshot import MarketEvent

_COLUMNAR = "candlescope.spawn-events.columnar/1"
_LARGE_BATCH = 50_000
_CHUNK = 4096
_SEGMENTED = b"\x00CSTE1"
_SIZE = struct.Struct("<I")


def _unchanged(events):
    return events


def _restore_columnar(buffer, digest, count):
    if "sha256:" + hashlib.sha256(buffer).hexdigest() != digest:
        raise ValueError("spawned market events do not match their identity")
    # During spawn every decoded row stays live. Repeated cyclic collections
    # scan a growing corpus without reclaiming it. Never change collection
    # policy during execution or in an already multithreaded process.
    if (count < _LARGE_BATCH or sys.implementation.name != "cpython"
            or threading.active_count() != 1 or not gc.isenabled()):
        return _decode_columnar(buffer, count)
    gc.disable()
    try:
        return _decode_columnar(buffer, count)
    finally:
        gc.enable()


def _encode_segments(events):
    from .strategy import qualified_json

    columns = getattr(qualified_json._tape, "spawn_columns", None)
    if columns is None or not qualified_json._ENABLED:
        return None
    output = io.BytesIO()
    output.write(_SEGMENTED)
    prior = -1
    for i in range(0, len(events), _CHUNK):
        part = columns(events[i:i + _CHUNK], MarketEvent, prior)
        if part is None:
            return None
        prior = part[-1]
        payload = marshal.dumps(part[:4])
        if len(payload) >= 1 << 32:
            return None
        output.write(_SIZE.pack(len(payload)))
        output.write(payload)
    return output.getvalue()


def _decode_segments(buffer, count):
    events = []
    pos = len(_SEGMENTED)
    with memoryview(buffer) as view:
        while pos < len(view):
            if pos + _SIZE.size > len(view):
                raise ValueError("truncated spawned market event segment")
            size, = _SIZE.unpack_from(view, pos)
            pos += _SIZE.size
            if pos + size > len(view):
                raise ValueError("truncated spawned market event segment")
            with view[pos:pos + size] as segment:
                columns = marshal.loads(segment)
            if len(columns) != 4 or not 0 < len(columns[0]) <= _CHUNK:
                raise ValueError("invalid spawned market event segment")
            if any(len(col) != len(columns[0]) for col in columns[1:]):
                raise ValueError("spawned market event column count changed")
            events.extend(map(MarketEvent, *columns))
            pos += size
    if len(events) != count:
        raise ValueError("spawned market event count changed")
    return tuple(events)


def _decode_columnar(buffer, count):
    if buffer[:len(_SEGMENTED)] == _SEGMENTED:
        return _decode_segments(buffer, count)
    tag, sequences, times, roles, payloads, order = marshal.loads(buffer)
    if tag != _COLUMNAR:
        raise ValueError("unsupported spawned market event encoding")
    events = tuple(map(MarketEvent, sequences, times, roles, payloads))
    if order is not None:
        events = tuple(events[index] for index in order)
    if len(events) != count:
        raise ValueError("spawned market event count changed")
    return events


class SpawnMapping:
    """Own a single anonymous buffer until the spawned reader has attached.

    Windows uses a named page-file mapping. Linux transfers an anonymous
    file descriptor (a short write or ENOSPC can fall back to the pipe).
    Never write a named market archive or depend on the size of /dev/shm.

    A standby worker gets its run over a pipe after it has started. Neither a
    descriptor nor this shared flag can be pickled then, so a standby mapping
    passes only the Windows mapping name; the worker sets the flag it was
    started with. Elsewhere a standby run uses the pipe.
    """

    def __init__(self, context, *, standby=False):
        self._resource = None
        self.attached = context.RawValue("b", 0)
        self._standby = standby

    def offer(self, buffer, digest, count):
        if self._standby and os.name != "nt":
            return None
        try:
            if os.name == "nt":
                from multiprocessing.shared_memory import SharedMemory
                self._resource = SharedMemory(create=True, size=len(buffer))
                self._resource.buf[:] = buffer
                reference = self._resource.name
            elif hasattr(os, "memfd_create"):
                from multiprocessing.reduction import DupFd
                self._resource = os.fdopen(os.memfd_create("backtest-events"), "w+b", buffering=0)
                if self._resource.write(buffer) != len(buffer):
                    self.close()
                    return None
                reference = DupFd(self._resource.fileno())
            else:
                return None
        except (OSError, MemoryError, OverflowError):
            self.close()
            return None
        if self._standby:
            return _restore_standby_mapped, (reference, len(buffer), digest, count)
        return _restore_mapped, (reference, len(buffer), digest, count, self.attached)

    def close(self):
        if self._resource is not None:
            self._resource.close()
            self._resource = None


# Set by a standby worker to the attach flag it received when it started.
_standby_attached = None


def _restore_standby_mapped(reference, size, digest, count):
    if _standby_attached is None:
        raise ValueError("mapped market events reached a process that is not a standby worker")
    return _restore_mapped(reference, size, digest, count, _standby_attached)


def _restore_mapped(reference, size, digest, count, attached):
    if os.name == "nt":
        from multiprocessing.shared_memory import SharedMemory
        mapping = SharedMemory(name=reference)
        try:
            attached.value = 1
            # A Windows mapping can be rounded up to a whole page.
            with mapping.buf[:size] as payload:
                return _restore_columnar(payload, digest, count)
        finally:
            mapping.close()
    with os.fdopen(reference.detach(), "rb", buffering=0) as stream:
        with mmap.mmap(stream.fileno(), size, access=mmap.ACCESS_READ) as payload:
            attached.value = 1
            return _restore_columnar(payload, digest, count)


class _ColumnarEvents:
    def __init__(self, events, mapping=None):
        self.events = events
        self.mapping = mapping

    def __reduce__(self):
        events = self.events
        if self.mapping is not None and len(events) >= _LARGE_BATCH:
            buffer = _encode_segments(events)
            if buffer is not None:
                return self._transport(buffer)
        if any(kind is not MarketEvent for kind in set(map(type, events))):
            return _PackedEvents(events).__reduce__()
        unique, order = events, None
        sequences = [event.sequence for event in events]
        # A contiguous sequence proves these frozen rows cannot alias.
        # Avoid building a second million-entry identity index in that case.
        contiguous = not sequences or (
            type(sequences[0]) is int
            and all(type(seq) is int and seq == index for index, seq in enumerate(sequences, sequences[0]))
        )
        if not contiguous and len(set(map(id, events))) != len(events):
            # Repeated MarketEvent objects stay one object in the worker.
            positions, unique, order = {}, [], []
            for event in events:
                identity = id(event)
                position = positions.get(identity)
                if position is None:
                    position = positions[identity] = len(unique)
                    unique.append(event)
                order.append(position)
            sequences = [event.sequence for event in unique]
        try:
            buffer = marshal.dumps((
                _COLUMNAR,
                sequences,
                [event.event_time_ms for event in unique],
                [event.role for event in unique],
                [event.payload for event in unique],
                order,
            ))
        except ValueError:
            return _PackedEvents(events).__reduce__()
        return self._transport(buffer)

    def _transport(self, buffer):
        events = self.events
        digest = "sha256:" + hashlib.sha256(buffer).hexdigest()
        if self.mapping is not None and len(events) >= _LARGE_BATCH:
            offer = self.mapping.offer(buffer, digest, len(events))
            if offer is not None:
                return offer
        return _restore_columnar, (buffer, digest, len(events))


def _restore(rows):
    memo = {}
    result = []
    for row in rows:
        key = id(row)
        event = memo.get(key)
        if event is None:
            event = MarketEvent(*row)
            memo[key] = event
        result.append(event)
    return tuple(result)


class _PackedEvents:
    def __init__(self, events):
        self.events = events

    def __reduce__(self):
        rows, memo = [], {}
        scalar = (str, int, float, bool, type(None))
        for event in self.events:
            if (type(event) is not MarketEvent or type(event.sequence) is not int
                    or type(event.event_time_ms) is not int or type(event.role) is not str
                    or type(event.payload) is not dict
                    or any(type(key) is not str or type(value) not in scalar for key, value in event.payload.items())):
                return _unchanged, (self.events,)
            key = id(event)
            row = memo.get(key)
            if row is None:
                row = (event.sequence, event.event_time_ms, event.role, event.payload)
                memo[key] = row
            rows.append(row)
        return _restore, (tuple(rows),)


def pack_events(events, *, mapping=None):
    if (getenv("BACKTEST_COMPACT_SPAWN_ENABLED", "1").strip() != "1"
            or type(events) is not tuple
            or MarketEvent.__slots__ != ("sequence", "event_time_ms", "role", "payload")
            or getattr(getattr(MarketEvent.__init__, "__code__", None), "co_filename", None) != "<string>"
            or getattr(MarketEvent, "__post_init__", None) is not None):
        return events
    if getenv("BACKTEST_COLUMNAR_SPAWN_ENABLED", "1").strip() != "1":
        return _PackedEvents(events)
    if getenv("BACKTEST_MAPPED_SPAWN_ENABLED", "1").strip() != "1":
        mapping = None
    return _ColumnarEvents(events, mapping)
