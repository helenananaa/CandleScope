"""Supervised whole-run BAR/dual-clock/per-trade worker for built-ins and trusted Python only."""

from __future__ import annotations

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


def _worker(connection, settings, run_id, spec, events, options, call_deadline, commit_revision, log_fd=None):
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
        connection.send(("ok", completed))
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


def execute(service, run_id, spec, events, options):
    from .worker_stdio import SpawnWriter
    from .spawn_events import SpawnMapping, pack_events
    from .strategy.python_runner import MAX_STDERR_BYTES

    context = multiprocessing.get_context("spawn")
    settings = replace(service.settings, **{
        item.name: getattr(service.settings, item.name).resolve()
        for item in fields(service.settings)
        if isinstance(getattr(service.settings, item.name), Path)
    })
    mapping = SpawnMapping(context)
    parent, child = context.Pipe(duplex=False)
    deadline = context.RawValue("d", time.monotonic() + 15.0)
    # One shared counter coalesces committed child updates. The supervisor
    # already wakes for deadlines/control; no per-event pipe payload or extra
    # database polling is introduced for result subscriptions.
    commit_revision = context.Value("Q", 0)
    observed_revision = 0
    read_fd, write_fd = os.pipe()
    overflow = threading.Event()
    reader = None
    process = context.Process(target=_worker, args=(
        child, settings, run_id, spec, pack_events(events, mapping=mapping), options, deadline, commit_revision, SpawnWriter(write_fd),
    ), name=f"backtest-run-{run_id}", daemon=True)
    generation = int(service.get_run(run_id)["generation"])
    overall_deadline = time.monotonic() + service.settings.max_run_seconds
    try:
        process.start()
        child.close()
        os.close(write_fd)
        write_fd = None
        def drain():
            size = 0
            try:
                while chunk := os.read(read_fd, 16384):
                    size += len(chunk)
                    if size > MAX_STDERR_BYTES:
                        overflow.set()
                        return
            except OSError:
                return
        reader = threading.Thread(target=drain, name="backtest-run-stderr", daemon=True)
        reader.start()
        while True:
            if mapping.attached.value:
                mapping.close()
            if overflow.is_set():
                raise BacktestError("STDERR_TOO_LARGE", "worker stderr exceeded budget")
            if parent.poll(.05):
                status, result = parent.recv()
                # Publish the final committed state before returning or raising,
                # even if the whole run completed within one supervisor tick.
                service.repository.run_updates.notify(run_id)
                if status == "ok":
                    if overflow.is_set():
                        raise BacktestError("STDERR_TOO_LARGE", "worker stderr exceeded budget")
                    return result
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
            now = time.monotonic()
            call_limit = deadline.value
            if call_limit and now > call_limit:
                raise BacktestError("PROVIDER_TIMEOUT", "whole-run worker provider call exceeded budget")
            if now > overall_deadline:
                raise BacktestError("BUDGET_EXCEEDED", "backtest run exceeded time ceiling")
            if not process.is_alive():
                raise BacktestError("PROVIDER_CRASH_UNRECOVERABLE", "whole-run worker exited without a result")
    except BaseException as exc:
        if process.pid is not None and process.is_alive():
            process.terminate()
            process.join(2)
            if process.is_alive():
                process.kill()
                process.join(2)
        if not isinstance(exc, Exception):
            # Preserve the runtime's interruption/requeue path.
            raise
        error = exc if isinstance(exc, BacktestError) else BacktestError("PROVIDER_CRASH_UNRECOVERABLE", str(exc))
        current = service.repository.get_run_by_id(run_id)
        if current is not None and current["state"] == "QUEUED":
            service.fail_queued_run(run_id, error, now_ms=options.get("now_ms"),
                                    expected_generation=generation)
        service._mark_failed(run_id, options.get("now_ms") or int(time.time()*1000), error, expected_generation=generation)
        if error is exc:
            raise
        raise error from exc
    finally:
        mapping.close()
        parent.close()
        child.close()
        if process.pid is not None:
            process.join(2)
            if process.is_alive():
                process.terminate()
                process.join(2)
            process.close()
        if reader is not None:
            reader.join(2)
        os.close(read_fd)
        if write_fd is not None:
            os.close(write_fd)
