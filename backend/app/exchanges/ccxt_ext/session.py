"""L2 session adapter for a shared CCXT Pro exchange instance."""

from __future__ import annotations

import asyncio
import logging
import random
import time
from typing import Any

from app.data_engine.ingestion.config import IngestionConfig
from app.data_engine.ingestion.metrics import LayerMetrics
from app.data_engine.ingestion.models import (
    DataSource,
    FeedMode,
    RawMessage,
    SessionHealth,
    StreamDescriptor,
    StreamType,
)
from app.data_engine.ingestion.session_types import HealthCallback, MessageCallback
from app.exchanges.rate_limits import RateLimitDeferred

from .models import CcxtLifecycleEvent, CcxtRawMarketEvent
from .profile import CcxtExchangeProfile
from .runtime import CcxtRuntime, CcxtRuntimePool, get_shared_ccxt_runtime_pool

logger = logging.getLogger("ingestion.ccxt.session")

_FUNDING_STALE_SECONDS = 120.0


class CcxtRawQueueOverflow(RuntimeError):
    """Raised instead of silently dropping an intercepted exchange payload."""


class CcxtProviderSession:
    """A lightweight per-descriptor session over a pooled CCXT connection."""

    def __init__(
        self,
        *,
        config: IngestionConfig,
        descriptor: StreamDescriptor,
        profile: CcxtExchangeProfile,
        pool: CcxtRuntimePool | None = None,
    ) -> None:
        self._cfg = config
        self._descriptor = descriptor
        self._profile = profile
        self._pool = pool or get_shared_ccxt_runtime_pool()
        self._metrics = LayerMetrics("L2_CcxtProvider")
        self._health = SessionHealth.DISCONNECTED
        self._on_message: MessageCallback | None = None
        self._on_health_change: HealthCallback | None = None
        self._runtime: CcxtRuntime | None = None
        self._subscription_token: str | None = None
        self._ccxt_symbol: str | None = None
        self._result_projector: Any | None = None
        self._queue: asyncio.Queue[CcxtRawMarketEvent] = asyncio.Queue(
            maxsize=max(1, int(config.ccxt_raw_queue_size)),
        )
        self._overflowed = False
        self._route_changed = False
        self._watch_timeout: asyncio.Timeout | None = None
        self._delivery_failed = False
        self._running = False
        self._watch_task: asyncio.Task[None] | None = None
        self._delivery_task: asyncio.Task[None] | None = None
        self._consecutive_failures = 0
        self._last_message_time = 0.0
        self._last_lifecycle: CcxtLifecycleEvent | None = None
        self._source_epoch = 0
        self._source_break_task: asyncio.Task[None] | None = None
        self._proxy_route: Any | None = None
        self._proxy_ws_lease: Any | None = None
        self._failed_proxy_url: str | None = None

    @property
    def health(self) -> SessionHealth:
        return self._health

    @property
    def feed_mode(self) -> FeedMode:
        return FeedMode.PLUGIN_STREAM

    @property
    def manages_recovery_while_http(self) -> bool:
        return True

    @property
    def http_fallback_health_states(self) -> frozenset[SessionHealth]:
        if self._descriptor.stream_type == StreamType.FULL_DEPTH:
            return frozenset()
        return frozenset({SessionHealth.UNHEALTHY})

    def on_message(self, callback: MessageCallback) -> None:
        self._on_message = callback

    def on_health_change(self, callback: HealthCallback) -> None:
        self._on_health_change = callback

    async def start(self) -> None:
        if self._running:
            return
        if not self._profile.supports(self._descriptor):
            raise ValueError(f"CCXT profile does not support {self._descriptor.key}")
        self._running = True
        await self._set_health(SessionHealth.CONNECTING, "CCXT runtime starting")
        self._delivery_task = asyncio.create_task(
            self._delivery_loop(),
            name=f"ccxt_delivery_{self._descriptor.key}",
        )
        self._watch_task = asyncio.create_task(
            self._watch_loop(),
            name=f"ccxt_watch_{self._descriptor.key}",
        )

    async def stop(self) -> None:
        self._running = False
        current = asyncio.current_task()
        tasks = [self._watch_task, self._delivery_task, self._source_break_task]
        self._watch_task = None
        self._delivery_task = None
        self._source_break_task = None
        for task in tasks:
            if task is not None and task is not current and not task.done():
                task.cancel()
        await asyncio.gather(
            *(task for task in tasks if task is not None and task is not current),
            return_exceptions=True,
        )
        await self._detach_runtime()
        await self._set_health(SessionHealth.DISCONNECTED, "stopped")

    def snapshot(self) -> dict[str, Any]:
        return {
            "layer": "L2_CcxtProvider",
            "stream_key": self._descriptor.key,
            "provider": "ccxt",
            "proxy_route_id": self._proxy_route.id if self._proxy_route else None,
            "health": self._health.value,
            "ccxt_symbol": self._ccxt_symbol,
            "queue_size": self._queue.qsize(),
            "queue_capacity": self._queue.maxsize,
            "overflowed": self._overflowed,
            "consecutive_failures": self._consecutive_failures,
            "last_message_time": self._last_message_time,
            "last_lifecycle": (
                self._last_lifecycle.state if self._last_lifecycle else None
            ),
            "runtime": self._runtime.snapshot() if self._runtime else None,
            "metrics": self._metrics.snapshot(),
        }

    def refresh_proxy_route(self) -> None:
        """Wake even an idle watch when its bound route has been removed."""
        if not self._running:
            return
        route = self._proxy_route
        if self._cfg.proxy_mode == "pool":
            from app.core.proxy_pool import get_proxy_pool

            try:
                allowed = get_proxy_pool().routes(self._cfg, self._descriptor.exchange)
            except ValueError:
                allowed = []  # no route allowed, stay off the old one
            if route is not None and any(
                (r.id, r.url, r.egress_group) == (route.id, route.url, route.egress_group)
                for r in allowed
            ):
                return
        elif route is None:
            return
        self._route_changed = True
        self._interrupt_watch()

    def _interrupt_watch(self) -> None:
        # Interrupt only the active watch, never its supervisor or shutdown.
        if self._watch_timeout is not None and not self._watch_timeout.expired():
            self._watch_timeout.reschedule(0)

    def _discard_raw_queue(self) -> None:
        self._source_epoch += 1
        while not self._queue.empty():
            self._queue.get_nowait()
            self._queue.task_done()
        self._observe_proxy_queue()

    def _enqueue_raw(self, event: CcxtRawMarketEvent) -> None:
        if self._route_changed or self._overflowed:
            return
        try:
            self._queue.put_nowait(event)
        except asyncio.QueueFull:
            self._overflowed = True
            self._metrics.inc("raw_queue_overflows")
            self._interrupt_watch()
        self._observe_proxy_queue()

    def _observe_proxy_queue(self) -> None:
        if self._proxy_ws_lease is not None:
            from app.core.proxy_pool import get_proxy_pool
            get_proxy_pool().observe_ws_queue(self._proxy_ws_lease, self._queue.qsize(), self._queue.maxsize)

    def _observe_lifecycle(self, event: CcxtLifecycleEvent) -> None:
        self._last_lifecycle = event
        self._metrics.inc(f"lifecycle_{event.state}")
        if self._running and event.state in {"resetting", "disconnected", "error"}:
            self._discard_raw_queue()
            interrupted = getattr(self._result_projector, "source_interrupted", None)
            if callable(interrupted):
                interrupted()
            if self._source_break_task is None or self._source_break_task.done():
                self._source_break_task = asyncio.create_task(self._set_health(
                    SessionHealth.RECONNECTING, event.error or f"CCXT websocket {event.state}",
                ), name=f"ccxt_source_break_{self._descriptor.key}")
        if (
            self._descriptor.stream_type == StreamType.LIQUIDATION
            and event.state == "connected"
            and self._running
        ):
            # A sparse stream may legitimately receive no payload for hours, so
            # its connection lifecycle is the only prompt evidence that startup
            # or recovery succeeded.  Continuous streams still require a data
            # update before they may claim CONNECTED.
            asyncio.create_task(
                self._restore_sparse_stream_health(),
                name=f"ccxt_sparse_health_{self._descriptor.key}",
            )

    async def _restore_sparse_stream_health(self) -> None:
        if not self._running:
            return
        try:
            await self._set_health(
                SessionHealth.CONNECTED,
                "CCXT sparse stream websocket connected",
            )
        except Exception:  # noqa: BLE001 - observer callbacks must not leak tasks
            logger.exception(
                "Sparse CCXT health callback failed (%s)",
                self._descriptor.key,
            )

    def _stale_timeout(self) -> float:
        timeout = float(self._cfg.ws_stale_timeout)
        if self._descriptor.stream_type == StreamType.FUNDING_RATE:
            # Venues such as OKX send a funding rate every 30 to 90 seconds.
            return max(timeout, _FUNDING_STALE_SECONDS)
        return timeout

    async def _watch_loop(self) -> None:
        delay = float(self._cfg.ws_reconnect_delay_initial)
        while self._running:
            watch_generation: int | None = None
            try:
                if self._route_changed:
                    self._discard_raw_queue()
                    await self._set_health(SessionHealth.RECONNECTING, "proxy route removed")
                    await self._detach_runtime()
                    self._failed_proxy_url = None
                    self._route_changed = False
                if self._overflowed:
                    if self._runtime is not None:
                        watch_generation = self._runtime.websocket_generation
                    raise CcxtRawQueueOverflow(
                        f"raw queue overflow for {self._descriptor.key}"
                    )
                if self._runtime is None:
                    await self._attach_runtime()
                assert self._runtime is not None
                assert self._ccxt_symbol is not None
                if self._source_break_task is not None:
                    await asyncio.shield(self._source_break_task)
                watch_generation = self._runtime.websocket_generation
                source_epoch = self._source_epoch
                if self._route_changed:
                    continue
                # A quiet liquidation stream is healthy. Its watch still
                # needs to wake on a route change or a raw queue overflow.
                sparse = self._descriptor.stream_type == StreamType.LIQUIDATION
                try:
                    async with asyncio.timeout(None if sparse else self._stale_timeout()) as deadline:
                        self._watch_timeout = deadline
                        result = await self._runtime.watch(self._descriptor, self._ccxt_symbol)
                except asyncio.TimeoutError:
                    if self._route_changed or self._overflowed:
                        continue
                    raise
                finally:
                    self._watch_timeout = None
                if self._route_changed:
                    continue
                if self._source_break_task is not None:
                    await asyncio.shield(self._source_break_task)
                if (watch_generation != self._runtime.websocket_generation
                        or source_epoch != self._source_epoch):
                    self._metrics.inc("obsolete_watch_results")
                    continue
                if self._result_projector is not None:
                    for event in self._result_projector.project(result):
                        self._enqueue_raw(event)
                if self._overflowed:
                    raise CcxtRawQueueOverflow(
                        f"raw queue overflow for {self._descriptor.key}"
                    )
                self._consecutive_failures = 0
                if self._proxy_route is not None:
                    from app.core.proxy_pool import get_proxy_pool
                    get_proxy_pool().record(self._proxy_route, self._descriptor.exchange, kind="ws")
                    get_proxy_pool().mark_ws_connected(self._proxy_ws_lease)
                self._failed_proxy_url = None
                delay = float(self._cfg.ws_reconnect_delay_initial)
                if not self._delivery_failed:
                    await self._set_health(SessionHealth.CONNECTED, "CCXT stream active")
                self._metrics.inc("watch_updates")
            except asyncio.CancelledError as exc:
                # CCXT cancels its per-subscription Future when a websocket is
                # recycled.  That cancellation must enter the reconnect path;
                # only cancellation of this watch task itself means shutdown.
                current = asyncio.current_task()
                if not self._running or (current is not None and current.cancelling()):
                    break
                if self._route_changed or self._overflowed:
                    continue
                self._consecutive_failures += 1
                self._metrics.inc("watch_cancellations")
                self._metrics.inc("watch_failures")
                self._metrics.mark("last_failure_at")
                await self._set_health(
                    SessionHealth.RECONNECTING,
                    "CCXT subscription cancelled during websocket recycle",
                )
                logger.warning(
                    "CCXT stream subscription cancelled; reconnecting (%s): %s",
                    self._descriptor.key,
                    exc,
                )
                await self._rebuild_runtime_after_failure(watch_generation)
                await asyncio.sleep(random.uniform(0.5, 1.0) * min(delay, self._cfg.ws_reconnect_delay_max))
                delay = min(delay * 2, self._cfg.ws_reconnect_delay_max)
            except RateLimitDeferred as exc:
                await self._set_health(SessionHealth.RECONNECTING, exc.reason)
                await asyncio.sleep(max(0.05, min(exc.retry_after_seconds,
                                                max(1, self._cfg.ws_reconnect_delay_max))))
            except Exception as exc:  # noqa: BLE001 - CCXT exchange/network errors
                from .admission import quota_error_feedback
                feedback = quota_error_feedback(exc)
                if feedback.get("status_code") in {418, 429} or feedback.get("body_code") in {"-1003", "50011"}:
                    # Implicit REST (e.g. a depth snapshot) may reject a watch.
                    # Its physical hook has already updated the exact bucket.
                    # Do not turn quota pressure into proxy failure/migration.
                    self._metrics.inc("quota_deferrals")
                    await self._set_health(SessionHealth.RECONNECTING, "exchange_quota")
                    await asyncio.sleep(max(1.0, min(60.0, self._cfg.ws_reconnect_delay_max)))
                    continue
                if self._proxy_route is not None and not isinstance(exc, CcxtRawQueueOverflow):
                    from app.core.proxy_pool import get_proxy_pool
                    get_proxy_pool().record(self._proxy_route, self._descriptor.exchange, error=exc, kind="ws")
                self._consecutive_failures += 1
                self._metrics.inc("watch_failures")
                self._metrics.mark("last_failure_at")
                health = (
                    SessionHealth.UNHEALTHY
                    if self._overflowed
                    or self._consecutive_failures
                    >= self._cfg.ws_consecutive_failure_threshold
                    else SessionHealth.RECONNECTING
                )
                await self._set_health(health, str(exc)[:256])
                logger.warning("CCXT stream failed (%s): %s", self._descriptor.key, exc)
                if not self._running:
                    break
                overflowed = self._overflowed
                if overflowed:
                    self._discard_raw_queue()
                elif self._proxy_route is not None and self._consecutive_failures >= 3:
                    # Reattach a fresh, route-bound runtime. Its websocket book
                    # caches are empty; healthy sessions retain their runtime.
                    self._failed_proxy_url = self._proxy_route.url
                    await self._detach_runtime()
                    self._discard_raw_queue()
                recovered = await self._rebuild_runtime_after_failure(watch_generation)
                if overflowed and recovered:
                    self._overflowed = False
                await asyncio.sleep(random.uniform(0.5, 1.0) * min(delay, self._cfg.ws_reconnect_delay_max))
                delay = min(delay * 2, self._cfg.ws_reconnect_delay_max)

    async def _rebuild_runtime_after_failure(
        self,
        expected_generation: int | None,
    ) -> bool:
        runtime = self._runtime
        if runtime is None or expected_generation is None:
            return runtime is None
        self._metrics.inc("runtime_rebuild_requests")
        try:
            rebuilt = await runtime.rebuild_if_generation(expected_generation)
        except Exception as exc:  # noqa: BLE001 - retry loop must remain supervised
            self._metrics.inc("runtime_rebuild_failures")
            logger.warning(
                "CCXT runtime rebuild failed (%s): %s",
                self._descriptor.key,
                exc,
            )
            return False
        if rebuilt:
            self._metrics.inc("runtime_rebuilds")
        return True

    async def _attach_runtime(self) -> None:
        config = self._cfg
        if getattr(config, "proxy_mode", "system") == "pool":
            from app.core.proxy_pool import get_proxy_pool
            self._proxy_ws_lease = get_proxy_pool().acquire_ws(
                config, [self._descriptor], kind="ccxt", avoid_url=self._failed_proxy_url,
            )
            self._proxy_route = self._proxy_ws_lease.route
            config = self._proxy_route.bind(config)
        runtime = None
        token = None
        try:
            runtime = await self._pool.acquire(self._profile, config, self._descriptor)
            ccxt_symbol = runtime.resolve_symbol(self._descriptor)
            token = runtime.subscribe(
                self._descriptor,
                self._enqueue_raw,
                self._observe_lifecycle,
            )
            projector_factory = getattr(self._profile, "make_projector", None)
            projector = (
                projector_factory(self._descriptor)
                if callable(projector_factory)
                else None
            )
        except BaseException:
            try:
                if runtime is not None:
                    if token is not None:
                        runtime.unsubscribe(token)
                    await self._pool.release(runtime, self._descriptor)
            finally:
                if self._proxy_ws_lease is not None:
                    from app.core.proxy_pool import get_proxy_pool
                    get_proxy_pool().release_ws(self._proxy_ws_lease)
                    self._proxy_ws_lease = None
                    self._proxy_route = None
            raise
        self._runtime = runtime
        self._ccxt_symbol = ccxt_symbol
        self._subscription_token = token
        self._result_projector = projector
        self._observe_proxy_queue()

    async def _detach_runtime(self) -> None:
        runtime = self._runtime
        token = self._subscription_token
        self._runtime = None
        self._proxy_route = None
        self._subscription_token = None
        self._ccxt_symbol = None
        self._result_projector = None
        try:
            if runtime is not None and token is not None:
                runtime.unsubscribe(token)
            if runtime is not None:
                await self._pool.release(runtime, self._descriptor)
        finally:
            if self._proxy_ws_lease is not None:
                from app.core.proxy_pool import get_proxy_pool
                get_proxy_pool().release_ws(self._proxy_ws_lease)
                self._proxy_ws_lease = None

    async def _delivery_loop(self) -> None:
        while self._running:
            try:
                event = await self._queue.get()
                self._observe_proxy_queue()
            except asyncio.CancelledError:
                break
            source_epoch = self._source_epoch
            if self._source_break_task is not None:
                await asyncio.shield(self._source_break_task)
            if self._route_changed or self._overflowed or source_epoch != self._source_epoch:
                self._queue.task_done()
                continue
            message = RawMessage(
                payload=event.payload,
                source=DataSource.WEBSOCKET,
                stream_type=self._descriptor.stream_type,
                received_at_ms=event.received_at_ms,
                endpoint="ccxt+ws://" + self._profile.exchange_id,
            )
            while self._running:
                if self._route_changed or self._overflowed or source_epoch != self._source_epoch:
                    break
                try:
                    if self._on_message is not None:
                        await self._on_message(message)
                    recovered = self._delivery_failed
                    self._delivery_failed = False
                    if recovered and source_epoch == self._source_epoch and not (
                        self._route_changed or self._overflowed
                    ):
                        await self._set_health(SessionHealth.CONNECTED, "source delivery recovered")
                    self._last_message_time = time.monotonic()
                    self._metrics.inc("events_forwarded")
                    break
                except asyncio.CancelledError:
                    raise
                except Exception:
                    self._delivery_failed = True
                    self._metrics.inc("delivery_failures")
                    await self._set_health(SessionHealth.UNHEALTHY, "source delivery failed; retrying")
                    logger.exception("CCXT source delivery failed (%s)", self._descriptor.key)
                    await asyncio.sleep(min(1.0, max(0.05, self._cfg.ws_reconnect_delay_initial)))
            self._queue.task_done()

    async def _set_health(self, health: SessionHealth, reason: str) -> None:
        if health == self._health:
            return
        self._health = health
        self._metrics.set("health", health.value)
        self._metrics.mark("health_changed_at")
        if self._on_health_change is not None:
            await self._on_health_change(health, reason)
