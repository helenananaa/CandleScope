"""Host-owned, explicitly requested counters, not traces of customer payloads."""
import asyncio
import json
import threading
import time

import httpx
import pytest

from app.plugins.host.errors import PlatformHostRemoteError
from app.plugins.lifecycle import diagnostics as diag
from app.plugins.lifecycle.api import create_unified_router
from app.plugins.security.management import LocalManagementGuard
from tests.test_extension_scanners import TS, PY, active, descriptor, direct, windows
from tests.test_local_publishers import BASE


def test_short_dispatch_does_not_round_down_to_a_windows_clock_tick(monkeypatch):
    ticks = iter([1000000000, 1000825000])
    calls = diag.Calls()
    with monkeypatch.context() as patch:
        patch.setattr(diag.time, "perf_counter_ns", lambda: next(ticks))
        with calls.observe():
            pass
    assert calls.snapshot()["lastMs"] == calls.snapshot()["maxMs"] == 0.825


def test_counters_and_resource_markers_have_no_untrusted_messages(tmp_path):
    calls = diag.Calls()
    with calls.observe():
        assert calls.snapshot()["inFlight"] == 1
    for error in (TimeoutError("secret"), asyncio.CancelledError(),
                  PlatformHostRemoteError(code="untrusted", message="sensitive", details={"url": "hidden"})):
        with pytest.raises(type(error)):
            with calls.observe():
                raise error
    summary = calls.snapshot()
    assert summary["lastFailure"] == "REMOTE_ERROR" and summary["failed"] == 2
    assert summary["timeouts"] == summary["cancelled"] == summary["completed"] == 1
    assert not summary["inFlight"] and not any(x in str(summary) for x in ("secret", "sensitive", "untrusted"))
    size = {"token": "expected", "cpuMs": 3, "peakMemoryBytes": 82, "diskBytes": 2, "sampledAtMs": 5}
    path = tmp_path / "usage.json"
    path.write_text(json.dumps(size))
    assert diag._sample(tmp_path, "expected")["peakMemoryBytes"] == 82
    assert diag._sample(tmp_path, "stale") is None
    for wrong in ({"diskBytes": True}, {"secret": 1}, {"cpuMs": -1}, {"sampledAtMs": 2**56}):
        path.write_text(json.dumps({**size, **wrong}))
        assert diag._sample(tmp_path, "expected") is None


@windows
@pytest.mark.asyncio
async def test_guarded_sampling_observes_real_isolated_runners_without_plugin_calls(tmp_path, record_property):
    async with active(tmp_path, PY, TS) as (runtime, host):
        app = runtime.app
        app.state.unified_plugin_runtime = runtime
        guard = LocalManagementGuard(["http://127.0.0.1:15173"])
        app.state.unified_management_guard = guard
        app.include_router(create_unified_router())
        headers = guard.trusted_headers(user_action="inspect")
        target = BASE + "/diagnostics"
        items = await host.catalog()
        for pid in (PY, TS):
            assert (await host.query(direct(descriptor(items, pid), "BTC")))["result"]["observations"]
        counts = [r.executor.transport.snapshot()["requests"] for r in runtime.running.values()]
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 4567)),
                                     base_url="http://127.0.0.1:18080") as client:
            assert (await client.post(target, headers=guard.trusted_headers(), json={})).status_code == 403
            assert (await client.post(target, headers=headers, json={"pluginId": PY})).status_code == 400
            reply = await client.post(target, headers=headers, json={})
            assert reply.status_code == 200
            result = reply.json()
            assert result["mode"] == {"safe": False, "publisherPreview": True, "marketplace": False, "practice": False}
            assert result["schema"] == "candlescope.plugin-diagnostics/1"
            assert len(result["plugins"]) == 2
            for row in result["plugins"]:
                entry, = row["entries"]
                usage = entry["resources"]
                assert entry["isolated"] and entry["calls"]["completed"] == 1
                assert not entry["calls"]["inFlight"] and not entry["calls"]["failed"]
                assert entry["calls"]["limit"] == 4  # excludes 512 cancellation-only frames
                assert usage and usage["peakMemoryBytes"] > 0 and usage["cpuMs"] >= 0 and usage["diskBytes"] >= 0
                assert 0 <= time.time_ns() // 1000000 - usage["sampledAtMs"] < 5000
                record_property(entry["runtime"], json.dumps(usage))
            for hidden in ("BTCUSDT", "observations", "receiptId", "usage.request", "stderr",
                           "sessionToken", "instanceId", "isolationId", "credentialRevision", str(tmp_path)):
                assert hidden not in reply.text
            assert [r.executor.transport.snapshot()["requests"] for r in runtime.running.values()] == counts
            another = await diag.inspect_runtime(runtime)
            for a, b in zip(result["plugins"], another["plugins"], strict=True):
                before, now = (p["entries"][0]["resources"] for p in (a, b))
                assert now["sampledAtMs"] > before["sampledAtMs"] and now["cpuMs"] >= before["cpuMs"]
        for run in runtime.running.values():
            root = run.executor.transport.process_spec.sandbox_policy.runtime_directory
            assert not list(root.rglob("usage.request"))


@windows
@pytest.mark.asyncio
async def test_retirement_during_sampling_drops_the_old_observation(tmp_path, monkeypatch):
    async with active(tmp_path, PY) as (runtime, _):
        entered, release = threading.Event(), threading.Event()

        def delayed(roots):
            entered.set()
            assert release.wait(10)
            return {k: {"stale": True} for k in roots}

        monkeypatch.setattr(diag, "_samples", delayed)
        inspection = asyncio.create_task(diag.inspect_runtime(runtime))
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            runtime.store.disable(PY, expected_revision=runtime.store.snapshot()["revision"])
            await asyncio.wait_for(runtime.reconcile(), 6)
        finally:
            release.set()
        result = await inspection
        assert "stale" not in str(result)
        assert result["plugins"][0]["status"] == "disabled" and result["plugins"][0]["entries"] == []
