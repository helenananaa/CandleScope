"""Public-market-data routes, shared egress budgets and bounded health feedback.

Routes are immutable request context. Selection precedes quota reservation;
credentials never appear in the operational snapshot. Private trading does not
use this pool.
"""
from __future__ import annotations

import asyncio
import re
import threading
from functools import wraps
from statistics import quantiles
import time
import weakref
import uuid
from collections import OrderedDict, deque
from dataclasses import dataclass, field, replace
from typing import Any
from urllib.parse import urlsplit


def redact_proxy_url(url: str | None) -> str:
    if not url:
        return ""
    try:
        parsed = urlsplit(url)
        port = parsed.port
        hostname = parsed.hostname
    except ValueError:
        return "(invalid proxy)"
    if not hostname:
        return "(invalid proxy)"
    host = f"[{hostname}]" if ":" in hostname else hostname
    return f"{parsed.scheme}://{host}" + (f":{port}" if port else "")


def normalize_proxy_pool(routes: list[dict] | None, strategy: str = "failover") -> tuple[list[dict], str]:
    if strategy not in {"failover", "balanced"}:
        raise ValueError("proxy strategy must be failover or balanced")
    if not isinstance(routes or [], list) or len(routes or []) > 16:
        raise ValueError("at most 16 proxy routes are supported")
    result: list[dict] = []
    ids: set[str] = set()
    url_groups: dict[str, str] = {}
    for raw in routes or []:
        if not isinstance(raw, dict):
            raise ValueError("invalid proxy route")
        route_id = str(raw.get("id", "")).strip()
        group = str(raw.get("egress_group") or "shared").strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", route_id) or route_id in ids:
            raise ValueError("proxy route ids must be unique, 1-64 letters, digits, underscores or hyphens")
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", group):
            raise ValueError("invalid proxy egress group")
        url = str(raw.get("url", "")).strip()
        try:
            parsed = urlsplit(url)
            valid = parsed.scheme in {"http", "https"} and parsed.hostname and parsed.port
        except ValueError:
            valid = False
        from app.proxy_subscriptions.store import REFERENCE
        managed = REFERENCE.fullmatch(url)
        if managed and route_id != "sub_" + managed[2]:
            raise ValueError("managed route id does not match its node")
        if not managed and (not valid or parsed.path not in {"", "/"} or parsed.query or parsed.fragment):
            raise ValueError("proxy routes require an HTTP(S) proxy URL with an explicit port")
        if url in url_groups and url_groups[url] != group:
            raise ValueError("the same proxy address must use the same egress group")
        url_groups[url] = group
        exchanges = raw.get("exchanges") or []
        if not isinstance(exchanges, list) or len(exchanges) > 128:
            raise ValueError("invalid proxy exchange allowlist")
        exchanges = sorted({str(value).strip().lower() for value in exchanges})
        if any(not re.fullmatch(r"[a-z0-9_-]{1,64}", value) for value in exchanges):
            raise ValueError("invalid exchange id")
        concurrency = raw.get("max_concurrency", 4)
        if not isinstance(concurrency, int) or isinstance(concurrency, bool) or not 1 <= concurrency <= 32:
            raise ValueError("proxy concurrency must be between 1 and 32")
        ws_capacity = raw.get("max_ws_subscriptions", 64)
        if not isinstance(ws_capacity, int) or isinstance(ws_capacity, bool) or not 1 <= ws_capacity <= 4096:
            raise ValueError("proxy websocket subscription capacity must be between 1 and 4096")
        if not isinstance(raw.get("enabled", True), bool):
            raise ValueError("proxy enabled must be a boolean")
        result.append({
            "id": route_id, "name": str(raw.get("name") or route_id).strip()[:80],
            "url": url, "egress_group": group, "enabled": bool(raw.get("enabled", True)),
            "exchanges": exchanges, "max_concurrency": concurrency,
            "max_ws_subscriptions": ws_capacity,
        })
        ids.add(route_id)
    return result, strategy


@dataclass(frozen=True, slots=True)
class ProxyRoute:
    id: str
    name: str
    url: str
    egress_group: str
    max_concurrency: int
    max_ws_subscriptions: int = 64

    def bind(self, config: Any) -> Any:
        # A clone prevents one request changing the proxy under another request
        # or a live CCXT websocket. Runtime keys already include proxy URL.
        return replace(config, proxy_mode="custom", http_proxy=self.url,
                       proxy_routes=[], proxy_route_id=self.id,
                       proxy_egress_group=self.egress_group)


@dataclass(slots=True)
class ProxyWsLease:
    """One owned session; multiplexed and duplicate descriptors share capacity."""
    token: str
    route: ProxyRoute
    keys: tuple[tuple[str, str, str], ...]
    kind: str
    queue_size: int = 0
    queue_capacity: int = 0


@dataclass(frozen=True, slots=True)
class ProxyArchiveLease:
    token: str
    route: ProxyRoute
    exchange: str
    host: str
    source_id: str = ""
    object_key: str = ""
    priority: str = "background"
    public_permit: Any = field(default=None, compare=False, repr=False)


@dataclass(slots=True)
class _ArchiveTraffic:
    requests: int = 0
    payload_bytes: int = 0
    failures: int = 0
    cancellations: int = 0
    bytes_per_second: float = 0.0


@dataclass(slots=True)
class _Health:
    failures: int = 0
    successes: int = 0
    latency_ms: float = 250.0
    retry_at: float = 0.0
    last_status: int | None = None
    latency_samples: int = 0
    # A cold handshake must not determine placement for a whole viewport.
    history_times: deque = field(default_factory=lambda: deque(maxlen=7))


def ws_payload_bytes(payload: Any) -> int:
    """Delivered application payload bytes, excluding wire/compression overhead."""
    if isinstance(payload, str):
        return len(payload.encode("utf-8"))
    if isinstance(payload, (bytes, bytearray, memoryview)):
        return len(payload)
    return 0


@dataclass(slots=True)
class _WsTraffic:
    # Fixed 30-second window; at most one aggregate per monotonic second.
    buckets: deque = field(default_factory=lambda: deque(maxlen=30))
    messages: int = 0
    payload_bytes: int = 0
    disconnects: int = 0
    last_message_at: float | None = None

    def add(self, now: float, size: int = 0, *, disconnected: bool = False) -> None:
        second = int(now)
        if not self.buckets or self.buckets[-1][0] != second:
            self.buckets.append([second, 0, 0, 0])
        bucket = self.buckets[-1]
        if disconnected:
            bucket[3] += 1
            self.disconnects += 1
        else:
            bucket[1] += 1
            bucket[2] += size
            self.messages += 1
            self.payload_bytes += size
            self.last_message_at = now

    def snapshot(self, now: float) -> dict:
        while self.buckets and self.buckets[0][0] <= int(now) - 30:
            self.buckets.popleft()
        return {"window_seconds": 30, "messages_per_second": sum(b[1] for b in self.buckets) / 30,
                "payload_bytes_per_second": sum(b[2] for b in self.buckets) / 30,
                "messages_total": self.messages, "payload_bytes_total": self.payload_bytes,
                "disconnects_total": self.disconnects, "disconnects_recent": sum(b[3] for b in self.buckets),
                "last_message_age_seconds": max(0, now - self.last_message_at)
                if self.last_message_at is not None else None}


class _HttpState:
    """Process-wide HTTP admission; no event-loop-bound locks or futures."""
    def __init__(self):
        self.lock = threading.RLock()
        self.health = {}
        self.active = {}
        self.leases = {}
        self.cooldowns = {}
        self.traffic = OrderedDict()
        self.waiters = OrderedDict()
        self.public_waiters = {}
        # Conservative shared ceilings, independent of per-router prefetch limits.
        self.global_limit = 4
        self.host_limit = 2
        self.egress_limit = 2
        self.queue_limit = 64


def _http_locked(method):
    @wraps(method)
    def locked(self, *args, **kwargs):
        with self._http.lock:
            return method(self, *args, **kwargs)
    return locked


class ProxyPool:
    def __init__(self, *, http_state=None) -> None:
        self._http = http_state if http_state is not None else _HttpState()
        self._health = self._http.health
        self._active = self._http.active
        self._ws_preferred: dict[str, str] = {}
        self._ws_leases: dict[str, ProxyWsLease] = {}
        self._ws_load: dict[str, dict[tuple[str, str, str], int]] = {}
        self._ws_history: OrderedDict[tuple[str, str, str], str] = OrderedDict()
        self._ws_connected: set[str] = set()
        self._ws_traffic: OrderedDict[str, _WsTraffic] = OrderedDict()
        self._archive_leases = self._http.leases
        self._archive_cooldowns = self._http.cooldowns
        self._archive_traffic = self._http.traffic

    def record_ws_traffic(self, route: ProxyRoute | str | None, payload: Any = None,
                          *, disconnected: bool = False) -> None:
        if route is None:
            return
        url = route.url if isinstance(route, ProxyRoute) else route
        traffic = self._ws_traffic.setdefault(url, _WsTraffic())
        self._ws_traffic.move_to_end(url)
        # Bound retained observations when proxy configurations change repeatedly.
        while len(self._ws_traffic) > 128:
            self._ws_traffic.popitem(last=False)
        traffic.add(time.monotonic(), ws_payload_bytes(payload), disconnected=disconnected)

    def observe_ws_queue(self, lease: ProxyWsLease | None, size: int, capacity: int) -> None:
        if lease is not None and self._ws_leases.get(lease.token) is lease:
            lease.queue_size = max(0, size)
            lease.queue_capacity = max(0, capacity)

    def record_ws_receive(self, lease: ProxyWsLease, payload: Any) -> None:
        if self._ws_leases.get(lease.token) is lease:
            self.record_ws_traffic(lease.route, payload)

    def ws_traffic(self, url: str, now: float | None = None) -> dict:
        result = (self._ws_traffic.get(url) or _WsTraffic()).snapshot(
            time.monotonic() if now is None else now)
        leases = [lease for lease in self._ws_leases.values() if lease.route.url == url]
        result.update(queue_size=sum(lease.queue_size for lease in leases),
                      queue_capacity=sum(lease.queue_capacity for lease in leases),
                      queue_pressure=max((lease.queue_size / lease.queue_capacity for lease in leases
                                          if lease.queue_capacity), default=0))
        return result

    def routes(self, config: Any, exchange: str) -> list[ProxyRoute]:
        if getattr(config, "proxy_mode", "system") != "pool":
            return []
        values, _ = normalize_proxy_pool(getattr(config, "proxy_routes", []),
                                        getattr(config, "proxy_strategy", "failover"))
        from app.proxy_subscriptions.runtime import resolve
        from app.proxy_subscriptions.source import SubscriptionError
        routes = []
        for value in values:
            if not value["enabled"] or (value["exchanges"] and exchange not in value["exchanges"]):
                continue
            try:
                endpoint = resolve(value["url"])
            except SubscriptionError:
                continue
            routes.append(ProxyRoute(value["id"], value["name"], endpoint, value["egress_group"],
                                     value["max_concurrency"], value["max_ws_subscriptions"]))
        if not routes:
            raise ValueError(f"no enabled proxy route for {exchange}")
        return routes

    def _refresh_ws_circuits(self, routes: list[ProxyRoute], exchange: str) -> None:
        from app.exchanges.rate_limits import get_shared_rate_limit_manager
        now = time.monotonic()
        circuits = get_shared_rate_limit_manager().circuit_snapshot()
        for route in routes:
            circuit = circuits.get(f"{exchange}:ip:egress={route.egress_group}", {})
            if circuit.get("open"):
                health = self.health(route, exchange, "ws")
                health.retry_at = max(health.retry_at, now + circuit["cooldown_remaining_seconds"])

    @staticmethod
    def _ws_keys(descriptors: list[Any]) -> tuple[tuple[str, str, str], ...]:
        return tuple(sorted({(item.exchange, item.market_type, item.key) for item in descriptors}))

    @staticmethod
    def _ws_deferred(route: ProxyRoute, reason: str, wait: float):
        from app.exchanges.rate_limits import RateLimitAdmission, RateLimitDeferred
        wait = max(0.05, wait)
        return RateLimitDeferred(RateLimitAdmission(
            False, f"proxy:{route.id}:ws", 1, reason, wait,
            time.monotonic() + wait, int((time.time() + wait) * 1000), "proxy_ws",
        ))

    @_http_locked
    def acquire_ws(self, config: Any, descriptors: list[Any], *, kind: str = "native",
                   avoid_url: str | None = None) -> ProxyWsLease | None:
        if getattr(config, "proxy_mode", "system") != "pool":
            return None
        keys = self._ws_keys(descriptors)
        if not keys or len({key[:2] for key in keys}) != 1:
            raise ValueError("a websocket lease requires descriptors from one exchange and market")
        exchange = keys[0][0]
        routes = self.routes(config, exchange)
        self._refresh_ws_circuits(routes, exchange)
        now = time.monotonic()
        available = []
        waits = []
        for index, route in enumerate(routes):
            load = self._ws_load.get(route.url, {})
            added = sum(key not in load for key in keys)
            health = self.health(route, exchange, "ws")
            wait = max(0, health.retry_at - now)
            if len(load) + added > route.max_ws_subscriptions:
                waits.append((max(0.25, wait), index, route, "route_capacity"))
            elif wait > 0:
                waits.append((wait, index, route, "route_cooldown"))
            else:
                available.append((index, route, len(load)))
        if not available:
            wait, _index, route, reason = min(waits, key=lambda item: item[:2])
            raise self._ws_deferred(route, reason, wait)
        alternatives = [item for item in available if item[1].url != avoid_url]
        if alternatives:
            available = alternatives
        # Reuse the active descriptor's route before remembered placement.
        preferred = next((route.url for _, route, _ in available
                          if any(key in self._ws_load.get(route.url, {}) for key in keys)), None)
        remembered = next((self._ws_history[key] for key in keys if key in self._ws_history), None)
        if getattr(config, "proxy_strategy", "failover") == "failover":
            preferred = preferred or remembered or self._ws_preferred.get(exchange)
            chosen = min(available, key=lambda item: (item[1].url != preferred, item[0]))
        else:
            traffic = {route.url: self.ws_traffic(route.url, now) for _, route, _ in available}
            max_messages = max((row["messages_per_second"] for row in traffic.values()), default=0)
            max_bytes = max((row["payload_bytes_per_second"] for row in traffic.values()), default=0)

            def pressure(route: ProxyRoute) -> float:
                row = traffic[route.url]
                # Relative traffic is a placement hint, not a measured bandwidth limit.
                flow = max(row["messages_per_second"] / max_messages if max_messages else 0,
                           row["payload_bytes_per_second"] / max_bytes if max_bytes else 0)
                return flow * 0.5 + row["queue_pressure"] + min(0.5, row["disconnects_recent"] * 0.1)

            chosen = min(available, key=lambda item: (
                item[1].url != preferred if preferred else False,
                item[2] / item[1].max_ws_subscriptions + pressure(item[1]),
                item[2], item[1].url != remembered, item[0],
            ))
        route = chosen[1]
        lease = ProxyWsLease(uuid.uuid4().hex, route, keys, kind)
        self._ws_leases[lease.token] = lease
        self._add_ws_keys(route, keys)
        if getattr(config, "proxy_strategy", "failover") == "failover":
            self._ws_preferred[exchange] = route.url
        return lease

    def _add_ws_keys(self, route: ProxyRoute, keys: tuple[tuple[str, str, str], ...]) -> None:
        load = self._ws_load.setdefault(route.url, {})
        for key in keys:
            load[key] = load.get(key, 0) + 1
            self._ws_history[key] = route.url
            self._ws_history.move_to_end(key)
        while len(self._ws_history) > 4096:
            self._ws_history.popitem(last=False)

    def _remove_ws_keys(self, lease: ProxyWsLease) -> None:
        load = self._ws_load.get(lease.route.url, {})
        for key in lease.keys:
            count = load.get(key, 0) - 1
            if count <= 0:
                load.pop(key, None)
            else:
                load[key] = count
        if not load:
            self._ws_load.pop(lease.route.url, None)

    @_http_locked
    def ws_route_has_room(self, config: Any, descriptors: list[Any]) -> bool:
        """Whether a route ``acquire_ws`` could choose now takes ``descriptors`` beside its load.

        For a session between connections (holding no lease): ``acquire_ws``
        will count every other session on the route as well, and skip routes
        cooling down. Raises ValueError when no route allows the exchange.
        """
        keys = self._ws_keys(descriptors)
        if not keys:
            return True
        exchange = keys[0][0]
        routes = self.routes(config, exchange)
        self._refresh_ws_circuits(routes, exchange)
        now = time.monotonic()
        for route in routes:
            if self.health(route, exchange, "ws").retry_at > now:
                continue
            load = self._ws_load.get(route.url, {})
            if len(load) + sum(key not in load for key in keys) <= route.max_ws_subscriptions:
                return True
        return False

    @_http_locked
    def can_update_ws(self, lease: ProxyWsLease, descriptors: list[Any]) -> bool:
        load = self._ws_load.get(lease.route.url, {})
        keys = self._ws_keys(descriptors)
        retained = {key for key, count in load.items() if count > int(key in lease.keys)}
        return len(retained | set(keys)) <= lease.route.max_ws_subscriptions

    @_http_locked
    def update_ws(self, lease: ProxyWsLease | None, descriptors: list[Any]) -> None:
        if lease is None or self._ws_leases.get(lease.token) is not lease:
            return
        keys = self._ws_keys(descriptors)
        if keys and (not lease.keys or any(key[:2] != lease.keys[0][:2] for key in keys)):
            raise ValueError("websocket capacity updates must preserve the exchange and market")
        # Dropping keys frees capacity even on a route that is over its limit
        # (a route sharing its proxy address took load since).
        if not set(keys) <= set(lease.keys) and not self.can_update_ws(lease, descriptors):
            raise self._ws_deferred(lease.route, "route_capacity", 0.25)
        self._remove_ws_keys(lease)
        lease.keys = keys
        self._add_ws_keys(lease.route, lease.keys)

    def mark_ws_connected(self, lease: ProxyWsLease | None) -> None:
        if lease and self._ws_leases.get(lease.token) is lease:
            self._ws_connected.add(lease.token)

    def mark_ws_disconnected(self, lease: ProxyWsLease | None) -> None:
        if lease is not None and lease.token in self._ws_connected:
            self._ws_connected.discard(lease.token)
            self.record_ws_traffic(lease.route, disconnected=True)

    def release_ws(self, lease: ProxyWsLease | None) -> None:
        if lease is None or self._ws_leases.pop(lease.token, None) is None:
            return
        self._ws_connected.discard(lease.token)
        self._remove_ws_keys(lease)

    @_http_locked
    def health(self, route: ProxyRoute, exchange: str, kind: str = "rest") -> _Health:
        return self._health.setdefault((route.url, exchange, kind), _Health())

    @_http_locked
    def _history_load(self, routes, exchange, now):
        load: dict[str, int] = {}
        seconds = {}
        for route in routes:
            group = route.egress_group
            load[group] = load.get(group, 0) + self._active.get(route.url, 0)
            samples = [elapsed for stamp, elapsed in self.health(route, exchange).history_times
                       if now - stamp <= 60]
            if len(samples) >= 3:
                seconds[route.url] = quantiles(samples, n=4, method="inclusive")
        return load, seconds

    async def select_rest(
        self, config: Any, request: Any, rule: Any, manager: Any, *, spread_egress: bool = False,
        preferred_groups: set[str] | None = None,
        busy_connections: set[str] | None = None,
    ) -> ProxyRoute | None:
        from app.exchanges.public_admission import get_public_admission
        from app.exchanges.rate_limits import (
            RateLimitAdmission,
            RateLimitDeferred,
            scope_rate_limit_rule,
        )

        routes = self.routes(config, request.exchange)
        if not routes:
            return None
        scheduler = get_public_admission(manager)
        candidates = []
        for route in routes:
            scoped = scope_rate_limit_rule(rule, route.egress_group)
            admission = await manager.inspect(scoped, request)
            health = self.health(route, request.exchange)
            active = self._active.get(route.url, 0)
            now = time.monotonic()
            wait = max(admission.retry_after_seconds if not admission.allowed else 0.0,
                       health.retry_at - now, 0.0)
            # Initial quota probes can temporarily cap a new exit at the
            # smallest inspected weight. Keep its place for connection reuse
            # only. It remains ineligible for dispatch until quota allows it.
            if (spread_egress and preferred_groups is not None and admission.initial_probe_wait
                    and health.retry_at <= now and active < route.max_concurrency):
                preferred_groups.add(route.egress_group)
            if active >= route.max_concurrency or scheduler.endpoint_full(scoped):
                wait = max(wait, 0.05)
            candidates.append((route, scoped, health, active, wait))

        choices = []
        if spread_egress:
            # A busy tunnel is local to the chosen route. Only a transport
            # backoff on every idle exit can defer the rest of a cold window.
            now = time.monotonic()
            retry_at = min(health.retry_at for _, _, health, _, _ in candidates)
            if retry_at > now and not any(active for _, _, _, active, _ in candidates):
                delay = retry_at - now
                raise RateLimitDeferred(RateLimitAdmission(
                    False, f"proxy:rest:{request.exchange}", 1, "proxy_pool_cooldown", delay,
                    retry_at, int((time.time() + delay) * 1000), "proxy_route",
                ))
            group_load, seconds = self._history_load(routes, request.exchange, now)
            fastest_upper = min((seconds[r.url][2] for r, _, _, _, wait in candidates
                                 if not wait and r.url in seconds), default=0.0)
        for index, (route, scoped, health, active, wait) in enumerate(candidates):
            delay = (active + 1) * health.latency_ms / 1000.0 + health.failures * 0.25
            if getattr(config, "proxy_strategy", "failover") == "failover":
                score = (wait > 0, wait, index)
            else:
                # Prefer capacity that can support more of this work, while
                # retaining measured latency/load and explicit failover order.
                available = manager.available_capacity(scoped)
                refill = scoped.capacity / max(scoped.refill_interval_seconds, 0.001)
                scarcity = scoped.request_cost(request) / max(available + refill, 1.0)
                load = 0
                saturated = False
                if spread_egress and not wait:
                    # Idle exits usually reuse a connection. Opening a second
                    # tunnel can cost seconds, so keep least-loaded placement
                    # unless a warm route is persistently >3x slower.
                    load = group_load[route.egress_group]
                    # Between pool.end and the woken sibling's pool.begin the
                    # connection can already be promised while active is zero.
                    # Floor at one, never double-count the in-flight owner.
                    if busy_connections and scoped.bucket_key in busy_connections:
                        load = max(1, load)
                    saturated = load >= max(1, rule.max_concurrency or 1)
                    slow = False
                    if route.url in seconds:
                        lower, latency, _ = seconds[route.url]
                        delay = latency * (1 + load) + health.failures * 0.25
                        # Score by the median. Open another tunnel only for
                        # sustained separation, not a short burst of jitter.
                        slow = lower > 3 * fastest_upper
                        load += int(slow)
                    # The single-tunnel preference must use the same snapshot
                    # as placement, including this request's cost and cooldown.
                    if not slow and preferred_groups is not None:
                        preferred_groups.add(route.egress_group)
                score = (wait > 0, saturated, load, wait + delay + scarcity, index)
            choices.append((score, route))
        return min(choices, key=lambda item: item[0])[1]

    @_http_locked
    def select_ws(self, config: Any, exchange: str) -> ProxyRoute | None:
        routes = self.routes(config, exchange)
        if not routes:
            return None
        now = time.monotonic()
        self._refresh_ws_circuits(routes, exchange)
        preferred = self._ws_preferred.get(exchange)
        routes.sort(key=lambda route: route.url != preferred)
        route = min(routes, key=lambda route: (
            self.health(route, exchange, "ws").retry_at > now,
            max(0.0, self.health(route, exchange, "ws").retry_at - now),
            routes.index(route),
        ))
        wait = self.health(route, exchange, "ws").retry_at - now
        if wait > 0:
            from app.exchanges.rate_limits import RateLimitAdmission, RateLimitDeferred
            raise RateLimitDeferred(RateLimitAdmission(
                False, f"proxy:{route.id}:ws", 1, "route_cooldown", wait,
                now + wait, int((time.time() + wait) * 1000), "proxy_ws",
            ))
        self._ws_preferred[exchange] = route.url
        return route

    @_http_locked
    def select_session(self, config: Any, exchange: str, *, kind: str,
                       current: ProxyRoute | None = None) -> ProxyRoute:
        """The route for one long-lived private session (read-only account).

        The session stays on `current` while that route is still eligible for the
        exchange and not cooling down after failures; otherwise it takes the first
        healthy route in the configured order, or the one that recovers soonest.
        Raises ValueError when no route allows the exchange.
        """
        routes = self.routes(config, exchange)
        now = time.monotonic()

        def wait(route):
            return max(0.0, self.health(route, exchange, kind).retry_at - now)

        for route in routes:
            if current is not None and (route.id, route.url) == (current.id, current.url) and not wait(route):
                return route
        return min(routes, key=lambda route: (wait(route), routes.index(route)))

    @_http_locked
    def begin(self, route: ProxyRoute | None, exchange: str, *, kind: str = "rest") -> None:
        if route is None:
            return
        health = self.health(route, exchange, kind)
        wait = max(0.0, health.retry_at - time.monotonic())
        if self._active.get(route.url, 0) >= route.max_concurrency:
            wait = max(wait, 0.05)
        if wait:
            from app.exchanges.rate_limits import RateLimitAdmission, RateLimitDeferred
            raise RateLimitDeferred(RateLimitAdmission(
                allowed=False, bucket_key=f"proxy:{route.id}", cost=1,
                reason="route_busy", retry_after_seconds=wait,
                retry_at_monotonic=time.monotonic() + wait,
                retry_at_ms=int((time.time() + wait) * 1000), rule_name="proxy_route",
            ))
        self._active[route.url] = self._active.get(route.url, 0) + 1

    @_http_locked
    def end(self, route: ProxyRoute | None) -> None:
        if route:
            self._active[route.url] = max(0, self._active.get(route.url, 0) - 1)

    @_http_locked
    def _archive_choice(self, config, exchange, host, exclude_urls, priority, non_pool_proxy, *, bound=None):
        if not getattr(config, "archive_downloads_enabled", True):
            raise ValueError("archive downloads disabled")
        available = self.routes(config, exchange) if config.proxy_mode == "pool" else [
            ProxyRoute("non-pool", "non-pool", non_pool_proxy or "", "non-pool", 5)
        ]
        routes = [r for r in available if r.url not in exclude_urls and r.max_concurrency > 1
                  and (bound is None or r == bound)]
        if not routes:
            raise ValueError("no archive route with foreground capacity reserved")
        now = time.monotonic()
        for key, until in tuple(self._archive_cooldowns.items()):
            if until <= now:
                self._archive_cooldowns.pop(key, None)
        leases = tuple(self._archive_leases.values())
        global_limit = self._http.global_limit - (priority == "background")
        busy = len(leases) >= global_limit or sum(l.host == host for l in leases) >= self._http.host_limit
        choices = []
        for index, route in enumerate(routes):
            health = self.health(route, exchange, f"archive:{host}")
            group_active = sum(l.route.egress_group == route.egress_group for l in leases)
            active = self._active.get(route.url, 0)
            group_limit = min(self._http.egress_limit, *(r.max_concurrency - 1 for r in available
                              if r.egress_group == route.egress_group and r.max_concurrency > 1))
            wait = max(0.0, health.retry_at - now, self._archive_cooldowns.get((host, route.egress_group), 0.0) - now)
            if busy or active >= route.max_concurrency - 1 or group_active >= group_limit:
                # Resource release wakes all owning loops. This timer only
                # detects external config changes and lost notifications.
                wait = max(wait, 0.25)
            traffic = self._archive_traffic.get(route.url)
            speed = traffic.bytes_per_second if traffic else 0
            service = 1024 ** 2 / speed if speed > 0 else health.latency_ms / 1000
            delay = (active + 1) * service + health.failures * 0.25
            score = ((wait > 0, wait, index) if config.proxy_strategy == "failover"
                     else (wait > 0, wait + delay, index))
            choices.append((score, wait, route))
        _, wait, route = min(choices, key=lambda choice: choice[0])
        return wait, route

    @_http_locked
    def _release_archive_resource(self, lease):
        if self._archive_leases.pop(lease.token, None) is not None:
            self.end(lease.route)
            for loop, manager in tuple(self._http.public_waiters.values()):
                if not loop.is_closed():
                    loop.call_soon_threadsafe(manager.notify_change)

    async def acquire_archive(
        self, config: Any, exchange: str, host: str, *, exclude_urls: set[str],
        source_id: str = "", object_key: str = "", priority: str = "background",
        non_pool_proxy: str | None = None,
    ) -> ProxyArchiveLease | None:
        """Use public demand/permit admission; this pool only supplies resources.

        Cross-loop resource ceilings, last REST slot and shared CDN cooldowns
        remain process-owned. No independent archive priority queue or token
        debit runs beside the public scheduler.
        """
        from app.exchanges.public_admission import PublicDemand, TrafficClass, current_demand, get_public_admission
        from app.exchanges.rate_limits import HistoricalRequest, RateLimitRule, RateLimitDeferred
        if priority not in {"foreground", "background"}:
            raise ValueError("invalid archive request priority")
        token = uuid.uuid4().hex
        initial_mode = config.proxy_mode
        scheduler = get_public_admission()
        parent = current_demand()
        demand = PublicDemand(
            TrafficClass.INTERACTIVE if priority == "foreground" else TrafficClass.BACKGROUND,
            owner=parent.owner, purpose="archive:" + source_id, deadline=parent.deadline,
            defer=True, alive=parent.alive,
        )
        # Preserve caller urgency without turning an ordinary archive's default
        # NORMAL context into a foreground demand.
        if parent.priority() < TrafficClass.NORMAL:
            demand.inherit(parent)
        if parent.defer:
            demand = parent  # Retain the business chunk's age across retries.
        with self._http.lock:
            if len(self._http.waiters) >= self._http.queue_limit:
                raise ValueError("archive admission queue full")
            self._http.waiters[token] = (priority, host)
            self._http.public_waiters[token] = (asyncio.get_running_loop(), scheduler.manager)
        try:
            while True:
                if config.proxy_mode != initial_mode:
                    return None
                _, route = self._archive_choice(config, exchange, host, exclude_urls, priority, non_pool_proxy)
                # A declared conservative CDN fallback, never an exchange API
                # request-weight bucket. Host + actual exit is the quota identity.
                rule = RateLimitRule("archive_cdn", f"archive:{host}:egress={route.egress_group}",
                                     8, 1.0, max_concurrency=self._http.host_limit, cooldown_seconds=30.0)
                request = HistoricalRequest(exchange, "archive", f"archive://{host}", "",
                                            egress_group=route.egress_group)
                resource = _ArchivePermitResource(self, config, exchange, host, exclude_urls,
                    priority, non_pool_proxy, route, token, source_id, object_key, scheduler, rule, request)
                try:
                    permit = await scheduler.acquire([rule], request, demand=demand, resource=resource)
                except RateLimitDeferred as exc:
                    if parent.defer:
                        # Business queues own delayed work; no worker or route
                        # lease remains occupied while they wait.
                        parent.bypasses = max(parent.bypasses, demand.bypasses)
                        raise
                    scheduler.protect(demand, rule.bucket_key, rules=[rule], request=request, resource=resource)
                    # Config objects can be updated in place without a quota
                    # notification. Bound that recheck to 4 Hz; resource and
                    # response changes still wake immediately.
                    await scheduler.manager.wait_for_change(min(0.25, exc.retry_after_seconds))
                    continue
                lease = replace(permit.resource_lease, public_permit=permit)
                return lease
        finally:
            scheduler.forget(demand)
            with self._http.lock:
                self._http.waiters.pop(token, None)
                self._http.public_waiters.pop(token, None)

    @_http_locked
    def finish_archive(
        self, lease: ProxyArchiveLease, *, elapsed: float, received_bytes: int,
        status: int | None = None, retry_after: float = 0.0,
        failed: bool = False, cancelled: bool = False,
    ) -> None:
        if lease.token not in self._archive_leases:
            return
        if lease.public_permit is not None:
            lease.public_permit.finish(status_code=status, retry_after=retry_after or None,
                                       response_unknown=cancelled or status is None)
        else:
            self._release_archive_resource(lease)
        traffic = self._archive_traffic.setdefault(lease.route.url, _ArchiveTraffic())
        self._archive_traffic.move_to_end(lease.route.url)
        while len(self._archive_traffic) > 128:
            self._archive_traffic.popitem(last=False)
        traffic.requests += 1
        traffic.payload_bytes += max(0, received_bytes)
        traffic.cancellations += int(cancelled)
        if not failed and not cancelled and status == 200 and received_bytes >= 64 * 1024 and elapsed > 0:
            sample = received_bytes / elapsed
            traffic.bytes_per_second = (0.8 * traffic.bytes_per_second + 0.2 * sample
                                        if traffic.bytes_per_second else sample)
        health = self.health(lease.route, lease.exchange, f"archive:{lease.host}")
        health.last_status = status
        if cancelled:
            return
        if status in {418, 429}:
            # Aliases of the same exit cannot bypass a host's Retry-After.
            key = (lease.host, lease.route.egress_group)
            self._archive_cooldowns[key] = max(
                self._archive_cooldowns.get(key, 0),
                time.monotonic() + max(retry_after, 60.0 if status == 418 else 30.0),
            )
            health.retry_at = max(health.retry_at, self._archive_cooldowns[key])
        elif failed:
            traffic.failures += 1
            health.failures += 1
            health.retry_at = time.monotonic() + max(
                retry_after, min(60, 2 ** min(health.failures, 6)),
            )
        else:
            # Missing objects/schema problems are not broken proxy routes.
            health.successes += 1
            health.failures = 0
            health.retry_at = 0
            if elapsed > 0:
                health.latency_ms = (health.latency_ms * 0.8 + elapsed * 1000 * 0.2
                                     if health.latency_samples else elapsed * 1000)
                health.latency_samples += 1

    @_http_locked
    def archive_traffic(self, url: str) -> dict:
        traffic = self._archive_traffic.get(url) or _ArchiveTraffic()
        return {
            "requests_total": traffic.requests, "payload_bytes_total": traffic.payload_bytes,
            "failures_total": traffic.failures, "cancellations_total": traffic.cancellations,
            "active_requests": sum(lease.route.url == url for lease in self._archive_leases.values()),
            "payload_bytes_per_second": round(traffic.bytes_per_second, 1) or None,
        }

    @_http_locked
    def record(self, route: ProxyRoute | None, exchange: str, *, elapsed: float = 0,
               error: BaseException | None = None, kind: str = "rest", history: bool = False) -> None:
        if route is None:
            return
        from app.exchanges.rate_limits import RateLimitDeferred
        if isinstance(error, RateLimitDeferred):
            return
        health = self.health(route, exchange, kind)
        status = getattr(error, "status_code", None)
        body_code = getattr(error, "body_code", None)
        if error is not None and status is None:
            from app.exchanges.ccxt_ext.admission import quota_error_feedback
            feedback = quota_error_feedback(error)
            status = feedback.get("status_code")
            body_code = body_code or feedback.get("body_code")
        health.last_status = status
        if error is None:
            health.successes += 1
            health.failures = 0
            health.retry_at = 0
            if elapsed > 0:
                health.latency_ms = (health.latency_ms * 0.8 + elapsed * 1000 * 0.2
                                     if health.latency_samples else elapsed * 1000)
                health.latency_samples += 1
                if history:
                    health.history_times.append((time.monotonic(), elapsed))
        elif status in {418, 429} or body_code in {"-1003", "50011"}:
            # Exchange quota is handled by RateLimitManager, never by health
            # failover or resetting a connection's budget.
            return
        elif status is None or status >= 500:
            health.failures += 1
            if kind == "rest" or health.failures >= 3:
                health.retry_at = time.monotonic() + min(60, 2 ** min(health.failures, 6))

    @_http_locked
    def snapshot(self, config: Any) -> dict:
        from app.exchanges.rate_limits import get_shared_rate_limit_manager
        budgets = get_shared_rate_limit_manager().snapshot()
        from app.exchanges.ccxt_ext.runtime import get_shared_ccxt_runtime_pool
        runtimes = get_shared_ccxt_runtime_pool().snapshot()["runtimes"].values()
        values = getattr(config, "proxy_routes", [])
        rows = []
        for value in values:
            from app.proxy_subscriptions.runtime import resolve
            available = True
            try:
                url = resolve(value["url"])
            except ValueError:
                available = False
                url = value["url"]
            observations = []
            for (observed_url, exchange, kind), health in self._health.items():
                if observed_url == url:
                    observations.append({"exchange": exchange, "kind": kind,
                                         "successes": health.successes, "failures": health.failures,
                                         "latency_ms": round(health.latency_ms, 1) if health.latency_samples else None,
                                         "cooldown_seconds": round(max(0, health.retry_at - time.monotonic()), 2),
                                         "last_status": health.last_status})
            suffix = ":egress=" + value["egress_group"]
            leases = [lease for lease in self._ws_leases.values() if lease.route.url == url]
            route_runtimes = [runtime for runtime in runtimes
                              if runtime.get("proxy_route_id") == value["id"]
                              and runtime.get("proxy_egress_group") == value["egress_group"]
                              and runtime.get("proxy_endpoint") == redact_proxy_url(url)]
            rows.append({"id": value["id"], "name": value["name"], "enabled": value["enabled"],
                         "endpoint": redact_proxy_url(url), "available": available,
                         "egress_group": value["egress_group"], "active_requests": self._active.get(url, 0),
                         "ws_subscriptions": len(self._ws_load.get(url, {})),
                         "ws_sessions": len(leases),
                         "max_ws_subscriptions": value.get("max_ws_subscriptions", 64),
                         "native_websockets": sum(lease.kind == "native" and lease.token in self._ws_connected
                                                  for lease in leases),
                         "ccxt_runtimes": len(route_runtimes),
                         "ccxt_physical_websockets": sum(runtime.get("physical_websockets", 0)
                                                         for runtime in route_runtimes),
                         "ws_traffic": self.ws_traffic(url),
                         "archive_traffic": self.archive_traffic(url),
                         "observations": observations,
                         "budgets": {key: budget for key, budget in budgets.items() if key.endswith(suffix)}})
        return {"strategy": getattr(config, "proxy_strategy", "failover"), "routes": rows,
                "archive_admission": self.archive_admission_snapshot()}

    @_http_locked
    def archive_admission_snapshot(self) -> dict:
        return {"active": len(self._archive_leases), "queued": len(self._http.waiters),
                "global_limit": self._http.global_limit, "host_limit": self._http.host_limit,
                "egress_limit": self._http.egress_limit, "queue_limit": self._http.queue_limit,
                "reserved_route_slots": 1, "reserved_foreground_archive_slots": 1,
                "requests": [{"source_id": lease.source_id, "object_key": lease.object_key,
                              "host": lease.host, "priority": lease.priority,
                              "route_id": lease.route.id, "egress_group": lease.route.egress_group}
                             for lease in self._archive_leases.values()]}



class _ArchivePermitResource:
    """Atomic non-waiting route reservation used by PublicAdmission."""
    def __init__(self, pool, config, exchange, host, excluded, priority, proxy, route,
                 token, source, obj, scheduler, rule, request):
        self.pool, self.config, self.exchange, self.host = pool, config, exchange, host
        self.excluded, self.priority, self.proxy, self.route = excluded, priority, proxy, route
        self.token, self.source, self.obj = token, source, obj
        self.scheduler, self.rule, self.request = scheduler, rule, request
        self.keys = ("archive:execution", f"archive:host:{host}", f"archive:exit:{route.egress_group}")

    def available(self):
        try:
            wait, _ = self.pool._archive_choice(self.config, self.exchange, self.host,
                self.excluded, self.priority, self.proxy, bound=self.route)
            return wait == 0
        except ValueError:
            return False  # Disabled or replaced routes cannot protect capacity.

    def reserve(self):
        with self.pool._http.lock:
            wait, _ = self.pool._archive_choice(self.config, self.exchange, self.host,
                self.excluded, self.priority, self.proxy, bound=self.route)
            if wait:
                raise self.scheduler._deferred(self.rule, self.request, "archive_resources", wait)
            self.pool.begin(self.route, self.exchange, kind=f"archive:{self.host}")
            lease = ProxyArchiveLease(self.token, self.route, self.exchange, self.host,
                                      self.source, self.obj, self.priority)
            self.pool._archive_leases[self.token] = lease
            return lease

    def release(self, lease):
        self.pool._release_archive_resource(lease)


_POOLS: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
_SHARED_HTTP = _HttpState()


def get_proxy_pool() -> ProxyPool:
    loop = asyncio.get_running_loop()
    with _SHARED_HTTP.lock:
        pool = _POOLS.get(loop)
        if pool is None:
            pool = ProxyPool(http_state=_SHARED_HTTP)
            _POOLS[loop] = pool
        return pool
