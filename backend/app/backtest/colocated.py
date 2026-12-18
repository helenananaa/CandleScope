"""Supervised whole-run BAR/dual-clock/per-trade worker for built-ins and trusted Python only."""

from __future__ import annotations

import logging
import multiprocessing
import os
import threading
import sys
import time
import json
from pathlib import Path
from dataclasses import fields, replace

from app.core.config import getenv
from .errors import BacktestError
from .chart_book import DUAL_MODES
from .strategy.isolated import IsolatedStrategyProvider
from .strategy.python_provider import PythonHostProvider


_LANES = {
    "BAR_APPROX": ("BACKTEST_COLOCATED_BAR_ENABLED", "COLOCATED_BAR_V1"),
    **{mode: ("BACKTEST_COLOCATED_DUAL_CLOCK_ENABLED", "COLOCATED_DUAL_CLOCK_V1") for mode in DUAL_MODES},
    "TRADE_TAPE": ("BACKTEST_COLOCATED_TRADE_ENABLED", "COLOCATED_TRADE_V1"),
    "AGG_TRADE_TAPE": ("BACKTEST_COLOCATED_TRADE_ENABLED", "COLOCATED_TRADE_V1"),
}


def provider_spec(provider, *, fidelity="BAR_APPROX"):
    flag = _LANES[fidelity][0]
    if getenv(flag, "1").strip() != "1":
        return None
    if type(provider) is IsolatedStrategyProvider and provider._process is None and not provider._terminated:
        return {"kind": "builtin", "revision": provider._revision_id,
                "call_timeout": provider._step_timeout_s}
    if type(provider) is PythonHostProvider and provider.runner.mode == "TRUSTED_LOCAL" and provider.runner._process is None and not provider.runner.editor_authorized:
        return {"kind": "python", "bundle": provider.bundle_dir.resolve(),
                "entrypoint": provider.entrypoint, "parameters": provider.parameters,
                "call_timeout": provider.runner.step_timeout_s,
                "bound_transcript": provider.runner._bound_transcript}
    return None


class _GuardedProvider:
    """Publish deadlines in shared memory, without a per-call IPC exchange."""
    def __init__(self, provider, deadline, step_timeout, call_timeout):
        self.provider = provider
        self.deadline = deadline
        self.step_timeout = step_timeout
        self.call_timeout = call_timeout
        self._description = None

    def describe(self):
        # This wrapper only owns the built-in and SDK providers constructed
        # below. Their per-session capabilities are read-only host metadata.
        if self._description is None:
            self.deadline.value = time.monotonic() + 5.0
            try:
                self._description = self.provider.describe()
            finally:
                self.deadline.value = 0.0
        return self._description

    def __getattr__(self, name):
        method = getattr(self.provider, name)
        if not callable(method):
            return method
        def invoke(*args, **kwargs):
            if name in {"prepare", "restore"}:
                self._description = None
            timeout = (min(self.step_timeout, self.call_timeout) if name in {"step", "warmup"}
                       else self.call_timeout if name == "on_execution_report" else 5.0)
            self.deadline.value = time.monotonic() + timeout
            try:
                return method(*args, **kwargs)
            finally:
                self.deadline.value = 0.0
        # Provider method identities are fixed for these owned adapters; user
        # Python strategy methods are still dispatched dynamically by the runner.
        setattr(self, name, invoke)
        return invoke


_START_SECONDS = 15.0
# Hashes that identify the stored result; the acknowledgement carries only these.
_ACK_HASHES = ("decision_hash", "fill_hash", "ledger_hash", "report_hash")


def _acknowledgement(completed):
    result = completed.get("result") or {}
    return {
        "run_id": completed["run_id"], "state": completed["state"], "generation": completed["generation"],
        "execution_lane": completed["execution_lane"], "worker_python": completed["worker_python"],
        "result_hashes": {name: result[name] for name in _ACK_HASHES if name in result},
    }


def _worker(connection, settings, run_id, spec, events, options, call_deadline, commit_revision, log_fd=None,
            ack=False):
    from .service import BacktestService
    from .strategy.pine_adapter import PineStrategyProvider
    from .strategy.registry import build_default_strategy_registry
    from .strategy.local_python import LocalPythonRunner

    service = None
    release_commits = None
    working_directory = Path.cwd()
    stdout, stderr = sys.stdout, sys.stderr
    try:
        if log_fd is not None:
            os.dup2(log_fd, 1)
            os.dup2(log_fd, 2)
            os.close(log_fd)
            sys.stdout = os.fdopen(os.dup(1), "w", buffering=1, encoding="utf-8")
            sys.stderr = os.fdopen(os.dup(2), "w", buffering=1, encoding="utf-8")
        service = BacktestService.start(settings)
        def committed():
            with commit_revision.get_lock():
                commit_revision.value += 1
        release_commits = service.repository.run_updates.listen_commits(run_id, committed)
        service._colocated_worker = True
        service._acknowledges_only = ack
        if spec["kind"] == "python":
            from .strategy.python_runner import SDK_SRC
            sys.path.insert(0, str(SDK_SRC))
            # Relative file access has always been rooted in the immutable bundle.
            os.chdir(spec["bundle"])
            record = service.get_run(run_id)
            config = json.loads(str(record["config_json"]))
            if config.get("python_execution_protocol") == "MARKET_BATCH_V1":
                from .strategy.python_market_batch import PythonMarketBatchProvider
                provider = PythonMarketBatchProvider(spec["bundle"], events, entrypoint=spec["entrypoint"],
                    warmup_events=service._resolve_warmup(record, options.get("warmup_events")))
            else:
                provider = PythonHostProvider.__new__(PythonHostProvider)
                provider.bundle_dir = spec["bundle"]
                provider.entrypoint = spec["entrypoint"]
                provider.parameters = spec["parameters"]
                provider.runner = LocalPythonRunner(bound_transcript=spec["bound_transcript"])
        else:
            revision = spec["revision"]
            provider = (PineStrategyProvider() if revision == "pine-long-flat-v1"
                        else build_default_strategy_registry().build(revision))
        guarded = _GuardedProvider(provider, call_deadline, settings.provider_step_timeout_ms / 1000,
                                   spec["call_timeout"])
        call_deadline.value = 0.0
        fidelity = service.get_run(run_id)["fidelity_mode"]
        execute_run = (service.execute_dual_clock_run if fidelity in DUAL_MODES else
                       service.execute_bar_run if fidelity == "BAR_APPROX" else service.execute_trade_run)
        completed = execute_run(run_id, events=events, provider=guarded, **options)
        completed["execution_lane"] = _LANES[fidelity][1]
        completed["worker_python"] = sys.executable
        # The result and report are already committed. A caller that only
        # needs to know the run finished skips pickling the whole record.
        connection.send(("ok", _acknowledgement(completed) if ack else completed))
    except BaseException as exc:
        connection.send(("error", (getattr(exc, "code", "PROVIDER_CRASH_UNRECOVERABLE"), str(exc))))
    finally:
        if log_fd is not None:
            sys.stdout.close()
            sys.stderr.close()
        sys.stdout, sys.stderr = stdout, stderr
        if release_commits is not None:
            release_commits()
        if service is not None:
            service.shutdown()
        os.chdir(working_directory)
        connection.close()


def _standby(connection, jobs, call_deadline, commit_revision, attached, log_fd):
    """Make the imports _worker makes before a run exists, then serve exactly one run."""
    from . import spawn_events
    from .service import BacktestService  # noqa: F401
    from .strategy.pine_adapter import PineStrategyProvider  # noqa: F401
    from .strategy.registry import build_default_strategy_registry  # noqa: F401
    from .strategy.local_python import LocalPythonRunner  # noqa: F401

    spawn_events._standby_attached = attached
    try:
        connection.send(("ready", None))
        settings, run_id, spec, events, options, ack = jobs.recv()
    except (EOFError, BrokenPipeError):
        return  # discarded before a run arrived
    except BaseException as exc:
        # The run could not be decoded, for example a damaged event buffer.
        connection.send(("error", ("PROVIDER_CRASH_UNRECOVERABLE", str(exc))))
        return
    finally:
        jobs.close()
    _worker(connection, settings, run_id, spec, events, options, call_deadline, commit_revision, log_fd, ack)


def _environment():
    # What a spawned interpreter inherits when it starts. A standby serves a
    # run only while these are unchanged, so it never runs with stale switches.
    return dict(os.environ), os.getcwd(), tuple(sys.path)


_MAPPED_TRANSFER = ("BACKTEST_COMPACT_SPAWN_ENABLED", "BACKTEST_COLUMNAR_SPAWN_ENABLED", "BACKTEST_MAPPED_SPAWN_ENABLED")


def _keeps_cold_start(events):
    # A cold worker reads a large batch straight from its start pipe, or maps
    # it from an anonymous file on Linux. A running standby would receive it as
    # one pipe message and hold that whole message while decoding it. Only a
    # Windows mapping, which passes just a name, suits a standby.
    from .spawn_events import _LARGE_BATCH

    return len(events) >= _LARGE_BATCH and (
        os.name != "nt" or any(getenv(name, "1").strip() != "1" for name in _MAPPED_TRANSFER))


class _RunProcess:
    """One spawned run worker with its pipes and shared supervision values."""

    def __init__(self, context, *, standby):
        from .spawn_events import SpawnMapping

        self.mapping = SpawnMapping(context, standby=standby)
        self.results, self.child_results = context.Pipe(duplex=False)
        self.child_jobs, self.jobs = context.Pipe(duplex=False) if standby else (None, None)
        self.deadline = context.RawValue("d", 0.0)
        # One shared counter coalesces committed child updates. The supervisor
        # already wakes for deadlines/control; no per-event pipe payload or extra
        # database polling is introduced for result subscriptions.
        self.commit_revision = context.Value("Q", 0)
        self.read_fd, self.write_fd = os.pipe()
        self.overflow = threading.Event()
        self.process = None
        self.reader = None
        self.job = None
        self.environment = None

    @classmethod
    def standby(cls, context):
        from .worker_stdio import SpawnWriter

        worker = cls(context, standby=True)
        try:
            worker.environment = _environment()
            worker.process = context.Process(target=_standby, args=(
                worker.child_results, worker.child_jobs, worker.deadline, worker.commit_revision,
                worker.mapping.attached, SpawnWriter(worker.write_fd),
            ), name="backtest-standby", daemon=True)
            worker.process.start()
            worker.started()
        except BaseException:
            worker.discard()
            raise
        return worker

    def started(self):
        self.child_results.close()
        if self.child_jobs is not None:
            self.child_jobs.close()
        os.close(self.write_fd)
        self.write_fd = None

    def usable(self):
        return self.process.is_alive() and self.environment == _environment()

    def drain(self, limit):
        def drain():
            size = 0
            try:
                while chunk := os.read(self.read_fd, 16384):
                    size += len(chunk)
                    if size > limit:
                        self.overflow.set()
                        return
            except OSError:
                return
        self.reader = threading.Thread(target=drain, name="backtest-run-stderr", daemon=True)
        self.reader.start()

    def send_job(self):
        job, self.job = self.job, None
        self.jobs.send_bytes(job)
        self.jobs.close()

    def stop(self):
        if self.process is not None and self.process.pid is not None and self.process.is_alive():
            self.process.terminate()
            self.process.join(2)
            if self.process.is_alive():
                self.process.kill()
                self.process.join(2)

    def close(self):
        self.mapping.close()
        self.results.close()
        self.child_results.close()
        for end in (self.jobs, self.child_jobs):
            if end is not None:
                end.close()
        if self.process is not None and self.process.pid is not None:
            self.process.join(2)
            if self.process.is_alive():
                self.process.terminate()
                self.process.join(2)
            self.process.close()
        if self.reader is not None:
            self.reader.join(2)
        os.close(self.read_fd)
        if self.write_fd is not None:
            os.close(self.write_fd)

    def discard(self):
        """Stop a standby that never received a run; it holds no run state."""
        self.stop()
        self.close()


class WorkerStandby:
    """One pre-started run worker, owned by the long-lived BacktestWorker.

    The process imports the run stack, then waits for exactly one run and exits
    when it finishes. Taking it starts its replacement in the background, so
    runs that follow each other also find one ready. Each run still gets a new
    process. The first standby starts when the first run asks for one, so that
    run is a cold start.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._ready = None
        self._starting = False
        self._closed = False

    def take(self):
        enabled = getenv("BACKTEST_STANDBY_WORKER_ENABLED", "1").strip() == "1"
        with self._lock:
            worker, self._ready = self._ready, None
        if worker is not None and not (enabled and worker.usable()):
            worker.discard()
            worker = None
        if enabled:
            self._replenish()
        return worker

    def _replenish(self):
        with self._lock:
            if self._closed or self._starting or self._ready is not None:
                return
            self._starting = True
        try:
            threading.Thread(target=self._start, name="backtest-run-standby-start", daemon=True).start()
        except RuntimeError:
            # No thread for the replacement this time. The current run goes
            # ahead, and the next take() tries again.
            logging.getLogger(__name__).warning("Backtest standby worker did not start", exc_info=True)
            with self._lock:
                self._starting = False

    def _start(self):
        worker = None
        try:
            worker = _RunProcess.standby(multiprocessing.get_context("spawn"))
        except Exception:
            logging.getLogger(__name__).warning("Backtest standby worker did not start", exc_info=True)
        with self._lock:
            self._starting = False
            if worker is not None and not self._closed and self._ready is None:
                self._ready, worker = worker, None
        if worker is not None:
            worker.discard()

    def close(self):
        with self._lock:
            self._closed = True
            worker, self._ready = self._ready, None
        if worker is not None:
            worker.discard()


def execute(service, run_id, spec, events, options):
    from .worker_stdio import SpawnWriter
    from .spawn_events import pack_events
    from .strategy.python_runner import MAX_STDERR_BYTES
    from multiprocessing.reduction import ForkingPickler

    context = multiprocessing.get_context("spawn")
    settings = replace(service.settings, **{
        item.name: getattr(service.settings, item.name).resolve()
        for item in fields(service.settings)
        if isinstance(getattr(service.settings, item.name), Path)
    })
    generation = int(service.get_run(run_id)["generation"])
    overall_deadline = time.monotonic() + service.settings.max_run_seconds
    # Only the long-lived BacktestWorker sets a standby. It discards the
    # returned record, so its runs also return a short acknowledgement.
    standby = getattr(service, "_worker_standby", None)
    ack = standby is not None
    worker = None if standby is None or _keeps_cold_start(events) else standby.take()
    cold = worker is None
    if cold:
        worker = _RunProcess(context, standby=False)
        worker.process = context.Process(target=_worker, args=(
            worker.child_results, settings, run_id, spec, pack_events(events, mapping=worker.mapping), options,
            worker.deadline, worker.commit_revision, SpawnWriter(worker.write_fd), ack,
        ), name=f"backtest-run-{run_id}", daemon=True)
    else:
        worker.process.name = f"backtest-run-{run_id}"
    mapping, deadline, commit_revision = worker.mapping, worker.deadline, worker.commit_revision
    parent, process, overflow = worker.results, worker.process, worker.overflow
    observed_revision = 0
    try:
        # A cold start and a standby both get the same start budget from here.
        deadline.value = time.monotonic() + _START_SECONDS
        if cold:
            process.start()
            worker.started()
        else:
            worker.job = ForkingPickler.dumps(
                (settings, run_id, spec, pack_events(events, mapping=mapping), options, ack))
        worker.drain(MAX_STDERR_BYTES)
        while True:
            if mapping.attached.value:
                mapping.close()
            if overflow.is_set():
                raise BacktestError("STDERR_TOO_LARGE", "worker stderr exceeded budget")
            if parent.poll(.05):
                status, result = parent.recv()
                if status == "ready" and worker.job is not None:
                    # The standby finished its imports and is reading its job.
                    worker.send_job()
                    continue
                # Publish the final committed state before returning or raising,
                # even if the whole run completed within one supervisor tick.
                service.repository.run_updates.notify(run_id)
                if status == "ok":
                    if overflow.is_set():
                        raise BacktestError("STDERR_TOO_LARGE", "worker stderr exceeded budget")
                    return result
                if status != "error":
                    raise BacktestError("PROVIDER_CRASH_UNRECOVERABLE", "whole-run worker sent an unexpected message")
                raise BacktestError(*result)
            revision = observed_revision
            commit_lock = commit_revision.get_lock()
            # A killed child can leave its mutex held. Notifications are
            # advisory: never block cancellation/deadline supervision on it.
            if commit_lock.acquire(False):
                try:
                    revision = commit_revision.get_obj().value
                finally:
                    commit_lock.release()
            if revision != observed_revision:
                observed_revision = revision
                service.repository.run_updates.notify(run_id)
            current = service.repository.get_run_by_id(run_id)
            if current is None or int(current["generation"]) != generation or current["state"] in {"CANCELLED", "CANCELLING"}:
                raise BacktestError("IDENTITY_MUTATION", "backtest run was cancelled or superseded")
            # A completed run may still be computing its cost-sensitivity matrix (#935).
            if current["state"] == "COMPLETED" and service.repository.cost_sensitivity_status(run_id) == ("FAILED", "CANCELLED"):
                raise BacktestError("IDENTITY_MUTATION", "cost sensitivity was cancelled")
            now = time.monotonic()
            call_limit = deadline.value
            if call_limit and now > call_limit:
                raise BacktestError("PROVIDER_TIMEOUT", "whole-run worker provider call exceeded budget")
            if now > overall_deadline:
                raise BacktestError("BUDGET_EXCEEDED", "backtest run exceeded time ceiling")
            if not process.is_alive():
                raise BacktestError("PROVIDER_CRASH_UNRECOVERABLE", "whole-run worker exited without a result")
    except BaseException as exc:
        worker.stop()
        stamp = options.get("now_ms") or int(time.time()*1000)
        if not isinstance(exc, Exception):
            # Preserve the runtime's interruption/requeue path.
            service.repository.interrupt_cost_sensitivity(run_id, now_ms=stamp, generation=generation)
            raise
        error = exc if isinstance(exc, BacktestError) else BacktestError("PROVIDER_CRASH_UNRECOVERABLE", str(exc))
        current = service.repository.get_run_by_id(run_id)
        if current is not None and current["state"] == "QUEUED":
            service.fail_queued_run(run_id, error, now_ms=options.get("now_ms"),
                                    expected_generation=generation)
        service._mark_failed(run_id, stamp, error, expected_generation=generation)
        # The child may have published the run and been stopped in its matrix.
        service.repository.end_cost_sensitivity(run_id, state="FAILED", code=error.code, message=str(error),
                                                updated_at_ms=stamp, generation=generation)
        if error is exc:
            raise
        raise error from exc
    finally:
        worker.close()
