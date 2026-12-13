"""Deterministic replay.v3 multi-market coordination primitives."""

from __future__ import annotations

import asyncio
import hashlib
from functools import lru_cache
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, AsyncIterator

from app.replay.canonical import canonical_json_bytes, canonical_sha256
from app.replay.models import MAX_TIMESTAMP_MS, validate_identifier, validate_timestamp_ms
from .. import tape_acceleration

from .models import MAX_V2_COUNTER, AdvanceBasis, coerce_enum, validate_v2_counter


if TYPE_CHECKING:
    from .event_blocks import PreparedEventBlock


GLOBAL_ORDERING_VERSION = "replay.global-order.v1"
MARKET_EVENT_PHASE = 20
_SINGLE_EVENT_SUFFIX = b'}],"schema_version":' + canonical_json_bytes(GLOBAL_ORDERING_VERSION) + b"}"
_EVENT_BLOCK_ROWS = 64
# Share run, starting sequence, version and creation time across the block.
# 324 bind variables also fit SQLite builds with the older 999 limit.
_INSERT_EVENT_BLOCK = """
    INSERT INTO replay_training_global_event(
        run_id, global_sequence, ordering_version, actual_event_time_ms,
        event_phase, track_id, source_sequence, ordering_hash, created_at_ms
    ) VALUES
""" + ",".join(
    f"(?1,?2+{offset},?3,?{5 * offset},?,?,?,?,?4)"
    for offset in range(1, _EVENT_BLOCK_ROWS + 1)
)


@dataclass(frozen=True, slots=True)
class StableMarketEvent:
    """The frozen total-order key for one source event in a TrainingRun."""

    actual_event_time_ms: int
    event_phase: int
    market_track_stable_id: str
    source_sequence: int

    def __post_init__(self) -> None:
        validate_timestamp_ms(self.actual_event_time_ms, field_name="actual_event_time_ms")
        validate_v2_counter(self.event_phase, field_name="event_phase")
        validate_identifier(self.market_track_stable_id, field_name="market_track_stable_id")
        if validate_v2_counter(self.source_sequence, field_name="source_sequence") < 1:
            raise ValueError("source_sequence must be positive")

    @property
    def ordering_key(self) -> tuple[int, int, str, int]:
        return (
            self.actual_event_time_ms,
            self.event_phase,
            self.market_track_stable_id,
            self.source_sequence,
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "actual_event_time_ms": self.actual_event_time_ms,
            "event_phase": self.event_phase,
            "market_track_stable_id": self.market_track_stable_id,
            "source_sequence": self.source_sequence,
        }


def stable_market_event_order(
    events: Iterable[StableMarketEvent],
) -> tuple[StableMarketEvent, ...]:
    materialized = tuple(events)
    if any(not isinstance(event, StableMarketEvent) for event in materialized):
        raise TypeError("events must contain StableMarketEvent values")
    # Tape intervals are already in total order. Avoid building a second
    # full key list and set, including on the sorted fallback.
    prior = None
    for event in materialized:
        key = event.ordering_key
        if prior is not None and key < prior:
            break
        if key == prior:
            raise ValueError("global market event ordering keys must be unique")
        prior = key
    else:
        return materialized
    ordered = tuple(sorted(materialized, key=lambda event: event.ordering_key))
    prior = None
    for event in ordered:
        key = event.ordering_key
        if key == prior:
            raise ValueError("global market event ordering keys must be unique")
        prior = key
    return ordered


@dataclass(frozen=True, slots=True)
class TapeEventKeys(Sequence[StableMarketEvent]):
    """Immutable SQL ordering keys. Materialize only requested public events."""

    keys: tuple[tuple[int, int, str, int], ...]

    @classmethod
    def from_basis(cls, rows, offset):
        keys = tuple((at + offset, phase, track, seq) for at, phase, track, seq, _ in rows)
        seen = set()
        prior = None
        for key in keys:
            at, phase, track, seq = key
            if (type(at) is not int or not 0 <= at <= MAX_TIMESTAMP_MS
                    or type(phase) is not int or phase != MARKET_EVENT_PHASE
                    or type(seq) is not int or not 1 <= seq <= MAX_V2_COUNTER
                    or type(track) is not str or (prior is not None and key <= prior)):
                # Match the general validator's precise errors and tie order.
                ordered = stable_market_event_order(StableMarketEvent(*entry) for entry in keys)
                return cls(tuple(event.ordering_key for event in ordered))
            if track not in seen:
                validate_identifier(track, field_name="market_track_stable_id")
                seen.add(track)
            prior = key
        return cls(keys)

    def __len__(self):
        return len(self.keys)

    def __getitem__(self, index):
        if isinstance(index, slice):
            return tuple(StableMarketEvent(*key) for key in self.keys[index])
        return StableMarketEvent(*self.keys[index])


def _key_digest(at, phase, track, seq):
    material = (
        b'{"events":[{"actual_event_time_ms":'
        + str(at).encode("ascii")
        + _single_event_middle(track, phase)
        + str(seq).encode("ascii")
        + _SINGLE_EVENT_SUFFIX
    )
    return "sha256:" + hashlib.sha256(material).hexdigest()


def global_ordering_hash(events: Sequence[StableMarketEvent]) -> str:
    if type(events) in (tuple, list) and len(events) == 1 and type(events[0]) is StableMarketEvent:
        event = events[0]
        if (type(event.actual_event_time_ms) is int
                and type(event.event_phase) is int
                and type(event.source_sequence) is int
                and type(event.market_track_stable_id) is str):
            # Exact v1 JSON, with only validated native integer fields varying.
            # The general encoder remains the reference for other input types.
            return _key_digest(*event.ordering_key)
    ordered = stable_market_event_order(events)
    return canonical_sha256(
        {
            "schema_version": GLOBAL_ORDERING_VERSION,
            "events": [event.to_dict() for event in ordered],
        }
    )


@lru_cache(maxsize=64)
def _single_event_middle(track_id: str, phase: int) -> bytes:
    return (b',"event_phase":' + str(phase).encode("ascii")
            + b',"market_track_stable_id":' + canonical_json_bytes(track_id)
            + b',"source_sequence":')


def event_sequence_ranges(events):
    """Bounds for per-track identity probes, including out-of-order retries."""
    ranges = {}
    for event in events:
        track, sequence = event.market_track_stable_id, event.source_sequence
        prior = ranges.get(track)
        if prior is None:
            ranges[track] = [sequence, sequence]
        elif sequence > prior[1]:
            prior[1] = sequence
        elif sequence < prior[0]:
            prior[0] = sequence
    return tuple((track, low, high) for track, (low, high) in ranges.items())


@dataclass(frozen=True)
class PreparedGlobalEventHashes:
    """Command-local hashes bound to the exact immutable event tuple."""

    events: tuple[StableMarketEvent, ...] | TapeEventKeys
    values: tuple[str, ...]
    ranges: tuple[tuple[str, int, int], ...]
    blocks: tuple[tuple, ...] = ()
    packed: PreparedEventBlock | None = None

    @classmethod
    def prepare(cls, events, *, market_count=0):
        if market_count >= 128 and type(events) is TapeEventKeys:
            from .event_blocks import prepare_event_block
            packed = prepare_event_block(events, market_count)
            if packed is not None:
                return cls(events, (), packed.ranges, packed=packed)
        values = None
        native = tape_acceleration._native_tape
        if type(events) is TapeEventKeys:
            if (native is not None and _EVENT_BLOCK_ROWS <= len(events) <= 8192
                    and GLOBAL_ORDERING_VERSION == "replay.global-order.v1"):
                values = native.event_hashes(events.keys)
            if values is None:
                values = tuple(_key_digest(*key) for key in events.keys)
        else:
            values = tuple(global_ordering_hash((event,)) for event in events)
        if type(events) in (tuple, TapeEventKeys) and len(events) >= _EVENT_BLOCK_ROWS:
            ranges, blocks = _ordered_blocks(events, values)
            return cls(events, values, ranges, blocks)
        return cls(events, values, event_sequence_ranges(events))

    def validate(self, events):
        if self.events is not events or (self.packed is None and len(self.values) != len(events)):
            raise ValueError("prepared global hashes lost their event basis")

    def insert_blocks(self, connection, run_id, sequence, now_ms):
        if not connection.in_transaction:
            raise RuntimeError("global event blocks require a writer transaction")
        if self.packed is not None:
            return self.packed.insert(connection, run_id, sequence, now_ms)
        connection.executemany(_INSERT_EVENT_BLOCK, (
            (run_id, sequence + index * _EVENT_BLOCK_ROWS, GLOBAL_ORDERING_VERSION, now_ms, *block)
            for index, block in enumerate(self.blocks)
        ))
        return len(self.blocks) * _EVENT_BLOCK_ROWS


def _ordered_blocks(events, hashes):
    """Prove a fresh append is internally ordered and identity-unique, including its tail."""
    ranges = {}
    prior = None
    blocks, params = [], []
    keys = events.keys if type(events) is TapeEventKeys else (event.ordering_key for event in events)
    for key, digest in zip(keys, hashes, strict=True):
        at, phase, track, seq = key
        bounds = ranges.get(track)
        if (prior is not None and key <= prior) or (bounds is not None and seq <= bounds[1]):
            return event_sequence_ranges(events), ()
        prior = key
        if bounds is None:
            ranges[track] = [seq, seq]
        else:
            bounds[1] = seq
        params.extend((at, phase, track, seq, digest))
        if len(params) == 5 * _EVENT_BLOCK_ROWS:
            blocks.append(tuple(params))
            params.clear()
    return tuple((track, low, high) for track, (low, high) in ranges.items()), tuple(blocks)


class TrainingRunActor:
    """Serialize all domain mutations that share one TrainingRun clock."""

    def __init__(self, run_id: str) -> None:
        self.run_id = validate_identifier(run_id, field_name="run_id")
        self._lock = asyncio.Lock()
        self._playback_state = "PAUSED"
        self._playback_basis: AdvanceBasis | None = None
        self._playback_rate = 1
        self._playback_display_interval: str | None = None
        self._playback_viewer_revision: int | None = None
        self._playback_profile_revision = 0
        self._playback_client_id: str | None = None
        self._playback_reason: str | None = None
        self._playback_generation = 0
        self._playback_tick = 0
        self._playback_stop = asyncio.Event()
        self._playback_task: asyncio.Task[None] | None = None
        self._pause_lookups = 0
        self._pause_lookup_ready = asyncio.Event()

    @asynccontextmanager
    async def serialized(self) -> AsyncIterator[None]:
        async with self._lock:
            yield

    def begin_ordered_playback(
        self,
        *,
        client_instance_id: str,
        basis: AdvanceBasis,
        rate: int,
        display_interval: str | None,
        viewer_revision: int | None,
    ) -> tuple[int, asyncio.Event]:
        """Start one server-owned playback generation while serialized."""

        if self._playback_state == "PLAYING":
            raise RuntimeError("ordered playback is already running")
        self._playback_generation += 1
        self._playback_tick = 0
        self._playback_state = "PLAYING"
        self._set_playback_profile(
            basis=basis,
            rate=rate,
            display_interval=display_interval,
            viewer_revision=viewer_revision,
        )
        self._playback_client_id = validate_identifier(
            client_instance_id,
            field_name="client_instance_id",
        )
        self._playback_reason = None
        self._playback_stop = asyncio.Event()
        self._playback_task = None
        self._pause_lookups = 0
        return self._playback_generation, self._playback_stop

    def attach_ordered_playback_task(
        self,
        *,
        generation: int,
        task: asyncio.Task[None],
    ) -> None:
        if generation != self._playback_generation or self._playback_state != "PLAYING":
            task.cancel()
            raise RuntimeError("ordered playback generation is no longer active")
        self._playback_task = task

    def request_ordered_pause(
        self, *, reason: str = "PAUSED"
    ) -> asyncio.Task[None] | None:
        """Signal the loop without awaiting it while the actor lock is held."""

        self.signal_ordered_stop(reason=reason)
        return self._playback_task

    def signal_ordered_stop(self, *, reason: str | None = None) -> None:
        """Trip the pause barrier, leaving state unchanged without a reason."""

        if self._playback_state == "PLAYING":
            self._playback_stop.set()
            self._pause_lookup_ready.set()
            if reason is not None:
                self._playback_state = "PAUSED"
                self._playback_reason = reason

    @contextmanager
    def hold_playback_for_pause_lookup(self) -> Iterator[int]:
        generation = self._playback_generation
        self._pause_lookups += 1
        self._pause_lookup_ready.clear()
        try:
            yield generation
        finally:
            if generation == self._playback_generation:
                self._pause_lookups -= 1
                if not self._pause_lookups or self._playback_stop.is_set():
                    self._pause_lookup_ready.set()

    async def wait_for_pause_lookup(self, generation: int) -> None:
        while (
            self.playback_is_active(generation)
            and not self._playback_stop.is_set()
            and self._pause_lookups
        ):
            await self._pause_lookup_ready.wait()

    def update_ordered_profile(
        self,
        *,
        basis: AdvanceBasis,
        rate: int,
        display_interval: str | None,
        viewer_revision: int | None,
    ) -> None:
        self._set_playback_profile(
            basis=basis,
            rate=rate,
            display_interval=display_interval,
            viewer_revision=viewer_revision,
        )

    def update_ordered_speed(self, speed: int | str) -> None:
        """Compatibility adapter for pre-Phase-13 callers."""

        if speed == "MAX":
            normalized = 10_000
        elif isinstance(speed, bool) or not isinstance(speed, int):
            raise ValueError("ordered playback speed is invalid")
        else:
            normalized = speed
        self._set_playback_profile(
            basis=self._playback_basis or AdvanceBasis.BASE_BAR,
            rate=normalized,
            display_interval=self._playback_display_interval,
            viewer_revision=self._playback_viewer_revision,
        )

    def next_playback_tick(self, generation: int) -> int:
        if generation != self._playback_generation or self._playback_state != "PLAYING":
            raise RuntimeError("ordered playback generation is no longer active")
        self._playback_tick += 1
        return self._playback_tick

    def playback_is_active(self, generation: int | None = None) -> bool:
        return self._playback_state == "PLAYING" and (
            generation is None or generation == self._playback_generation
        )

    def set_playback_data_wait(self, generation: int, *, waiting: bool) -> None:
        """Keep the play intent while a progressive source waits for publication."""
        if self.playback_is_active(generation):
            self._playback_reason = "DATASET_PENDING" if waiting else None

    def finish_ordered_playback(
        self,
        *,
        generation: int,
        state: str = "PAUSED",
        reason: str | None = None,
    ) -> None:
        if generation != self._playback_generation:
            return
        if state not in {"PAUSED", "ENDED", "ERROR"}:
            raise ValueError("ordered playback terminal state is invalid")
        self._playback_state = state
        self._playback_reason = reason
        self._playback_stop.set()
        self._playback_task = None

    def playback_snapshot(self) -> dict[str, object]:
        return {
            "contract": "replay.playback.v1",
            "mode": "ORDERED",
            "state": self._playback_state,
            "basis": (
                None if self._playback_basis is None else self._playback_basis.value
            ),
            "rate": self._playback_rate,
            "speed": self._playback_rate,
            "display_interval": self._playback_display_interval,
            "viewer_revision": self._playback_viewer_revision,
            "profile_revision": self._playback_profile_revision,
            "reason": self._playback_reason,
            "generation": self._playback_generation,
            "tick": self._playback_tick,
        }

    def _set_playback_profile(
        self,
        *,
        basis: AdvanceBasis,
        rate: int,
        display_interval: str | None,
        viewer_revision: int | None,
    ) -> None:
        normalized_basis = coerce_enum(
            AdvanceBasis,
            basis,
            field_name="playback basis",
        )
        normalized_rate = validate_v2_counter(rate, field_name="playback rate")
        if not 1 <= normalized_rate <= 10_000:
            raise ValueError("playback rate must be between 1 and 10000")
        if normalized_basis is AdvanceBasis.DISPLAY_BAR:
            if not isinstance(display_interval, str) or not display_interval:
                raise ValueError("display playback requires an interval")
            revision = validate_v2_counter(
                viewer_revision,
                field_name="viewer_revision",
            )
        else:
            if display_interval is not None or viewer_revision is not None:
                raise ValueError(
                    "non-display playback cannot carry a display binding"
                )
            revision = None
        self._playback_basis = normalized_basis
        self._playback_rate = normalized_rate
        self._playback_display_interval = display_interval
        self._playback_viewer_revision = revision
        self._playback_profile_revision += 1

    @property
    def playback_task(self) -> asyncio.Task[None] | None:
        return self._playback_task

    @property
    def playback_client_id(self) -> str | None:
        return self._playback_client_id

    @staticmethod
    def ordered_full_tracks(
        tracks: Iterable[Mapping[str, object]],
    ) -> tuple[Mapping[str, object], ...]:
        full = [track for track in tracks if track.get("subscription_tier") == "FULL"]
        return tuple(
            sorted(
                full,
                key=lambda track: (
                    validate_v2_counter(
                        track.get("stable_ordinal"),
                        field_name="stable_ordinal",
                    ),
                    validate_identifier(track.get("track_id"), field_name="track_id"),
                ),
            )
        )


__all__ = [
    "GLOBAL_ORDERING_VERSION",
    "MARKET_EVENT_PHASE",
    "StableMarketEvent",
    "TrainingRunActor",
    "global_ordering_hash",
    "stable_market_event_order",
]
