"""Backtest worker start-up: lean worker imports and the queue wake-up (#920)."""
import os
from pathlib import Path
import subprocess
import sys
import threading
import time

import pytest

from app.backtest.service import BacktestService
from tests.test_backtest_control_plane import _settings, _payload

BACKEND = Path(__file__).resolve().parents[1]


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
        stopped = time.monotonic()
    finally:
        host.shutdown()
        api.shutdown()
    assert time.monotonic() - stopped < 5
