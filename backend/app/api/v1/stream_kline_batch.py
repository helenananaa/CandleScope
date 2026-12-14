"""Bounded multi-instrument K-line WebSocket transport.

The endpoint is additive and default-off.  One browser connection owns many
stable logical subscription IDs while DataManager remains the only owner of
physical stream lifecycle and EventBus fan-out.
"""
from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass, field
from typing import Any, Callable

from fastapi import WebSocket, WebSocketDisconnect

from app.api.v1.stream_klines import (
    _BROWSER_KLINE_EVENTS,
    _KlineWsOutbox,
    _require_active_stream_info,
    _serialize_browser_kline_event,
    _subscription_failure,
    should_forward_browser_event,
)
from app.api.v1.stream_utils import (
    close_for_resync,
    normalize_market_type,
    send_json_with_timeout,
    send_text_with_timeout,
    validate_ws_interval,
)
from app.core import config
from app.core.async_cleanup import finish_cleanup
from app.data_engine.data_manager import StreamCapacityError
from app.data_engine.consumer_recovery import ConsumerRecoveryRequired
from app.data_engine.data_manager.models import DataEventType
from app.data_engine.interval_policy import parse_interval_spec
from app.data_engine.series_identity import KlineSeriesIdentity, identity_from_mapping
from app.exchanges import bootstrap_default_adapters, get_exchange_registry, supports_realtime_identity
from app.exchanges.symbols import normalize_symbol


KLINE_BATCH_PROTOCOL = "candlescope.kline-batch/1"
_CLIENT_ID_RE = re.compile(r"^[A-Za-z0-9_.:@|/-]{1,128}$")
_EVENT_TYPES = _BROWSER_KLINE_EVENTS
_INITIAL_SUBSCRIBE_MAX_CONCURRENCY = 4


@dataclass(frozen=True, slots=True)
class KlineBatchLimits:
    max_series_per_client: int
    max_intervals_per_series: int
    max_total_subscriptions: int
    outbox_size: int
    app_max_active_series: int

    @classmethod
    def from_config(cls) -> "KlineBatchLimits":
        return cls(
            max_series_per_client=max(
                1,
                int(config.KLINE_BATCH_MAX_SERIES_PER_CLIENT),
            ),
            max_intervals_per_series=max(
                1,
                int(config.KLINE_BATCH_MAX_INTERVALS_PER_SERIES),
            ),
            max_total_subscriptions=max(
                1,
                int(config.KLINE_BATCH_MAX_TOTAL_SUBSCRIPTIONS),
            ),
            outbox_size=max(1, int(config.KLINE_BATCH_OUTBOX_SIZE)),
            app_max_active_series=max(1, int(config.KLINE_APP_MAX_ACTIVE_SERIES)),
        )

    def to_wire(self) -> dict[str, int]:
        return {
            "maxSeriesPerClient": self.max_series_per_client,
            "maxIntervalsPerSeries": self.max_intervals_per_series,
            "maxTotalSubscriptions": self.max_total_subscriptions,
            "outboxSize": self.outbox_size,
            "appMaxActiveSeries": self.app_max_active_series,
        }


@dataclass(slots=True)
class _BatchSubscription:
    client_id: str
    exchange: str
    market_type: str
    symbol: str
    consumer_id: str
    identity: KlineSeriesIdentity | None = None
    handles: dict[str, Any] = field(default_factory=dict)

    @property
    def intervals(self) -> set[str]:
        return set(self.handles)

    @property
    def series_key(self) -> tuple[str, ...]:
        return (self.exchange, self.market_type, self.symbol, *(self.identity.storage_values if self.identity else ()))

    @property
    def identity_kwargs(self) -> dict[str, KlineSeriesIdentity]:
        return {"series_identity": self.identity} if self.identity else {}


class KlineBatchConnectionRegistry:
    """Process-owned diagnostics registry; it never owns socket lifecycle."""

    def __init__(self) -> None:
        self._connections: dict[str, "KlineBatchConnection"] = {}
        self.opened = 0
        self.closed = 0
        self.sent_by_type: dict[str, int] = {}

    def register(self, connection: "KlineBatchConnection") -> None:
        self._connections[connection.connection_id] = connection
        self.opened += 1

    def unregister(self, connection: "KlineBatchConnection") -> None:
        if self._connections.pop(connection.connection_id, None) is not None:
            self.closed += 1
            for event_type, count in connection.sent_by_type.items():
                self.sent_by_type[event_type] = (
                    self.sent_by_type.get(event_type, 0) + int(count)
                )

    def snapshot(self, *, offset: int = 0, limit: int = 20) -> dict[str, Any]:
        safe_offset = max(0, int(offset))
        safe_limit = min(100, max(0, int(limit)))
        ordered = [
            self._connections[key]
            for key in sorted(self._connections)
        ]
        summaries = [connection.snapshot() for connection in ordered]
        sent_by_type = dict(self.sent_by_type)
        for summary in summaries:
            for event_type, count in summary["sent_by_type"].items():
                sent_by_type[event_type] = sent_by_type.get(event_type, 0) + int(count)
        return {
            "protocol": KLINE_BATCH_PROTOCOL,
            "enabled": True,
            "websocket_connections": len(summaries),
            "logical_clients": sum(item["logical_series"] for item in summaries),
            "logical_series": sum(item["logical_series"] for item in summaries),
            "logical_subscriptions": sum(
                item["logical_subscriptions"] for item in summaries
            ),
            "outbox_depth": sum(item["outbox"]["depth"] for item in summaries),
            "outbox_dropped_replaceable": sum(
                item["outbox"]["dropped_replaceable"] for item in summaries
            ),
            "outbox_authoritative_timeouts": sum(
                item["outbox"]["authoritative_timeouts"] for item in summaries
            ),
            "item_failures": sum(item["item_failures"] for item in summaries),
            "interval_failures": sum(
                item["interval_failures"] for item in summaries
            ),
            "opened": self.opened,
            "closed": self.closed,
            "sent_by_type": dict(sorted(sent_by_type.items())),
            "limits": KlineBatchLimits.from_config().to_wire(),
            "detail_offset": safe_offset,
            "detail_limit": safe_limit,
            "detail_total": len(summaries),
            "connections": summaries[safe_offset:safe_offset + safe_limit],
        }


def kline_batch_registry_from_state(state: Any) -> KlineBatchConnectionRegistry:
    registry = getattr(state, "kline_batch_registry", None)
    if isinstance(registry, KlineBatchConnectionRegistry):
        return registry
    registry = KlineBatchConnectionRegistry()
    setattr(state, "kline_batch_registry", registry)
    return registry


class _ItemError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


class KlineBatchConnection:
    def __init__(
        self,
        websocket: WebSocket,
        dm: Any,
        *,
        limits: KlineBatchLimits,
        connection_id: str | None = None,
    ) -> None:
        self.websocket = websocket
        self.dm = dm
        self.limits = limits
        self.connection_id = connection_id or f"batch-{id(websocket)}"
        self.subscriptions: dict[str, _BatchSubscription] = {}
        self.outbox = _KlineWsOutbox(maxsize=limits.outbox_size)
        self.closed = False
        self._recovering = False
        self._recovery_keys: set = set()
        self._recovery_removed = asyncio.Event()
        self._stopping = asyncio.Event()
        self.commands = 0
        self.item_acks = 0
        self.item_failures = 0
        self.interval_failures = 0
        self.recent_failures: list[dict[str, str]] = []
        self.sent_by_type: dict[str, int] = {}
        self._send_lock = asyncio.Lock()
        self._state_lock = asyncio.Lock()
        self._reserved_client_ids: set[str] = set()
        self._reserved_new_client_ids: set[str] = set()
        self._reserved_logical_subscriptions = 0
        # Last exchange availability sent per client: True means "offline".
        self._upstream_sent: dict[str, bool] = {}
        self._upstream_tasks: set[asyncio.Task] = set()
        self._upstream_unsubscribe: Callable[[], None] | None = None

    async def run(self) -> None:
        forwarder = asyncio.create_task(
            self._forward(),
            name=f"kline-batch-forward:{self.connection_id}",
        )
        self._watch_upstream()
        try:
            while not self.closed:
                raw = await self.websocket.receive_text()
                if raw.strip().lower() == "ping":
                    await self._safe_send_text("pong")
                    continue
                try:
                    message = json.loads(raw)
                except json.JSONDecodeError:
                    await self._send_command_error(None, "invalid_json", "Invalid JSON")
                    continue
                await self._handle_command(message)
        except WebSocketDisconnect:
            self.closed = True
        finally:
            self.closed = True
            forwarder.cancel()
            try:
                await forwarder
            except (asyncio.CancelledError, Exception):
                pass
            await self.close()

    async def close(self) -> None:
        self._stopping.set()
        self._stop_upstream_watch()
        if not self.subscriptions:
            return
        await finish_cleanup(self._close_owned())

    # ── Exchange availability ────────────────────────────────

    def _watch_upstream(self) -> None:
        availability = getattr(self.dm, "upstream_availability", None)
        subscribe = getattr(availability, "subscribe", None)
        if callable(subscribe) and self._upstream_unsubscribe is None:
            self._upstream_unsubscribe = subscribe(self._on_upstream_change)

    def _stop_upstream_watch(self) -> None:
        unsubscribe, self._upstream_unsubscribe = self._upstream_unsubscribe, None
        if unsubscribe is not None:
            unsubscribe()
        for task in tuple(self._upstream_tasks):
            task.cancel()

    def _upstream_offline(self, subscription: _BatchSubscription) -> bool:
        availability = getattr(self.dm, "upstream_availability", None)
        is_offline = getattr(availability, "is_offline", None)
        return bool(callable(is_offline) and is_offline(
            "kline", subscription.exchange, subscription.market_type, subscription.symbol,
        ))

    def _on_upstream_change(self, change: Any) -> None:
        market = change.market
        if self.closed or market.kind != "kline":
            return
        for subscription in tuple(self.subscriptions.values()):
            if (subscription.exchange.lower(), subscription.market_type.lower(),
                    subscription.symbol.upper()) != (market.exchange, market.market_type, market.symbol):
                continue
            if self._upstream_sent.get(subscription.client_id, False) == change.offline:
                continue
            self._upstream_sent[subscription.client_id] = change.offline
            task = asyncio.get_running_loop().create_task(self._safe_send_json(
                self._upstream_status(subscription, change.offline, change.reason),
            ))
            self._upstream_tasks.add(task)
            task.add_done_callback(self._upstream_tasks.discard)

    async def _sync_upstream_status(self, client_id: str) -> None:
        """Tell a (re)subscribed client the exchange state it cannot observe."""
        subscription = self.subscriptions.get(client_id)
        if subscription is None:
            self._upstream_sent.pop(client_id, None)
            return
        offline = self._upstream_offline(subscription)
        if self._upstream_sent.get(client_id, False) == offline:
            return
        self._upstream_sent[client_id] = offline
        await self._safe_send_json(self._upstream_status(
            subscription, offline, "upstream_unavailable" if offline else "upstream_available",
        ))

    @staticmethod
    def _upstream_status(subscription: _BatchSubscription, offline: bool, reason: str) -> dict[str, Any]:
        # No interval: the status covers every interval of the instrument.
        return {
            "type": "stream_status",
            "protocol": KLINE_BATCH_PROTOCOL,
            "client_id": subscription.client_id,
            "exchange": subscription.exchange,
            "market_type": subscription.market_type,
            "symbol": subscription.symbol,
            **(subscription.identity.to_dict() if subscription.identity else {}),
            "status": "offline" if offline else "online",
            "source": "upstream",
            "reason": reason,
        }

    async def _close_owned(self) -> None:
        subscriptions = list(self.subscriptions.values())
        self.subscriptions.clear()
        for subscription in subscriptions:
            await self._remove_intervals_owned(subscription, subscription.intervals)

    async def _forward(self) -> None:
        while not self.closed:
            message = await self.outbox.get()
            if self._recovering:
                subscription = self.subscriptions.get(message.get("client_id"))
                handle = subscription.handles.get(message.get("interval")) if subscription else None
                if handle is None or getattr(handle, "key", None) in self._recovery_keys:
                    continue
            if not await self._safe_send_json(message):
                return

    async def _safe_send_json(self, payload: dict[str, Any]) -> bool:
        if self.closed:
            return False
        try:
            async with self._send_lock:
                await send_json_with_timeout(self.websocket, payload)
            event_type = str(payload.get("event_type") or payload.get("type") or "unknown")
            self.sent_by_type[event_type] = self.sent_by_type.get(event_type, 0) + 1
            return True
        except Exception:
            self.closed = True
            return False

    async def _safe_send_text(self, payload: str) -> bool:
        if self.closed:
            return False
        try:
            async with self._send_lock:
                await send_text_with_timeout(self.websocket, payload)
            return True
        except Exception:
            self.closed = True
            return False

    async def _handle_command(self, message: Any) -> None:
        self.commands += 1
        if not isinstance(message, dict):
            await self._send_command_error(None, "invalid_command", "command must be an object")
            return
        action = str(message.get("action") or "").strip().lower()
        request_id = message.get("request_id")
        items = message.get("items")
        if action not in {"subscribe", "update", "unsubscribe"}:
            await self._send_command_error(
                request_id,
                "unknown_action",
                f"Unknown action: {action}",
            )
            return
        if not isinstance(items, list) or not items:
            await self._send_command_error(
                request_id,
                "items_required",
                "items must be a non-empty list",
            )
            return
        if len(items) > self.limits.max_series_per_client:
            await self._send_command_error(
                request_id,
                "command_item_limit",
                "command contains too many items",
            )
            return
        if action == "subscribe" and len(items) > 1:
            semaphore = asyncio.Semaphore(_INITIAL_SUBSCRIBE_MAX_CONCURRENCY)

            async def _bounded_subscribe(raw_item: Any) -> dict[str, Any]:
                async with semaphore:
                    return await self._execute_item(action, raw_item)

            acknowledgements = await asyncio.gather(*(
                _bounded_subscribe(raw_item) for raw_item in items
            ))
        else:
            acknowledgements = [
                await self._execute_item(action, raw_item)
                for raw_item in items
            ]

        # Preserve command item order on the wire even though cold upstream
        # streams are admitted in bounded groups. This keeps reconnect/replay and
        # per-item failure handling deterministic for existing clients.
        for index, ack in enumerate(acknowledgements):
            ack.update({"request_id": request_id, "item_index": index})
            self.item_acks += 1
            if not await self._safe_send_json(ack):
                return
        for ack in acknowledgements:
            client_id = ack.get("client_id")
            if isinstance(client_id, str):
                await self._sync_upstream_status(client_id)

    async def _execute_item(
        self,
        action: str,
        raw_item: Any,
    ) -> dict[str, Any]:
        try:
            if action == "subscribe":
                return await self._subscribe(raw_item)
            if action == "update":
                return await self._update(raw_item)
            return await self._unsubscribe(raw_item)
        except _ItemError as exc:
            self.item_failures += 1
            return self._failure_ack(
                action,
                raw_item,
                code=exc.code,
                message=str(exc),
            )
        except StreamCapacityError as exc:
            self.item_failures += 1
            return self._failure_ack(
                action,
                raw_item,
                code="kline_app_capacity",
                message=str(exc),
            )
        except Exception as exc:
            self.item_failures += 1
            return self._failure_ack(
                action,
                raw_item,
                code="stream_subscription_failed",
                message=str(exc),
            )

    async def _subscribe(self, raw_item: Any) -> dict[str, Any]:
        item = self._normalize_item(raw_item, require_intervals=True)
        client_id = item["client_id"]
        reserved_additions = 0
        reservation_released = False
        async with self._state_lock:
            if client_id in self._reserved_client_ids:
                raise _ItemError(
                    "client_id_conflict",
                    "clientId already has a subscribe operation in flight",
                )
            existing = self.subscriptions.get(client_id)
            if existing is not None and existing.series_key != item["series_key"]:
                raise _ItemError(
                    "client_id_conflict",
                    "clientId already owns another instrument; use update",
                )
            if existing is None and (
                len(self.subscriptions) + len(self._reserved_new_client_ids)
                >= self.limits.max_series_per_client
            ):
                raise _ItemError("series_limit", "per-client series limit reached")
            reserved_additions = len(
                set(item["intervals"])
                - (existing.intervals if existing else set())
            )
            self._require_total_capacity(reserved_additions)
            self._reserved_client_ids.add(client_id)
            if existing is None:
                self._reserved_new_client_ids.add(client_id)
            self._reserved_logical_subscriptions += reserved_additions
            subscription = existing or self._new_subscription(item)

        try:
            failures = await self._add_intervals(subscription, item["intervals"])
            self._record_interval_failures("subscribe", client_id, failures)
            async with self._state_lock:
                if subscription.handles:
                    self.subscriptions[client_id] = subscription
                self._reserved_client_ids.discard(client_id)
                self._reserved_new_client_ids.discard(client_id)
                self._reserved_logical_subscriptions = max(
                    0,
                    self._reserved_logical_subscriptions - reserved_additions,
                )
                reservation_released = True
            return self._success_ack("subscribe", subscription, failures=failures)
        finally:
            if not reservation_released:
                async with self._state_lock:
                    self._reserved_client_ids.discard(client_id)
                    self._reserved_new_client_ids.discard(client_id)
                    self._reserved_logical_subscriptions = max(
                        0,
                        self._reserved_logical_subscriptions - reserved_additions,
                    )

    async def _update(self, raw_item: Any) -> dict[str, Any]:
        item = self._normalize_item(raw_item, require_intervals=True)
        client_id = item["client_id"]
        current = self.subscriptions.get(client_id)
        if current is None:
            raise _ItemError("subscription_not_found", "clientId is not subscribed")
        requested = set(item["intervals"])
        if current.series_key != item["series_key"]:
            replacement = self._new_subscription(item)
            self._require_total_capacity(len(requested))
            failures = await self._add_intervals(replacement, item["intervals"])
            self._record_interval_failures("update", client_id, failures)
            if not replacement.handles:
                raise _ItemError(
                    "update_failed",
                    failures[0]["message"] if failures else "replacement has no active intervals",
                )
            self.subscriptions[client_id] = replacement
            await self._release_subscription(current)
            return self._success_ack("update", replacement, failures=failures)

        additions = requested - current.intervals
        self._require_total_capacity(len(additions))
        failures = await self._add_intervals(current, sorted(additions))
        self._record_interval_failures("update", client_id, failures)
        successful_requested = requested - {
            failure["interval"] for failure in failures
        }
        await self._remove_intervals(current, current.intervals - successful_requested)
        if not current.handles:
            self.subscriptions.pop(client_id, None)
        return self._success_ack("update", current, failures=failures)

    async def _unsubscribe(self, raw_item: Any) -> dict[str, Any]:
        if not isinstance(raw_item, dict):
            raise _ItemError("invalid_item", "subscription item must be an object")
        client_id = self._client_id(raw_item)
        current = self.subscriptions.get(client_id)
        if current is None:
            return {
                "type": "subscription_ack",
                "protocol": KLINE_BATCH_PROTOCOL,
                "action": "unsubscribe",
                "ok": True,
                "status": "already_absent",
                "client_id": client_id,
                "active_intervals": [],
            }
        raw_intervals = raw_item.get("intervals")
        if raw_intervals is None:
            remove = current.intervals
        else:
            remove = set(self._normalize_intervals(raw_intervals))
        await self._remove_intervals(current, remove)
        if not current.handles:
            self.subscriptions.pop(client_id, None)
        return self._success_ack("unsubscribe", current)

    def _normalize_item(
        self,
        raw_item: Any,
        *,
        require_intervals: bool,
    ) -> dict[str, Any]:
        if not isinstance(raw_item, dict):
            raise _ItemError("invalid_item", "subscription item must be an object")
        client_id = self._client_id(raw_item)
        exchange = str(raw_item.get("exchange") or "binance").strip().lower()
        bootstrap_default_adapters()
        if not get_exchange_registry().has(exchange):
            raise _ItemError("unknown_exchange", f"Unknown exchange: {exchange}")
        market_type = normalize_market_type(
            str(raw_item.get("market_type") or raw_item.get("marketType") or "spot")
        )
        raw_symbol = str(raw_item.get("symbol") or "").strip()
        if not raw_symbol or len(raw_symbol) > 64:
            raise _ItemError("invalid_symbol", "symbol must be 1..64 characters")
        symbol = normalize_symbol(raw_symbol, exchange=exchange, market_type=market_type)
        intervals = self._normalize_intervals(raw_item.get("intervals"))
        if require_intervals and not intervals:
            raise _ItemError("intervals_required", "intervals must be a non-empty list")
        try:
            identity = identity_from_mapping(exchange, raw_item)
        except ValueError as exc:
            raise _ItemError("invalid_series_identity", str(exc)) from exc
        if identity.is_legacy_default_for(exchange):
            identity = None
        if identity is not None and not all(
            supports_realtime_identity(
                exchange=exchange, market_type=market_type, interval=interval, identity=identity,
            )
            for interval in intervals
        ):
            raise _ItemError("series_identity_unsupported", "Series identity is not admitted for this realtime interval")
        return {
            "client_id": client_id,
            "exchange": exchange,
            "market_type": market_type,
            "symbol": symbol,
            "intervals": intervals,
            "identity": identity,
            "series_key": (exchange, market_type, symbol, *(identity.storage_values if identity else ())),
        }

    @staticmethod
    def _client_id(raw_item: dict[str, Any]) -> str:
        client_id = str(raw_item.get("clientId") or raw_item.get("client_id") or "").strip()
        if not _CLIENT_ID_RE.fullmatch(client_id):
            raise _ItemError(
                "invalid_client_id",
                "clientId must be 1..128 safe identifier characters",
            )
        return client_id

    def _normalize_intervals(self, value: Any) -> list[str]:
        if not isinstance(value, list):
            return []
        if len(value) > self.limits.max_intervals_per_series:
            raise _ItemError(
                "interval_limit",
                "per-series interval limit reached",
            )
        result: list[str] = []
        for raw_interval in value:
            if not isinstance(raw_interval, str) or not validate_ws_interval(raw_interval):
                raise _ItemError("invalid_interval", f"Unsupported interval: {raw_interval}")
            spec = parse_interval_spec(raw_interval)
            canonical = spec.canonical if spec is not None else raw_interval
            if canonical not in result:
                result.append(canonical)
        return result

    def _new_subscription(self, item: dict[str, Any]) -> _BatchSubscription:
        client_id = item["client_id"]
        return _BatchSubscription(
            client_id=client_id,
            exchange=item["exchange"],
            market_type=item["market_type"],
            symbol=item["symbol"],
            identity=item.get("identity"),
            consumer_id=f"ws:klines_batch:{self.connection_id}:{client_id}",
        )

    def _require_total_capacity(self, additions: int) -> None:
        projected = (
            self.logical_subscription_count
            + self._reserved_logical_subscriptions
            + max(0, int(additions))
        )
        if projected > self.limits.max_total_subscriptions:
            raise _ItemError(
                "total_subscription_limit",
                "per-client total subscription limit reached",
            )

    async def _add_intervals(
        self,
        subscription: _BatchSubscription,
        intervals: list[str] | set[str],
    ) -> list[dict[str, str]]:
        previous = subscription.intervals
        try:
            return await self._admit_intervals(subscription, intervals)
        except BaseException:
            # Capacity and cancellation abort the whole item. Ordinary interval
            # failures below still return an explicit partial acknowledgement.
            await self._remove_intervals(subscription, subscription.intervals - previous)
            raise

    async def _admit_intervals(
        self, subscription: _BatchSubscription, intervals: list[str] | set[str],
    ) -> list[dict[str, str]]:
        failures: list[dict[str, str]] = []
        for interval in intervals:
            if interval in subscription.handles:
                continue
            claimed = False
            try:
                info = await self.dm.ensure_stream(
                    subscription.symbol,
                    interval,
                    exchange=subscription.exchange,
                    market_type=subscription.market_type,
                    focus_scope="websocket",
                    subscription_tier="batch",
                    consumer_id=subscription.consumer_id,
                    **subscription.identity_kwargs,
                )
                claimed = True
                _require_active_stream_info(info, interval)
                callback = self._event_callback(subscription)
                handle = await self.dm.subscribe_async(
                    callback=callback,
                    on_recovery=self._require_resync,
                    symbol=subscription.symbol,
                    interval=interval,
                    exchange=subscription.exchange,
                    market_type=subscription.market_type,
                    event_types=_EVENT_TYPES,
                    **subscription.identity_kwargs,
                )
            except asyncio.CancelledError:
                # ensure_stream may already own a lease while callback admission
                # is still waiting for the GC guard. No handle exists to close.
                await finish_cleanup(self._release_stream(subscription, interval))
                raise
            except StreamCapacityError:
                if claimed:
                    await finish_cleanup(self._release_stream(subscription, interval))
                raise
            except Exception as exc:
                failures.append(_subscription_failure(interval, exc))
                await self._release_stream(subscription, interval)
                continue
            subscription.handles[interval] = handle
        return failures

    async def _require_resync(self, error=None) -> None:
        if self.closed:
            return
        source_timeout = getattr(error, 'reason', None) == 'source_gap_timeout'
        key = next((getattr(handle, 'key', None)
                    for subscription in self.subscriptions.values()
                    for handle in subscription.handles.values()
                    if getattr(handle, 'id', None) == getattr(error, 'subscription_id', None)), None)
        wait_source = getattr(self.dm, 'wait_for_source_continuity', None)
        if source_timeout and key is not None and callable(wait_source):
            if key in self._recovery_keys:
                return
            self._recovery_keys.add(key)
            leader = not self._recovering
            self._recovering = True
            try:
                # Sending yields to unsubscribe/update. Notify only affected
                # charts and never iterate a live mapping across that await.
                targets = [
                    (sub, interval, handle) for sub in self.subscriptions.values()
                    for interval, handle in sub.handles.items() if getattr(handle, "key", None) == key
                ]
                for subscription, interval, handle in targets:
                    if subscription.handles.get(interval) is not handle:
                        continue
                    if not await self._safe_send_json({
                        'type': 'stream_status', 'protocol': KLINE_BATCH_PROTOCOL,
                        'client_id': subscription.client_id, 'exchange': subscription.exchange,
                        'market_type': subscription.market_type, 'symbol': subscription.symbol,
                        'interval': interval, 'status': 'reconnecting',
                        'reason': 'source_gap_repair_pending',
                    }):
                        return
                if not leader:
                    return
                while self._recovery_keys:
                    keys = frozenset(self._recovery_keys)
                    self._recovery_removed.clear()
                    source = asyncio.create_task(wait_source(keys, fail_on_error=True))
                    stopped = asyncio.create_task(self._stopping.wait())
                    removed = asyncio.create_task(self._recovery_removed.wait())
                    tasks = (source, stopped, removed)
                    try:
                        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                        if self._stopping.is_set():
                            return
                        if self._recovery_removed.is_set():
                            continue
                        await source
                        if keys == self._recovery_keys:
                            break
                    finally:
                        for task in tasks:
                            task.cancel()
                        await asyncio.gather(*tasks, return_exceptions=True)
                if not self._recovery_keys:
                    return
            except ConsumerRecoveryRequired:
                pass  # A terminal source failure needs a fresh snapshot.
            except asyncio.CancelledError:
                if leader and self._recovery_keys and not self._stopping.is_set() and not self.closed:
                    self.closed = True
                    self._stopping.set()
                    await finish_cleanup(close_for_resync(self.websocket))
                raise
            except Exception as exc:
                self._record_interval_failures('recovery', '', [{
                    'interval': key.interval, 'code': 'source_continuity_wait_failed',
                    'message': type(exc).__name__,
                }])
            finally:
                if leader:
                    self._recovering = False
        if self.closed or self._stopping.is_set():
            return
        self.closed = True
        self._stopping.set()
        await close_for_resync(self.websocket)

    def _event_callback(self, subscription: _BatchSubscription) -> Callable[[Any], Any]:
        client_id = subscription.client_id
        wire_identity = subscription.identity.to_dict() if subscription.identity else {}

        async def callback(event: Any) -> None:
            if self.closed or event.key in self._recovery_keys or not should_forward_browser_event(event):
                return
            if subscription.identity is not None and event.key.identity != subscription.identity:
                return
            key = (
                client_id,
                event.key.exchange,
                event.key.market_type,
                event.key.symbol,
                event.key.interval,
            )
            payload = _serialize_browser_kline_event(event)
            payload.update(wire_identity)
            payload.update(protocol=KLINE_BATCH_PROTOCOL, client_id=client_id)
            if event.event_type == DataEventType.SOURCE_GAP and event.detail.get("state") == "failed":
                # The strict worker requests resync as soon as this callback
                # returns. Send the terminal range before closing its socket.
                await self._safe_send_json(payload)
                return
            queued = await self.outbox.put(
                payload, key=key,
                replaceable=event.event_type == DataEventType.BAR_UPDATED,
                timeout=1.0,
            )
            if not queued and event.event_type != DataEventType.BAR_UPDATED:
                self.closed = True
                try:
                    await self.websocket.close(
                        code=1013,
                        reason="authoritative K-line outbox exhausted",
                    )
                except Exception:
                    pass

        return callback

    async def _remove_intervals(
        self,
        subscription: _BatchSubscription,
        intervals: set[str],
    ) -> None:
        await finish_cleanup(self._remove_intervals_owned(subscription, intervals))

    async def _remove_intervals_owned(
        self,
        subscription: _BatchSubscription,
        intervals: set[str],
    ) -> None:
        for interval in sorted(intervals):
            handle = subscription.handles.pop(interval, None)
            if handle is not None:
                key = getattr(handle, "key", None)
                if key in self._recovery_keys and not any(
                    getattr(other, "key", None) == key
                    for sub in self.subscriptions.values() for other in sub.handles.values()
                ):
                    self._recovery_keys.discard(key)
                    self._recovery_removed.set()
                try:
                    await self.dm.unsubscribe_async(handle)
                except Exception:
                    pass
                await self._release_stream(subscription, interval)

    async def _release_subscription(self, subscription: _BatchSubscription) -> None:
        await self._remove_intervals(subscription, subscription.intervals)

    async def _release_stream(
        self,
        subscription: _BatchSubscription,
        interval: str,
    ) -> None:
        release = getattr(self.dm, "release_stream", None)
        if not callable(release):
            return
        try:
            await release(
                subscription.symbol,
                interval,
                exchange=subscription.exchange,
                market_type=subscription.market_type,
                focus_scope="websocket",
                subscription_tier="batch",
                consumer_id=subscription.consumer_id,
                **subscription.identity_kwargs,
            )
        except Exception:
            pass

    def _success_ack(
        self,
        action: str,
        subscription: _BatchSubscription,
        *,
        failures: list[dict[str, str]] | None = None,
    ) -> dict[str, Any]:
        failed = failures or []
        return {
            "type": "subscription_ack",
            "protocol": KLINE_BATCH_PROTOCOL,
            "action": action,
            "ok": not failed,
            "status": "partial" if failed else "ok",
            "client_id": subscription.client_id,
            "exchange": subscription.exchange,
            "market_type": subscription.market_type,
            "symbol": subscription.symbol,
            "active_intervals": sorted(subscription.intervals),
            "failed": failed,
            **(subscription.identity.to_dict() if subscription.identity else {}),
        }

    def _record_interval_failures(
        self,
        action: str,
        client_id: str,
        failures: list[dict[str, str]],
    ) -> None:
        self.interval_failures += len(failures)
        for failure in failures:
            self.recent_failures.append({
                "action": action,
                "client_id": client_id,
                "interval": str(failure.get("interval") or ""),
                "code": str(failure.get("code") or "stream_subscription_failed"),
                "message": str(failure.get("message") or ""),
            })
        if len(self.recent_failures) > 20:
            del self.recent_failures[:-20]

    def _failure_ack(
        self,
        action: str,
        raw_item: Any,
        *,
        code: str,
        message: str,
    ) -> dict[str, Any]:
        client_id = ""
        if isinstance(raw_item, dict):
            client_id = str(
                raw_item.get("clientId") or raw_item.get("client_id") or ""
            ).strip()
        existing = self.subscriptions.get(client_id)
        return {
            "type": "subscription_ack",
            "protocol": KLINE_BATCH_PROTOCOL,
            "action": action,
            "ok": False,
            "status": "failed",
            "client_id": client_id,
            "code": code,
            "message": message,
            "active_intervals": sorted(existing.intervals) if existing else [],
        }

    async def _send_command_error(
        self,
        request_id: Any,
        code: str,
        message: str,
    ) -> None:
        await self._safe_send_json({
            "type": "error",
            "protocol": KLINE_BATCH_PROTOCOL,
            "request_id": request_id,
            "code": code,
            "message": message,
        })

    @property
    def logical_subscription_count(self) -> int:
        return sum(len(subscription.handles) for subscription in self.subscriptions.values())

    def snapshot(self) -> dict[str, Any]:
        by_series: dict[str, int] = {}
        for subscription in self.subscriptions.values():
            label = ":".join(subscription.series_key)
            by_series[label] = by_series.get(label, 0) + len(subscription.handles)
        return {
            "connection_id": self.connection_id,
            "logical_series": len(self.subscriptions),
            "logical_subscriptions": self.logical_subscription_count,
            "commands": self.commands,
            "item_acks": self.item_acks,
            "item_failures": self.item_failures,
            "interval_failures": self.interval_failures,
            "recent_failures": list(self.recent_failures),
            "source_recovery_wait": self._recovering and not self.closed,
            "sent_by_type": dict(sorted(self.sent_by_type.items())),
            "closed": self.closed,
            "outbox": self.outbox.snapshot(),
            "subscriptions_by_series": dict(sorted(by_series.items())[:64]),
            "subscriptions_by_client": {
                client_id: {
                    "exchange": subscription.exchange,
                    "market_type": subscription.market_type,
                    "symbol": subscription.symbol,
                    "intervals": sorted(subscription.intervals),
                }
                for client_id, subscription in sorted(self.subscriptions.items())[:64]
            },
        }


async def stream_batch_kline(
    websocket: WebSocket,
    dm: Any,
    *,
    registry: KlineBatchConnectionRegistry,
) -> None:
    limits = KlineBatchLimits.from_config()
    connection = KlineBatchConnection(websocket, dm, limits=limits)
    registry.register(connection)
    try:
        await send_json_with_timeout(websocket, {
            "type": "connected",
            "protocol": KLINE_BATCH_PROTOCOL,
            "connection_id": connection.connection_id,
            "capabilities": limits.to_wire(),
        })
        await connection.run()
    finally:
        try:
            await connection.close()
        finally:
            registry.unregister(connection)


__all__ = [
    "KLINE_BATCH_PROTOCOL",
    "KlineBatchConnection",
    "KlineBatchConnectionRegistry",
    "KlineBatchLimits",
    "kline_batch_registry_from_state",
    "stream_batch_kline",
]
