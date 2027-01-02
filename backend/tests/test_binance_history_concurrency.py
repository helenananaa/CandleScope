"""Binance USD-M history sizing, shared exits and bounded physical requests."""

import asyncio
from collections import Counter
from dataclasses import replace
from types import SimpleNamespace

import pytest

from app.core.proxy_pool import ProxyPool
from app.data_engine.backfill.config import BackfillConfig
from app.data_engine.backfill.fetcher import HistoricalFetcher
from app.data_engine.backfill.models import BackfillTask
from app.data_engine.ingestion.config import IngestionConfig
from app.data_engine.ingestion.transport import TransportLayer
from app.exchanges.pagination import BinanceHistoricalPaginationPolicy
from app.exchanges.plugins.binance.plugin import BinancePlugin
from app.exchanges.rate_limits import (
    HistoricalRequest,
    RateLimitManager,
    scope_rate_limit_rule,
)


def task(start=0, count=83, *, interval="1m", market="futures"):
    return BackfillTask(
        "BTCUSDT",
        interval,
        start,
        start + (count - 1) * 60_000,
        exchange="binance",
        market_type=market,
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    "state",
    ["first_budget", "first_probe", "spent", "cooldown", "recovery", "proxy_backoff"],
)
async def test_cold_exit_keeps_its_warmup_place_without_allowing_a_request(
    state, monkeypatch
):
    clock = 1000.0
    monkeypatch.setattr(
        "app.exchanges.rate_limits.time",
        SimpleNamespace(monotonic=lambda: clock, time=lambda: clock),
    )
    cfg = IngestionConfig(
        proxy_mode="pool",
        proxy_strategy="balanced",
        proxy_routes=[
            {"id": group, "url": f"http://127.0.0.1:{31760 + i}", "egress_group": group}
            for i, group in enumerate("ab")
        ],
    )
    pool = ProxyPool()
    a, b = pool.routes(cfg, "binance")
    manager = RateLimitManager(conservative_cold_start=state != "spent")
    small = HistoricalRequest(
        "binance", "futures", "/fapi/v1/klines", "BTCUSDT", limit=41
    )
    larger = replace(small, limit=240)
    rule = replace(
        BinancePlugin._rate_limit_policy().rule_for(small),
        capacity=10,
        refill_interval_seconds=1,
    )
    other = scope_rate_limit_rule(rule, "b")
    held = []
    if state == "spent":
        held = await manager.acquire_many_nowait([other], replace(small, limit=1500))
    elif state == "first_probe":
        held = await manager.acquire_many_nowait([other], small)
    elif state in {"cooldown", "recovery"}:
        manager.record_response(other, status_code=429, retry_after=60)
        if state == "recovery":
            clock += 61
            held = await manager.acquire_many_nowait([other], small)
    else:
        # A small first inspection caps an unprobed bucket at one request.
        await manager.inspect(other, small)
        if state == "proxy_backoff":
            pool.health(b, "binance").retry_at = float("inf")
    pool.begin(a, "binance")
    try:
        assert not (await manager.inspect(other, larger)).allowed
        preferred = set()
        picked = await pool.select_rest(
            cfg, larger, rule, manager, spread_egress=True, preferred_groups=preferred
        )
        assert picked == a
        assert not (await manager.inspect(other, larger)).allowed
        assert preferred == ({"a", "b"} if state.startswith("first_") else {"a"})
    finally:
        pool.end(a)
        for reservation in held:
            reservation.record_response(status_code=200)


@pytest.mark.parametrize(
    "count,weight", [(1, 1), (99, 1), (100, 2), (499, 2), (500, 5), (1100, 5)]
)
def test_requested_limit_tracks_inclusive_span_and_weight(count, weight):
    page = BinanceHistoricalPaginationPolicy().first_request(
        task(count=count), batch_size=1000, now_ms=10**12
    )
    assert page.limit == min(count, 1000)
    request = HistoricalRequest(
        "binance", "futures", "/fapi/v1/klines", "BTCUSDT", limit=page.limit
    )
    assert (
        BinancePlugin._rate_limit_policy().rule_for(request).request_cost(request)
        == weight
    )


def test_forward_cursor_sizes_partial_tail_without_changing_boundaries():
    policy = BinanceHistoricalPaginationPolicy()
    work = task(count=1083)
    first = policy.first_request(work, batch_size=1000, now_ms=10**12)
    tail = policy.next_request(
        work, first, [SimpleNamespace(open_time=999 * 60_000)], batch_size=1000
    )
    assert (tail.start_ms, tail.end_ms, tail.limit) == (
        999 * 60_000 + 1,
        work.end_ms,
        83,
    )
    assert (
        policy.next_request(
            work, tail, [SimpleNamespace(open_time=work.end_ms)], batch_size=1000
        )
        is None
    )
    for unchanged in (task(interval="1M"), task(market="spot")):
        assert (
            policy.first_request(unchanged, batch_size=1000, now_ms=10**12).limit
            == 1000
        )


@pytest.mark.parametrize("override,expected", [(None, 2), ("1", 1), ("3", 3), ("0", 1)])
def test_physical_and_backfill_limits_agree(monkeypatch, override, expected):
    name = "BACKFILL_FETCH_BINANCE_FUTURES_CONCURRENCY"
    if override is None:
        monkeypatch.delenv(name, raising=False)
    else:
        monkeypatch.setenv(name, override)
    request = HistoricalRequest("binance", "futures", "/fapi/v1/klines", "BTCUSDT")
    for config in (BackfillConfig(), IngestionConfig()):
        rule = BinancePlugin._rate_limit_policy(config).rule_for(request)
        assert rule.max_concurrency == expected


@pytest.mark.parametrize(
    "groups,global_limit,expected",
    [
        (["a", "a"], 4, 2),
        (["a", "b"], 4, 4),
        (["a", "b"], 2, 2),
        (["a", "b", "c", "d"], 4, 4),
        ([], 4, 2),
    ],
)
def test_history_uses_distinct_egress_slots_and_releases_on_cancel(
    monkeypatch, groups, global_limit, expected
):
    async def run():
        routes = [
            {"id": f"r{i}", "url": f"http://127.0.0.1:{31310 + i}", "egress_group": g}
            for i, g in enumerate(groups)
        ]
        cfg = IngestionConfig(
            proxy_mode="pool" if routes else "none",
            proxy_strategy="balanced",
            proxy_routes=routes,
        )
        pool = ProxyPool()
        monkeypatch.setattr("app.core.proxy_pool.get_proxy_pool", lambda: pool)
        if routes:
            # Simulate a slow first TLS handshake on the second route.
            pool.health(pool.routes(cfg, "binance")[1], "binance").latency_ms = 5500
        transport = TransportLayer(cfg)
        fetcher = HistoricalFetcher(
            BackfillConfig(
                fetch_global_concurrency=global_limit, history_archive_enabled=False
            ),
            transport,
            cfg,
        )
        fetcher._rate_limit_manager = RateLimitManager()
        active = Counter()
        reached = asyncio.Event()
        release = asyncio.Event()

        async def physical(req):
            group = req.proxy_route.egress_group if req.proxy_route else "system"
            active[group] += 1
            try:
                if sum(active.values()) >= expected:
                    reached.set()
                await release.wait()
                return []
            finally:
                active[group] -= 1

        monkeypatch.setattr(transport, "_http_fetch", physical)
        work = [task(i * 6000000) for i in range(6)]
        pending = asyncio.create_task(fetcher.fetch(work))
        try:
            await asyncio.wait_for(reached.wait(), 3)
            await asyncio.sleep(0)
            assert sum(active.values()) == expected
            assert max(active.values()) <= 2
            assert len(active) == max(1, len(set(groups)))
        finally:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
            release.set()
        assert not sum(active.values()) and not any(pool._active.values())
        results = await asyncio.wait_for(fetcher.fetch(work), 3)
        assert all(not result.errors for result in results)

    asyncio.run(run())


@pytest.mark.parametrize(
    "groups,cooling,expected_peak",
    [
        (["a", "b", "c", "d"], False, 1),
        (["a", "b", "c", "c"], False, 2),
        (["a", "b", "c", "d"], True, 2),
    ],
)
def test_overlapping_history_route_choices_reuse_a_warm_tunnel_if_other_exits_can_fill_slots(
    monkeypatch, groups, cooling, expected_peak
):
    async def run():
        cfg = IngestionConfig(
            proxy_mode="pool",
            proxy_strategy="balanced",
            proxy_routes=[
                {
                    "id": f"r{i}",
                    "url": f"http://127.0.0.1:{31440 + i}",
                    "egress_group": group,
                }
                for i, group in enumerate(groups)
            ],
        )
        pool = ProxyPool()
        monkeypatch.setattr("app.core.proxy_pool.get_proxy_pool", lambda: pool)
        routes = pool.routes(cfg, "binance")
        if cooling:
            pool.health(routes[-1], "binance").retry_at = float("inf")
        transport = TransportLayer(cfg)
        fetcher = HistoricalFetcher(
            BackfillConfig(fetch_global_concurrency=4, history_archive_enabled=False),
            transport,
            cfg,
        )
        fetcher._rate_limit_manager = RateLimitManager()
        active = peak = 0

        select = pool.select_rest

        async def same_route(*args, **kwargs):
            # Reproduce a pair selected while other clients await metadata.
            await select(*args, **kwargs)
            return routes[0]

        async def fetch(req):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0)
            active -= 1
            return []

        monkeypatch.setattr(pool, "select_rest", same_route)
        monkeypatch.setattr(transport, "_http_fetch", fetch)
        results = await asyncio.wait_for(fetcher.fetch([task(0), task(6_000_000)]), 3)
        assert all(not result.errors for result in results)
        assert peak == expected_peak

    asyncio.run(run())


@pytest.mark.anyio
@pytest.mark.parametrize(
    "fast,other,expected",
    [
        # A noisy four-exit trace. The medians differ by more than 3x, but
        # their ordinary response times overlap. Reuse B before reconnecting A.
        (
            [0.56, 0.30, 1.31, 0.25, 0.53, 0.28, 0.23],
            [0.36, 0.55, 1.45, 1.12, 0.56, 2.16, 1.34],
            "b",
        ),
        # A single opposite outlier on each consistently separated route
        # must not undo demotion.
        (
            [0.10, 0.10, 0.11, 0.09, 0.10, 0.10, 1.40],
            [0.42, 0.41, 0.09, 0.39, 0.41, 0.42, 0.40],
            "a",
        ),
    ],
)
async def test_balanced_history_distinguishes_jitter_from_sustained_delay(
    fast, other, expected
):
    cfg = IngestionConfig(
        proxy_mode="pool",
        proxy_strategy="balanced",
        proxy_routes=[
            {"id": group, "url": f"http://127.0.0.1:{31780 + i}", "egress_group": group}
            for i, group in enumerate("ab")
        ],
    )
    pool = ProxyPool()
    a, b = pool.routes(cfg, "binance")
    for route, samples in [(a, fast), (b, other)]:
        for elapsed in samples:
            pool.record(route, "binance", elapsed=elapsed, history=True)
    req = HistoricalRequest(
        "binance", "futures", "/fapi/v1/klines", "BTCUSDT", limit=83
    )
    rule = BinancePlugin._rate_limit_policy().rule_for(req)
    preferred = set()
    pool.begin(a, "binance")
    try:
        choice = await pool.select_rest(
            cfg,
            req,
            rule,
            RateLimitManager(),
            spread_egress=True,
            preferred_groups=preferred,
        )
        assert choice.id == expected
        assert preferred == {"a", expected}
    finally:
        pool.end(a)


@pytest.mark.parametrize(
    "condition", ["cooldown", "slow", "mid_batch", "fastest_cooling"]
)
def test_balanced_history_counts_only_useful_exits_for_single_connection_reuse(
    monkeypatch, condition
):
    async def run():
        cfg = IngestionConfig(
            proxy_mode="pool",
            proxy_strategy="balanced",
            proxy_routes=[
                {"id": g, "url": f"http://127.0.0.1:{31450 + i}", "egress_group": g}
                for i, g in enumerate("abc" if condition == "fastest_cooling" else "ab")
            ],
        )
        pool = ProxyPool()
        monkeypatch.setattr("app.core.proxy_pool.get_proxy_pool", lambda: pool)
        routes = pool.routes(cfg, "binance")
        transport = TransportLayer(cfg)
        fetcher = HistoricalFetcher(
            BackfillConfig(
                fetch_global_concurrency=2,
                fetch_binance_futures_concurrency=2,
                history_archive_enabled=False,
            ),
            transport,
            cfg,
        )
        manager = fetcher._rate_limit_manager = RateLimitManager()
        quota = fetcher._rate_limit_rule(task(), fetcher._historical_request(task()))
        latencies = [0.1, 0.41] if condition == "slow" else [0.1, 0.2, 0.01]
        for route, latency in zip(routes, latencies):
            for _ in range(4):
                pool.record(route, "binance", elapsed=latency, history=True)

        def cool(group):
            manager.record_response(
                scope_rate_limit_rule(quota, group), status_code=429, retry_after=60
            )

        if condition == "cooldown":
            cool("b")
        if condition == "fastest_cooling":
            cool("c")
        preferred = set()
        await pool.select_rest(
            cfg,
            fetcher._historical_request(task()),
            quota,
            manager,
            spread_egress=True,
            preferred_groups=preferred,
        )
        assert preferred == (
            {"a", "b"} if condition in {"fastest_cooling", "mid_batch"} else {"a"}
        )
        active = Counter()
        peak = 0
        calls = []

        async def fetch(req):
            nonlocal peak
            group = req.proxy_route.egress_group
            calls.append(group)
            active[group] += 1
            peak = max(peak, active["a"])
            if condition == "mid_batch" and len(calls) == 1:
                cool("b")
            try:
                await asyncio.sleep(0)
                return []
            finally:
                active[group] -= 1

        monkeypatch.setattr(transport, "_http_fetch", fetch)
        results = await asyncio.wait_for(
            fetcher.fetch([task(i * 6_000_000) for i in range(8)]), 3
        )
        assert len(results) == len(calls) == 8 and not any(
            result.errors for result in results
        )
        assert not any(pool._active.values())
        if condition == "fastest_cooling":
            assert set(calls) == {"a", "b"} and peak == 1
        else:
            assert calls == ["a"] * 8 and peak == 2

    asyncio.run(run())
