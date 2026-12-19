"""Subscriptions and published events of the replay session actor."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping

from ..constants import REPLAY_PROTOCOL, ReplayEventType
from ..errors import ReplayDomainError, ReplayErrorCode
from ..models import ReplayEvent, validate_counter, validate_timestamp_ms
from ..projection import ProjectionBatch
from .models import ActorStreamSubscription, _SubscriberState
from .requests import _SubscribeRequest, _UnsubscribeRequest


class StreamingMixin:
    """Subscribers, event emission and projection batches."""

    def _handle_subscribe_request(self, request: _SubscribeRequest) -> None:
        # A caller can disconnect while this request waits behind one atomic
        # domain event.  Never allocate an actor-owned token that no caller can
        # receive and later release.
        if request.future.cancelled():
            return
        try:
            # Close any pre-handoff projection range before capturing the
            # subscriber's snapshot/catch-up floor.  Reusing a range that
            # started before the snapshot would replay old bar appends/ticks.
            self._publish_projection_batches(
                self._coalescer.flush(wall_time=self._read_wall())
            )
            replay = (
                None
                if request.after_sequence is None
                else self._events.after(request.after_sequence)
            )
            # An empty catch-up has no frame that can prove the client has
            # converged with this actor instance. This matters after process
            # recovery because controller ownership is intentionally cleared
            # without advancing the durable event sequence. Publish an atomic
            # snapshot whenever there is nothing to replay.
            reset = replay is None or not replay
            if reset:
                snapshot = self._public_snapshot_value()
                initial_events = (
                    ReplayEvent(
                        type=ReplayEventType.SNAPSHOT,
                        protocol=REPLAY_PROTOCOL,
                        session_id=self.session_id,
                        sequence=self._sequence,
                        revision=self._revision,
                        virtual_time_ms=self._clock.virtual_time_ms,
                        state_hash=self._compute_state_hash(),
                        data_epoch=self._data_epoch,
                        data={"reset": True, "snapshot": snapshot},
                    ),
                )
            else:
                initial_events = replay
            token = self._next_subscriber_token
            self._next_subscriber_token += 1
            queue: asyncio.Queue[ProjectionBatch] = asyncio.Queue(
                maxsize=request.max_pending
            )
            overflow = asyncio.Event()
            self._subscribers[token] = _SubscriberState(
                queue=queue,
                overflow=overflow,
                next_sequence=self._sequence + 1,
            )
            self._metrics["subscriber_opens"] = (
                int(self._metrics["subscriber_opens"] or 0) + 1
            )
            subscription = ActorStreamSubscription(
                token=token,
                initial_events=initial_events,
                reset=reset,
                queue=queue,
                overflow=overflow,
            )
            if not request.future.done():
                request.future.set_result(subscription)
        except BaseException as exc:
            if not request.future.done():
                request.future.set_exception(exc)

    def _handle_unsubscribe_request(self, request: _UnsubscribeRequest) -> None:
        self._complete_unsubscribe(request.token)

    def _request_unsubscribe(self, token: int) -> asyncio.Future[None] | None:
        """Transfer subscriber cleanup ownership to the actor without overflow.

        The regular mailbox remains strictly bounded.  If it is full, one
        coalesced control record is retained for the active token; a full
        business queue guarantees the actor will wake and drain this record.
        """

        existing = self._unsubscribe_completions.get(token)
        if existing is not None:
            return existing
        if self._closed or token not in self._subscribers:
            return None
        loop = asyncio.get_running_loop()
        completion: asyncio.Future[None] = loop.create_future()
        self._unsubscribe_completions[token] = completion
        request = _UnsubscribeRequest(token, completion)
        try:
            self._queue.put_nowait(request)
        except asyncio.QueueFull:
            self._deferred_unsubscribes.add(token)
            self._metrics["subscriber_cleanup_deferrals"] = (
                int(self._metrics["subscriber_cleanup_deferrals"] or 0) + 1
            )
        else:
            self._record_queue_high_water()
        return completion

    def _drain_deferred_unsubscribes(self) -> None:
        for token in tuple(self._deferred_unsubscribes):
            self._complete_unsubscribe(token)

    def _complete_unsubscribe(self, token: int) -> None:
        self._deferred_unsubscribes.discard(token)
        if self._subscribers.pop(token, None) is not None:
            self._metrics["subscriber_closes"] = (
                int(self._metrics["subscriber_closes"] or 0) + 1
            )
        completion = self._unsubscribe_completions.pop(token, None)
        if completion is not None and not completion.done():
            completion.set_result(None)

    def _emit_status(self, reason: str, *, mandatory: bool) -> None:
        self._status_reason = reason
        self._emit(
            ReplayEventType.STATUS,
            {
                "state": self._state.value,
                "reason": reason,
                "speed": self._clock.speed,
                "controller_client_id": self._controller_client_id,
            },
            mandatory=mandatory,
        )

    def _ensure_final_state_transport_anchor(self) -> None:
        if self._final_state_anchor_source_sequence is not None:
            return
        anchor = getattr(self._reducer, "final_state_transport_anchor", None)
        if not callable(anchor):
            raise ReplayDomainError(
                ReplayErrorCode.INVALID_STATE_TRANSITION,
                "replay reducer does not provide a final-state transport anchor",
            )
        bar_open_ms = anchor()
        if bar_open_ms is not None:
            bar_open_ms = validate_timestamp_ms(
                bar_open_ms,
                field_name="final_state_transport_anchor_open_ms",
            )
        self._final_state_anchor_source_sequence = self._source.cursor().source_sequence
        self._final_state_anchor_bar_open_ms = bar_open_ms

    def _emit_final_state_projection(self, reason: str, *, mandatory: bool) -> None:
        """Publish a compact atomic replacement after source events were hidden."""

        source_before = self._final_state_anchor_source_sequence
        if source_before is None:
            raise RuntimeError("final-state transport projection has no causal anchor")
        build_projection = getattr(
            self._reducer,
            "final_state_transport_projection",
            None,
        )
        if not callable(build_projection):
            raise ReplayDomainError(
                ReplayErrorCode.INVALID_STATE_TRANSITION,
                "replay reducer does not provide a final-state transport projection",
            )
        projection = build_projection(self._final_state_anchor_bar_open_ms)
        if not isinstance(projection, Mapping):
            raise TypeError("final-state transport projection must be an object")
        cursor = self._cursor_dict()
        source_to = validate_counter(
            cursor["source_sequence"],
            field_name="final_state_source_sequence_to",
        )
        if source_to < source_before:
            raise ReplayDomainError(
                ReplayErrorCode.DATASET_MISMATCH,
                "final-state transport source sequence moved backward",
            )
        source_from = source_before if source_to == source_before else source_before + 1
        self._status_reason = reason
        self._emit(
            ReplayEventType.FINAL_STATE,
            {
                "source_sequence_from": source_from,
                "source_sequence_to": source_to,
                "cursor": cursor,
                "state": self._state.value,
                "status_reason": reason,
                "speed": self._clock.speed,
                "controller_client_id": self._controller_client_id,
                "projection": dict(projection),
            },
            mandatory=mandatory,
        )
        self._final_state_anchor_source_sequence = None
        self._final_state_anchor_bar_open_ms = None

    def _emit_reset_snapshot(self, reason: str, *, mandatory: bool, pending_checkpoints: int = 0) -> None:
        """Publish one sequenced snapshot that atomically replaces client state.

        SEEK may move the source cursor and rendered bars backward.  A status
        frame cannot communicate that replacement and leaves future bars in a
        connected client.  Build the snapshot only after reserving its domain
        sequence so the envelope and nested snapshot describe one exact state.
        """

        self._status_reason = reason
        self._sequence += 1
        snapshot = self._public_snapshot_value()
        if pending_checkpoints:
            # The initial checkpoint is retained separately from the ring.
            snapshot["checkpoint_count"] = min(
                self._max_recent_checkpoints + 1, snapshot["checkpoint_count"] + pending_checkpoints
            )
        state_hash = snapshot["state_hash"]
        if not isinstance(state_hash, str):
            raise TypeError("public replay snapshot state_hash must be a string")
        event = ReplayEvent(
            type=ReplayEventType.SNAPSHOT,
            protocol=REPLAY_PROTOCOL,
            session_id=self.session_id,
            sequence=self._sequence,
            revision=self._revision,
            virtual_time_ms=self._clock.virtual_time_ms,
            state_hash=state_hash,
            data_epoch=self._data_epoch,
            data={"reset": True, "snapshot": snapshot},
        )
        if self._pending_events is not None:
            self._pending_events.append((event, mandatory))
            return
        self._publish_event(event, mandatory=mandatory)

    def _emit(
        self,
        event_type: ReplayEventType,
        data: Mapping[str, object],
        *,
        mandatory: bool,
        state_hash: str | None = None,
    ) -> None:
        self._sequence += 1
        event = ReplayEvent(
            type=event_type,
            protocol=REPLAY_PROTOCOL,
            session_id=self.session_id,
            sequence=self._sequence,
            revision=self._revision,
            virtual_time_ms=self._clock.virtual_time_ms,
            state_hash=(
                self._compute_state_hash() if state_hash is None else state_hash
            ),
            data_epoch=self._data_epoch,
            data=data,
        )
        if self._pending_events is not None:
            self._pending_events.append((event, mandatory))
            return
        self._publish_event(event, mandatory=mandatory)

    def _publish_event(self, event: ReplayEvent, *, mandatory: bool) -> None:
        self._events.append(event)
        batches = self._coalescer.offer(
            event,
            wall_time=self._read_wall(),
            mandatory=mandatory,
        )
        self._publish_projection_batches(batches)

    def _publish_projection_batches(
        self,
        batches: tuple[ProjectionBatch, ...],
    ) -> None:
        self._store_projection_batches(batches)
        for batch in batches:
            for token, subscriber in tuple(self._subscribers.items()):
                if batch.sequence_to < subscriber.next_sequence:
                    continue
                if batch.sequence_from != subscriber.next_sequence:
                    self._overflow_subscriber(token, subscriber)
                    continue
                try:
                    subscriber.queue.put_nowait(batch)
                    subscriber.next_sequence = batch.sequence_to + 1
                    self._metrics["subscriber_high_water"] = max(
                        int(self._metrics["subscriber_high_water"] or 0),
                        subscriber.queue.qsize(),
                    )
                except asyncio.QueueFull:
                    self._overflow_subscriber(token, subscriber)

    def _overflow_subscriber(
        self,
        token: int,
        subscriber: _SubscriberState,
    ) -> None:
        subscriber.overflow.set()
        self._subscribers.pop(token, None)
        self._metrics["subscriber_overflows"] = (
            int(self._metrics["subscriber_overflows"] or 0) + 1
        )

    def _store_projection_batches(self, batches: tuple[ProjectionBatch, ...]) -> None:
        for batch in batches:
            if batch.event_count > self._event_buffer_size:
                while self._projection_buffer:
                    self._evict_oldest_projection_batch()
                self._metrics["projection_buffer_oversize_drops"] = (
                    int(self._metrics["projection_buffer_oversize_drops"] or 0) + 1
                )
                continue
            while (
                self._projection_buffer
                and self._projection_buffer_domain_events + batch.event_count
                > self._event_buffer_size
            ):
                self._evict_oldest_projection_batch()
            self._projection_buffer.append(batch)
            self._projection_buffer_domain_events += batch.event_count

    def _evict_oldest_projection_batch(self) -> None:
        evicted = self._projection_buffer.popleft()
        self._projection_buffer_domain_events -= evicted.event_count
        if self._projection_buffer_domain_events < 0:
            raise RuntimeError("projection buffer domain-event accounting underflow")
        self._metrics["projection_buffer_evicted_domain_events"] = (
            int(self._metrics["projection_buffer_evicted_domain_events"] or 0)
            + evicted.event_count
        )
        self._metrics["projection_buffer_evictions"] = (
            int(self._metrics["projection_buffer_evictions"] or 0) + 1
        )
