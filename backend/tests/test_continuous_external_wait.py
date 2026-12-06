"""A forward run of an external model waits while its model can't be called, then continues.

Real controller, financial SQLite, connection store and model client; only the public
market transport is replaced. A restart closes every owner and opens the profile again.
"""
import asyncio
from contextlib import asynccontextmanager
import json
import threading
from types import SimpleNamespace

import pytest

from app.backtest import continuous_runtime as runtime_module
from app.backtest.continuous_controller import ContinuousStrategyController
from app.backtest.continuous_provider import ContinuousProviderFactory
from app.backtest.continuous_results import KINDS
from app.backtest.continuous_waits import (
    CONNECTION_REVOKED, CONNECTIONS_OFF, MODEL_NOT_CONNECTED, NO_FREE_SLOT, waiting_code, waiting_error,
)
from app.backtest.errors import BacktestError
from app.backtest.service import BacktestService
from app.core.bounded_executor import ExecutorBusyError
from app.data_engine.data_manager import continuous_strategy as access_module
from app.data_engine.data_manager.continuous_strategy import ContinuousStrategyAccess
from tests.test_backtest_control_plane import _settings
from tests.test_continuous_controller import creation_phase, market
from tests.test_continuous_external import Model, editor
from tests.test_continuous_provider import spec
from tests.test_external_provider_contracts import manifest
from tests.test_kline_revision_contract import storage as storage
from tests.test_query_cache_fencing import KEY, START, STEP

MARKET = {"exchange": KEY.exchange, "market_type": KEY.market_type, "symbol": KEY.symbol, "interval": KEY.interval}
ACCOUNT = {"account_model": "SPOT_CASH_V1"}


class Profile:
    """One data folder across restarts, with connections on or off for each start."""

    def __init__(self, tmp_path, storage, monkeypatch):
        self.path = tmp_path
        self.manager, self.active, self.calls = market(storage, monkeypatch, count=25)
        self.now = [START + 10 * STEP]
        self.connection = None
        self.revision = None

    @asynccontextmanager
    async def start(self, *, on, restore=True, capacity=2):
        service = BacktestService.start(_settings(self.path, BACKTEST_EXTERNAL_PROVIDER_ENABLED="1" if on else "0"), now_ms=1)
        owner = None
        try:
            if on:
                service.external.start()  # Ends every earlier client lease, as the runtime does.
            if self.revision is None:
                self.revision = str(service.create_strategy_revision(
                    {"name": "model", "language": "EXTERNAL_PROVIDER", "source_text": manifest()})["revision_id"])
                self.connection = service.external.create_forward(revision_id=self.revision, market=MARKET)
            owner = await ContinuousStrategyController.open(
                self.path / "continuous.db", self.manager, clock_ms=lambda: self.now[0], max_active_runs=capacity,
                provider_factory=ContinuousProviderFactory(scratch_root=self.path, external=service.external))
            started = SimpleNamespace(service=service, control=service.external, owner=owner, store=owner.store,
                                      result=await owner.restore() if restore else None)
            yield started
        finally:
            if owner is not None:
                await owner.close()
            service.shutdown()

    def model(self, start):
        return Model(start.control, self.connection)

    async def create(self, start, key="request", *, mode="HISTORY_LIVE", live=True):
        creation = await start.owner.create(
            key, provider=editor(self.revision, self.connection["connection_id"]), execution=ACCOUNT, series=KEY,
            mode=mode, warmup_bars=3, **({"from_ms": START} if mode == "HISTORY_LIVE" else {}))
        if live:
            await settled(start.store, creation["run_id"], lambda row: row["phase"] == "LIVE")
        return creation["run_id"]


async def settled(store, run_id, predicate):
    """The first committed row of ``run_id`` that matches, also before it exists."""
    async with asyncio.timeout(15):
        while True:
            try:
                row = store.summary(run_id)
            except BacktestError as failure:
                if failure.code != "CONTINUOUS_RUN_NOT_FOUND":
                    raise
            else:
                if predicate(row):
                    return row
            await asyncio.sleep(0.02)


async def preparation(store, predicate, key="request"):
    async with asyncio.timeout(15):
        while True:
            row = store.creations.describe(key)
            if predicate(row):
                return row
            await asyncio.sleep(0.02)


async def control(start, action, key="request"):
    row = start.store.creations.describe(key)
    return await start.owner.control(key, action, revision=row["revision"])


def account(store, run_id):
    engine = store.load(run_id)["checkpoint"]["engine"]
    return {kind: engine["account"]["journal"] if kind == "ledger" else engine.get(kind, []) for kind in KINDS}


@pytest.fixture
def profile(tmp_path, storage, monkeypatch):
    return Profile(tmp_path, storage, monkeypatch)


def run(scenario):
    asyncio.run(scenario())


@pytest.mark.parametrize("mode", ["HISTORY_LIVE", "LIVE_ONLY"])
def test_a_run_waits_while_connections_are_off_and_then_equals_an_uninterrupted_run(
        profile, storage, tmp_path_factory, monkeypatch, mode):
    async def scenario():
        async with profile.start(on=True, restore=False) as start:
            with profile.model(start):
                run_id = await profile.create(start, mode=mode)
                # A second bar proves that the checkpoint the run continues from is not its first.
                profile.now[0] = START + 12 * STEP
                start.owner.runtime.actors[run_id].wake.set()
                before = await settled(start.store, run_id, lambda row: row["phase"] == "LIVE"
                                       and row["event_time_ms"] == START + 12 * STEP - 1)
        saved = None
        async with profile.start(on=False) as start:
            row = start.store.summary(run_id)
            assert start.result["waiting"] == {run_id: CONNECTIONS_OFF} and start.result["started"] == []
            assert (row["phase"], row["error"]) == ("PAUSED", waiting_error(CONNECTIONS_OFF))
            assert "Markets → Settings → AI MCP" in row["error"]["message"]
            assert (row["sequence"], row["generation"]) == (before["sequence"], before["generation"])
            # Nothing runs for it: no stream, no slot, no model session.
            assert not profile.active and not start.owner.runtime.actors and not start.owner.runtime.waits.watched
            saved = start.store.load(run_id)["checkpoint"]
        async with profile.start(on=False) as start:
            # A second start with connections off changes nothing.
            assert start.store.summary(run_id) == row
        profile.now[0] = START + 20 * STEP
        async with profile.start(on=True) as start:
            # Connections are on, and the model program is not connected yet.
            assert start.result["waiting"] == {run_id: MODEL_NOT_CONNECTED} and not profile.active
            row = start.store.summary(run_id)
            assert (row["phase"], row["error"]) == ("PAUSED", waiting_error(MODEL_NOT_CONNECTED))
            assert start.store.load(run_id)["checkpoint"] == saved
            with profile.model(start) as model:
                row = await settled(start.store, run_id, lambda row: row["phase"] == "LIVE"
                                    and row["event_time_ms"] == START + 20 * STEP - 1)
                assert row["error"] is None and row["generation"] == before["generation"] + 1
                # It continues from its checkpoint: the model is prepared once and no bar repeats.
                assert [call for _id, call in model.calls].count("prepare") == 0
                assert len([call for _id, call in model.calls if call in ("warmup", "step")]) == 8
                assert profile.active and not start.owner.runtime.waits.watched
                continued = account(start.store, run_id)
                assert continued["fills"] and continued["ledger"]
                await control(start, "cancel")
        # The same bars, run without any restart.
        profile.now[0] = START + 10 * STEP
        async with profile.start(on=True) as start:
            with profile.model(start):
                other = await profile.create(start, "uninterrupted", mode=mode)
                profile.now[0] = START + 12 * STEP
                start.owner.runtime.actors[other].wake.set()
                await settled(start.store, other, lambda row: row["event_time_ms"] == START + 12 * STEP - 1)
                profile.now[0] = START + 20 * STEP
                start.owner.runtime.actors[other].wake.set()
                await settled(start.store, other, lambda row: row["event_time_ms"] == START + 20 * STEP - 1)
                uninterrupted = account(start.store, other)
                assert json.dumps(uninterrupted, sort_keys=True, default=str).replace(other, run_id) == json.dumps(
                    continued, sort_keys=True, default=str)
    run(scenario)


def test_an_ordinary_restart_waits_for_the_model_program_instead_of_timing_out(profile):
    async def scenario():
        async with profile.start(on=True, restore=False) as start:
            with profile.model(start):
                run_id = await profile.create(start)
        profile.now[0] = START + 15 * STEP
        async with profile.start(on=True) as start:
            assert start.result["waiting"] == {run_id: MODEL_NOT_CONNECTED}
            await asyncio.sleep(2.2)  # Longer than one model call may take.
            assert waiting_code(start.store.summary(run_id)) == MODEL_NOT_CONNECTED
            with profile.model(start):
                await settled(start.store, run_id, lambda row: row["phase"] == "LIVE"
                              and row["event_time_ms"] == START + 15 * STEP - 1)
        async with profile.start(on=True, restore=False) as start:
            with profile.model(start):
                # A model program that is already connected starts its run at once.
                assert (await start.owner.restore())["started"] == [run_id]
                await settled(start.store, run_id, lambda row: row["phase"] == "LIVE")
    run(scenario)


@pytest.mark.parametrize("on", [False, True])
def test_pause_while_waiting_is_the_users_own_pause(profile, on):
    async def scenario():
        async with profile.start(on=True, restore=False) as start:
            with profile.model(start):
                run_id = await profile.create(start)
        async with profile.start(on=on) as start:
            assert waiting_code(start.store.summary(run_id)) == (MODEL_NOT_CONNECTED if on else CONNECTIONS_OFF)
            await control(start, "pause")
            row = start.store.summary(run_id)
            assert (row["phase"], row["error"]) == ("PAUSED", None) and not start.owner.runtime.waits.watched
            await control(start, "pause")  # Already the user's own pause.
            assert start.store.summary(run_id) == row
        async with profile.start(on=True) as start:
            assert start.result["started"] == [] and start.result["waiting"] == {}
            with profile.model(start):
                await asyncio.sleep(0.3)
                assert start.store.summary(run_id) == row
                await control(start, "resume")
                await settled(start.store, run_id, lambda row: row["phase"] == "LIVE")
    run(scenario)


@pytest.mark.parametrize("on", [False, True])
def test_cancel_while_waiting_ends_the_run(profile, on):
    async def scenario():
        async with profile.start(on=True, restore=False) as start:
            with profile.model(start):
                run_id = await profile.create(start)
                saved = account(start.store, run_id)
        async with profile.start(on=on) as start:
            await control(start, "cancel")
            row = start.store.summary(run_id)
            assert row["phase"] == "CANCELLED" and not start.owner.runtime.waits.watched
        async with profile.start(on=True) as start:
            with profile.model(start):
                await asyncio.sleep(0.3)
                assert start.store.summary(run_id) == row and account(start.store, run_id) == saved
                assert start.result["started"] == [] and start.result["waiting"] == {}
    run(scenario)


def test_resume_and_retry_wait_too_while_the_model_cannot_be_called(profile):
    async def scenario():
        async with profile.start(on=True, restore=False) as start:
            with profile.model(start):
                run_id = await profile.create(start)
            # The model program is gone in the middle of the run: that is still a failure.
            profile.now[0] = START + 12 * STEP
            start.owner.runtime.actors[run_id].wake.set()
            failed = await settled(start.store, run_id, lambda row: row["phase"] == "FAILED")
            assert failed["error"]["code"] == "PROVIDER_TIMEOUT"
        async with profile.start(on=False) as start:
            assert start.store.summary(run_id) == failed and start.result["waiting"] == {}
            await control(start, "retry")
            assert start.store.summary(run_id)["error"] == waiting_error(CONNECTIONS_OFF)
            await control(start, "resume")
            assert start.store.summary(run_id)["error"] == waiting_error(CONNECTIONS_OFF)
        async with profile.start(on=True) as start:
            await control(start, "resume")
            assert start.store.summary(run_id)["error"] == waiting_error(MODEL_NOT_CONNECTED)
            with profile.model(start):
                await settled(start.store, run_id, lambda row: row["phase"] == "LIVE"
                              and row["event_time_ms"] == START + 12 * STEP - 1)
    run(scenario)


def test_revoking_a_connection_cancels_its_runs_and_they_never_wait(profile):
    async def scenario():
        async with profile.start(on=True, restore=False) as start:
            with profile.model(start):
                run_id = await profile.create(start)
            start.service.revoke_external_connection(profile.connection["connection_id"])
            assert await start.owner.cancel_external(profile.connection["connection_id"]) == [run_id]
            row = start.store.summary(run_id)
            assert row["phase"] == "CANCELLED"
        for on in (False, True):
            async with profile.start(on=on) as start:
                assert start.store.summary(run_id) == row
                assert start.result["waiting"] == {} and start.result["cancelled"] == []
    run(scenario)


def test_revoking_a_connection_cancels_the_run_that_waits_for_its_model(profile):
    async def scenario():
        async with profile.start(on=True, restore=False) as start:
            with profile.model(start):
                run_id = await profile.create(start)
        async with profile.start(on=True) as start:
            assert waiting_code(start.store.summary(run_id)) == MODEL_NOT_CONNECTED
            start.service.revoke_external_connection(profile.connection["connection_id"])
            assert await start.owner.cancel_external(profile.connection["connection_id"]) == [run_id]
            assert start.store.summary(run_id)["phase"] == "CANCELLED" and not start.owner.runtime.waits.watched
    run(scenario)


@pytest.mark.parametrize("off_between", [False, True])
def test_a_revocation_cut_off_before_it_cancelled_the_run_is_finished_at_the_next_start(profile, off_between):
    async def scenario():
        async with profile.start(on=True, restore=False) as start:
            with profile.model(start):
                run_id = await profile.create(start)
            start.control.revoke(profile.connection["connection_id"])  # The app stops before its runs are cancelled.
        if off_between:
            async with profile.start(on=False) as start:
                # The connection store stays closed while connections are off.
                assert waiting_code(start.store.summary(run_id)) == CONNECTIONS_OFF
        async with profile.start(on=True) as start:
            row = start.store.summary(run_id)
            assert start.result["cancelled"] == [run_id] and not profile.active
            assert (row["phase"], row["error"]) == ("CANCELLED", waiting_error(CONNECTION_REVOKED))
    run(scenario)


def test_a_run_whose_connection_is_unknown_fails_by_name_and_is_not_cancelled(profile):
    async def scenario():
        async with profile.start(on=True, restore=False) as start:
            with profile.model(start):
                run_id = await profile.create(start)
        async with profile.start(on=False) as start:
            assert waiting_code(start.store.summary(run_id)) == CONNECTIONS_OFF
        for name in ("connections.sqlite3", "connections.sqlite3-wal", "connections.sqlite3-shm"):
            (profile.path / "external-providers" / name).unlink(missing_ok=True)
        async with profile.start(on=True) as start:
            row = await settled(start.store, run_id, lambda row: row["phase"] == "FAILED")
            assert "external connection is unavailable" in row["error"]["message"]
    run(scenario)


def test_a_waiting_run_takes_no_slot_and_never_displaces_a_running_one(profile):
    async def scenario():
        async with profile.start(on=True, restore=False, capacity=1) as start:
            with profile.model(start):
                run_id = await profile.create(start)
        async with profile.start(on=False, capacity=1) as start:
            assert waiting_code(start.store.summary(run_id)) == CONNECTIONS_OFF
            creation = await start.owner.create("builtin", provider=spec(), execution=ACCOUNT, series=KEY,
                                                mode="HISTORY_LIVE", from_ms=START)
            await settled(start.store, creation["run_id"], lambda row: row["phase"] == "LIVE")
        async with profile.start(on=True, capacity=1) as start:
            assert start.result["started"] == [creation["run_id"]]
            with profile.model(start):
                row = await settled(start.store, run_id, lambda row: waiting_code(row) == NO_FREE_SLOT)
                assert row["error"] == waiting_error(NO_FREE_SLOT)
                assert set(start.owner.runtime.actors) == {creation["run_id"]}
                # It continues when the other run stops.
                await control(start, "pause", "builtin")
                await settled(start.store, run_id, lambda row: row["phase"] == "LIVE")
                assert not start.owner.runtime.waits.slots
    run(scenario)


async def waiting_run_and_builtin(profile):
    """A run that waits for its model, and the only slot taken by a builtin run."""
    async with profile.start(on=True, restore=False, capacity=1) as start:
        with profile.model(start):
            run_id = await profile.create(start)
    async with profile.start(on=False, capacity=1) as start:
        builtin = (await builtin_run(start))["run_id"]
        await settled(start.store, builtin, lambda row: row["phase"] == "LIVE")
    return run_id, builtin


async def builtin_run(start, key="builtin"):
    return await start.owner.create(key, provider=spec(), execution=ACCOUNT, series=KEY, mode="HISTORY_LIVE", from_ms=START)


async def builtin_run_live(start):
    run_id = (await builtin_run(start))["run_id"]
    await settled(start.store, run_id, lambda row: row["phase"] == "LIVE")
    return run_id


def test_a_slot_freed_while_a_run_is_told_to_wait_for_it_is_not_lost(profile, monkeypatch):
    async def scenario():
        run_id, _builtin = await waiting_run_and_builtin(profile)
        async with profile.start(on=True, capacity=1) as start:
            told, go = threading.Event(), threading.Event()
            original = start.store.wait

            def wait(*args, code, **options):
                if code == NO_FREE_SLOT:
                    told.set()
                    assert go.wait(10)
                return original(*args, code=code, **options)
            monkeypatch.setattr(start.store, "wait", wait)
            with profile.model(start):
                assert await asyncio.to_thread(told.wait, 10)
                # The other run stops after the check and before the wait is committed.
                await control(start, "pause", "builtin")
                assert not start.owner.runtime.actors
                go.set()
                await settled(start.store, run_id, lambda row: row["phase"] == "LIVE")
    run(scenario)


@pytest.mark.parametrize("ends", ["starts", "fails"])
def test_a_run_never_takes_the_slot_a_preparation_was_admitted_with(profile, monkeypatch, ends):
    async def scenario():
        async with profile.start(on=True, restore=False, capacity=1) as start:
            with profile.model(start):
                run_id = await profile.create(start)
        async with profile.start(on=True, capacity=1) as start:
            assert waiting_code(start.store.summary(run_id)) == MODEL_NOT_CONNECTED
            hold = asyncio.Event()
            original = start.owner._held

            async def held(creation):
                await hold.wait()
                if ends == "fails":
                    raise BacktestError("CONTINUOUS_INPUT_INVALID", "preparation ended")
                return await original(creation)
            monkeypatch.setattr(start.owner, "_held", held)
            creation = await builtin_run(start)
            with profile.model(start):
                await settled(start.store, run_id, lambda row: waiting_code(row) == NO_FREE_SLOT)
                assert not start.owner.runtime.actors and start.owner.jobs
                hold.set()
                if ends == "starts":
                    await settled(start.store, creation["run_id"], lambda row: row["phase"] == "LIVE")
                    assert waiting_code(start.store.summary(run_id)) == NO_FREE_SLOT
                    await control(start, "cancel", "builtin")
                # A preparation that ends without a run gives its slot back.
                await settled(start.store, run_id, lambda row: row["phase"] == "LIVE")
    run(scenario)


def test_a_start_that_ends_without_running_gives_its_slot_back(profile, monkeypatch):
    async def scenario():
        run_id, builtin = await waiting_run_and_builtin(profile)
        async with profile.start(on=True, capacity=1) as start:
            await control(start, "pause", "builtin")
            hold, begun = asyncio.Event(), asyncio.Event()

            async def setup(_actor):
                begun.set()
                await hold.wait()
                raise BacktestError("CONTINUOUS_SOURCE_GAP", "no stream")
            with monkeypatch.context() as patch:
                patch.setattr(runtime_module._Actor, "setup", setup)
                resumed = asyncio.create_task(control(start, "resume", "builtin"))
                await asyncio.wait_for(begun.wait(), 10)
            with profile.model(start):
                await settled(start.store, run_id, lambda row: waiting_code(row) == NO_FREE_SLOT)
                hold.set()
                with pytest.raises(BacktestError, match="no stream"):
                    await resumed
                await settled(start.store, run_id, lambda row: row["phase"] == "LIVE")
                assert builtin not in start.owner.runtime.actors
    run(scenario)


def test_a_lower_limit_at_the_next_start_never_leaves_the_run_live_without_an_owner(profile, monkeypatch):
    async def scenario():
        async with profile.start(on=True, restore=False) as start:
            with profile.model(start):
                run_id = await profile.create(start)
                builtin = (await builtin_run(start))["run_id"]
                await settled(start.store, builtin, lambda row: row["phase"] == "LIVE")
        async with profile.start(on=True, restore=False, capacity=1) as start:
            original = start.store.restore_candidates  # The builtin run is restored first.
            monkeypatch.setattr(start.store, "restore_candidates",
                                lambda: sorted(original(), key=lambda row: row["id"] != builtin))
            start.result = await start.owner.restore()
            assert start.result["started"] == [builtin]
            assert start.result["waiting"] == {run_id: MODEL_NOT_CONNECTED} and start.result["not_admitted"] == {}
            with profile.model(start):
                await settled(start.store, run_id, lambda row: waiting_code(row) == NO_FREE_SLOT)
                await control(start, "pause", "builtin")
                await settled(start.store, run_id, lambda row: row["phase"] == "LIVE")
    run(scenario)


def test_a_created_run_that_never_started_waits_for_a_slot_at_the_next_start(profile, monkeypatch):
    async def scenario():
        async with profile.start(on=True, restore=False) as start:
            with profile.model(start):
                with monkeypatch.context() as patch:
                    async def never(_creation):
                        return None
                    patch.setattr(start.owner, "_start_committed", never)  # The app stops right after the commit.
                    run_id = await profile.create(start, live=False)
                    await settled(start.store, run_id, lambda row: True)
                    async with asyncio.timeout(5):
                        while start.owner.jobs:
                            await asyncio.sleep(0.02)
                assert start.store.summary(run_id)["revision"] == 1
                builtin = (await builtin_run(start))["run_id"]
                await settled(start.store, builtin, lambda row: row["phase"] == "LIVE")
        async with profile.start(on=True, restore=False, capacity=1) as start:
            original = start.store.restore_candidates
            monkeypatch.setattr(start.store, "restore_candidates",
                                lambda: sorted(original(), key=lambda row: row["id"] != builtin))
            result = await start.owner.restore()
            assert result["started"] == [builtin] and result["waiting"] == {run_id: MODEL_NOT_CONNECTED}
            with profile.model(start):
                await settled(start.store, run_id, lambda row: waiting_code(row) == NO_FREE_SLOT)
                await control(start, "pause", "builtin")
                await settled(start.store, run_id, lambda row: row["phase"] == "LIVE")
    run(scenario)


@pytest.mark.parametrize("by", ["restore", "resume"])
def test_connecting_while_the_reason_changes_is_not_lost(profile, monkeypatch, by):
    async def scenario():
        async with profile.start(on=True, restore=False) as start:
            with profile.model(start):
                run_id = await profile.create(start)
        async with profile.start(on=False) as start:
            assert waiting_code(start.store.summary(run_id)) == CONNECTIONS_OFF
        async with profile.start(on=True, restore=False) as start:
            begun, go = threading.Event(), threading.Event()
            original = start.store.wait

            def wait(*args, **options):
                begun.set()
                assert go.wait(10)
                return original(*args, **options)
            monkeypatch.setattr(start.store, "wait", wait)
            starting = start.owner.runtime._start

            async def start_after_the_reason_is_written(*args, **options):
                if begun.is_set() and not go.is_set():
                    go.set()
                    await asyncio.sleep(0.3)
                return await starting(*args, **options)
            monkeypatch.setattr(start.owner.runtime, "_start", start_after_the_reason_is_written)
            decided = asyncio.create_task(start.owner.restore() if by == "restore" else control(start, "resume"))
            assert await asyncio.to_thread(begun.wait, 10)
            # The model is read as not connected; it connects before that is written.
            with profile.model(start):
                await asyncio.sleep(0.2)
                go.set()
                await decided
                await settled(start.store, run_id, lambda row: row["phase"] == "LIVE")
                assert not start.owner.runtime.waits.watched and not start.owner.runtime.waits.slots
    run(scenario)


@pytest.mark.parametrize("at", ["describe", "reason"])
def test_a_connection_while_the_storage_is_busy_is_not_lost(profile, monkeypatch, at):
    async def scenario():
        async with profile.start(on=True, restore=False) as start:
            with profile.model(start):
                run_id = await profile.create(start)
        async with profile.start(on=True) as start:
            assert waiting_code(start.store.summary(run_id)) == MODEL_NOT_CONNECTED
            busy, original = [0], runtime_module.run_storage

            async def storage(work, *args):
                wanted = start.store.describe if at == "describe" else start.owner.runtime.provider_factory.waiting
                if getattr(work, "func", work) == wanted and busy[0] < 2:
                    busy[0] += 1
                    raise ExecutorBusyError("storage")
                return await original(work, *args)
            monkeypatch.setattr(runtime_module, "run_storage", storage)
            with profile.model(start):
                await settled(start.store, run_id, lambda row: row["phase"] == "LIVE")
                assert busy == [2] and not start.owner.runtime.waits.slots
    run(scenario)


def test_a_full_storage_at_the_start_neither_fails_nor_forgets_a_run(profile, monkeypatch):
    async def scenario():
        async with profile.start(on=True, restore=False) as start:
            with profile.model(start):
                run_id = await profile.create(start)
        async with profile.start(on=True, restore=False) as start:
            busy, original = {}, runtime_module.run_storage

            async def storage(work, *args):
                name = getattr(getattr(work, "func", None), "__name__", "")
                if name in ("waiting", "wait") and busy.setdefault(name, 0) < 2:
                    busy[name] += 1
                    raise ExecutorBusyError("storage")
                return await original(work, *args)
            monkeypatch.setattr(runtime_module, "run_storage", storage)
            assert (await start.owner.restore())["waiting"] == {run_id: MODEL_NOT_CONNECTED}
            assert busy == {"waiting": 2, "wait": 2}
    run(scenario)


def test_other_languages_never_ask_for_a_model(profile, monkeypatch):
    async def scenario():
        async with profile.start(on=True, restore=False) as start:
            def waiting(_definition):
                raise AssertionError("not an external model")
            monkeypatch.setattr(start.owner.runtime.provider_factory, "waiting", waiting)
            monkeypatch.setattr(start.owner.runtime.provider_factory, "listen", waiting)
            creation = await builtin_run(start)
            await settled(start.store, creation["run_id"], lambda row: row["phase"] == "LIVE")
    run(scenario)


def test_a_model_that_leaves_while_the_history_is_completed_is_waited_for_again(profile, monkeypatch):
    async def scenario():
        async with profile.start(on=True, restore=False) as start:
            from app.backtest import continuous_controller as module
            gap = [True]

            def prepare(self, gaps=(), stream_unavailable=False):
                return original(self, ((0, 2**62),) if gap[0] else gaps, stream_unavailable)
            original = module._Preparation.prepare
            monkeypatch.setattr(module._Preparation, "prepare", prepare)
            with profile.model(start):
                await profile.create(start, live=False)
                waiting = await preparation(start.store, lambda row: (row["error"] or {}).get("code") == "CONTINUOUS_SOURCE_GAP")
            # Its lease ends while the preparation still waits for its history.
            ready = start.control.store.ready
            monkeypatch.setattr(start.control.store, "ready", lambda *_args, **_options: False)
            gap[0] = False
            start.owner.jobs["request"].wake.set()
            row = await preparation(start.store, lambda row: waiting_code(row) == MODEL_NOT_CONNECTED)
            assert row["watch"] == waiting["watch"] and row["cutoff_ms"] == waiting["cutoff_ms"]
            async with asyncio.timeout(5):
                while start.owner.jobs:
                    await asyncio.sleep(0.02)
            monkeypatch.setattr(start.control.store, "ready", ready)
            with profile.model(start):
                await settled(start.store, row["run_id"], lambda row: row["phase"] == "LIVE")
    run(scenario)


def test_a_model_that_leaves_while_the_history_is_frozen_is_waited_for_again(profile, monkeypatch):
    async def scenario():
        async with profile.start(on=True, restore=False) as start:
            from app.backtest.continuous_bar_source import ContinuousMarketBarSource
            ready, freeze = start.control.store.ready, ContinuousMarketBarSource.freeze_initial

            def leaves(self, *args, **options):
                monkeypatch.setattr(start.control.store, "ready", lambda *_args, **_options: False)
                return freeze(self, *args, **options)
            monkeypatch.setattr(ContinuousMarketBarSource, "freeze_initial", leaves)
            with profile.model(start):
                await profile.create(start, live=False)
                row = await preparation(start.store, lambda row: waiting_code(row) == MODEL_NOT_CONNECTED)
                assert row["input"] is not None  # The frozen history is kept.
                monkeypatch.setattr(ContinuousMarketBarSource, "freeze_initial", freeze)
                monkeypatch.setattr(start.control.store, "ready", ready)
                start.owner.waits.wake("request")
                await settled(start.store, row["run_id"], lambda row: row["phase"] == "LIVE")
    run(scenario)


def test_a_preparation_behind_another_one_waits_without_asking_again(profile, monkeypatch):
    async def scenario():
        async with profile.start(on=True, restore=False) as start:
            with profile.model(start):
                row = await prepared_request(profile, start, monkeypatch)
        async with profile.start(on=True) as start:
            start.owner.jobs["other"] = other_preparation()
            asked, original = [], start.owner.runtime.provider_factory.waiting
            with profile.model(start):
                await preparation(start.store, lambda row: waiting_code(row) == NO_FREE_SLOT)
                monkeypatch.setattr(start.owner.runtime.provider_factory, "waiting",
                                    lambda definition: asked.append(1) or original(definition))
                await asyncio.sleep(0.7)
                assert not asked and not start.owner.waits.tasks
                start.owner.jobs.pop("other")
                start.owner.runtime.slot_freed()
                await settled(start.store, row["run_id"], lambda row: row["phase"] == "LIVE")
    run(scenario)


def test_a_live_only_run_looks_at_its_model_after_its_source_is_registered(profile, monkeypatch):
    async def scenario():
        async with profile.start(on=True, restore=False) as start:
            from app.backtest.continuous_bar_source import ContinuousMarketBarSource
            ready, register = start.control.store.ready, ContinuousMarketBarSource.register

            def leaves(self, *args, **options):
                monkeypatch.setattr(start.control.store, "ready", lambda *_args, **_options: False)
                return register(self, *args, **options)
            monkeypatch.setattr(ContinuousMarketBarSource, "register", leaves)
            with profile.model(start):
                await profile.create(start, mode="LIVE_ONLY", live=False)
                row = await preparation(start.store, lambda row: waiting_code(row) == MODEL_NOT_CONNECTED)
                monkeypatch.setattr(ContinuousMarketBarSource, "register", register)
                monkeypatch.setattr(start.control.store, "ready", ready)
                start.owner.waits.wake("request")
                await settled(start.store, row["run_id"], lambda row: row["phase"] == "LIVE")
    run(scenario)


def test_revoking_ends_a_preparation_that_waits_for_its_history(profile, monkeypatch):
    async def scenario():
        async with profile.start(on=True, restore=False) as start:
            from app.backtest import continuous_controller as module
            original = module._Preparation.prepare
            monkeypatch.setattr(module._Preparation, "prepare",
                                lambda self, gaps=(), stream_unavailable=False: original(self, ((0, 2**62),), stream_unavailable))
            with profile.model(start):
                await profile.create(start, live=False)
                await preparation(start.store, lambda row: (row["error"] or {}).get("code") == "CONTINUOUS_SOURCE_GAP")
            start.service.revoke_external_connection(profile.connection["connection_id"])
            await start.owner.cancel_external(profile.connection["connection_id"])
            row = await preparation(start.store, lambda row: row["phase"] == "FAILED")
            assert row["error"] == waiting_error(CONNECTION_REVOKED)
            async with asyncio.timeout(5):
                while start.owner.jobs:
                    await asyncio.sleep(0.02)
    run(scenario)


def test_a_restored_preparation_over_the_limit_waits_for_a_slot(profile, monkeypatch):
    async def scenario():
        async with profile.start(on=True, restore=False, capacity=1) as start:
            with profile.model(start):
                row = await prepared_request(profile, start, monkeypatch)
                await builtin_run_live(start)
        async with profile.start(on=True, restore=False, capacity=1) as start:
            with profile.model(start):
                result = await start.owner.restore()
                assert result["waiting"] == {row["run_id"]: NO_FREE_SLOT} and result["not_admitted"] == {}
                await preparation(start.store, lambda row: waiting_code(row) == NO_FREE_SLOT)
                await control(start, "pause", "builtin")
                await settled(start.store, row["run_id"], lambda row: row["phase"] == "LIVE")
    run(scenario)


def test_many_wakes_during_one_continuation_look_once_more():
    async def scenario():
        calls, go = [], asyncio.Event()

        async def continue_one(key):
            calls.append(key)
            await go.wait()
        waits = runtime_module.ModelWaits(None, continue_one)
        waits.wait_for_slot("run")
        for _ in range(65):
            waits.wake("run")
        await asyncio.sleep(0)
        go.set()
        for _ in range(20):
            await asyncio.sleep(0)
        assert calls == ["run", "run"] and not waits.tasks and not waits.again
    run(scenario)


def test_a_model_that_leaves_while_its_stream_is_set_up_is_waited_for_again(profile, monkeypatch):
    async def scenario():
        async with profile.start(on=True, restore=False) as start:
            with profile.model(start):
                run_id = await profile.create(start)
        async with profile.start(on=True) as start:
            ready, setup = start.control.store.ready, runtime_module._Actor.setup

            async def leaves(self):
                monkeypatch.setattr(start.control.store, "ready", lambda *_args, **_options: False)
                await setup(self)
            monkeypatch.setattr(runtime_module._Actor, "setup", leaves)
            before = start.store.summary(run_id)
            with profile.model(start):
                async with asyncio.timeout(10):
                    while start.control.store.ready is ready or run_id in start.owner.runtime.actors or start.owner.runtime.starts:
                        await asyncio.sleep(0.02)
                row = start.store.summary(run_id)
                assert waiting_code(row) == MODEL_NOT_CONNECTED and row["generation"] == before["generation"]
                assert not profile.active and run_id in start.owner.runtime.waits.watched
                monkeypatch.setattr(runtime_module._Actor, "setup", setup)
                monkeypatch.setattr(start.control.store, "ready", ready)
                start.owner.runtime.waits.wake(run_id)
                await settled(start.store, run_id, lambda row: row["phase"] == "LIVE")
    run(scenario)


def test_a_binding_that_no_longer_holds_fails_by_name_also_without_a_free_slot(profile):
    async def scenario():
        run_id, builtin = await waiting_run_and_builtin(profile)
        for name in ("connections.sqlite3", "connections.sqlite3-wal", "connections.sqlite3-shm"):
            (profile.path / "external-providers" / name).unlink(missing_ok=True)
        async with profile.start(on=True, capacity=1) as start:
            assert start.result["started"] == [builtin] and start.result["waiting"] == {}
            row = start.store.summary(run_id)
            assert row["phase"] == "FAILED" and "external connection is unavailable" in row["error"]["message"]
            assert start.result["not_admitted"] == {run_id: row["error"]}
    run(scenario)


def test_a_request_key_that_reads_like_a_runs_id_is_not_its_slot(profile):
    async def scenario():
        async with profile.start(on=True, restore=False) as start:
            start.owner.jobs["run"] = SimpleNamespace(row=None, request_stop=lambda: None)
            start.owner.admitting.add("other")
            start.owner.runtime.max_active_runs = 2
            assert not start.owner.runtime._slot_free("run") and not start.owner.runtime._slot_free("other")
            start.owner.jobs.clear()
            start.owner.admitting.clear()
            assert start.owner.runtime._slot_free("run")
    run(scenario)


def test_a_waiting_run_can_be_paused_while_another_one_is_prepared(profile):
    async def scenario():
        async with profile.start(on=True, restore=False) as start:
            with profile.model(start):
                run_id = await profile.create(start)
        async with profile.start(on=True) as start:
            start.owner.jobs["other"] = other_preparation()
            try:
                with pytest.raises(BacktestError, match="Another initialization"):
                    await control(start, "cancel")
                await control(start, "pause")
            finally:
                start.owner.jobs.pop("other")
            row = start.store.summary(run_id)
            assert (row["phase"], row["error"]) == ("PAUSED", None)
            with profile.model(start):
                await asyncio.sleep(0.3)
                assert start.store.summary(run_id) == row
    run(scenario)


def test_connecting_while_the_start_is_still_deciding_is_not_lost(profile, monkeypatch):
    async def scenario():
        async with profile.start(on=True, restore=False) as start:
            with profile.model(start):
                run_id = await profile.create(start)
        async with profile.start(on=True, restore=False) as start:
            factory = start.owner.runtime.provider_factory
            original = factory.waiting
            models = []

            def waiting(definition):
                code = original(definition)
                if not models:
                    # The model connects after the reason was read and before it is committed.
                    models.append(profile.model(start).__enter__())
                return code

            monkeypatch.setattr(factory, "waiting", waiting)
            try:
                await start.owner.restore()
                await settled(start.store, run_id, lambda row: row["phase"] == "LIVE")
            finally:
                models[0].__exit__(None, None, None)
    run(scenario)


def test_a_connection_during_the_users_pause_does_not_restart_the_run(profile, monkeypatch):
    async def scenario():
        async with profile.start(on=True, restore=False) as start:
            with profile.model(start):
                run_id = await profile.create(start)
        async with profile.start(on=True) as start:
            runtime = start.owner.runtime
            original = runtime._pause
            models = []

            async def pause(value):
                models.append(profile.model(start).__enter__())  # Connects while the pause is applied.
                await asyncio.sleep(0.1)
                assert not runtime.starts and not runtime.actors
                return await original(value)

            monkeypatch.setattr(runtime, "_pause", pause)
            try:
                await control(start, "pause")
                await asyncio.sleep(0.3)
                row = start.store.summary(run_id)
                assert (row["phase"], row["error"]) == ("PAUSED", None) and not runtime.actors
            finally:
                models[0].__exit__(None, None, None)
    run(scenario)


def test_a_failed_pause_leaves_the_run_waiting_for_its_model(profile, monkeypatch):
    async def scenario():
        async with profile.start(on=True, restore=False) as start:
            with profile.model(start):
                run_id = await profile.create(start)
        async with profile.start(on=True) as start:
            models = []

            async def pause(_run_id):
                models.append(profile.model(start).__enter__())
                await asyncio.sleep(0.1)
                raise BacktestError("CONTINUOUS_COMMIT_CONFLICT", "changed")

            monkeypatch.setattr(start.owner.runtime, "_pause", pause)
            try:
                with pytest.raises(BacktestError, match="changed"):
                    await control(start, "pause")
                await settled(start.store, run_id, lambda row: row["phase"] == "LIVE")
            finally:
                models[0].__exit__(None, None, None)
    run(scenario)


async def prepared_request(profile, start, monkeypatch):
    """A creation that is reserved and not prepared when the app stops."""
    from app.backtest import continuous_controller as module

    async def stop_before_source(self):
        self.request_stop()

    with monkeypatch.context() as patch:
        patch.setattr(module._Preparation, "subscribe", stop_before_source)
        await profile.create(start, live=False)
        async with asyncio.timeout(5):
            while start.owner.jobs:
                await asyncio.sleep(0.02)
    return start.store.creations.describe("request")


def test_a_run_still_preparing_waits_and_continues_too(profile, monkeypatch):
    async def scenario():
        async with profile.start(on=True, restore=False) as start:
            with profile.model(start):
                row = await prepared_request(profile, start, monkeypatch)
                assert row["phase"] == "REQUESTED"
        async with profile.start(on=False) as start:
            assert start.result["waiting"] == {row["run_id"]: CONNECTIONS_OFF} and start.result["preparing"] == []
            waiting = start.store.creations.describe("request")
            assert (waiting["phase"], waiting["error"]) == ("PAUSED", waiting_error(CONNECTIONS_OFF))
            assert not start.owner.jobs and not profile.active
            # Its view ends instead of waiting for a preparation that does not run.
            assert (await start.owner.wait_initial("request"))["run"] is None
        async with profile.start(on=True) as start:
            waiting = await preparation(start.store, lambda row: waiting_code(row) == MODEL_NOT_CONNECTED)
            assert not start.owner.jobs
            with profile.model(start):
                await settled(start.store, row["run_id"], lambda row: row["phase"] == "LIVE"
                              and row["event_time_ms"] == START + 10 * STEP - 1)
                assert start.store.creations.describe("request")["phase"] == "COMMITTED"
    run(scenario)


@pytest.mark.parametrize("action", ["pause", "cancel"])
def test_pause_and_cancel_of_a_waiting_preparation(profile, monkeypatch, action):
    async def scenario():
        async with profile.start(on=True, restore=False) as start:
            with profile.model(start):
                await prepared_request(profile, start, monkeypatch)
        async with profile.start(on=True) as start:
            assert waiting_code(start.store.creations.describe("request")) == MODEL_NOT_CONNECTED
            await control(start, action)
            row = start.store.creations.describe("request")
            assert row["phase"] == {"pause": "PAUSED", "cancel": "CANCELLED"}[action] and row["error"] is None
            with profile.model(start):
                await asyncio.sleep(0.5)
                assert start.store.creations.describe("request") == row and not start.owner.jobs
    run(scenario)


def other_preparation():
    """One that holds the preparation slot, for example until its history is complete."""
    return SimpleNamespace(row={"run_id": "other"}, definition={}, request_stop=lambda: None)


@pytest.mark.parametrize("busy", [False, True])
def test_a_waiting_preparation_of_a_revoked_connection_fails_at_once(profile, monkeypatch, busy):
    async def scenario():
        async with profile.start(on=True, restore=False) as start:
            with profile.model(start):
                await prepared_request(profile, start, monkeypatch)
        async with profile.start(on=True) as start:
            assert waiting_code(start.store.creations.describe("request")) == MODEL_NOT_CONNECTED
            if busy:
                # Another preparation, which may wait for its history for a long time.
                start.owner.jobs["other"] = other_preparation()
            calls = len(profile.calls)
            start.service.revoke_external_connection(profile.connection["connection_id"])
            await start.owner.cancel_external(profile.connection["connection_id"])
            row = await preparation(start.store, lambda row: row["phase"] == "FAILED")
            assert row["error"] == waiting_error(CONNECTION_REVOKED) and len(profile.calls) == calls
            start.owner.jobs.pop("other", None)
            # Retrying it fails the same way, also without market work.
            await control(start, "retry")
            await preparation(start.store, lambda row: row["phase"] == "FAILED")
            assert len(profile.calls) == calls
    run(scenario)


def test_a_preparation_whose_model_connects_while_another_is_prepared_says_what_it_waits_for(profile, monkeypatch):
    async def scenario():
        async with profile.start(on=True, restore=False) as start:
            with profile.model(start):
                row = await prepared_request(profile, start, monkeypatch)
        async with profile.start(on=True) as start:
            start.owner.jobs["other"] = other_preparation()
            with profile.model(start):
                await preparation(start.store, lambda row: waiting_code(row) == NO_FREE_SLOT)
                # The user can still stop it from continuing by itself; its input stays untouched.
                with pytest.raises(BacktestError, match="Another initialization"):
                    await control(start, "cancel")
                await control(start, "pause")
                paused = start.store.creations.describe("request")
                assert (paused["phase"], paused["error"]) == ("PAUSED", None)
                start.owner.jobs.pop("other")
                start.owner.runtime.slot_freed()
                await asyncio.sleep(0.6)
                assert start.store.creations.describe("request") == paused and not start.owner.waits.tasks
                await control(start, "resume")
                await settled(start.store, row["run_id"], lambda row: row["phase"] == "LIVE")
    run(scenario)


def test_views_show_the_reason_also_before_the_history_is_done(profile, monkeypatch):
    async def scenario():
        async with profile.start(on=True, restore=False) as start:
            with profile.model(start):
                run_id = await profile.create(start)
        # The app stopped while the run was still calculating its history.
        async with profile.start(on=False, restore=False) as start:
            with start.store._transaction():
                start.store.db.execute("UPDATE creation_requests SET cutoff_ms=cutoff_ms+?", (STEP,))
            await start.owner.restore()
            owner = SimpleNamespace(continuous=start.owner, _closed=False, max_subscriptions=4, _subscriptions=set(),
                                    heartbeat_seconds=1, service=start.service)
            access = ContinuousStrategyAccess(owner)
            try:
                initial = await access.initial(run_id)
                assert initial["initial_result_ready"] is False
                assert initial["result"]["run"]["error"] == waiting_error(CONNECTIONS_OFF)
                status = await access.status(run_id)
                assert (status["run"]["phase"], status["run"]["error"]) == ("PAUSED", waiting_error(CONNECTIONS_OFF))
                view = await access.subscribe(run_id)
                packet = view.first
                assert packet["type"] == "snapshot" and packet["run"]["error"] == waiting_error(CONNECTIONS_OFF)
                view.close()
            finally:
                owner.continuous = None
                await access.shutdown()
    assert access_module.waiting_code is waiting_code
    run(scenario)
