"""Atomic snapshot-to-live replay.v1 WebSocket delivery."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from typing import Mapping

from fastapi import WebSocket, WebSocketDisconnect

from app.api.v1.replay import replay_error_payload, replay_service_from_state
from app.api.v1.stream_replay_bars import TapeSnapshotEncoder
from app.api.v1.stream_utils import send_json_with_timeout
from app.replay.actor import ActorStreamSubscription, ReplaySessionActor
from app.replay.constants import REPLAY_PROTOCOL, ReplayEventType
from app.replay.errors import ReplayDomainError, ReplayErrorCode
from app.replay.models import ReplayEvent, validate_identifier


_STREAM_CLEANUP_TIMEOUT_SECONDS = 1.0


async def stream_replay_session(
    websocket: WebSocket,
    *,
    session_id: str,
    after_sequence: int | None,
    data_epoch: str | None,
    compact_bars: bool = False,
) -> None:
    state = websocket.app.state
    manager = getattr(getattr(state, "data_manager_core", None), "replay", None)
    if manager is None:
        await _stream_replay_session(
            websocket, session_id=session_id, after_sequence=after_sequence,
            data_epoch=data_epoch, compact_bars=compact_bars,
        )
        return
    try:
        service = manager.control_plane()
    except ReplayDomainError as error:
        await _reject(websocket, error, close_code=1013)
        return
    try:
        await manager.serve_stream("adapter", session_id, lambda: _stream_replay_session(
            websocket, session_id=session_id, after_sequence=after_sequence, data_epoch=data_epoch,
            service=service, compact_bars=compact_bars))
    finally:
        if manager.closed:
            with suppress(Exception):
                async with asyncio.timeout(1.0):
                    await websocket.close(code=1001, reason="replay host stopping")


async def _stream_replay_session(
    websocket: WebSocket, *, session_id: str, after_sequence: int | None,
    data_epoch: str | None, compact_bars: bool, service=None,
) -> None:
    """Register inside the actor boundary, then deliver its atomic handoff."""

    actor: ReplaySessionActor | None = None
    subscription: ActorStreamSubscription | None = None
    try:
        normalized_session = validate_identifier(session_id, field_name="session_id")
        if service is None:
            service = replay_service_from_state(websocket.app.state)
        actor, subscription = await service.subscribe(
            normalized_session,
            after_sequence=after_sequence,
            data_epoch=data_epoch,
        )
    except (TypeError, ValueError):
        error = ReplayDomainError(
            ReplayErrorCode.SESSION_NOT_FOUND,
            "replay session does not exist",
        )
        await _reject(websocket, error, close_code=1008)
        return
    except ReplayDomainError as exc:
        close_code = (
            1013
            if exc.code
            in {ReplayErrorCode.REPLAY_DISABLED, ReplayErrorCode.PERSISTENCE_DEGRADED}
            else 1008
        )
        await _reject(websocket, exc, close_code=close_code)
        return

    sender: asyncio.Task[None] | None = None
    receiver: asyncio.Task[None] | None = None
    try:
        # Subscription precedes accept to preserve the atomic handoff.  Keep
        # accept inside this cleanup boundary so a transport failure cannot
        # leak the actor-side subscriber.
        await websocket.accept()
        sender = asyncio.create_task(
            _send_events(websocket, subscription, compact_bars=compact_bars),
            name=f"replay-ws-send-{normalized_session}",
        )
        receiver = asyncio.create_task(
            _receive_heartbeats(websocket, service, normalized_session),
            name=f"replay-ws-receive-{normalized_session}",
        )
        done, pending = await asyncio.wait(
            {sender, receiver},
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        for task in done:
            error = task.exception()
            if error is None or isinstance(error, WebSocketDisconnect):
                continue
            if (
                isinstance(error, ReplayDomainError)
                and error.code is ReplayErrorCode.SCAN_LIMIT_EXCEEDED
            ):
                await _send_resync_required(websocket, actor)
                with suppress(Exception):
                    await websocket.close(code=1013, reason="replay resync required")
                return
            if isinstance(error, ReplayDomainError):
                with suppress(Exception):
                    await send_json_with_timeout(websocket, replay_error_payload(error))
                with suppress(Exception):
                    await websocket.close(code=1008, reason=error.code.value)
                return
            raise error
    except (WebSocketDisconnect, RuntimeError, asyncio.TimeoutError):
        return
    finally:
        tasks = tuple(task for task in (sender, receiver) if task is not None)
        unsubscribe_completion: asyncio.Future[None] | None = None
        if actor is not None and subscription is not None:
            with suppress(Exception):
                # Transfer token ownership before the first cleanup await.  A
                # second transport cancellation can no longer strand it even if
                # sender/receiver teardown consumes the whole bounded wait.
                unsubscribe_completion = actor.request_unsubscribe(
                    subscription.token
                )
        cleanup = asyncio.create_task(
            _cleanup_stream_resources(tasks, unsubscribe_completion),
            name=f"replay-ws-cleanup-{session_id}",
        )
        with suppress(Exception):
            await _await_task_uninterruptibly(cleanup)


async def _cleanup_stream_resources(
    tasks: tuple[asyncio.Task[None], ...],
    unsubscribe_completion: asyncio.Future[None] | None,
) -> None:
    """Bound transport teardown after actor cleanup ownership is transferred."""

    for task in tasks:
        if not task.done():
            task.cancel()
    try:
        async with asyncio.timeout(_STREAM_CLEANUP_TIMEOUT_SECONDS):
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            if unsubscribe_completion is not None:
                await asyncio.shield(unsubscribe_completion)
    except TimeoutError:
        # Sender/receiver tasks were already cancelled, and the actor-owned
        # unsubscribe control record remains live independently of this waiter.
        return


async def _await_task_uninterruptibly(cleanup: asyncio.Task[None]) -> None:
    """Bounded cleanup wins over repeated outer cancellation, then propagates it."""

    pending_cancellation: asyncio.CancelledError | None = None
    while not cleanup.done():
        try:
            await asyncio.shield(cleanup)
        except asyncio.CancelledError as exc:
            pending_cancellation = exc
    if pending_cancellation is not None:
        # Retrieve a possible cleanup exception without replacing transport
        # cancellation; actor finalization independently clears subscribers.
        with suppress(asyncio.CancelledError, Exception):
            cleanup.result()
        raise pending_cancellation
    await cleanup


async def _send_events(
    websocket: WebSocket,
    subscription: ActorStreamSubscription,
    *,
    compact_bars: bool,
) -> None:
    encoder = TapeSnapshotEncoder() if compact_bars else None
    for event in subscription.initial_events:
        await send_json_with_timeout(websocket, event.to_dict())
    while True:
        batch = await subscription.next_event()
        frame = encoder.encode(batch) if encoder is not None else batch.to_wire_dict()
        await send_json_with_timeout(websocket, frame)


async def _receive_heartbeats(websocket: WebSocket, service, session_id: str) -> None:
    while True:
        message = await websocket.receive_json()
        if not isinstance(message, Mapping) or set(message) != {
            "type",
            "protocol",
            "client_instance_id",
        }:
            raise ReplayDomainError(
                ReplayErrorCode.INVALID_STATE_TRANSITION,
                "replay WebSocket accepts heartbeat messages only",
            )
        if (
            message["type"] != "replay.heartbeat"
            or message["protocol"] != REPLAY_PROTOCOL
        ):
            raise ReplayDomainError(
                ReplayErrorCode.INVALID_STATE_TRANSITION,
                "invalid replay heartbeat envelope",
            )
        try:
            client_id = validate_identifier(
                message["client_instance_id"],
                field_name="client_instance_id",
            )
        except (TypeError, ValueError) as exc:
            raise ReplayDomainError(
                ReplayErrorCode.INVALID_STATE_TRANSITION,
                "invalid replay heartbeat client_instance_id",
            ) from exc
        await service.heartbeat(session_id, client_id)


async def _send_resync_required(
    websocket: WebSocket,
    actor: ReplaySessionActor,
) -> None:
    snapshot = actor.current_snapshot()
    event = ReplayEvent(
        type=ReplayEventType.RESYNC_REQUIRED,
        protocol=REPLAY_PROTOCOL,
        session_id=snapshot.session_id,
        sequence=snapshot.sequence,
        revision=snapshot.revision,
        virtual_time_ms=snapshot.cursor.virtual_time_ms,
        state_hash=snapshot.state_hash,
        data_epoch=snapshot.data_epoch,
        data={"reset": True, "reason": "slow_client"},
    )
    with suppress(Exception):
        await send_json_with_timeout(websocket, event.to_dict())


async def _reject(
    websocket: WebSocket,
    error: ReplayDomainError,
    *,
    close_code: int,
) -> None:
    await websocket.accept()
    with suppress(Exception):
        await send_json_with_timeout(websocket, replay_error_payload(error))
    with suppress(Exception):
        await websocket.close(code=close_code, reason=error.code.value)


__all__ = ["stream_replay_session"]
