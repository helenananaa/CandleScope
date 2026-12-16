"""Backtest worker start-up: lean worker imports, the standby process, the
acknowledgement return and the queue wake-up (#920)."""
from dataclasses import replace
import multiprocessing
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time

import pytest

from app.backtest import colocated, spawn_events
from app.backtest.colocated import WorkerStandby
from app.backtest.errors import BacktestError
from app.backtest.service import BacktestService
from app.backtest.spawn_events import pack_events
from app.backtest.strategy.isolated import IsolatedStrategyProvider
from app.backtest.strategy.python_provider import PythonHostProvider
from tests.test_backtest_colocated import bars, hanging_provider
from tests.test_backtest_control_plane import _settings, _payload

BACKEND = Path(__file__).resolve().parents[1]
SMA_BUNDLE = BACKEND.parent / "packages/candlescope-backtest-sdk/templates/sma_cross"


def _ready(standby, timeout=60.0):
    """Wait until the standby process has finished its imports."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        worker = standby._ready
        if worker is not None and worker.results.poll(0):
            return worker
        time.sleep(.01)
    raise AssertionError("standby worker never became ready")


def _warm(service):
    standby = WorkerStandby()
    service._worker_standby = standby
    assert standby.take() is None  # the first run is a cold start; it starts the standby
    return standby, _ready(standby)


def _run_processes():
    return [p for p in multiprocessing.active_children() if p.name.startswith("backtest-run-")]


def _seeded(tmp_path, *, lanes, **flags):
    settings = _settings(tmp_path, BACKTEST_CHECKPOINT_EVENT_INTERVAL="32", **flags)
    seed = BacktestService.start(settings, now_ms=1)
    run = seed.create_run(_payload(parameters={"fast": 3, "slow": 5}, execution_model_revision="EXECUTION_REALISM_V2"),
                          idempotency_key="same", now_ms=2)["run_id"]
    seed.shutdown()
    services = {}
    for lane in lanes:
        db = tmp_path / f"{lane}.db"
        shutil.copy2(settings.db_path, db)
        services[lane] = BacktestService.start(replace(settings, db_path=db), now_ms=1)
    return run, services


def test_worker_imports_leave_out_parent_only_modules():
    # The same imports a standby makes before its run arrives.
    probe = (
        "import sys\n"
        "import app.backtest.colocated\n"
        "from app.backtest.service import BacktestService\n"
        "from app.backtest.strategy.pine_adapter import PineStrategyProvider\n"
        "from app.backtest.strategy.registry import build_default_strategy_registry\n"
        "from app.backtest.strategy.local_python import LocalPythonRunner\n"
        "build_default_strategy_registry()\n"
        "import app.backtest.pine_chart_window  # every BAR and dual-clock run imports it\n"
        "parent_only = ('app.local_data', 'app.data_engine.history', 'app.exchanges',\n"
        "               'app.backtest.request_contracts', 'app.backtest.external_provider.contracts',\n"
        "               'pydantic', 'app.backtest.native', 'app.backtest.pine_stream')\n"
        "print(sorted(name for name in sys.modules if name.startswith(parent_only)))\n"
    )
    environment = {**os.environ, "PYTHONPATH": os.pathsep.join(filter(None, [str(BACKEND), os.environ.get("PYTHONPATH")]))}
    output = subprocess.run([sys.executable, "-c", probe], cwd=BACKEND, env=environment,
                            capture_output=True, text=True, check=True).stdout
    assert output.strip() == "[]"


def test_chart_window_discovery_off_runs_once_and_keeps_errors():
    from app.backtest.pine_chart_window import ChartWindowDiscovery
    from app.backtest.pine_stream import WindowRebaseRequired

    discovery = ChartWindowDiscovery(object(), None, object(), None, enabled=True, new_planner=None,
                                     deadline=0, control=lambda: pytest.fail("no control for other providers"))
    assert not discovery.enabled and not discovery.pending()
    calls = []
    assert discovery.execute(lambda: calls.append(1) or "result", lambda: pytest.fail("no reset")) == "result"
    assert calls == [1]

    def rebase():
        raise WindowRebaseRequired()
    with pytest.raises(WindowRebaseRequired):
        discovery.execute(rebase, lambda: pytest.fail("no reset"))


def test_moved_identity_strings_keep_their_values():
    from app.backtest.external_provider import CONNECTION_PROTOCOL, EXTERNAL_REVISION, contracts

    assert contracts.EXTERNAL_REVISION == EXTERNAL_REVISION == "external-decision-provider-v1"
    assert contracts.CONNECTION_PROTOCOL == CONNECTION_PROTOCOL == "candlescope.external-provider-connection/1"


@pytest.mark.parametrize("python", [False, True])
def test_standby_run_stores_the_same_report_as_a_cold_run(tmp_path, monkeypatch, python):
    monkeypatch.setenv("BACKTEST_PYTHON_TRUSTED_LOCAL_ENABLED", "1")
    monkeypatch.setenv("BACKTEST_COLOCATED_BAR_ENABLED", "1")
    run, services = _seeded(tmp_path, lanes=("cold", "standby"))

    def provider():
        if python:
            return PythonHostProvider(SMA_BUNDLE, parameters={"fast": 3, "slow": 5}, mode="TRUSTED_LOCAL",
                                      trusted_confirmed=True)
        return IsolatedStrategyProvider("builtin-sma-cross-v1", step_timeout_s=2)

    standby = None
    try:
        cold = services["cold"].execute_bar_run(run, events=bars(), provider=provider(), now_ms=3)
        standby, used = _warm(services["standby"])
        used_pid = used.process.pid
        acknowledged = services["standby"].execute_bar_run(run, events=bars(), provider=provider(), now_ms=3)
        # The run went to the pre-started process, which was then closed.
        assert used.process.name == f"backtest-run-{run}" and used.results.closed
        replacement = _ready(standby)
        assert replacement is not used and replacement.process.pid != used_pid
        assert set(acknowledged) == {"run_id", "state", "generation", "execution_lane", "worker_python",
                                     "result_hashes"}
        assert acknowledged["state"] == cold["state"] == "COMPLETED"
        assert acknowledged["execution_lane"] == cold["execution_lane"] == "COLOCATED_BAR_V1"
        assert acknowledged["result_hashes"] == {
            name: cold["result"][name] for name in ("decision_hash", "fill_hash", "ledger_hash", "report_hash")}
        assert services["standby"].get_report(run) == services["cold"].get_report(run)
        stored = [service.repository.connection.execute(
            "SELECT report_hash, report_json FROM backtest_reports WHERE run_id = ?", (run,)).fetchone()
            for service in services.values()]
        assert tuple(stored[0]) == tuple(stored[1])
    finally:
        if standby is not None:
            standby.close()
        for service in services.values():
            service.shutdown()
    assert not _run_processes()


@pytest.mark.parametrize("fidelity", ["AGG_TRADE_EXECUTION", "AGG_TRADE_TAPE"])
def test_trade_runs_through_a_standby_store_the_same_report(tmp_path, fidelity):
    from scripts.benchmark_trade_strategy import events, payload, settings

    config = settings(tmp_path, 64)
    body = payload()
    if fidelity == "AGG_TRADE_TAPE":
        body = {key: value for key, value in body.items()
                if key not in {"signal_clock", "signal_interval", "execution_clock", "bar_builder", "timezone"}}
        body["fidelity_mode"] = fidelity
    seed = BacktestService.start(config, now_ms=1)
    run = seed.create_run(body, idempotency_key="same", now_ms=2)["run_id"]
    seed.shutdown()
    services = {}
    for lane in ("cold", "standby"):
        shutil.copy2(config.db_path, tmp_path / f"{lane}.db")
        services[lane] = BacktestService.start(replace(config, db_path=tmp_path / f"{lane}.db"), now_ms=1)
    standby, _ = _warm(services["standby"])
    try:
        outcomes = {}
        for lane, service in services.items():
            execute = service.execute_dual_clock_run if fidelity == "AGG_TRADE_EXECUTION" else service.execute_trade_run
            outcomes[lane] = execute(run, events=events(500),
                provider=IsolatedStrategyProvider("builtin-sma-cross-v1", step_timeout_s=5), now_ms=3)
        assert outcomes["standby"]["execution_lane"] == outcomes["cold"]["execution_lane"]
        assert outcomes["standby"]["result_hashes"] == {
            name: outcomes["cold"]["result"][name] for name in ("decision_hash", "fill_hash", "ledger_hash", "report_hash")}
        assert services["standby"].get_report(run) == services["cold"].get_report(run)
    finally:
        standby.close()
        for service in services.values():
            service.shutdown()
    assert not _run_processes()


def test_switch_off_and_changed_environment_use_a_cold_start(tmp_path, monkeypatch):
    monkeypatch.setenv("BACKTEST_COLOCATED_BAR_ENABLED", "1")
    run, services = _seeded(tmp_path, lanes=("changed", "off"))
    provider = lambda: IsolatedStrategyProvider("builtin-sma-cross-v1", step_timeout_s=2)  # noqa: E731
    standby, stale = _warm(services["changed"])
    try:
        # A standby inherited the environment of its start; it never serves a run after a change.
        monkeypatch.setenv("CANDLESCOPE_STANDBY_TEST_SWITCH", "1")
        completed = services["changed"].execute_bar_run(run, events=bars(), provider=provider(), now_ms=3)
        assert completed["state"] == "COMPLETED" and "report" not in completed
        assert stale.results.closed
        standby.close()

        monkeypatch.setenv("BACKTEST_STANDBY_WORKER_ENABLED", "0")
        off = WorkerStandby()
        services["off"]._worker_standby = off
        completed = services["off"].execute_bar_run(run, events=bars(), provider=provider(), now_ms=3)
        assert completed["state"] == "COMPLETED" and "report" not in completed
        assert off._ready is None and not off._starting
        assert services["off"].get_report(run) == services["changed"].get_report(run)
    finally:
        standby.close()
        for service in services.values():
            service.shutdown()
    assert not _run_processes()


def test_dead_standby_falls_back_to_a_cold_start(tmp_path, monkeypatch):
    monkeypatch.setenv("BACKTEST_COLOCATED_BAR_ENABLED", "1")
    run, services = _seeded(tmp_path, lanes=("one",))
    service = services["one"]
    standby, dead = _warm(service)
    try:
        dead.process.kill()
        dead.process.join(5)
        completed = service.execute_bar_run(run, events=bars(),
            provider=IsolatedStrategyProvider("builtin-sma-cross-v1", step_timeout_s=2), now_ms=3)
        assert completed["state"] == "COMPLETED"
        assert dead.results.closed
    finally:
        standby.close()
        service.shutdown()
    assert not _run_processes()


def test_standby_timeout_and_cancel_fail_the_run_and_leave_no_worker(tmp_path, monkeypatch):
    bundle, marker = hanging_provider(tmp_path, monkeypatch)
    settings = _settings(tmp_path, BACKTEST_PROVIDER_STEP_TIMEOUT_MS="1000", BACKTEST_CHECKPOINT_EVENT_INTERVAL="32")
    service = BacktestService.start(settings, now_ms=1)
    standby, _ = _warm(service)
    provider = lambda: PythonHostProvider(bundle, mode="TRUSTED_LOCAL", trusted_confirmed=True)  # noqa: E731
    try:
        timed_out = service.create_run(_payload(), idempotency_key="timeout", now_ms=2)["run_id"]
        with pytest.raises(BacktestError, match="PROVIDER_TIMEOUT"):
            service.execute_bar_run(timed_out, events=bars(), provider=provider(), now_ms=3)
        assert service.get_run(timed_out)["state"] == "FAILED"
        assert service.repository.latest_checkpoint(timed_out)["sequence"] == 64
        assert not _run_processes()

        _ready(standby)
        cancelled = service.create_run(_payload(), idempotency_key="cancel", now_ms=4)["run_id"]
        (bundle / "entered").unlink(missing_ok=True)
        errors = []

        def execute():
            try:
                service.execute_bar_run(cancelled, events=bars(), provider=provider(), now_ms=5)
            except Exception as exc:
                errors.append(exc)
        thread = threading.Thread(target=execute)
        thread.start()
        deadline = time.monotonic() + 15
        while not (bundle / "entered").exists() and time.monotonic() < deadline:
            time.sleep(.02)
        service.cancel_run(cancelled, now_ms=6)
        thread.join(10)
        assert not thread.is_alive() and errors
        assert service.get_run(cancelled)["state"] == "CANCELLED"
        assert service.repository.get_report(cancelled) is None
        assert not _run_processes()

        # A resumed run in a fresh standby restores the checkpoint as before.
        marker.unlink()
        _ready(standby)
        service.resume_failed_run(timed_out, now_ms=7)
        resumed = service.execute_bar_run(timed_out, events=bars(), provider=provider(), now_ms=8)
        assert resumed["state"] == "COMPLETED"
    finally:
        standby.close()
        service.shutdown()
    assert not _run_processes()


def test_standby_that_cannot_decode_its_run_fails_it(tmp_path, monkeypatch):
    monkeypatch.setenv("BACKTEST_COLOCATED_BAR_ENABLED", "1")
    run, services = _seeded(tmp_path, lanes=("one",))
    service = services["one"]
    standby, _ = _warm(service)
    original = spawn_events._ColumnarEvents._transport

    def damaged(self, buffer):
        restore, args = original(self, buffer)
        return restore, (args[0], "sha256:" + "0" * 64, *args[2:])
    monkeypatch.setattr(spawn_events._ColumnarEvents, "_transport", damaged)
    try:
        with pytest.raises(BacktestError, match="PROVIDER_CRASH_UNRECOVERABLE"):
            service.execute_bar_run(run, events=bars(),
                provider=IsolatedStrategyProvider("builtin-sma-cross-v1", step_timeout_s=2), now_ms=3)
        assert service.get_run(run)["state"] == "FAILED"
        assert service.repository.get_report(run) is None
    finally:
        standby.close()
        service.shutdown()
    assert not _run_processes()


@pytest.mark.parametrize("descriptor", [True, False])
def test_large_batch_keeps_the_cold_start(tmp_path, monkeypatch, descriptor):
    # A regular file stands in for a Linux memfd; without one the batch goes
    # through the start pipe, as on macOS. Both run on every POSIX system.
    if os.name == "nt":
        pytest.skip("Windows hands its mapping name to a standby")
    monkeypatch.setenv("BACKTEST_COLOCATED_BAR_ENABLED", "1")
    run, services = _seeded(tmp_path, lanes=("cold", "large"))
    created = []

    def memfd_create(name):
        created.append(tmp_path / f"{name}-{len(created)}")
        return os.open(created[-1], os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
    if descriptor:
        monkeypatch.setattr(os, "memfd_create", memfd_create, raising=False)
    else:
        monkeypatch.delattr(os, "memfd_create", raising=False)
    monkeypatch.setattr(spawn_events, "_LARGE_BATCH", len(bars()))
    provider = lambda: IsolatedStrategyProvider("builtin-sma-cross-v1", step_timeout_s=2)  # noqa: E731
    standby = None
    try:
        cold = services["cold"].execute_bar_run(run, events=bars(), provider=provider(), now_ms=3)
        standby, ready = _warm(services["large"])
        acknowledged = services["large"].execute_bar_run(run, events=bars(), provider=provider(), now_ms=3)
        # Both runs started cold (by descriptor where there is one); the standby
        # still waits for a smaller run.
        assert len(created) == (2 if descriptor else 0)
        assert standby._ready is ready and ready.process.is_alive()
        assert set(acknowledged) == {"run_id", "state", "generation", "execution_lane", "worker_python",
                                     "result_hashes"}
        assert acknowledged["result_hashes"] == {
            name: cold["result"][name] for name in ("decision_hash", "fill_hash", "ledger_hash", "report_hash")}
        assert services["large"].get_report(run) == services["cold"].get_report(run)
    finally:
        if standby is not None:
            standby.close()
        for service in services.values():
            service.shutdown()
    assert not _run_processes()


def test_only_a_windows_mapping_brings_a_large_batch_to_a_standby(monkeypatch):
    monkeypatch.setattr(spawn_events, "_LARGE_BATCH", 3)
    small, large = (object(),) * 2, (object(),) * 3
    assert not colocated._keeps_cold_start(small)
    with monkeypatch.context() as patch:
        patch.setattr(os, "name", "posix")
        assert colocated._keeps_cold_start(large)
    for switch in ("BACKTEST_COMPACT_SPAWN_ENABLED", "BACKTEST_COLUMNAR_SPAWN_ENABLED",
                   "BACKTEST_MAPPED_SPAWN_ENABLED"):
        with monkeypatch.context() as patch:
            patch.setattr(os, "name", "nt")
            assert not colocated._keeps_cold_start(large)
            # Without any one of them the batch is not mapped and goes inline.
            patch.setenv(switch, "0")
            assert colocated._keeps_cold_start(large)
            assert not colocated._keeps_cold_start(small)


def test_replacement_without_a_thread_leaves_the_run_and_later_starts(monkeypatch):
    standby = WorkerStandby()
    start = threading.Thread.start

    def no_thread(self):
        if self.name == "backtest-run-standby-start":
            raise RuntimeError("can't start new thread")
        return start(self)
    monkeypatch.setattr(threading.Thread, "start", no_thread)
    assert standby.take() is None
    assert not standby._starting and standby._ready is None
    monkeypatch.setattr(threading.Thread, "start", start)
    try:
        assert standby.take() is None
        _ready(standby)
    finally:
        standby.close()


def test_closed_standby_stops_its_process_and_starts_no_other(tmp_path):
    standby = WorkerStandby()
    assert standby.take() is None
    worker = _ready(standby)
    standby.close()
    assert worker.results.closed
    assert not [p for p in multiprocessing.active_children() if p.name == "backtest-standby"]
    assert standby.take() is None
    assert standby._ready is None and not standby._starting


def test_standby_mapping_hands_over_only_a_windows_mapping_name(monkeypatch):
    rows = tuple(spawn_events.MarketEvent(i, i, "TRADES", {"source_sequence": i, "price": f"{i}.5"})
                 for i in range(1, 40))
    monkeypatch.setattr(spawn_events, "_LARGE_BATCH", 1)
    owner = spawn_events.SpawnMapping(multiprocessing.get_context("spawn"), standby=True)
    try:
        restore, args = pack_events(rows, mapping=owner).__reduce__()
        if os.name != "nt":
            # A descriptor cannot follow a run sent after the process started; use the pipe.
            assert restore is spawn_events._restore_columnar
            assert restore(*args) == rows
            return
        assert restore is spawn_events._restore_standby_mapped
        assert len(args) == 4 and not owner.attached.value
        monkeypatch.setattr(spawn_events, "_standby_attached", None)
        with pytest.raises(ValueError, match="standby"):
            restore(*args)
        monkeypatch.setattr(spawn_events, "_standby_attached", owner.attached)
        assert restore(*args) == rows and owner.attached.value
    finally:
        owner.close()


def _receive_late(connection, attached):
    spawn_events._standby_attached = attached
    rows = connection.recv()
    expected = tuple(spawn_events.MarketEvent(i, i, "TRADES", {"source_sequence": i, "price": f"{i}.5"})
                     for i in range(1, 2 * spawn_events._CHUNK + 2))
    assert rows == expected


@pytest.mark.skipif(os.name != "nt", reason="only a Windows mapping can be handed to a running standby")
def test_standby_mapping_reaches_an_already_running_process(monkeypatch):
    rows = tuple(spawn_events.MarketEvent(i, i, "TRADES", {"source_sequence": i, "price": f"{i}.5"})
                 for i in range(1, 2 * spawn_events._CHUNK + 2))
    monkeypatch.setattr(spawn_events, "_LARGE_BATCH", 1)
    context = multiprocessing.get_context("spawn")
    owner = spawn_events.SpawnMapping(context, standby=True)
    child, parent = context.Pipe(duplex=False)
    process = context.Process(target=_receive_late, args=(child, owner.attached))
    try:
        process.start()
        child.close()
        parent.send(pack_events(rows, mapping=owner))
        process.join(45)
        assert process.exitcode == 0
        assert owner.attached.value == 1
    finally:
        owner.close()
        parent.close()
        if process.is_alive():
            process.kill()
            process.join()
        process.close()


def test_queue_wakeups_follow_runs_that_become_claimable(tmp_path):
    service = BacktestService.start(_settings(tmp_path), now_ms=1)
    wakes = []
    release = service.repository.run_updates.listen_queue(lambda: wakes.append(1))
    try:
        run = service.create_run(_payload(), idempotency_key="queued", now_ms=2)["run_id"]
        assert len(wakes) == 1
        assert service.repository.claim_next_queued(owner="a", now_ms=3, lease_ms=1) is not None
        service.repository.update_run_state(run, state="RUNNING", updated_at_ms=3)
        assert len(wakes) == 1
        assert service.recover_expired_leases(now_ms=10) == [run]
        assert len(wakes) == 2
        service.repository.compare_and_set_run_state(run, expected_state="QUEUED", state="FAILED", updated_at_ms=11)
        service.repository.compare_and_set_run_state(run, expected_state="FAILED", state="QUEUED", updated_at_ms=12)
        assert len(wakes) == 3
    finally:
        release()
        service.repository.update_run_state(run, state="QUEUED", updated_at_ms=13)
        assert len(wakes) == 3
        service.shutdown()


def test_idle_worker_slot_wakes_when_a_run_is_queued(tmp_path, monkeypatch):
    from app.backtest import runtime
    from app.backtest.repository import BacktestRepository
    from app.backtest.runtime import BacktestRuntime, BacktestWorker

    # Without the wake-up the slot would not look again for a minute.
    monkeypatch.setattr(runtime, "_IDLE_POLL_SECONDS", 60.0)
    claimed = threading.Event()
    looked = threading.Event()
    services = []
    claim = BacktestRepository.claim_next_queued

    def observed_claim(self, **kwargs):
        record = claim(self, **kwargs)
        if record is None:
            looked.set()
        return record
    monkeypatch.setattr(BacktestRepository, "claim_next_queued", observed_claim)

    def execute(worker, service, record, *, owner):
        services.append(service)
        claimed.set()

    monkeypatch.setattr(BacktestWorker, "_execute", execute)
    settings = _settings(tmp_path, BACKTEST_MAX_ACTIVE_RUNS="1")
    host = BacktestRuntime.start(settings, local_data_dir=tmp_path / "local")
    # Another service on the same database, as the HTTP layer uses.
    api = BacktestService.start(settings, now_ms=1)
    try:
        assert looked.wait(10)  # the slot found nothing and is waiting
        queued = time.monotonic()
        api.create_run(_payload(), idempotency_key="wake", now_ms=2)
        assert claimed.wait(10)
        assert time.monotonic() - queued < 5
        # The long-lived worker opts its runs into the standby and the acknowledgement.
        assert services[0]._worker_standby is host.worker._standby
        stopped = time.monotonic()
    finally:
        host.shutdown()
        api.shutdown()
    assert time.monotonic() - stopped < 5


def test_shutdown_signalled_while_a_slot_clears_its_wakeup_still_stops_it(tmp_path, monkeypatch):
    from app.backtest import runtime
    from app.backtest.repository import BacktestRepository
    from app.backtest.runtime import BacktestRuntime

    monkeypatch.setattr(runtime, "_IDLE_POLL_SECONDS", 60.0)
    looked = threading.Event()
    claim = BacktestRepository.claim_next_queued

    def observed_claim(self, **kwargs):
        record = claim(self, **kwargs)
        if record is None:
            looked.set()
        return record
    monkeypatch.setattr(BacktestRepository, "claim_next_queued", observed_claim)
    host = BacktestRuntime.start(_settings(tmp_path, BACKTEST_MAX_ACTIVE_RUNS="1"), local_data_dir=tmp_path / "local")
    wake = host.worker._wakes[0]
    signals, clearing = [], threading.Event()
    set_wake, clear_wake = wake.set, wake.clear

    def counted_set():
        signals.append(1)
        set_wake()

    def late_clear():
        # Clear only after shutdown has set both the stop flag and this wake-up.
        clearing.set()
        deadline = time.monotonic() + 5
        while len(signals) < 2 and time.monotonic() < deadline:
            time.sleep(.001)
        clear_wake()
    try:
        assert looked.wait(10)  # the slot is idle in its wait
        wake.set, wake.clear = counted_set, late_clear
        wake.set()  # as a queued run would
        assert clearing.wait(10)
        stopped = time.monotonic()
    finally:
        host.shutdown()
    assert len(signals) == 2
    assert time.monotonic() - stopped < 5
