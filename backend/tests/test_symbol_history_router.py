"""Chart reads' missing base ranges through the per-symbol planner (ADR-DATA-001 S5)."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from app.data_engine.data_manager import DataManager
from app.data_engine.data_manager.backfill_contracts import (
    RepairOutcome, RepairReportSummary, RepairRequest, RepairWrittenRangeSummary,
)
from app.data_engine.data_manager.models import MissingRange, QueryResult, QuerySource
from app.data_engine.data_manager.symbol_history import router as router_module
from app.data_engine.data_manager.symbol_history.router import HistoryDemandRouter
from app.data_engine.interval_resolution import IntervalRouteKind

MINUTE = 60_000
DAY = 1440 * MINUTE
TARGET = 89 * MINUTE
T0 = 1_764_115_200_000  # on a 2-day piece block
NOW = T0 + 10 * DAY


class FakeResolver:
    def resolve(self, *, exchange, market_type, interval, purpose):
        if interval == "89m":
            return SimpleNamespace(kind=IntervalRouteKind.DERIVED, base_interval="1m")
        if interval == "90s":
            return SimpleNamespace(kind=IntervalRouteKind.DERIVED, base_interval="1s")
        return SimpleNamespace(kind=IntervalRouteKind.NATIVE, base_interval=None)


class FakeCoordinator:
    """Source pieces wait for ``finish``; target requests complete on submission."""

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.outcomes: dict[str, asyncio.Future] = {}
        self.listeners: list = []
        self.released: list[tuple[str, str]] = []
        self.priority_changes: list[tuple[str, str, str, int]] = []

    def update_piece_priority(self, request_id, owner_id, reason, priority):
        self.priority_changes.append((request_id, owner_id, reason, priority))

    async def release_demand(self, request_id, *, owner_id, cancel_if_unobserved=True, reason=""):
        self.released.append((request_id, owner_id))
        return True

    def trigger(self, symbol, interval, start_ms, end_ms, exchange="binance", market_type="spot", **kwargs):
        request_id = f"rq{len(self.calls) + 1}"
        self.calls.append(dict(id=request_id, symbol=symbol, interval=interval, start_ms=start_ms,
                               end_ms=end_ms, exchange=exchange, market_type=market_type, **kwargs))
        if interval == "1m":
            self.outcomes[request_id] = asyncio.get_running_loop().create_future()
        return request_id

    async def wait_for_request(self, request_id):
        return await self.outcomes[request_id]

    def add_demand_listener(self, listener) -> None:
        self.listeners.append(listener)

    def lease(self, request_id) -> str:
        return next(call for call in self.calls if call["id"] == request_id)["metadata"]["demand_owner_id"]

    def pieces(self) -> list[dict]:
        return [call for call in self.calls if call["interval"] == "1m"]

    def targets(self) -> list[dict]:
        return [call for call in self.calls if call["interval"] != "1m"]

    def finish(self, request_id, status="completed", *, written=(), error=None, retryable=False):
        call = next(call for call in self.calls if call["id"] == request_id)
        request = RepairRequest(call["symbol"], "1m", call["start_ms"], call["end_ms"],
                                exchange=call["exchange"], market_type=call["market_type"])
        report = RepairReportSummary(
            status=status, errors=(), error_count=0, reconcile_result=None, fetch_result_count=0,
            fetched_bar_count=0, written_range_count=len(written),
            written_ranges=tuple(RepairWrittenRangeSummary(call["exchange"], call["market_type"], call["symbol"],
                                                           "1m", a, b) for a, b in written), elapsed_ms=1)
        self.outcomes[request_id].set_result(RepairOutcome(request=request, status=status, report=report,
                                                           error=error, retryable=retryable))


def project(*, symbol, target_interval, base_interval, start_ms, end_ms, exchange, market_type):
    return {"interval": target_interval, "start_ms": start_ms - start_ms % TARGET, "end_ms": end_ms - end_ms % TARGET}


def make_router(coordinator, loop):
    return HistoryDemandRouter(coordinator, loop=loop, project_target=project, trigger_target=coordinator.trigger,
                               resolver=FakeResolver(), clock_ms=lambda: NOW)


def read(router, *, start=T0, end=T0 + 3 * DAY - MINUTE, requester="klines_history", metadata=None):
    return router.register(symbol="BTCUSDT", exchange="binance", market_type="futures", target_interval="89m",
                           base_interval="1m", start_ms=start, end_ms=end, reason="initial_history",
                           requester=requester, metadata=metadata or {"demand_owner_id": "pane-1",
                                                                      "demand_scope": "pane-1",
                                                                      "demand_generation": 3})


async def tick(rounds: int = 5) -> None:
    for _ in range(rounds):
        await asyncio.sleep(0)


def test_only_single_base_chart_reads_go_to_the_planner():
    async def run():
        router = make_router(FakeCoordinator(), asyncio.get_running_loop())
        takes = lambda **kw: router.takes(**{"exchange": "binance", "market_type": "futures",  # noqa: E731
                                             "target_interval": "89m", "base_interval": "1m",
                                             "requester": "klines_history", "metadata": {}, **kw})
        assert takes()
        assert takes(requester="klines_history_before") and takes(requester="klines_range")
        assert not takes(requester="query")  # not a chart read: the engine would not reuse stored base
        # Warm-start demand (S5b): the forming bucket's components and the tail rebuild.
        assert takes(requester="warm_start_custom_seed") and takes(requester="warm_start_custom_tail")
        assert takes(target_interval="1m", base_interval="1m")  # native chart shares the same source
        assert not takes(target_interval="1m", base_interval="1m", requester="warm_start_custom_tail")
        assert not takes(base_interval="5m")  # not this interval's history base
        assert not takes(metadata={"required_history_composition": {"policy": "k130"}})
        assert not takes(metadata={"series_identity": {"provider_id": "x"}})
        assert takes(exchange="okx")
        assert not takes(market_type="options")
        # The engine reuses stored base only on 1m-or-wider Binance/OKX bases; elsewhere the
        # served read's target run would fetch the whole base again.
        assert not takes(exchange="binance", market_type="spot", target_interval="90s", base_interval="1s")
        assert not takes(exchange="bybit")
    asyncio.run(run())


def test_a_target_gap_maps_to_the_base_slots_of_its_buckets():
    async def run():
        router = make_router(FakeCoordinator(), asyncio.get_running_loop())
        first, last = 100 * TARGET, 120 * TARGET
        assert router.base_range_of(exchange="binance", market_type="futures", target_interval="89m",
                                    start_ms=first, end_ms=last) == ("1m", first, last + TARGET - MINUTE)
        assert router.base_range_of(exchange="binance", market_type="futures", target_interval="89m",
                                    start_ms=first + MINUTE, end_ms=last) is None  # not a bucket open
        assert router.base_range_of(exchange="binance", market_type="futures", target_interval="1h",
                                    start_ms=0, end_ms=3_600_000) is None  # native
    asyncio.run(run())


@pytest.mark.parametrize("native_first", [True, False])
def test_native_and_three_custom_charts_share_minute_input_and_cancel_independently(native_first):
    async def run():
        coordinator = FakeCoordinator()
        loop = asyncio.get_running_loop()
        router = HistoryDemandRouter(coordinator, loop=loop, project_target=project,
            trigger_target=coordinator.trigger, clock_ms=lambda: NOW)
        intervals = ["1m", "89m", "97m", "101m"]
        if not native_first:
            intervals.reverse()
        for interval in intervals:
            assert router.takes(exchange="binance", market_type="futures", target_interval=interval,
                base_interval="1m", requester="klines_history", metadata={})
            ids = router.register(symbol="BTCUSDT", exchange="binance", market_type="futures",
                target_interval=interval, base_interval="1m", start_ms=T0, end_ms=T0 + 3 * DAY - MINUTE,
                reason="initial_history", requester="klines_history", metadata={"demand_owner_id": interval})
            assert len(ids) == 2
        assert not router.takes(exchange="binance", market_type="futures", target_interval="10007m",
            base_interval="1m", requester="klines_history", metadata={})
        assert len(coordinator.pieces()) == 2
        coordinator.listeners[0]("owner", "97m")
        await tick()
        assert not coordinator.released
        for request_id in ids:
            coordinator.finish(request_id)
        await tick()
        assert {call["interval"] for call in coordinator.targets()} == {"89m", "101m"}
        assert router.snapshot()["served_native"] == 1
        assert router.snapshot()["planners"][0]["demands"] == 0
        await router.close()
    asyncio.run(run())


def test_a_read_is_served_by_source_pieces_and_a_poll_adds_nothing():
    async def run():
        coordinator = FakeCoordinator()
        router = make_router(coordinator, asyncio.get_running_loop())
        ids = read(router)
        pieces = coordinator.pieces()
        assert ids == [call["id"] for call in pieces] and len(ids) == 2
        # Newest piece first, inclusive bounds, the read's urgency, one writer lane (1m).
        assert [(call["start_ms"], call["end_ms"]) for call in pieces] == [
            (T0 + 2 * DAY, T0 + 3 * DAY - MINUTE), (T0, T0 + 2 * DAY - MINUTE)]
        assert {(call["reason"], call["priority"], call["requester"]) for call in pieces} == {
            ("initial_history", 10, "symbol_history")}
        assert all(call["metadata"]["requires_trusted_finality"] for call in pieces)
        # Each piece holds its own lease, so the scheduler can cancel it once no chart wants it.
        leases = {call["metadata"]["demand_owner_id"] for call in pieces}
        assert len(leases) == 2 and all(lease.startswith("symbol_history:binance:futures:BTCUSDT:") for lease in leases)
        assert coordinator.targets() == []

        assert sorted(read(router)) == sorted(ids)  # the chart polls: same pieces, nothing submitted
        assert len(coordinator.calls) == 2
        await router.close()
    asyncio.run(run())


def test_a_read_from_a_storage_thread_gets_the_piece_ids_from_the_loop():
    async def run():
        coordinator = FakeCoordinator()
        loop = asyncio.get_running_loop()
        router = make_router(coordinator, loop)
        ids = await loop.run_in_executor(None, lambda: read(router))
        assert ids == [call["id"] for call in coordinator.pieces()] and len(ids) == 2
        await router.close()
    asyncio.run(run())


def test_a_loop_that_does_not_answer_keeps_the_existing_path(monkeypatch):
    monkeypatch.setattr(router_module, "REGISTER_TIMEOUT_SECONDS", 0.05)
    idle_loop = asyncio.new_event_loop()  # not running while the read waits
    try:
        coordinator = FakeCoordinator()
        router = make_router(coordinator, idle_loop)
        assert read(router) is None
        assert router.metrics["fallbacks"] == 1
        # The existing path has the range now: the late callback registers nothing.
        idle_loop.run_until_complete(asyncio.sleep(0))
        assert coordinator.calls == [] and router.snapshot()["planners"] == []
    finally:
        idle_loop.close()


def test_chart_promotes_shared_tail_then_release_restores_priority_without_another_submission():
    async def run():
        coordinator = FakeCoordinator()
        router = make_router(coordinator, asyncio.get_running_loop())
        [tail] = router.register(symbol="BTCUSDT", exchange="binance", market_type="futures",
            target_interval="89m", base_interval="1m", start_ms=T0 + 2 * DAY, end_ms=T0 + 3 * DAY - MINUTE,
            reason="tail_gap", requester="warm_start_custom_tail", metadata={})
        for _ in range(3):
            assert read(router)[0] == tail
        assert len(coordinator.pieces()) == 2
        coordinator.listeners[0]("scope", "pane-1", 4)
        await tick()
        assert coordinator.priority_changes == [
            (tail, coordinator.lease(tail), "initial_history", 10),
            (tail, coordinator.lease(tail), "tail_gap", 25),
        ]
        assert all(rid != tail for rid, _ in coordinator.released)
        await router.close()
    asyncio.run(run())


def test_a_read_with_nothing_to_plan_keeps_the_existing_path():
    async def run():
        coordinator = FakeCoordinator()
        router = make_router(coordinator, asyncio.get_running_loop())
        # Only the forming slot: it belongs to the live stream, not the planner.
        assert read(router, start=NOW, end=NOW + MINUTE) is None
        assert coordinator.calls == [] and router.snapshot()["planners"][0]["demands"] == 0
        await router.close()
    asyncio.run(run())


def test_a_served_read_derives_its_target_window_once_as_a_chart_read():
    async def run():
        coordinator = FakeCoordinator()
        router = make_router(coordinator, asyncio.get_running_loop())
        first, second = read(router)
        coordinator.finish(first)
        await tick()
        assert coordinator.targets() == []  # one piece still running: not settled
        coordinator.finish(second)
        await tick()
        [target] = coordinator.targets()
        assert target["interval"] == "89m" and target["requester"] == "klines_history"
        assert (target["start_ms"], target["end_ms"]) == (T0 - T0 % TARGET, (T0 + 3 * DAY - MINUTE)
                                                          - (T0 + 3 * DAY - MINUTE) % TARGET)
        assert (target["reason"], target["priority"]) == ("initial_history", 10)
        metadata = target["metadata"]
        assert metadata["symbol_history_served"] == "derive"
        assert metadata["derived_from"] == "1m" and metadata["requires_trusted_finality"] is True
        assert metadata["base_missing_range"] == {"start_ms": T0, "end_ms": T0 + 3 * DAY - MINUTE}
        assert (metadata["demand_owner_id"], metadata["demand_scope"], metadata["demand_generation"]) == (
            "pane-1", "pane-1", 3)
        assert router.metrics["served_derive"] == 1
        # Served: the planner forgot it; nothing more is derived or fetched.
        assert router.snapshot()["planners"][0]["demands"] == 0
        await tick()
        assert len(coordinator.calls) == 3
        await router.close()
    asyncio.run(run())


def test_cold_read_derives_only_the_newly_complete_suffix_including_cross_piece_buckets():
    async def run():
        coordinator = FakeCoordinator()
        router = make_router(coordinator, asyncio.get_running_loop())
        end = NOW - NOW % TARGET
        start = end - 129 * TARGET
        ids = read(router, start=start, end=end - MINUTE)
        assert len(ids) >= 4
        stop = end
        for request_id, piece in zip(ids, coordinator.pieces()):
            coordinator.finish(request_id)
            await tick()
            first = piece["start_ms"] + (-piece["start_ms"]) % TARGET
            request = coordinator.targets()[-1]
            assert (request["start_ms"], request["end_ms"]) == (first, stop - TARGET)
            metadata = request["metadata"]
            assert metadata["base_missing_range"] == {"start_ms": first, "end_ms": stop - MINUTE}
            assert metadata["demand_generation"] == 3 and metadata["requires_trusted_finality"]
            stop = first
            if stop > start:
                assert read(router, start=start, end=end - MINUTE)
        assert stop == start and len(coordinator.targets()) == len(ids)
        assert router.snapshot()["planners"][0]["demands"] == 0
        await router.close()
    asyncio.run(run())


@pytest.mark.parametrize("verified", [True, False])
def test_first_verified_page_serves_complete_buckets_while_older_pages_are_blocked(verified):
    from app.data_engine.data_manager.backfill_coordinator import BackfillCoordinator

    async def run():
        loop = asyncio.get_running_loop()
        coordinator = BackfillCoordinator(storage=SimpleNamespace(), bars_backfilled=None,
            emit_event=None, loop=loop, chunk_bars=300, max_concurrency=1)
        targets = []
        router = HistoryDemandRouter(coordinator, loop=loop, project_target=project,
            trigger_target=lambda *args, **kw: targets.append((args[2], args[3], kw["metadata"])),
            resolver=FakeResolver(), clock_ms=lambda: NOW)
        end = NOW - NOW % TARGET
        start = end - 16 * TARGET
        older, release = asyncio.Event(), asyncio.Event()

        async def execute(req):
            if req.end_ms != end - MINUTE:
                older.set()
                await release.wait()
            return RepairOutcome(req, "completed", verified_contiguous=verified,
                                 remaining_missing_bars=0 if verified else 1)

        coordinator._scheduler._execute = execute
        try:
            [handle] = read(router, start=start, end=end - MINUTE)
            await asyncio.wait_for(older.wait(), 2)
            await tick()
            if verified:
                # 1,424 source rows split into 224 newest + four pages of 300.
                # Only two whole 89m bars belong to the first page.
                assert [(a, b) for a, b, _ in targets] == [(end - 2 * TARGET, end - TARGET)]
                assert targets[0][2]["requires_trusted_finality"]
                assert targets[0][2]["demand_generation"] == 3
            else:
                assert not targets
            release.set()
            await asyncio.wait_for(coordinator.wait_for_request(handle), 3)
            await tick()
            if verified:
                assert [(a, b) for a, b, _ in targets[1:]] == [(start, end - 3 * TARGET)]
        finally:
            release.set()
            await router.close()
            await coordinator.shutdown()
    asyncio.run(run())


def test_newest_page_hint_cannot_outlive_its_chart_generation_or_settle_a_warm_tail():
    async def run():
        coordinator = FakeCoordinator()
        router = make_router(coordinator, asyncio.get_running_loop())
        end = NOW - NOW % TARGET
        start = end - 16 * TARGET
        [tail] = router.register(symbol="BTCUSDT", exchange="binance", market_type="futures",
            target_interval="89m", base_interval="1m", start_ms=start, end_ms=end - MINUTE,
            reason="tail_gap", requester="warm_start_custom_tail", metadata={})
        assert read(router, start=start, end=end - MINUTE) == [tail]
        page = SimpleNamespace(**{**coordinator.pieces()[0], "start_ms": end - 224 * MINUTE})
        coordinator.listeners[0]("source_page", page)
        coordinator.listeners[0]("scope", "pane-1", 4)
        await tick()
        assert not coordinator.targets() and not coordinator.released
        coordinator.finish(tail)
        await tick()
        [repair] = coordinator.targets()
        assert repair["requester"] == "warm_start_custom_tail"
        assert (repair["start_ms"], repair["end_ms"]) == (start, end - TARGET)
        await router.close()
    asyncio.run(run())


def test_progress_waits_for_the_right_edge_and_hands_back_only_the_unserved_prefix():
    async def run():
        coordinator = FakeCoordinator()
        router = make_router(coordinator, asyncio.get_running_loop())
        end = NOW - NOW % TARGET
        start = end - 90 * TARGET
        ids = read(router, start=start, end=end - MINUTE)
        assert len(ids) == 3
        coordinator.finish(ids[1])
        await tick()
        assert coordinator.targets() == []
        coordinator.finish(ids[0])
        await tick()
        [tail] = coordinator.targets()
        assert tail["end_ms"] == end - TARGET
        assert tail["start_ms"] > start
        coordinator.finish(ids[2], "failed", error="timeout")
        await tick()
        _, prefix = coordinator.targets()
        assert prefix["metadata"]["symbol_history_served"] == "fetch_handed_back"
        assert (prefix["start_ms"], prefix["end_ms"]) == (start, tail["start_ms"] - TARGET)
        await router.close()
    asyncio.run(run())


def test_progress_stops_at_generation_change():
    async def run():
        coordinator = FakeCoordinator()
        router = make_router(coordinator, asyncio.get_running_loop())
        end = NOW - NOW % TARGET
        ids = read(router, start=end - 90 * TARGET, end=end - MINUTE)
        coordinator.finish(ids[0])
        await tick()
        assert len(coordinator.targets()) == 1
        coordinator.listeners[0]("scope", "pane-1", 4)
        for request_id in ids[1:]:
            coordinator.finish(request_id)
        await tick()
        assert len(coordinator.targets()) == 1
        assert router.snapshot()["planners"] == [] or not router.snapshot()["planners"][0]["demands"]
        await router.close()
    asyncio.run(run())


def test_later_pieces_and_early_derivation_keep_original_deletion_permission(monkeypatch):
    monkeypatch.setattr(router_module, "MAX_SUBMITTED_PIECES", 1)
    async def run():
        coordinator = FakeCoordinator()
        coordinator.acquisition_floor = lambda: 10
        router = make_router(coordinator, asyncio.get_running_loop())
        end = NOW - NOW % TARGET
        start = end - 90 * TARGET
        [first] = read(router, start=start, end=end - MINUTE)
        coordinator.acquisition_floor = lambda: 99
        assert read(router, start=start, end=end - MINUTE) == [first]
        for i in range(3):
            coordinator.finish(coordinator.pieces()[i]["id"])
            await tick()
        assert len(coordinator.targets()) == 3
        assert {call["metadata"]["acquisition_revision"] for call in coordinator.calls} == {10}
        await router.close()
    asyncio.run(run())


def test_a_failed_piece_is_fetched_by_the_existing_target_path_once_the_read_settles():
    async def run():
        coordinator = FakeCoordinator()
        router = make_router(coordinator, asyncio.get_running_loop())
        first, second = read(router)
        coordinator.finish(first, "failed", error="rest timeout",
                           written=[(T0 + 2 * DAY, T0 + 2 * DAY + 99 * MINUTE)])
        await tick()
        assert coordinator.targets() == []
        coordinator.finish(second)
        await tick()
        [target] = coordinator.targets()
        assert target["metadata"]["symbol_history_served"] == "fetch_handed_back"
        assert target["requester"] == "klines_history"  # the engine reuses the stored base slots
        assert target["metadata"]["base_missing_range"] == {"start_ms": T0, "end_ms": T0 + 3 * DAY - MINUTE}
        assert router.metrics["served_with_fetch"] == 1
        # Handed-back slots are not planned again while the existing path has them.
        assert read(router) is None
        await router.close()
    asyncio.run(run())


def test_a_newer_scope_generation_releases_the_read_so_nothing_is_derived():
    async def run():
        coordinator = FakeCoordinator()
        router = make_router(coordinator, asyncio.get_running_loop())
        first, second = read(router)
        [listener] = coordinator.listeners
        listener("scope", "pane-1", 4)
        await tick()
        # Nothing wants the pieces: their own leases go, so the scheduler may cancel them.
        assert sorted(coordinator.released) == [(first, coordinator.lease(first)), (second, coordinator.lease(second))]
        coordinator.finish(first)
        coordinator.finish(second)
        await tick()
        assert coordinator.targets() == []
        assert router.snapshot()["planners"][0]["demands"] == 0
        read(router, start=T0 + 5 * DAY, end=T0 + 5 * DAY + 59 * MINUTE,
             metadata={"demand_owner_id": "pane-2"})
        assert [planner["demands"] for planner in router.snapshot()["planners"]] == [1]
        await router.close()
    asyncio.run(run())


def test_a_revoked_owner_releases_its_reads():
    async def run():
        coordinator = FakeCoordinator()
        router = make_router(coordinator, asyncio.get_running_loop())
        first, second = read(router)
        read(router, start=T0 + 2 * DAY, end=T0 + 2 * DAY + 59 * MINUTE, metadata={"demand_owner_id": "pane-2"})
        coordinator.listeners[0]("owner", "pane-1")
        await tick()
        # pane-2 still wants part of the newest piece: only the older piece is released.
        assert coordinator.released == [(second, coordinator.lease(second))]
        coordinator.finish(first)
        coordinator.finish(second)
        await tick()
        [target] = coordinator.targets()  # only pane-2's read is served
        assert target["metadata"]["demand_owner_id"] == "pane-2"
        await router.close()
    asyncio.run(run())


# DataManager ------------------------------------------------------------------


class StubRouter:
    def __init__(self, ids):
        self.ids = ids
        self.registered: list[dict] = []

    def takes(self, **kwargs):
        return kwargs["requester"] == "klines_history" and kwargs["base_interval"] == "15m"

    def register(self, **kwargs):
        self.registered.append(kwargs)
        return self.ids

    def base_range_of(self, *, exchange, market_type, target_interval, start_ms, end_ms):
        return ("15m", start_ms, end_ms + 1_800_000) if target_interval == "45m" else None


def derived_result():
    return QueryResult(
        bars=[], symbol="BTCUSDT", interval="45m", exchange="binance", market_type="spot",
        source=QuerySource.EMPTY,
        missing_ranges=[MissingRange(symbol="BTCUSDT", interval="15m", start_ms=900_000, end_ms=1_800_000,
                                     exchange="binance", market_type="spot", reason="query_interior_gap")],
        metadata={"derived_from": "15m"},
    )


@pytest.mark.parametrize("ids, expect_trigger", [(["rq-piece-1", "rq-piece-2"], False), (None, True)])
def test_data_manager_returns_planner_piece_ids_or_keeps_the_existing_path(ids, expect_trigger):
    calls: list[tuple] = []
    dm = DataManager()
    dm.set_backfill_trigger(lambda *args, **kwargs: calls.append((args, kwargs)) or "rq-target")
    dm.set_backfill_suppression_lookup(lambda *args: None)
    router = StubRouter(ids)
    dm.set_history_router(router)

    result = dm._submit_missing_ranges(derived_result(), reason="initial_history", requester="klines_history",
                                       backfill_metadata={"demand_owner_id": "pane-1"})

    [registered] = router.registered
    assert (registered["target_interval"], registered["base_interval"]) == ("45m", "15m")
    assert (registered["start_ms"], registered["end_ms"]) == (900_000, 1_800_000)
    assert registered["metadata"] == {"demand_owner_id": "pane-1", "query_reason": "query_interior_gap"}
    assert result.backfill_triggered is True
    if expect_trigger:
        assert result.metadata["backfill_request_ids"] == ["rq-target"]
        assert calls[0][0][1] == "45m"
    else:
        assert result.metadata["backfill_request_ids"] == ["rq-piece-1", "rq-piece-2"]
        assert calls == []


def mixed_target_result(*, mixed_target_repair=True):
    # mixed_query on a cold store: the closed target buckets themselves, on the target interval.
    return QueryResult(
        bars=[], symbol="BTCUSDT", interval="45m", exchange="binance", market_type="spot",
        source=QuerySource.EMPTY,
        missing_ranges=[MissingRange(symbol="BTCUSDT", interval="45m", start_ms=2_700_000, end_ms=8_100_000,
                                     exchange="binance", market_type="spot", reason="query_empty")],
        metadata={"derived_from": "mixed", **({"mixed_target_repair": True} if mixed_target_repair else {})},
    )


@pytest.mark.parametrize("mixed_target_repair", [True, False])
def test_data_manager_plans_a_cold_mixed_read_s_target_gap_as_its_base_slots(mixed_target_repair):
    calls: list[tuple] = []
    dm = DataManager()
    dm.set_backfill_trigger(lambda *args, **kwargs: calls.append((args, kwargs)) or "rq-target")
    dm.set_backfill_suppression_lookup(lambda *args: None)
    router = StubRouter(["rq-piece-1"])
    dm.set_history_router(router)

    result = dm._submit_missing_ranges(mixed_target_result(mixed_target_repair=mixed_target_repair),
                                       reason="visible_range_gap", requester="klines_history",
                                       backfill_metadata={"demand_owner_id": "pane-1"})

    if not mixed_target_repair:  # any other target-interval gap keeps its own repair
        assert router.registered == [] and calls[0][0][1:4] == ("45m", 2_700_000, 8_100_000)
        return
    # The existing repair would fetch the 15m base of these 45m buckets itself; the planner
    # fetches it as pieces instead, through the last 15m slot of the last bucket.
    [registered] = router.registered
    assert (registered["target_interval"], registered["base_interval"]) == ("45m", "15m")
    assert (registered["start_ms"], registered["end_ms"]) == (2_700_000, 9_900_000)
    assert registered["metadata"] == {"demand_owner_id": "pane-1", "query_reason": "query_empty"}
    assert calls == [] and result.metadata["backfill_request_ids"] == ["rq-piece-1"]


def test_data_manager_keeps_other_requesters_on_the_existing_path():
    calls: list[tuple] = []
    dm = DataManager()
    dm.set_backfill_trigger(lambda *args, **kwargs: calls.append((args, kwargs)) or "rq-target")
    dm.set_backfill_suppression_lookup(lambda *args: None)
    router = StubRouter(["rq-piece-1"])
    dm.set_history_router(router)

    dm._submit_missing_ranges(derived_result(), reason="tail_gap", requester="query")

    assert router.registered == [] and len(calls) == 1


def test_data_manager_builds_the_router_on_the_coordinator():
    async def run():
        dm = DataManager()
        coordinator = FakeCoordinator()
        router = dm.enable_history_planner(coordinator, loop=asyncio.get_running_loop())
        assert dm.get_history_router() is router
        assert coordinator.listeners == [router.on_demand_event]
        await router.close()
    asyncio.run(run())


def test_verifier_and_bounded_read_join_the_same_planner_and_keep_disjoint_gaps():
    from app.api.v1.klines import _submit_verification_repairs

    async def run():
        dm = DataManager()
        coordinator = FakeCoordinator()
        router = make_router(coordinator, asyncio.get_running_loop())
        dm.set_history_router(router)
        dm.set_backfill_trigger(coordinator.trigger)
        dm.set_backfill_suppression_lookup(lambda *args, **kwargs: None)
        owner = {"demand_owner_id": "http", "demand_scope": "chart", "demand_generation": 5}
        stop = NOW - NOW % TARGET
        first = stop - 95 * TARGET
        try:
            read_ids = read(router, start=stop - 20 * TARGET, end=stop - MINUTE, metadata=owner)
            gaps = [dict(symbol="BTCUSDT", interval="89m", exchange="binance", market_type="futures",
                         start_ms=lo, end_ms=hi - TARGET)
                    for lo, hi in [(first, first + 20 * TARGET), (stop - 60 * TARGET, stop - 20 * TARGET)]]
            submitted, ids, excluded = _submit_verification_repairs(
                dm, gaps, reason="initial_history", requester="klines_history", demand_metadata=owner)
            assert submitted == 2 and ids and not excluded
            assert set(ids).isdisjoint(read_ids) and not coordinator.targets()
            assert router.snapshot()["planners"][0]["demands"] == 3
            for request_id in [*read_ids, *ids]:
                coordinator.finish(request_id)
            await tick()
            actual = [t for call in coordinator.targets()
                      for t in range(call["start_ms"], call["end_ms"] + 1, TARGET)]
            assert sorted(actual) == [*range(first, first + 20 * TARGET, TARGET), *range(stop - 60 * TARGET, stop, TARGET)]
            assert router.snapshot()["planners"][0]["demands"] == 0
        finally:
            await router.close()
            await dm.shutdown()
    asyncio.run(run())


def test_left_page_only_polls_materialized_rows_while_its_own_source_pieces_are_active(monkeypatch):
    async def run():
        coordinator = FakeCoordinator()
        dm = DataManager()
        router = make_router(coordinator, asyncio.get_running_loop())
        dm._history_router = router
        end = NOW - NOW % TARGET
        owner = dict(demand_scope="pane-1", demand_generation=3, demand_owner_id="pane-1")
        ids = read(router, start=end - 109 * TARGET, end=end - MINUTE,
                   requester="klines_history_before", metadata=owner)
        calls = []

        def query(*args, **kwargs):
            calls.append(kwargs.get("_materialized_only", False))
            return QueryResult(bars=[], symbol="BTCUSDT", interval="89m", exchange="binance",
                               market_type="futures", source=QuerySource.EMPTY)
        monkeypatch.setattr(dm.query_engine, "query_before", query)

        def poll(before=end, auto_backfill=False):
            dm.query_before("BTCUSDT", "89m", before, 109, market_type="futures",
                            backfill_requester="klines_history_before", auto_backfill=auto_backfill,
                            backfill_metadata=owner)
        try:
            poll(auto_backfill=None)
            poll()
            poll(before=end - 109 * TARGET)
            for request_id in ids:
                coordinator.finish(request_id)
            await tick()
            poll()
            assert calls == [False, True, False, False]
        finally:
            await router.close()
            await dm.shutdown()
    asyncio.run(run())


def test_polls_reuse_committed_targets_only_for_the_same_active_chart_generation():
    async def run():
        coordinator = FakeCoordinator()
        router = make_router(coordinator, asyncio.get_running_loop())
        end = NOW - NOW % TARGET
        ids = read(router, start=end - 90 * TARGET, end=end - MINUTE)
        owner = dict(demand_scope="pane-1", demand_generation=3)
        def poll(interval="89m", symbol="BTCUSDT", start=end - 100 * TARGET, stop=end - TARGET, **changes):
            return router.pending_read(symbol, interval, "binance", "futures", start, stop, {**owner, **changes})
        assert poll()
        assert not poll(stop=end - 91 * TARGET)
        assert poll(stop=end - 90 * TARGET)
        assert not poll(start=None)
        assert not poll(bounded_history_batch_contract="separate-contract")
        assert not poll(required_history_composition="separate-composition")
        assert not poll(demand_generation=4)
        assert not poll(demand_scope="pane-2")
        assert not poll(symbol="ETHUSDT") and not poll(interval="97m")
        assert not poll(stop=end)
        for request_id in ids:
            coordinator.finish(request_id)
        await tick()
        assert not poll()
        await router.close()
    asyncio.run(run())
