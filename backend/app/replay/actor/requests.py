"""Requests queued to the replay session actor."""

from __future__ import annotations

import asyncio
import math
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass

from ..timing import RequestTiming
from ..multi_commit import MutationGroup
from ..commands import CommandResult
from ..models import ReplayCommand
from ..period_summary import ReplayPeriodSummary
from .models import ActorSnapshot, ActorStreamSubscription


@dataclass(slots=True)
class _CommandRequest:
    command: ReplayCommand
    future: asyncio.Future[CommandResult]
    enqueued_wall: float
    timing: RequestTiming | None = None
    group: MutationGroup | None = None


@dataclass(slots=True)
class _HeartbeatRequest:
    client_instance_id: str
    future: asyncio.Future[None]


@dataclass(slots=True)
class _SnapshotRequest:
    future: asyncio.Future[ActorSnapshot]


@dataclass(slots=True)
class _PublicSnapshotRequest:
    future: asyncio.Future[dict[str, object]]


@dataclass(slots=True)
class _ReportRequest:
    future: asyncio.Future[Mapping[str, object]]


@dataclass(slots=True)
class _CheckpointRequest:
    future: asyncio.Future[bytes]


@dataclass(slots=True)
class _DurableStateRequest:
    future: asyncio.Future[dict[str, object]]


@dataclass(slots=True)
class _SummaryAuthorityRequest:
    future: asyncio.Future[dict[str, object]]


@dataclass(slots=True)
class _PeriodSummaryJumpRequest:
    summary: ReplayPeriodSummary
    client_instance_id: str
    expected_revision: int
    future: asyncio.Future[dict[str, object]]


@dataclass(slots=True)
class _SourceChunkPlanRequest:
    target_time_ms: int
    max_events: int
    future: asyncio.Future[dict[str, object]]
    screen_interactions: bool = False
    preserve_valuation: bool = False
    indexed: bool = False
    prepare_tape: bool = False
    resident_plan: object | None = None


@dataclass(slots=True)
class _SourceGoalScanRequest:
    max_events: int
    future: asyncio.Future[dict[str, object]]


@dataclass(slots=True)
class _SourceEventsPageRequest:
    after_sequence: int
    limit: int
    future: asyncio.Future[dict[str, object]]


@dataclass(slots=True)
class _SubscribeRequest:
    after_sequence: int | None
    max_pending: int
    future: asyncio.Future[ActorStreamSubscription]


@dataclass(slots=True)
class _UnsubscribeRequest:
    token: int
    future: asyncio.Future[None]


@dataclass(slots=True)
class _ShutdownRequest:
    future: asyncio.Future[None]
    step_timeout: float
    force_pause_reason: bool


_ActorRequest = (
    _CommandRequest
    | _HeartbeatRequest
    | _SnapshotRequest
    | _PublicSnapshotRequest
    | _ReportRequest
    | _CheckpointRequest
    | _DurableStateRequest
    | _SummaryAuthorityRequest
    | _PeriodSummaryJumpRequest
    | _SourceChunkPlanRequest
    | _SourceGoalScanRequest
    | _SourceEventsPageRequest
    | _SubscribeRequest
    | _UnsubscribeRequest
    | _ShutdownRequest
)


def _consume_abandoned_future(future: asyncio.Future[object]) -> None:
    """Retrieve a detached mutation failure after its caller was cancelled."""

    if future.cancelled():
        return
    try:
        future.exception()
    except BaseException:
        pass


class _LatencyWindow:
    def __init__(self, *, max_samples: int = 2_048) -> None:
        self._values: deque[float] = deque(maxlen=max_samples)

    def add(self, milliseconds: float) -> None:
        if math.isfinite(milliseconds) and milliseconds >= 0:
            self._values.append(float(milliseconds))

    def snapshot(self) -> dict[str, int | float]:
        if not self._values:
            return {"samples": 0, "p50": 0.0, "p95": 0.0, "max": 0.0}
        ordered = sorted(self._values)

        def percentile(fraction: float) -> float:
            index = max(0, math.ceil(len(ordered) * fraction) - 1)
            return round(ordered[index], 3)

        return {
            "samples": len(ordered),
            "p50": percentile(0.50),
            "p95": percentile(0.95),
            "max": round(ordered[-1], 3),
        }
