"""Opt-in, fixed-schema host observations without plugin payloads or execution handles."""
from __future__ import annotations

import asyncio
import json
import time
import uuid
from contextlib import contextmanager

from app.plugins.host.errors import PlatformHostError, PlatformHostRemoteError
from app.plugins.transitions import provisional

from .paths import is_link
from .support import support

MAX_TIME = 1.5
FIELDS = ("cpuMs", "peakMemoryBytes", "diskBytes", "sampledAtMs")


class Calls:
    """Loop-owned measurements scoped to one entry instance."""

    def __init__(self):
        self.active = self.completed = self.failed = self.cancelled = self.timeouts = 0
        self.last = self.maximum = self.failure = self.failed_at = None
        self.started = time.monotonic()

    @contextmanager
    def observe(self):
        start = time.perf_counter_ns()
        self.active += 1
        try:
            yield
        except asyncio.CancelledError:
            self.cancelled += 1
            raise
        except Exception as exc:
            self.failed += 1
            self.failed_at = time.time_ns() // 1000000
            if isinstance(exc, TimeoutError) or isinstance(exc, PlatformHostError) and exc.code == "PLUGIN_PLATFORM_TIMEOUT":
                self.timeouts += 1
                self.failure = "TIMEOUT"
            elif isinstance(exc, PlatformHostError) and exc.code == "PLUGIN_PLATFORM_IN_FLIGHT_LIMIT":
                self.failure = "BUSY"
            elif isinstance(exc, PlatformHostRemoteError):
                self.failure = "REMOTE_ERROR"
            else:
                self.failure = "CALL_FAILED"
            raise
        else:
            self.completed += 1
        finally:
            self.active -= 1
            self.last = round((time.perf_counter_ns() - start) / 1_000_000, 3)
            self.maximum = max(self.maximum or 0, self.last)

    def snapshot(self):
        return {"inFlight": self.active, "completed": self.completed, "failed": self.failed,
                "cancelled": self.cancelled, "timeouts": self.timeouts, "lastMs": self.last, "maxMs": self.maximum,
                "lastFailure": self.failure, "lastFailureMs": self.failed_at,
                "uptimeMs": int((time.monotonic() - self.started) * 1000)}


def _sample(directory, token):
    path = directory / "usage.json"
    try:
        if is_link(path):
            return None
        with path.open("rb") as stream:
            data = json.loads(stream.read(513))
        if (isinstance(data, dict) and set(data) == {"token", *FIELDS} and data["token"] == token
                and all(type(data[key]) is int and 0 <= data[key] < 2**53 for key in FIELDS)):
            return {key: data[key] for key in FIELDS}
    except (OSError, ValueError):
        pass
    return None


def _samples(roots):
    # All jobs share a single deadline, regardless of the number of plugins.
    pending = {}
    results = {}
    until = time.monotonic() + MAX_TIME
    try:
        for key, root in roots.items():
            try:
                if is_link(root):
                    continue
                launches = list(root.glob("launch-*"))
                if len(launches) != 1 or is_link(launches[0]) or not launches[0].is_dir():
                    continue
                directory = launches[0]
                token = uuid.uuid4().hex
                with (directory / "usage.request").open("x", encoding="ascii") as stream:
                    pending[key] = directory, token
                    stream.write(token)
            except OSError:
                continue
        while pending.keys() - results.keys() and time.monotonic() < until:
            time.sleep(0.04)
            for key in pending.keys() - results.keys():
                sample = _sample(*pending[key])
                if sample is not None:
                    results[key] = sample
    finally:
        for folder, token in pending.values():
            marker = folder / "usage.request"
            try:
                if not is_link(marker) and marker.read_bytes() == token.encode():
                    marker.unlink()
            except OSError:
                pass
    return results


def _entries(runtime, state):
    for key, run in runtime.running.items():
        if run.entry.kind != "sidecar" or key[0] in provisional(state):
            continue
        if runtime._current(run, snapshot=state) and runtime.packages[key[0]]["coreReady"]:
            yield key, run


def _entry(run, sample):
    transport = run.executor.transport
    stats = transport.snapshot()
    return {
        "id": run.entry.id, "runtime": run.entry.runtime,
        "isolated": transport.process_spec.sandbox_policy is not None, "resources": sample,
        "calls": {**run.executor.calls.snapshot(), "pending": stats["pending"],
                  "hostCalls": stats["hostCalls"], "hostCallsPending": stats["hostCallsPending"],
                  "lateResponses": stats["lateResponses"], "limit": run.executor.call_capacity},
    }


async def inspect_runtime(runtime):
    # Hold the lifecycle mutex only while reading current instances. Do not
    # block activation, removal or user revocation for the sampling interval.
    async with runtime.lock:
        state = await asyncio.to_thread(runtime.store.snapshot)
        initial = dict(_entries(runtime, state))
        roots = {key: policy.runtime_directory for key, run in initial.items()
                 if (policy := run.executor.transport.process_spec.sandbox_policy) is not None}
    facts, samples = await asyncio.gather(asyncio.to_thread(support), asyncio.to_thread(_samples, roots))
    async with runtime.lock:
        state = await asyncio.to_thread(runtime.store.snapshot)
        current = dict(_entries(runtime, state))
        extensions = runtime._providers.extensions if runtime._providers is not None else None
        links = list(extensions.services.links.values()) if extensions else []
        rows = []
        for pid, record in sorted(state["plugins"].items()):
            packages = runtime.packages.get(pid)
            observed = [_entry(run, samples.get(key) if run is initial.get(key) else None)
                        for key, run in current.items() if key[0] == pid]
            if not record["enabled"]:
                status = "disabled"
            elif pid in provisional(state):
                status = "checking"
            elif pid in runtime.errors:
                status = "failed"
            elif (packages and packages["coreReady"] and packages["identity"].generation == record["generation"]
                  and all((pid, e.id) in current for e in packages["manifest"].entries if e.kind == "sidecar")):
                status = "ready"
            else:
                status = "unavailable"
            consumers = [link for link in links if link.request.plugin_id == pid and link.token]
            rows.append({
                "id": pid, "version": record["version"], "sha256": record["packageSha256"],
                "status": status, "entries": observed,
                "activeLinks": len(consumers), "subscriptions": sum(len(link.methods.feeds) for link in consumers),
                "approval": runtime.local_statuses.get(pid) if "localPublisher" in record else None,
            })
        center = getattr(runtime.app.state, "plugin_platform_v2", None)
        marketplace = getattr(center, "marketplace", None)
        return {
            "schema": "candlescope.plugin-diagnostics/1", "createdAtMs": time.time_ns() // 1000000,
            "revision": state["revision"], "host": facts, "plugins": rows,
            "mode": {"safe": runtime.safe_mode, "publisherPreview": runtime.store.local_publishers is not None,
                     "marketplace": bool(getattr(marketplace, "enabled", False)),
                     "practice": runtime.practice is not None},
        }
