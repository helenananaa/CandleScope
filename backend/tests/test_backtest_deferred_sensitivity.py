"""#935: a run publishes its result first; its cost-sensitivity matrix follows in its own record."""
from dataclasses import replace
import multiprocessing
import os
from pathlib import Path
import sqlite3
import threading
import time
from types import SimpleNamespace

import pytest

import app.backtest.service as service_module
from app.backtest.errors import BacktestError
from app.backtest.identity import canonical_json
from app.backtest.reports import _report_digest, export_bundle, verify_report_hash
from app.backtest.sensitivity_record import REF, matrix_digest
from app.backtest.service import BacktestService
from app.backtest.strategy.builtin import build_builtin_provider
from app.backtest.strategy.python_provider import PythonHostProvider
from app.simulation import cost_sensitivity as costs
from scripts.benchmark_trade_strategy import events, settings
from tests.test_backtest_colocated import bars
from tests.test_backtest_control_plane import _payload
from tests.test_backtest_recovery_m10 import _InjectedWorkerDeath
from tests.test_trade_research_options import Orders, request

SWITCH = "BACKTEST_DEFERRED_SENSITIVITY_ENABLED"
V2 = {"execution_model_revision": "EXECUTION_REALISM_V2"}


def same_matrix(*completed):
    """Runs compared across lanes, switches or a resume stored the same matrix in their records.

    Their reports hold only REF, so report equality alone no longer covers the matrix.
    """
    views = [run["cost_sensitivity"] for run in completed]
    assert {view["state"] for view in views} == {"READY"}
    assert all(view["matrix"] == views[0]["matrix"] == run["result"]["cost_sensitivity"]
               for view, run in zip(views, completed))
    return True


def settled_matrix(service, run_id, timeout=10.0):
    """Wait for a published run's matrix record to leave COMPUTING and return its matrix."""
    deadline = time.monotonic() + timeout
    while (view := service.get_cost_sensitivity(run_id))["state"] == "COMPUTING":
        assert time.monotonic() < deadline, view
        time.sleep(0.02)
    assert view["state"] == "READY", view
    return view["matrix"]


def _case(kind):
    """(create request, execute method name, events, provider factory) for one kernel."""
    if kind.startswith("bar"):
        return (_payload(parameters={"fast": 3, "slow": 5}, **V2), "execute_bar_run", bars(300),
                lambda: build_builtin_provider("builtin-sma-cross-v1"))
    if kind == "trade":
        return request(False), "execute_trade_run", events(400, 10), Orders
    # Forty prints a bar let a fresh worker reuse its signal positions for the matrix.
    return request(True), "execute_dual_clock_run", events(2001, 40) if kind == "dual-offsets" else events(400, 10), Orders


def _service(path, *, chunked=False):
    path.mkdir(parents=True, exist_ok=True)
    config = settings(path, 100)
    if chunked:
        config = replace(config, max_report_bytes=20_000)
    return BacktestService.start(config, now_ms=1)


def _execute(path, monkeypatch, kind, *, deferred, chunked=False, **extra):
    monkeypatch.setenv(SWITCH, "1" if deferred else "0")
    body, method, tape, provider = _case(kind)
    service = _service(path, chunked=chunked)
    service._colocated_worker = kind == "dual-offsets"
    try:
        body = {key: value for key, value in {**body, **extra}.items() if value is not None}
        run = service.create_run(body, idempotency_key="same", now_ms=2)
        completed = getattr(service, method)(run["run_id"], events=tape, provider=provider(), now_ms=3)
        run_id = run["run_id"]
        row, _ = service.repository.get_cost_sensitivity(run_id)
        parts = service.repository.connection.execute(
            "SELECT COUNT(*) FROM backtest_report_parts WHERE run_id = ?", (run_id,)).fetchone()[0]
        return {"completed": completed, "row": row, "stored": service.get_report(run_id), "parts": parts,
                "summary": service.get_report_view(run_id), "view": service.get_cost_sensitivity(run_id),
                "export": service.export_run(run_id), "run": service.get_run(run_id)}
    finally:
        service.shutdown()


@pytest.mark.parametrize("kind,chunked", [("bar", False), ("bar", True), ("trade", False), ("dual", False),
                                          ("dual-offsets", False)])
def test_deferred_matrix_is_the_inline_matrix_and_the_result_is_unchanged(tmp_path, monkeypatch, kind, chunked):
    replays = []
    original = costs._replay_signal_ranges
    monkeypatch.setattr(costs, "_replay_signal_ranges", lambda *args: replays.append(True) or original(*args))
    old = _execute(tmp_path / "old", monkeypatch, kind, deferred=False, chunked=chunked)
    new = _execute(tmp_path / "new", monkeypatch, kind, deferred=True, chunked=chunked)
    if kind == "dual-offsets":
        assert replays == [True, True]
    matrix = old["stored"]["cost_sensitivity"]
    assert matrix["schemaVersion"] == "candlescope.cost-sensitivity/1" and old["row"] is None
    assert new["stored"]["cost_sensitivity"] == REF
    for name in ("decision_hash", "fill_hash", "ledger_hash"):
        assert new["completed"]["result"][name] == old["completed"]["result"][name]
    # The record holds the old inline matrix byte for byte, so every scenario hash is unchanged.
    assert new["row"]["state"] == "READY"
    assert new["row"]["matrix_json"] == canonical_json(matrix)
    assert new["row"]["matrix_hash"] == matrix["matrix_hash"] == new["view"]["matrixHash"]
    assert new["view"]["matrix"] == matrix and new["view"]["storage"] == "RECORD"
    # Only the moved matrix differs: putting it back reproduces the old report hash.
    report = new["stored"]
    assert report["hashes"]["report"] != old["stored"]["hashes"]["report"]
    assert _report_digest({**report, "cost_sensitivity": matrix}) == old["stored"]["hashes"]["report"]
    assert {**report, "runId": None, "cost_sensitivity": None, "hashes": None} == {
        **old["stored"], "runId": None, "cost_sensitivity": None, "hashes": None}
    assert verify_report_hash(report) and new["summary"]["reportHash"] == report["hashes"]["report"]
    assert new["summary"]["summary"]["cost_sensitivity"] == REF
    assert (new["parts"] > 0) == (old["parts"] > 0) == chunked
    # In memory the run returns the matrix as before, plus the record's view.
    assert new["completed"]["result"]["cost_sensitivity"] == matrix
    assert new["completed"]["cost_sensitivity"] == new["view"]
    assert "cost_sensitivity" not in old["completed"]


def test_result_is_readable_while_the_matrix_is_computing(tmp_path, monkeypatch):
    monkeypatch.delenv(SWITCH, raising=False)
    body, method, tape, provider = _case("trade")
    service = _service(tmp_path)
    run_id = service.create_run(body, idempotency_key="first", now_ms=2)["run_id"]
    entered, release = threading.Event(), threading.Event()
    original = service._build_cost_sensitivity

    def held(*args, **kwargs):
        entered.set()
        assert release.wait(10)
        return original(*args, **kwargs)

    monkeypatch.setattr(service, "_build_cost_sensitivity", held)
    seen = []
    stop = service.repository.run_updates.listen_commits(
        run_id, lambda: seen.append(service.repository.cost_sensitivity_status(run_id)))
    outcome = {}
    worker = threading.Thread(target=lambda: outcome.update(completed=getattr(service, method)(
        run_id, events=tape, provider=provider(), now_ms=3)))
    try:
        worker.start()
        assert entered.wait(10)
        assert service.get_run(run_id)["state"] == "COMPLETED"
        report = service.get_report(run_id)
        assert verify_report_hash(report) and report["cost_sensitivity"] == REF
        view = service.get_cost_sensitivity(run_id)
        assert view["state"] == "COMPUTING" and view["matrix"] is None
        assert view["reportHash"] == report["hashes"]["report"]
        assert ("COMPUTING", None) in seen
        computing = service.export_run(run_id)
        assert computing["manifest"]["costSensitivity"] == {"state": "COMPUTING", "matrixHash": None}
        service.repository.save_result_replay_note(
            run_id, "sha256:" + "cd" * 32, report["hashes"]["report"], "n1", expected_revision=0,
            cursor=1, time_ms=None, body="note", saved_at_ms=4)
        release.set()
        worker.join(10)
        assert seen[-1] == ("READY", None)
        ready = service.export_run(run_id)
        assert ready["manifest"]["reportHash"] == computing["manifest"]["reportHash"]
        assert ready["manifest"]["costSensitivity"]["matrixHash"] == ready["cost_sensitivity"]["matrixHash"]
        assert ready["cost_sensitivity"]["matrix"] == outcome["completed"]["result"]["cost_sensitivity"]
        assert ready["report"] == computing["report"] and ready["csv"] == computing["csv"]
        # A note bound to the report hash stays listed: the matrix does not change that hash.
        assert [note["id"] for note in service.repository.result_replay_notes(
            run_id, "sha256:" + "cd" * 32, report["hashes"]["report"], 10)] == ["n1"]
    finally:
        release.set()
        stop()
        service.shutdown()


def test_a_read_that_began_before_completion_is_not_ready_rather_than_corrupt(tmp_path, monkeypatch):
    monkeypatch.delenv(SWITCH, raising=False)
    body, method, tape, provider = _case("trade")
    service = _service(tmp_path)
    try:
        run_id = service.create_run(body, idempotency_key="race", now_ms=2)["run_id"]
        before = service.repository.get_cost_sensitivity(run_id)
        assert before == (None, None)
        getattr(service, method)(run_id, events=tape, provider=provider(), now_ms=3)
        # The first read saw neither record nor report; the report and its REF committed after it.
        monkeypatch.setattr(service.repository, "get_cost_sensitivity", lambda _run_id: before)
        with pytest.raises(BacktestError, match="not ready"):
            service.get_cost_sensitivity(run_id)
    finally:
        service.shutdown()


@pytest.mark.parametrize("extra", [{"cost_sensitivity_mode": "SKIP"}, {"execution_model_revision": None},
                                   {"study_id": "st_owner"}])
def test_runs_without_a_deferred_matrix_keep_their_reports(tmp_path, monkeypatch, extra):
    outcomes = [_execute(tmp_path / str(deferred), monkeypatch, "trade", deferred=deferred, **extra)
                for deferred in (False, True)]
    assert outcomes[0]["stored"] == {**outcomes[1]["stored"], "runId": outcomes[0]["stored"]["runId"]}
    expected = {"cost_sensitivity_mode": "SKIP"} == extra and "SKIPPED" or (
        "study_id" in extra and "READY" or "NOT_APPLICABLE")
    for outcome in outcomes:
        assert outcome["row"] is None and "cost_sensitivity" not in outcome["completed"]
        assert outcome["view"]["state"] == expected and outcome["view"]["storage"] == "REPORT"
        assert outcome["export"] == export_bundle(outcome["run"], outcome["stored"])
        assert "costSensitivity" not in outcome["export"]["manifest"]


def test_old_inline_report_reads_verifies_and_exports_as_before(tmp_path, monkeypatch):
    old = _execute(tmp_path, monkeypatch, "bar", deferred=False)
    assert old["export"] == export_bundle(old["run"], old["stored"])
    assert "costSensitivity" not in old["export"]["manifest"] and "cost_sensitivity" not in old["export"]
    assert old["view"]["state"] == "READY" and old["view"]["storage"] == "REPORT"
    assert old["view"]["matrix"] == old["stored"]["cost_sensitivity"]
    service = _service(tmp_path)
    try:
        assert service.recover_expired_leases(now_ms=10**13, recover_orphans=True) == []
        assert service.repository.get_cost_sensitivity(old["run"]["run_id"])[0] is None
    finally:
        service.shutdown()


@pytest.mark.parametrize("failure", ["error", "deadline"])
def test_a_failed_matrix_leaves_the_published_run_completed(tmp_path, monkeypatch, failure):
    monkeypatch.delenv(SWITCH, raising=False)
    body, method, tape, provider = _case("bar")
    service = _service(tmp_path)
    original = service._build_cost_sensitivity

    def matrix(*args, **kwargs):
        if failure == "error":
            raise BacktestError("BUDGET_EXCEEDED", "matrix ran out")
        value = original(*args, **kwargs)
        monkeypatch.setattr(service_module, "time", SimpleNamespace(monotonic=lambda: float("inf"), time=time.time))
        return value

    monkeypatch.setattr(service, "_build_cost_sensitivity", matrix)
    try:
        run_id = service.create_run(body, idempotency_key="fail", now_ms=2)["run_id"]
        completed = getattr(service, method)(run_id, events=tape, provider=provider(), now_ms=3)
        assert completed["state"] == service.get_run(run_id)["state"] == "COMPLETED"
        assert completed["cost_sensitivity"]["state"] == "FAILED"
        assert completed["cost_sensitivity"]["error"]["code"] == "BUDGET_EXCEEDED"
        assert completed["result"]["cost_sensitivity"] == REF
        assert verify_report_hash(service.get_report(run_id))
        assert service.get_cost_sensitivity(run_id) == completed["cost_sensitivity"]
    finally:
        service.shutdown()


def test_cancel_ends_a_computing_matrix_and_keeps_the_result(tmp_path, monkeypatch):
    monkeypatch.delenv(SWITCH, raising=False)
    body, method, tape, provider = _case("trade")
    service = _service(tmp_path)
    entered, release = threading.Event(), threading.Event()
    original = service._build_cost_sensitivity

    def held(*args, **kwargs):
        entered.set()
        assert release.wait(10)
        return original(*args, **kwargs)

    monkeypatch.setattr(service, "_build_cost_sensitivity", held)
    run_id = service.create_run(body, idempotency_key="cancel", now_ms=2)["run_id"]
    outcome = {}
    worker = threading.Thread(target=lambda: outcome.update(completed=getattr(service, method)(
        run_id, events=tape, provider=provider(), now_ms=3)))
    try:
        worker.start()
        assert entered.wait(10)
        cancelled = service.cancel_run(run_id, now_ms=5)
        assert cancelled["state"] == "COMPLETED"
        assert cancelled["cost_sensitivity"]["state"] == "FAILED"
        assert cancelled["cost_sensitivity"]["error"]["code"] == "CANCELLED"
        with pytest.raises(BacktestError, match="already terminal"):
            service.cancel_run(run_id, now_ms=6)
        release.set()
        worker.join(10)
        # The late READY write is refused; the record keeps the cancellation.
        assert outcome["completed"]["cost_sensitivity"]["state"] == "FAILED"
        assert service.get_cost_sensitivity(run_id)["error"]["code"] == "CANCELLED"
    finally:
        release.set()
        service.shutdown()


def test_interruption_and_recovery_settle_a_computing_matrix(tmp_path, monkeypatch):
    monkeypatch.delenv(SWITCH, raising=False)
    body, method, tape, provider = _case("trade")

    def crash(point, details):
        if point == "before_cost_sensitivity":
            raise _InjectedWorkerDeath("power loss")

    service = BacktestService.start(settings(tmp_path, 100), fault_injector=crash, now_ms=1)
    try:
        run_id = service.create_run(body, idempotency_key="crash", now_ms=2)["run_id"]
        with pytest.raises(_InjectedWorkerDeath):
            getattr(service, method)(run_id, events=tape, provider=provider(), now_ms=3)
        assert service.get_run(run_id)["state"] == "COMPLETED"
        view = service.get_cost_sensitivity(run_id)
        assert view["state"] == "INTERRUPTED" and view["error"]["code"] == "WORKER_INTERRUPTED"
        repository = service.repository
        generation = int(service.get_run(run_id)["generation"])
        # A late failure cannot overwrite a settled record.
        assert not repository.end_cost_sensitivity(run_id, state="FAILED", code="X", message="late",
                                                   updated_at_ms=4)
        assert service.get_cost_sensitivity(run_id) == view
        matrix = {"schemaVersion": "candlescope.cost-sensitivity/1", "scenarios": []}
        matrix["matrix_hash"] = matrix_digest(matrix)

        def computing(lease_expires=None, owner="w1"):
            repository.connection.execute("UPDATE backtest_cost_sensitivity SET state = 'COMPUTING', "
                                          "failure_code = NULL, failure_message = NULL WHERE run_id = ?", (run_id,))
            repository.connection.execute("DELETE FROM backtest_job_leases")
            if lease_expires is not None:
                repository.connection.execute("INSERT INTO backtest_job_leases VALUES (?, ?, 1, ?)",
                                              (run_id, owner, lease_expires))
            repository.connection.commit()

        def state():
            return repository.cost_sensitivity_status(run_id)[0]

        computing(lease_expires=1_000)          # a live lease: its worker may still finish
        service.recover_expired_leases(now_ms=500, recover_orphans=True)
        assert state() == "COMPUTING"
        service.recover_expired_leases(now_ms=2_000)   # the lease expired
        assert state() == "INTERRUPTED"
        # Its worker was only stalled (a laptop asleep): the matrix it then finishes is kept.
        assert repository.end_cost_sensitivity(run_id, state="READY", matrix_json=canonical_json(matrix),
                                               matrix_hash=matrix["matrix_hash"], updated_at_ms=2_100)
        ready = service.get_cost_sensitivity(run_id)
        assert ready["state"] == "READY" and ready["matrix"] == matrix and ready["error"] is None
        computing()
        # A supervisor cleaning up after a superseded generation leaves the matrix alone.
        assert not repository.end_cost_sensitivity(run_id, state="FAILED", code="X", message="old",
                                                   updated_at_ms=2_200, generation=generation - 1)
        assert not repository.interrupt_cost_sensitivity(run_id, now_ms=2_200, generation=generation - 1)
        assert state() == "COMPUTING"
        assert repository.interrupt_cost_sensitivity(run_id, now_ms=2_200, generation=generation)
        assert state() == "INTERRUPTED"
        computing()                             # no lease at all, seen at startup only
        service.recover_expired_leases(now_ms=2_000)
        assert state() == "COMPUTING"
        service.recover_expired_leases(now_ms=2_000, recover_orphans=True)
        assert state() == "INTERRUPTED"
        computing(lease_expires=10**13)         # the lease holder returns without settling
        repository.release_lease(run_id, owner="someone-else", now_ms=3_000)
        assert state() == "COMPUTING"
        repository.release_lease(run_id, owner="w1", now_ms=3_000)
        assert state() == "INTERRUPTED"
    finally:
        service.shutdown()


@pytest.mark.parametrize("tamper", ["matrix_json", "matrix_hash", "report_hash", "missing"])
def test_a_damaged_or_missing_record_is_reported_corrupt(tmp_path, monkeypatch, tamper):
    new = _execute(tmp_path, monkeypatch, "trade", deferred=True)
    run_id = new["run"]["run_id"]
    connection = sqlite3.connect(tmp_path / "backtest.db")
    if tamper == "missing":
        connection.execute("DELETE FROM backtest_cost_sensitivity")
    else:
        value = new["row"][tamper].replace('"fill_count":', '"fill_count":1') if tamper == "matrix_json" else "sha256:" + "0" * 64
        connection.execute(f"UPDATE backtest_cost_sensitivity SET {tamper} = ?", (value,))
    connection.commit()
    connection.close()
    service = _service(tmp_path)
    try:
        with pytest.raises(BacktestError, match="REPORT_CORRUPT"):
            service.get_cost_sensitivity(run_id)
        with pytest.raises(BacktestError, match="REPORT_CORRUPT"):
            service.export_run(run_id)
        assert verify_report_hash(service.get_report(run_id))
    finally:
        service.shutdown()


def test_an_existing_v9_database_gains_the_table_without_a_migration_copy(tmp_path):
    database = tmp_path / "backtest.db"
    _service(tmp_path).shutdown()
    connection = sqlite3.connect(database)
    connection.execute("DROP TABLE backtest_cost_sensitivity")
    connection.commit()
    connection.close()
    _service(tmp_path).shutdown()
    connection = sqlite3.connect(database)
    try:
        assert connection.execute("SELECT schema_version FROM backtest_schema_meta").fetchall() == [(9,)]
        assert connection.execute("SELECT name FROM sqlite_master WHERE name = 'backtest_cost_sensitivity'").fetchone()
    finally:
        connection.close()
    assert not list(tmp_path.glob("backtest.db.pre-*"))


def _held_matrix_bundle(path):
    """A trusted Python strategy whose worker holds its matrix while a marker file exists."""
    bundle = path / "held"
    bundle.mkdir()
    (bundle / "hold").touch()
    (bundle / "strategy.py").write_text('''from pathlib import Path
import time
from candlescope_backtest_sdk import TargetPosition
import app.backtest.service as service_module

_build = service_module.BacktestService._build_cost_sensitivity
def _held(self, *args, **kwargs):
    Path(__file__).with_name("entered").touch()
    while Path(__file__).with_name("hold").exists():
        time.sleep(0.01)
    return _build(self, *args, **kwargs)
service_module.BacktestService._build_cost_sensitivity = _held

class Strategy:
 def prepare(self, context): self.seen = 0
 def warmup(self, frame): pass
 def step(self, frame):
  self.seen = frame.sequence
  return TargetPosition(quantity="1" if frame.sequence % 10 < 5 else "0")
 def on_execution_report(self, report): pass
 def snapshot(self): return {"seen": self.seen}
 def restore(self, payload): self.seen = payload["seen"]
 def close(self): pass
''', encoding="utf-8")
    return bundle


@pytest.mark.parametrize("ending", ["ready", "cancel", "crash"])
def test_colocated_worker_publishes_first_and_its_supervisor_settles_the_matrix(tmp_path, monkeypatch, ending):
    monkeypatch.delenv(SWITCH, raising=False)
    monkeypatch.setenv("BACKTEST_PYTHON_TRUSTED_LOCAL_ENABLED", "1")
    monkeypatch.setenv("BACKTEST_COLOCATED_BAR_ENABLED", "1")
    bundle = _held_matrix_bundle(tmp_path)
    service = _service(tmp_path)
    run_id = service.create_run(_payload(**V2), idempotency_key=ending, now_ms=2)["run_id"]
    outcome = {}

    def execute():
        try:
            outcome["completed"] = service.execute_bar_run(run_id, events=bars(), now_ms=3, provider=PythonHostProvider(
                bundle, mode="TRUSTED_LOCAL", trusted_confirmed=True))
        except BaseException as exc:
            outcome["error"] = exc

    worker = threading.Thread(target=execute)
    try:
        worker.start()
        deadline = time.monotonic() + 60
        while not (bundle / "entered").exists():
            assert time.monotonic() < deadline and worker.is_alive()
            time.sleep(0.02)
        assert service.get_run(run_id)["state"] == "COMPLETED"
        assert verify_report_hash(service.get_report(run_id))
        assert service.get_cost_sensitivity(run_id)["state"] == "COMPUTING"
        if ending == "ready":
            (bundle / "hold").unlink()
        elif ending == "cancel":
            service.cancel_run(run_id, now_ms=5)
        else:
            [child] = [p for p in multiprocessing.active_children() if p.name == f"backtest-run-{run_id}"]
            os.kill(child.pid, 9)
        worker.join(30)
        assert not worker.is_alive()
        view = service.get_cost_sensitivity(run_id)
        if ending == "ready":
            assert outcome["completed"]["execution_lane"] == "COLOCATED_BAR_V1"
            assert view["state"] == "READY" and outcome["completed"]["cost_sensitivity"] == view
            assert outcome["completed"]["result"]["cost_sensitivity"] == view["matrix"]
        else:
            assert isinstance(outcome["error"], BacktestError)
            assert view["state"] == "FAILED"
            assert view["error"]["code"] == ("CANCELLED" if ending == "cancel" else "PROVIDER_CRASH_UNRECOVERABLE")
        assert service.get_run(run_id)["state"] == "COMPLETED"
        assert not [p for p in multiprocessing.active_children() if p.name.startswith("backtest-run-")]
    finally:
        (bundle / "hold").unlink(missing_ok=True)
        worker.join(30)
        service.shutdown()


def test_http_serves_the_record_and_exports_it_with_the_report(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.api.v1.backtests import router

    monkeypatch.delenv(SWITCH, raising=False)
    body, method, tape, provider = _case("trade")
    service = _service(tmp_path)
    api = FastAPI()
    api.include_router(router, prefix="/api/v1")
    api.state.backtest_service = service
    client = TestClient(api)
    try:
        run_id = service.create_run(body, idempotency_key="http", now_ms=2)["run_id"]
        completed = getattr(service, method)(run_id, events=tape, provider=provider(), now_ms=3)
        served = client.get(f"/api/v1/backtests/runs/{run_id}/cost-sensitivity")
        assert served.status_code == 200 and served.json() == completed["cost_sensitivity"]
        exported = client.get(f"/api/v1/backtests/runs/{run_id}/export").json()
        assert exported["manifest"]["costSensitivity"]["state"] == "READY"
        assert exported["cost_sensitivity"]["matrix"] == completed["result"]["cost_sensitivity"]
        assert exported["report"] == service.get_report(run_id)
        assert client.get("/api/v1/backtests/runs/bt_missing/cost-sensitivity").status_code >= 400
    finally:
        service.shutdown()


def test_a_worker_that_keeps_only_an_acknowledgement_releases_the_report_first(tmp_path, monkeypatch):
    monkeypatch.delenv(SWITCH, raising=False)
    body, method, tape, provider = _case("trade")
    service = _service(tmp_path)
    service._acknowledges_only = True
    original = service._build_cost_sensitivity
    held = []
    monkeypatch.setattr(service, "_build_cost_sensitivity", lambda *a, **k: held.append(True) or original(*a, **k))
    try:
        run_id = service.create_run(body, idempotency_key="ack", now_ms=2)["run_id"]
        completed = getattr(service, method)(run_id, events=tape, provider=provider(), now_ms=3)
        assert held == [True] and "report" not in completed
        assert completed["cost_sensitivity"]["state"] == "READY"
        assert verify_report_hash(service.get_report(run_id))
    finally:
        service.shutdown()
