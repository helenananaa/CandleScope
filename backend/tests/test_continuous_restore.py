"""One forward run whose market stream can't start leaves the other runs working after a restart."""
import asyncio

import pytest

from app.backtest.errors import BacktestError
from app.data_engine.data_manager.models import DataEvent, DataEventType, SeriesKey, StreamNotReady, StreamStatus
from app.data_engine.interval_resolution import IntervalPurpose, IntervalResolutionError, IntervalResolutionErrorCode
from app.data_engine.storage import klines_repo
from tests.test_continuous_controller import market, open_owner
from tests.test_continuous_provider import spec
from tests.test_continuous_strategy_runtime import wait_row
from tests.test_kline_revision_contract import storage as storage
from tests.test_query_cache_fencing import KEY, SOURCE, START, STEP, _row
from tests.slow_disk import patient_klines_waits

OTHER = SeriesKey("ETHUSDT", "1m")


@pytest.fixture(autouse=True)
def slow_disk(monkeypatch):
    # A creation that gives up on a busy K-line file never reaches the restart under test.
    patient_klines_waits(monkeypatch)


def not_ready():
    return StreamNotReady(KEY, StreamStatus.ERROR, role="requested", error="feed refused")


def no_boundaries():
    return IntervalResolutionError(IntervalResolutionErrorCode.NATIVE_BASIS_UNKNOWN, "no declared bar boundaries",
        exchange=KEY.exchange, market_type=KEY.market_type, interval=KEY.interval, purpose=IntervalPurpose.REALTIME)


async def running(tmp_path, manager, now):
    """Two forward runs that were LIVE when CandleScope closed; returns their ids by symbol."""
    klines_repo.upsert_klines(OTHER.symbol, OTHER.interval,
        [_row(START + i * STEP, 100 + i % 7) for i in range(25)], source=SOURCE)
    owner = await open_owner(tmp_path, manager, now)
    try:
        runs = {}
        for key in (KEY, OTHER):
            accepted = await owner.create(key.symbol, provider=spec(), execution={"account_model": "SPOT_CASH_V1"},
                series=key, mode="HISTORY_LIVE", from_ms=START)
            runs[key.symbol] = accepted["run_id"]
            job = owner.jobs.get(key.symbol)
            initial = await asyncio.wait_for(owner.wait_initial(key.symbol), 10)
            # A preparation that ends without an account says why, not that its run is missing.
            assert initial["run"] is not None, (initial["creation"]["phase"], initial["creation"]["error"])
            await wait_row(owner.store, accepted["run_id"], lambda row: row["phase"] == "LIVE" and row["sequence"] == 20)
            if job is not None:
                await asyncio.wait_for(asyncio.wait({job.task}), 10)
        return runs
    finally:
        await owner.close()


def fail_start(monkeypatch, manager, symbol, start):
    """Only ``symbol``'s stream start is replaced; returns how to let it start again."""
    ensure = manager.bars.ensure_stream

    async def guarded(requested, *args, **kwargs):
        return await (start() if requested == symbol else ensure(requested, *args, **kwargs))

    monkeypatch.setattr(manager.bars, "ensure_stream", guarded)
    return lambda: monkeypatch.setattr(manager.bars, "ensure_stream", ensure)


@pytest.mark.parametrize("broken", [KEY, OTHER], ids=lambda key: key.symbol)
@pytest.mark.parametrize("failure", [not_ready, no_boundaries])
def test_one_stream_that_cannot_start_leaves_the_other_run_working(storage, tmp_path, monkeypatch, broken, failure):
    manager, active, _ = market(storage, monkeypatch)
    now = [START + 20 * STEP]

    async def scenario():
        runs = await running(tmp_path, manager, now)

        async def refuse():
            raise failure()

        recover = fail_start(monkeypatch, manager, broken.symbol, refuse)
        working = OTHER if broken is KEY else KEY
        broken_run, working_run = runs[broken.symbol], runs[working.symbol]
        owner = await open_owner(tmp_path, manager, now)
        try:
            saved = owner.store.load(broken_run)
            result = await owner.restore()
            assert result["started"] == [working_run]
            assert list(result["not_admitted"]) == [broken_run]

            # The run that can't start is visibly stopped with its reason and holds nothing.
            row = owner.store.summary(broken_run)
            assert row["phase"] == "FAILED"
            assert row["error"] == result["not_admitted"][broken_run]
            assert str(failure()) in row["error"]["message"]
            assert owner.store.load(broken_run)["checkpoint"] == saved["checkpoint"]
            assert set(owner.runtime.actors) == {working_run} and not owner.runtime.starts
            assert active == {"strategy:continuous:" + working_run}

            # The other run keeps computing new bars.
            now[0] = START + 25 * STEP
            await manager.event_bus.emit(DataEvent(DataEventType.BAR_CLOSED, working))
            await wait_row(owner.store, working_run, lambda value: value["phase"] == "LIVE" and value["sequence"] == 25)

            # Once its stream starts again, the user's retry continues the same account.
            recover()
            creation = owner.store.creations.describe(broken.symbol)
            await owner.control(broken.symbol, "retry", revision=creation["revision"])
            row = await wait_row(owner.store, broken_run, lambda value: value["phase"] == "LIVE" and value["sequence"] == 25)
            assert row["error"] is None
            fills = saved["checkpoint"]["engine"]["fills"]
            assert fills and owner.store.load(broken_run)["checkpoint"]["engine"]["fills"][:len(fills)] == fills
        finally:
            await owner.close()
            await manager.event_bus.close()
        assert not active

    asyncio.run(scenario())


def test_a_pause_made_while_the_stream_start_fails_is_kept(storage, tmp_path, monkeypatch):
    manager, _, _ = market(storage, monkeypatch)
    now = [START + 20 * STEP]

    async def scenario():
        runs = await running(tmp_path, manager, now)
        owner = await open_owner(tmp_path, manager, now)

        async def paused_meanwhile():
            row = owner.store.summary(runs[KEY.symbol])
            owner.store.stop(row["id"], generation=row["generation"], revision=row["revision"])
            raise not_ready()

        fail_start(monkeypatch, manager, KEY.symbol, paused_meanwhile)
        try:
            result = await owner.restore()
            assert result["started"] == [runs[OTHER.symbol]]
            assert list(result["not_admitted"]) == [runs[KEY.symbol]]
            row = owner.store.summary(runs[KEY.symbol])
            assert row["phase"] == "PAUSED" and row["error"] is None
        finally:
            await owner.close()
            await manager.event_bus.close()

    asyncio.run(scenario())


def test_a_stream_stopped_by_shutdown_is_not_a_failed_run(storage, tmp_path, monkeypatch):
    manager, active, _ = market(storage, monkeypatch)
    now = [START + 20 * STEP]

    async def scenario():
        runs = await running(tmp_path, manager, now)
        owner = await open_owner(tmp_path, manager, now)

        async def closing():
            owner.runtime.closed = True
            raise not_ready()

        fail_start(monkeypatch, manager, KEY.symbol, closing)
        fail_start(monkeypatch, manager, OTHER.symbol, closing)
        try:
            with pytest.raises((StreamNotReady, BacktestError)):
                await owner.restore()
            assert {owner.store.summary(run_id)["phase"] for run_id in runs.values()} == {"LIVE"}
        finally:
            await owner.close()
            await manager.event_bus.close()
        assert not active

    asyncio.run(scenario())


@pytest.mark.parametrize("failure", [not_ready, no_boundaries])
def test_resume_whose_stream_cannot_start_answers_with_the_reason(storage, tmp_path, monkeypatch, failure):
    """The app gets a readable refusal, not a server error, and the run stays paused."""
    from tests.test_continuous_strategy_access import access_setup, create
    manager, service, gate, active, _, _ = access_setup(storage, tmp_path, monkeypatch)

    async def scenario():
        try:
            await gate.start_continuous()
            access, controller = gate.continuous_access(), gate.continuous
            accepted = await create(access)
            await controller.wait_initial("request")
            await wait_row(controller.store, accepted["run_id"], lambda row: row["phase"] == "LIVE")
            status = await access.status(accepted["run_id"])
            paused = await access.control("request", "pause", revision=status["creation"]["revision"],
                expected=status["identity"])
            assert paused["run"]["phase"] == "PAUSED"

            async def refuse():
                raise failure()

            recover = fail_start(monkeypatch, manager, KEY.symbol, refuse)
            status = await access.status(accepted["run_id"])
            with pytest.raises(BacktestError) as refused:
                await access.control("request", "resume", revision=status["creation"]["revision"],
                    expected=status["identity"])
            assert refused.value.code == "CONTINUOUS_START_FAILED"
            assert str(failure()) in refused.value.message
            assert controller.store.summary(accepted["run_id"])["phase"] == "PAUSED"
            assert not controller.runtime.actors and not active

            recover()
            resumed = await access.control("request", "resume", revision=status["creation"]["revision"],
                expected=status["identity"])
            assert resumed["run"]["phase"] in {"CATCHING_UP", "LIVE"}
        finally:
            await gate.shutdown()
            await manager.event_bus.close()
        assert not active

    try:
        asyncio.run(scenario())
    finally:
        service.shutdown()
