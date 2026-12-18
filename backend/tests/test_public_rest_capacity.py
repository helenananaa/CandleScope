"""Public download capacity at the CCXT seam. No external I/O or sleeps for timing."""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest

from app.core.proxy_pool import ProxyPool
from app.data_engine.backfill.config import BackfillConfig
from app.data_engine.backfill.fetcher import (
    _SIBLING_GATES,
    HistoricalFetcher,
    _SiblingGates,
)
from app.data_engine.backfill.lookahead import ColdTurn, _ReadAhead, current_turn
from app.data_engine.ingestion.config import IngestionConfig
from app.data_engine.ingestion.metrics import LayerMetrics
from app.data_engine.ingestion.models import (
    StreamDescriptor,
    StreamType,
    TransportRequest,
)
from app.data_engine.ingestion.transport import TransportError, TransportLayer
from app.data_engine.memory_budget import MemoryBudget
from app.exchanges.ccxt_ext.admission import PublicCcxtAdmissionMixin
from app.exchanges.public_admission import (
    PublicAdmission,
    PublicDemand,
    TrafficClass,
    get_public_admission,
)
from app.exchanges.public_download import (
    DownloadWindow,
    current_download,
    download_window,
)
from app.exchanges.rate_limits import (
    HistoricalRequest,
    RateLimitDeferred,
    RateLimitManager,
    RateLimitPolicy,
    RateLimitRule,
    scope_rate_limit_rule,
)
from tests.test_binance_history_concurrency import task

PATH = "/fapi/v1/klines"
TARGET = HistoricalRequest("binance", "futures", PATH, "BTCUSDT", limit=83)
RULE = RateLimitRule("test", "test:ip", 100, 3600, max_concurrency=2)


class Vendor:
    def __init__(self, manager):
        self._candlescope_rate_limit_manager = manager
        self._candlescope_rate_limit_policy = RateLimitPolicy(endpoint_rules=(RULE,))
        self.pacing = asyncio.Event()
        self.ready = asyncio.Event()
        self.sending = asyncio.Event()
        self.finish = asyncio.Event()
        self.started = self.active = self.peak = 0
        self.id = "binanceusdm"

    async def throttle(self, cost):
        assert cost == 2
        self.started += 1
        self.pacing.set()
        await self.ready.wait()

    async def fetch(self, *args):
        self.active += 1
        self.peak = max(self.peak, self.active)
        self.sending.set()
        try:
            await self.finish.wait()
            return []
        finally:
            self.active -= 1

    async def page(self):
        await self.throttle(2)
        return await self.fetch(
            "https://example.invalid" + PATH + "?symbol=BTCUSDT&limit=83"
        )


class Exchange(PublicCcxtAdmissionMixin, Vendor):
    pass


def window():
    return DownloadWindow(
        asyncio.Semaphore(1), asyncio.Semaphore(1), LayerMetrics("test")
    )


@pytest.mark.anyio
@pytest.mark.parametrize("phase", ["pace", "slot", "wire"])
async def test_cancel_does_not_leak_or_charge_unsent_attempts(phase):
    manager = RateLimitManager()
    client = Exchange(manager)
    broker = get_public_admission(manager)
    limit = window()
    if phase == "slot":
        await limit.slots.acquire()
    with download_window(limit):
        work = asyncio.create_task(client.page())
    assert current_download.get() is None
    await asyncio.wait_for(client.pacing.wait(), 2)
    if phase != "pace":
        client.ready.set()
    if phase == "slot":
        async with asyncio.timeout(2):
            while not limit.siblings.locked():
                await asyncio.sleep(0)
    if phase == "wire":
        await asyncio.wait_for(client.sending.wait(), 2)
    assert limit.slots.locked() == (phase != "pace")
    assert broker.snapshot()["in_flight"] == int(phase == "wire")
    work.cancel()
    with pytest.raises(asyncio.CancelledError):
        await work
    if phase == "slot":
        limit.slots.release()
    assert broker.snapshot()["pending"] == broker.snapshot()["in_flight"] == 0
    assert (
        not limit.slots.locked() and not limit.siblings.locked() and not client.active
    )
    assert broker.snapshot()["counts"].get("attempts", 0) == int(phase == "wire")
    assert broker.snapshot()["counts"].get("unknown", 0) == int(phase == "wire")


@pytest.mark.anyio
async def test_provider_retries_charge_each_physical_request_only():
    manager = RateLimitManager()
    client = Exchange(manager)
    client.ready.set()
    client.finish.set()
    limit = window()
    with download_window(limit):
        await client.page()
        await client.page()
    assert limit.metrics.get_counter("physical_attempts") == 2
    assert get_public_admission(manager).snapshot()["counts"]["completed"] == 2
    assert 98 <= manager.available_capacity(RULE) < 98.1
    assert not limit.slots.locked() and not limit.siblings.locked()


@pytest.mark.anyio
@pytest.mark.parametrize("defer", [True, False])
async def test_quota_rechecked_after_wait_and_never_holds_download_while_cooling(
    monkeypatch, defer
):
    manager = RateLimitManager()
    scheduler = PublicAdmission(manager)
    limit = window()
    asleep = asyncio.Event()

    async def wait(_timeout):
        asleep.set()
        await asyncio.Future()

    monkeypatch.setattr(manager, "wait_for_change", wait)
    await limit.slots.acquire()
    work = asyncio.create_task(
        scheduler.acquire(
            [RULE], TARGET, demand=PublicDemand(defer=defer), download=limit
        )
    )
    async with asyncio.timeout(2):
        while scheduler.snapshot()["pending"] != 1:
            await asyncio.sleep(0)
    manager.record_response(RULE, status_code=429, retry_after=60)
    limit.slots.release()
    if defer:
        with pytest.raises(RateLimitDeferred):
            await work
    else:
        await asyncio.wait_for(asleep.wait(), 2)
        assert not limit.slots.locked() and not limit.siblings.locked()
        work.cancel()
        with pytest.raises(asyncio.CancelledError):
            await work
    assert not limit.slots.locked() and not limit.siblings.locked()
    assert not scheduler.snapshot()["counts"].get("attempts")
    assert scheduler.snapshot()["pending"] == 0


@pytest.mark.anyio
@pytest.mark.parametrize("shared", [True, False])
async def test_priority_waiter_blocked_on_own_download_cannot_fence_runnable_work(
    shared,
):
    scheduler = PublicAdmission(RateLimitManager(), max_in_flight=1)
    limit = window()
    await limit.slots.acquire()
    critical = PublicDemand(TrafficClass.REQUIRED)
    pending = asyncio.create_task(
        scheduler.acquire([RULE], TARGET, demand=critical, download=limit)
    )
    try:
        async with asyncio.timeout(2):
            while not scheduler.snapshot()["waiting_for_download"]:
                await asyncio.sleep(0)
        assert scheduler.snapshot()["downloading"] == 0
        rule = RULE if shared else scope_rate_limit_rule(RULE, "independent")
        other = await scheduler.acquire(
            [rule], TARGET, demand=PublicDemand(TrafficClass.BACKGROUND, defer=True)
        )
        other.finish(status_code=200)
        limit.slots.release()
        permit = await asyncio.wait_for(pending, 2)
        assert scheduler.snapshot()["downloading"] == 1
        assert scheduler.snapshot()["waiting_for_download"] == 0
        permit.finish(status_code=200)
        assert not limit.slots.locked() and not limit.siblings.locked()
        assert scheduler.snapshot()["pending"] == scheduler.snapshot()["in_flight"] == 0
    finally:
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)


@pytest.mark.anyio
async def test_cancel_after_getting_download_before_scheduler_lock():
    scheduler = PublicAdmission(RateLimitManager())
    limit = window()
    async with scheduler._lock:
        pending = asyncio.create_task(scheduler.acquire([RULE], TARGET, download=limit))
        async with asyncio.timeout(2):
            while not limit.slots.locked():
                await asyncio.sleep(0)
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
    assert not limit.slots.locked() and not limit.siblings.locked()
    assert scheduler.snapshot()["pending"] == scheduler.snapshot()["in_flight"] == 0
    assert scheduler.manager.available_capacity(RULE) == RULE.capacity


@pytest.mark.anyio
@pytest.mark.parametrize("scenario", ["extra_finishes_first", "needs_memory", "cancel"])
async def test_preparation_queue_uses_first_free_position_and_respects_page_memory(
    scenario,
):
    cfg = IngestionConfig(proxy_mode="none")
    fetcher = HistoricalFetcher(
        BackfillConfig(fetch_global_concurrency=1, history_archive_enabled=False),
        TransportLayer(cfg),
        cfg,
    )
    # Two small pages fit together. The 100-row page only fits on its own.
    fetcher.memory_budget = MemoryBudget()
    fetcher.memory_budget.register("history-backfill", limit_bytes=900_000, usage=dict)
    started = [asyncio.Event() for _ in range(3)]
    release = [asyncio.Event() for _ in range(2)]
    waiting = asyncio.Event()

    async def request(work, **kwargs):
        index = work.start_ms // 6_000_000
        started[index].set()
        if index < 2:
            await release[index].wait()

    async def run(index):
        if index == 2:
            waiting.set()
        count = 100 if index == 2 and scenario != "extra_finishes_first" else 10
        work = task(index * 6_000_000, count)
        work.metadata["mixed_cold_candidates"] = True
        await fetcher._fetch_rest_task(
            work, consume=lambda _: pytest.fail("no payload")
        )

    fetcher._fetch_rest_task_inner = request
    jobs = [asyncio.create_task(run(i)) for i in range(3)]
    try:
        async with asyncio.timeout(3):
            await asyncio.gather(started[0].wait(), started[1].wait(), waiting.wait())
            assert not started[2].is_set()
            if scenario == "extra_finishes_first":
                release[1].set()
                await jobs[2]
                assert started[2].is_set() and not jobs[0].done()
                release[0].set()
            else:
                release[0].set()
                await jobs[0]
                await asyncio.sleep(0)
                assert not jobs[2].done() and not started[2].is_set()
                if scenario == "cancel":
                    jobs[2].cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await jobs[2]
                release[1].set()
            await asyncio.gather(*jobs[:2])
            if scenario != "cancel":
                await jobs[2]
            assert started[2].is_set() == (scenario != "cancel")
            assert (
                fetcher.memory_budget.rejections == 0 and fetcher._reserved_pages == 0
            )
            assert fetcher.memory_budget.snapshot()["reserved_bytes"] == 0
    finally:
        for job in jobs:
            job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "condition", ["ordinary", "tight", "one_tunnel", "one_tunnel_wide"]
)
async def test_bounded_pages_can_prepare_ahead_but_never_run_an_extra_download(
    condition, monkeypatch
):
    cfg = IngestionConfig(proxy_mode="none")
    pool = ProxyPool()
    if condition.startswith("one_tunnel"):
        cfg = config()
        cfg.proxy_routes.pop()
        monkeypatch.setattr("app.core.proxy_pool.get_proxy_pool", lambda: pool)
    transport = TransportLayer(cfg)
    manager = RateLimitManager()
    client = Exchange(manager)

    async def provider(req, config):
        assert current_download.get() is not None
        return await client.page()

    binding = SimpleNamespace(
        manages_physical_admission=True,
        supports_download_window=True,
        fetch_history_with_config=provider,
    )
    transport._registry = SimpleNamespace(get_plugin=lambda _exchange: binding)
    concurrency = 2 if condition == "one_tunnel_wide" else 1
    fetcher = HistoricalFetcher(
        BackfillConfig(
            fetch_global_concurrency=concurrency, history_archive_enabled=False
        ),
        transport,
        cfg,
    )
    fetcher._rate_limit_manager = manager
    fetcher.memory_budget = MemoryBudget()
    budget = 9 * 1024 * 1024 if condition == "tight" else 64 * 1024 * 1024
    fetcher.memory_budget.register("history-backfill", limit_bytes=budget, usage=dict)
    work = asyncio.create_task(
        fetcher.fetch(
            [task(i * 6_000_000) for i in range(4)],
            on_native_page=lambda _: pytest.fail("empty payload"),
        )
    )
    try:
        expected = 2 if condition == "ordinary" else 1
        async with asyncio.timeout(3):
            while client.started < expected and not work.done():
                await asyncio.sleep(0)
        assert client.started == expected and not fetcher._semaphore.locked()
        client.ready.set()
        await asyncio.wait_for(client.sending.wait(), 2)
        assert client.active == 1 and fetcher._semaphore.locked() == (concurrency == 1)
        client.finish.set()
        await asyncio.wait_for(work, 3)
        assert client.started == 4 and client.peak == 1
        assert fetcher.metrics.get_counter("physical_attempts") == 4
        assert not any(pool._active.values())
    finally:
        work.cancel()
        await asyncio.gather(work, return_exceptions=True)
    assert not fetcher._preparations.locked() and not fetcher._semaphore.locked()
    assert fetcher._reserved_pages == 0
    assert fetcher.memory_budget.rejections == 0
    assert fetcher.memory_budget.snapshot()["reserved_bytes"] == 0


def config():
    return IngestionConfig(
        proxy_mode="pool",
        proxy_strategy="balanced",
        proxy_routes=[
            {
                "id": g,
                "url": f"http://127.0.0.1:{31500 + i}",
                "egress_group": g,
                "max_concurrency": 1,
            }
            for i, g in enumerate("ab")
        ],
    )


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["successor", "independent", "cancel"])
async def test_inflight_lookahead_shares_physical_limit_only_with_its_consumer(
    mode,
):
    successor = mode != "independent"
    cfg = IngestionConfig(proxy_mode="none", ccxt_fork_kline_enabled=True)
    transport = TransportLayer(cfg)
    manager = RateLimitManager()
    client = Exchange(manager)
    client.ready.set()

    async def page(req, config):
        return await client.page()

    binding = SimpleNamespace(
        manages_physical_admission=True,
        supports_download_window=True,
        fetch_history_with_config=page,
    )
    transport._registry = SimpleNamespace(get_plugin=lambda _: binding)
    settings = BackfillConfig(
        fetch_global_concurrency=3,
        fetch_binance_futures_concurrency=2,
        mixed_history_lookahead=True,
        history_archive_enabled=False,
    )
    fetcher = HistoricalFetcher(settings, transport, cfg)
    fetcher.memory_budget = MemoryBudget()
    fetcher.memory_budget.register(
        "history-backfill", limit_bytes=64 * 1024 * 1024, usage=dict
    )
    fetcher._rate_limit_manager = manager
    engine = SimpleNamespace(fetcher=fetcher, _storage=object(), _cfg=settings)
    plan = SimpleNamespace(
        mixed_binding=SimpleNamespace(validate=lambda: None),
        metadata={"mixed_cold_candidates": True},
    )
    gates = _SIBLING_GATES.set(_SiblingGates())
    try:
        incoming = _ReadAhead(engine, None, lambda: True, None)
        incoming.job = asyncio.create_task(incoming.read(task()))
        incoming.ready.set()
    finally:
        _SIBLING_GATES.reset(gates)
    token = current_turn.set(ColdTurn(incoming, None) if successor else None)
    jobs = None
    try:
        await asyncio.wait_for(client.sending.wait(), 2)
        jobs = asyncio.create_task(
            fetcher.fetch(
                [task(6_000_000), task(12_000_000)],
                cold_batch=(engine, plan),
                on_native_page=lambda _: pytest.fail("no data"),
            )
        )
        async with asyncio.timeout(3):
            while client.started < 3 and not jobs.done():
                await asyncio.sleep(0)
        scheduler = get_public_admission(manager)
        assert client.started == 3 and client.active == 2
        assert scheduler.snapshot()["counts"].get(
            "deferred_endpoint_concurrency", 0
        ) == int(not successor)
        if mode == "cancel":
            assert scheduler.snapshot()["waiting_for_download"] == 1
            jobs.cancel()
            with pytest.raises(asyncio.CancelledError):
                await jobs
            assert scheduler.snapshot()["pending"] == 0
            assert client.active == 1 and not incoming.job.done()
        elif successor:
            client.finish.set()
            await asyncio.wait_for(jobs, 2)
            assert scheduler.snapshot()["counts"]["completed"] == 3
        else:
            client.finish.set()
            with pytest.raises(RateLimitDeferred):
                await asyncio.wait_for(jobs, 2)
        assert client.peak == 2
    finally:
        client.finish.set()
        current_turn.reset(token)
        if jobs is not None:
            jobs.cancel()
            await asyncio.gather(jobs, return_exceptions=True)
        await incoming.close()
    assert scheduler.snapshot()["in_flight"] == scheduler.snapshot()["pending"] == 0
    assert not any(gate.locked() for gate in incoming.sibling_gates.values())
    assert fetcher.memory_budget.snapshot()["reserved_bytes"] == 0


@pytest.mark.anyio
async def test_balanced_history_waits_only_until_the_first_idle_proxy_can_recover():
    pool, cfg, manager = ProxyPool(), config(), RateLimitManager()
    a, b = pool.routes(cfg, "binance")
    now = time.monotonic()
    pool.health(a, "binance").retry_at = now + 30
    pool.health(b, "binance").retry_at = now + 10
    with pytest.raises(RateLimitDeferred) as deferred:
        await pool.select_rest(cfg, TARGET, RULE, manager, spread_egress=True)
    assert deferred.value.reason == "proxy_pool_cooldown"
    assert deferred.value.retry_at_monotonic == now + 10
    assert not get_public_admission(manager).snapshot()["counts"].get("attempts")

    pool.health(b, "binance").retry_at = 0
    assert await pool.select_rest(cfg, TARGET, RULE, manager, spread_egress=True) == b
    pool.begin(b, "binance")
    try:
        # A pending response can reopen B. Do not park the entire viewport.
        pool.health(b, "binance").retry_at = now + 5
        assert (
            await pool.select_rest(cfg, TARGET, RULE, manager, spread_egress=True) == b
        )
    finally:
        pool.end(b)


@pytest.mark.anyio
async def test_other_public_users_of_an_endpoint_count_in_route_selection():
    cfg, pool, manager = config(), ProxyPool(), RateLimitManager()
    scheduler = get_public_admission(manager)
    quota = scope_rate_limit_rule(RULE, "a")
    first = await scheduler.acquire([quota], TARGET)
    second = await scheduler.acquire([quota], TARGET)
    try:
        assert scheduler.endpoint_full(quota)
        assert (await pool.select_rest(cfg, TARGET, RULE, manager)).id == "b"
    finally:
        first.finish(status_code=200)
        second.finish(status_code=200)
    assert not scheduler.endpoint_full(quota)


@pytest.mark.anyio
async def test_unbound_transport_waits_for_endpoint_capacity_before_choosing_client(
    monkeypatch,
):
    cfg, pool, manager = config(), ProxyPool(), RateLimitManager()
    monkeypatch.setattr("app.core.proxy_pool.get_proxy_pool", lambda: pool)
    transport = TransportLayer(cfg)
    transport._rate_limits = manager
    binding = SimpleNamespace(
        protocol=lambda: SimpleNamespace(rest_request=lambda req, config: None),
        provider_rate_limit_endpoint=lambda req: PATH,
        rate_limit_policy=lambda cfg: RateLimitPolicy(endpoint_rules=(RULE,)),
    )
    transport._registry = SimpleNamespace(get_plugin=lambda _: binding)
    scheduler = get_public_admission(manager)
    held = [
        await scheduler.acquire([scope_rate_limit_rule(RULE, group)], TARGET)
        for group in "aabb"
    ]
    sent = []

    async def wait(_delay):
        assert not held[-1].settled and not any(pool._active.values())
        held[-1].finish(status_code=200)

    async def physical(req):
        sent.append(req.proxy_route.id)
        return []

    monkeypatch.setattr(manager, "wait_for_change", wait)
    monkeypatch.setattr(transport, "_http_fetch", physical)
    descriptor = StreamDescriptor(
        "BTCUSDT", StreamType.KLINE, interval="1m", market_type="futures"
    )
    try:
        request = TransportRequest(descriptor, defer_on_rate_limit=True)
        with pytest.raises(RateLimitDeferred, match="endpoint_concurrency"):
            await transport.http_fetch(request)
        assert request.proxy_route is None and not sent
        request.defer_on_rate_limit = False
        await transport.http_fetch(request)
        assert sent == ["b"] and not any(pool._active.values())
        assert scheduler.snapshot()["counts"]["attempts"] == 4
    finally:
        for permit in held:
            permit.finish(status_code=200)


@pytest.mark.anyio
async def test_balanced_rest_reselects_on_capacity_change_without_corrupting_a_reservation(
    monkeypatch,
):
    cfg, pool = config(), ProxyPool()
    monkeypatch.setattr("app.core.proxy_pool.get_proxy_pool", lambda: pool)
    transport = TransportLayer(cfg)
    transport._rate_limits = RateLimitManager()
    routes = pool.routes(cfg, "binance")
    for route in routes:
        pool.begin(route, "binance")
    waited = []
    calls = []

    async def wait(duration):
        waited.append(duration)
        assert len(waited) == 1
        pool.end(routes[1])

    async def physical(req):
        calls.append(req.proxy_route.id)
        return []

    monkeypatch.setattr(transport._rate_limits, "wait_for_change", wait)
    monkeypatch.setattr(transport, "_http_fetch", physical)
    descriptor = StreamDescriptor("BTCUSDT", StreamType.KLINE, interval="1m")
    try:
        await transport.http_fetch(TransportRequest(descriptor))
        assert waited and calls == ["b"]
        assert transport._metrics.get_counter("route_changes") == 1
        bound = TransportRequest(
            descriptor, proxy_route=routes[0], defer_on_rate_limit=True
        )
        with pytest.raises(RateLimitDeferred):
            await transport.http_fetch(bound)
        assert bound.proxy_route == routes[0] and calls == ["b"]
    finally:
        pool.end(routes[0])
    assert not any(pool._active.values())


@pytest.mark.anyio
@pytest.mark.parametrize("limit", [1, 4])
@pytest.mark.parametrize("phase", ["cancel", "immediate", "capture"])
async def test_balanced_batch_wakes_on_other_tunnel_return(monkeypatch, limit, phase):
    cfg, pool = config(), ProxyPool()
    for route in cfg.proxy_routes:
        route["max_concurrency"] = limit
    monkeypatch.setattr("app.core.proxy_pool.get_proxy_pool", lambda: pool)
    transport = TransportLayer(cfg)
    fetcher = HistoricalFetcher(
        BackfillConfig(fetch_global_concurrency=2, history_archive_enabled=False),
        transport,
        cfg,
    )
    manager = fetcher._rate_limit_manager = RateLimitManager()
    fetcher.memory_budget = MemoryBudget()
    fetcher.memory_budget.register(
        "history-backfill", limit_bytes=64 * 1024 * 1024, usage=dict
    )
    clients = {k: Exchange(manager) for k in "ab"}
    for client in clients.values():
        client.ready.set()
    sent = []
    waiting = asyncio.Event()
    capturing = asyncio.Event()
    recorded = asyncio.Event()
    select = pool.select_rest
    selections = []

    async def choose(*args, **kwargs):
        route = await select(*args, **kwargs)
        selections.append(route.id)
        if len(selections) == 3:
            waiting.set()
        return route

    async def page(req, config):
        name = req.proxy_route.id
        sent.append(name)
        result = await clients[name].page()
        if phase == "capture" and name == "b":
            # CCXT's HTTP permit is already released. The provider keeps
            # the proxy until the asynchronous source journal is durable.
            capturing.set()
            await recorded.wait()
        return result

    monkeypatch.setattr(pool, "select_rest", choose)
    binding = SimpleNamespace(
        manages_physical_admission=True,
        supports_download_window=True,
        fetch_history_with_config=page,
    )
    transport._registry = SimpleNamespace(get_plugin=lambda _: binding)
    work = asyncio.create_task(
        fetcher.fetch(
            [task(i * 6_000_000) for i in range(3)],
            on_native_page=lambda _: pytest.fail("no data"),
        )
    )
    try:
        await asyncio.wait_for(waiting.wait(), 2)
        assert selections == ["a", "b", "a"] and sent == ["a", "b"]
        if phase == "cancel":
            work.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(work, 2)
            stats = get_public_admission(manager).snapshot()
            assert (
                stats["pending"] == stats["in_flight"] == fetcher._reserved_pages == 0
            )
            assert stats["counts"]["attempts"] == 2 and sent == ["a", "b"]
            assert not any(pool._active.values())
            assert not any(client.active for client in clients.values())
            return
        clients["b"].finish.set()
        if phase == "capture":
            await asyncio.wait_for(capturing.wait(), 2)
            await asyncio.sleep(0)
            assert get_public_admission(manager).snapshot()["in_flight"] == 1
            assert selections == ["a", "b", "a"]
            recorded.set()
        async with asyncio.timeout(1):
            while len(sent) < 3 and not work.done():
                await asyncio.sleep(0)
        assert sent == ["a", "b", "b"] and clients["a"].active == 1
        clients["a"].finish.set()
        await asyncio.wait_for(work, 2)
        assert get_public_admission(manager).snapshot()["counts"]["completed"] == 3
        assert fetcher.metrics.get_counter("route_changes") == 1
    finally:
        work.cancel()
        await asyncio.gather(work, return_exceptions=True)
    assert not any(pool._active.values())


@pytest.mark.anyio
async def test_connection_handoff_does_not_send_new_arrivals_behind_the_woken_sibling(
    monkeypatch,
):
    cfg, pool = config(), ProxyPool()
    monkeypatch.setattr("app.core.proxy_pool.get_proxy_pool", lambda: pool)
    fetcher = HistoricalFetcher(
        BackfillConfig(fetch_global_concurrency=2, history_archive_enabled=False),
        TransportLayer(cfg),
        cfg,
    )
    fetcher._rate_limit_manager = RateLimitManager()
    work = task()
    desc = StreamDescriptor(
        "BTCUSDT", StreamType.KLINE, interval="1m", market_type="futures"
    )
    req = TransportRequest(desc, limit=83)
    quota = fetcher._rate_limit_rule(work, fetcher._historical_request(work, req))
    batch = _SiblingGates()
    gate = batch.gate("reuse:" + scope_rate_limit_rule(quota, "a").bucket_key, 0)
    token = _SIBLING_GATES.set(batch)
    pending = asyncio.create_task(gate.acquire())
    try:
        await asyncio.sleep(0)
        # A is no longer in flight, but its wakeup owns the connection. B is idle.
        gate.release()
        assert gate.locked() and not pending.done()
        await fetcher._rate_limit_admission(work, req)
        assert req.proxy_route.egress_group == "b"
        assert not any(pool._active.values())
    finally:
        _SIBLING_GATES.reset(token)
        await pending
        gate.release()


@pytest.mark.anyio
@pytest.mark.parametrize("queued_on", ["reuse", "tunnel", "mode_change"])
async def test_queued_history_reselects_once_before_spending_or_sending(
    monkeypatch, queued_on
):
    cfg, pool = config(), ProxyPool()
    monkeypatch.setattr("app.core.proxy_pool.get_proxy_pool", lambda: pool)
    transport = TransportLayer(cfg)
    fetcher = HistoricalFetcher(
        BackfillConfig(fetch_global_concurrency=2, history_archive_enabled=False),
        transport,
        cfg,
    )
    manager = fetcher._rate_limit_manager = RateLimitManager()
    desc = StreamDescriptor(
        "BTCUSDT", StreamType.KLINE, interval="1m", market_type="futures"
    )
    req = TransportRequest(desc, limit=83)
    work = task()
    quota = fetcher._rate_limit_rule(work, fetcher._historical_request(work, req))
    scoped = scope_rate_limit_rule(quota, "a")
    batch = _SiblingGates()
    key = (
        "reuse:" + scoped.bucket_key
        if queued_on == "reuse"
        else "proxy:" + pool.routes(cfg, "binance")[0].url
    )
    busy = batch.gate(key, 0)
    other = batch.gate("reuse:" + scope_rate_limit_rule(quota, "b").bucket_key, 0)
    token = _SIBLING_GATES.set(batch)
    seen = []

    async def physical(req):
        seen.append(req.proxy_route.egress_group)
        return []

    monkeypatch.setattr(transport, "_http_fetch", physical)
    pending = asyncio.create_task(fetcher._request_page(work, req, pipeline=True))
    try:
        async with asyncio.timeout(2):
            while req.proxy_route is None:
                await asyncio.sleep(0)
        assert req.proxy_route.id == "a" and not seen
        if queued_on == "mode_change":
            cfg.proxy_mode = "none"
            busy.release()
            with pytest.raises(TransportError, match="Proxy policy changed"):
                await asyncio.wait_for(pending, 2)
            assert not seen and not busy.locked() and not any(pool._active.values())
            return
        manager.record_response(scoped, status_code=429, retry_after=60)
        other.release()
        busy.release()
        await asyncio.wait_for(pending, 2)
        assert seen == ["b"] and not any(pool._active.values())
        assert fetcher.metrics.get_counter("route_changes") == 1
        assert fetcher.metrics.get_counter("route_rechecks") == 1
        assert not busy.locked()
    finally:
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)
        _SIBLING_GATES.reset(token)
