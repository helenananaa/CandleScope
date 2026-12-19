"""Shared types and limits of the replay session actor."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Awaitable, Protocol

from ..checkpoints import CheckpointPlan
from ..clock import ClockSnapshot
from ..commands import CommandResult
from ..constants import SessionState
from ..errors import ReplayDomainError, ReplayErrorCode
from ..models import ReplayCommand, ReplayCursor, ReplayEvent, validate_counter
from ..projection import ProjectionBatch
from ..sources.base import ReplayMarketSource, SourceCursor


ACTOR_STATE_HASH_SCHEMA_VERSION = "replay-actor-state-hash.v1"
ACTOR_CHECKPOINT_STATE_SCHEMA_VERSION = "replay-actor-checkpoint-state.v3"
SHARED_ACTOR_CHECKPOINT_STATE_SCHEMA_VERSION = "replay-actor-checkpoint-state.v4"
LEGACY_ACTOR_CHECKPOINT_STATE_SCHEMA_VERSION = "replay-actor-checkpoint-state.v2"
MIN_TASK_EXIT_GRACE_SECONDS = 0.05
MAX_JOURNAL_ENTRIES = 4_096
COMMAND_EVENT_LOOP_YIELD_INTERVAL = 64
MAX_SOURCE_GOAL_SCAN_EVENTS = 100_000
_DIGEST_PATTERN = re.compile(r"^sha256:[0-9a-f]{64}$")


class ReplayReducer(Protocol):
    def apply_source_event(
        self,
        event: object,
    ) -> Mapping[str, object] | Awaitable[Mapping[str, object]]: ...

    def snapshot(self) -> Mapping[str, object]: ...

    def restore(self, state: Mapping[str, object]) -> None: ...

    def reset(self) -> None: ...

    def has_trading_state(self) -> bool: ...

    def final_state_transport_anchor(self) -> int | None: ...

    def final_state_transport_projection(
        self,
        replace_from_open_ms: int | None,
    ) -> Mapping[str, object]: ...


class NullReplayReducer:
    def apply_source_event(self, event: object) -> Mapping[str, object]:
        del event
        return {}

    def snapshot(self) -> Mapping[str, object]:
        return {}

    def restore(self, state: Mapping[str, object]) -> None:
        if state:
            raise ValueError("null replay reducer cannot restore non-empty state")

    def reset(self) -> None:
        return None

    def has_trading_state(self) -> bool:
        return False

    def final_state_transport_anchor(self) -> int | None:
        return None

    def final_state_transport_projection(
        self,
        replace_from_open_ms: int | None,
    ) -> Mapping[str, object]:
        del replace_from_open_ms
        raise ReplayDomainError(
            ReplayErrorCode.INVALID_STATE_TRANSITION,
            "final-state projection is unavailable without a replay reducer",
        )


@dataclass(frozen=True, slots=True)
class ActorSnapshot:
    session_id: str
    state: SessionState
    revision: int
    sequence: int
    cursor: ReplayCursor
    state_hash: str
    data_epoch: str
    controller_client_id: str | None
    speed: int | str
    checkpoint_count: int

    def to_dict(self) -> dict[str, object]:
        return {
            "session_id": self.session_id,
            "state": self.state.value,
            "revision": self.revision,
            "sequence": self.sequence,
            "cursor": {
                "virtual_time_ms": self.cursor.virtual_time_ms,
                "source_sequence": self.cursor.source_sequence,
                "last_base_bar_open_ms": self.cursor.last_base_bar_open_ms,
                "last_trade_time_ms": self.cursor.last_trade_time_ms,
                "last_agg_trade_id": self.cursor.last_agg_trade_id,
                "at_end": self.cursor.at_end,
            },
            "state_hash": self.state_hash,
            "data_epoch": self.data_epoch,
            "controller_client_id": self.controller_client_id,
            "speed": self.speed,
            "checkpoint_count": self.checkpoint_count,
        }


@dataclass(frozen=True, slots=True)
class ActorMutation:
    """A candidate actor mutation that must commit before publication/ack."""

    kind: str
    session_id: str
    session_state: Mapping[str, object]
    checkpoint: bytes | CheckpointPlan | None
    events: tuple[ReplayEvent, ...]
    source_events: tuple[Mapping[str, object], ...]
    component_state: Mapping[str, object]
    previous_component_state: Mapping[str, object] | None = None
    command: ReplayCommand | None = None
    result: CommandResult | None = None
    error: ReplayDomainError | None = None
    history_frames: tuple[Mapping[str, object], ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "session_state",
            MappingProxyType(dict(self.session_state)),
        )
        object.__setattr__(
            self,
            "source_events",
            tuple(MappingProxyType(dict(event)) for event in self.source_events),
        )
        object.__setattr__(
            self,
            "component_state",
            MappingProxyType(dict(self.component_state)),
        )
        if self.previous_component_state is not None:
            object.__setattr__(
                self,
                "previous_component_state",
                MappingProxyType(dict(self.previous_component_state)),
            )


@dataclass(frozen=True, slots=True)
class _ActorRollback:
    component_state: Mapping[str, object]
    expected_state_hash: str
    source: ReplayMarketSource
    source_cursor: SourceCursor
    clock: ClockSnapshot
    state: SessionState
    status_reason: str
    controller_client_id: str | None
    controller_deadline_wall: float | None
    revision: int
    sequence: int
    domain_command_position: int
    command_log_offset: int
    event_chain_hash: str
    revealed: bool
    journal_entries: tuple[Mapping[str, object], ...]
    final_state_anchor_source_sequence: int | None
    final_state_anchor_bar_open_ms: int | None
    terminal_deferred: bool
    shared_source_anchor: Mapping[str, object] | None = None


@dataclass(frozen=True, slots=True)
class _SeekPlan:
    target_time_ms: int
    checkpoint_payload: Mapping[str, object]
    checkpoint_source: ReplayMarketSource
    replay_event_count: int


@dataclass(frozen=True, slots=True)
class ActorRecoveryTarget:
    mutations: tuple[Mapping[str, object], ...]
    revision: int
    event_sequence: int
    command_log_offset: int
    state_hash: str

    def __post_init__(self) -> None:
        for name in ("revision", "event_sequence", "command_log_offset"):
            validate_counter(getattr(self, name), field_name=f"recovery {name}")
        if not isinstance(self.state_hash, str) or not _DIGEST_PATTERN.fullmatch(
            self.state_hash
        ):
            raise ValueError("recovery state_hash must be a SHA-256 digest")
        object.__setattr__(
            self,
            "mutations",
            tuple(MappingProxyType(dict(event)) for event in self.mutations),
        )


@dataclass(slots=True)
class ActorStreamSubscription:
    token: int
    initial_events: tuple[ReplayEvent, ...]
    reset: bool
    queue: asyncio.Queue[ProjectionBatch]
    overflow: asyncio.Event

    async def next_event(self) -> ProjectionBatch:
        if self.overflow.is_set():
            raise ReplayDomainError(
                ReplayErrorCode.SCAN_LIMIT_EXCEEDED,
                "replay stream subscriber queue overflowed",
            )
        event_task = asyncio.create_task(self.queue.get())
        overflow_task = asyncio.create_task(self.overflow.wait())
        try:
            done, pending = await asyncio.wait(
                {event_task, overflow_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            if overflow_task in done and overflow_task.result():
                if not event_task.done():
                    event_task.cancel()
                    await asyncio.gather(event_task, return_exceptions=True)
                raise ReplayDomainError(
                    ReplayErrorCode.SCAN_LIMIT_EXCEEDED,
                    "replay stream subscriber queue overflowed",
                )
            return event_task.result()
        finally:
            for task in (event_task, overflow_task):
                if not task.done():
                    task.cancel()
            await asyncio.gather(event_task, overflow_task, return_exceptions=True)


@dataclass(slots=True)
class _SubscriberState:
    queue: asyncio.Queue[ProjectionBatch]
    overflow: asyncio.Event
    next_sequence: int
