"""Portable P7 host scheduling tests with deterministic in-memory readers."""
from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI

from candlescope_plugin_sdk.unified import Manifest
from candlescope_plugin_sdk.unified.planning import ActivationIdentity

from app.plugins.capabilities.series import scanners
from app.plugins.capabilities.series.contract import ExtensionError
from app.plugins.capabilities.series.runtime import ExtensionRuntime
from app.plugins.lifecycle.api import create_unified_router
from app.plugins.lifecycle.providers import provider_contributions
from app.plugins.security.management import LocalManagementGuard

EXAMPLE = Path(__file__).resolve().parents[2] / "examples" / "unified-plugins" / "activity-scan"
CUTOFF = 1_735_894_800_000


async def live_screens(reader, *, count=1):
    """Use the ordinary manifest validator, registry, cache and scan coordinator."""
    identities = {}
    ext = ExtensionRuntime(reader, lambda item, snap: snap.get(item.plugin_id), identities.copy)
    for n in range(count):
        spec = json.loads((EXAMPLE / "manifest.json").read_bytes())
        spec["id"] = f"test.activity-{n}"
        spec["entries"] = [spec["entries"][1]]
        data, plot, scan = [item["configuration"] for item in spec["contributions"]]
        del data["historyEntry"]
        data["bindings"] = [
            {"asset": f"A{i}", "symbol": f"A{i}USD", "exchange": "sample", "marketType": "spot"}
            for i in range(24)
        ]
        plot["input"]["maxAgeMs"] = 1000
        scan.update(modes=["live"], assets=[b["asset"] for b in data["bindings"]])
        manifest = Manifest.from_wire(spec)
        identity = ActivationIdentity(manifest.id, manifest.version, "sha256:" + f"{n:064x}", 1)
        identities[manifest.id] = identity.to_wire()
        items = [replace(c, instance=f"activation-{n}") for c in provider_contributions(manifest)]
        ext.register(items, package={"manifest": manifest, "identity": identity}, packages={})
    visible = await ext.catalog()
    screens = ext.scanners.catalog(visible)
    assert len(screens) == count
    requests = [{
        **{k: item[k] for k in ("pluginId", "id", "instanceId", "credentialRevision")},
        **{k: item["configuration"][k] for k in ("assets", "operator", "threshold")},
        "mode": "live",
    } for item in screens]
    return ext, requests


@pytest.mark.asyncio
async def test_maximum_screens_share_work_but_retain_independent_cancellation():
    full = asyncio.Event()
    go = asyncio.Event()
    calls = []

    async def reader(item, payload):
        calls.append((item.plugin_id, payload["asset"]))
        if len(calls) == 8:
            full.set()
        await go.wait()
        return {"observations": []}

    ext, requests = await live_screens(reader, count=5)
    jobs = [asyncio.create_task(ext.scanners.run(req)) for req in requests[:4]]
    try:
        async with asyncio.timeout(10):
            await full.wait()
            assert len(ext._running) == 8 and len(ext.scanners.jobs) == 4
            with pytest.raises(ExtensionError, match="BUSY"):
                await ext.scanners.run(requests[-1])
            request = requests[0]
            direct = {
                **{k: request[k] for k in ("pluginId", "instanceId", "credentialRevision")},
                "mode": "live", "id": "scores",
                "market": {"exchange": "sample", "marketType": "spot", "symbol": "A0USD"},
            }
            shared = asyncio.create_task(ext.query(direct))
            jobs.append(shared)
            while not any(r.waiters == 2 for r in ext._reads.values()):
                await asyncio.sleep(0.001)
            jobs[0].cancel()
            with pytest.raises(asyncio.CancelledError):
                await jobs[0]
            assert len(ext._running) == 7 and not shared.done()
            await ext.remove(requests[1]["pluginId"])
            assert jobs[1].cancelled() and len(ext.scanners.jobs) == 2
            last = asyncio.create_task(ext.scanners.run(requests[-1]))
            jobs.append(last)
            go.set()
            assert (await shared)["result"]["asset"] == "A0"
            for job in (jobs[2], jobs[3], last):
                report = await job
                assert [row["asset"] for row in report["rows"]] == request["assets"]
                assert not any(row["matched"] for row in report["rows"])
            assert len(calls) == len(set(calls)) == 2 + 2 + 3 * 24
            assert not ext._reads and not ext._running and not ext.scanners.jobs
    finally:
        go.set()
        for job in jobs:
            job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)


@pytest.mark.asyncio
async def test_one_cutoff_per_run_and_reproject_cached_values_at_the_age_boundary(monkeypatch):
    now = CUTOFF
    calls = []
    monkeypatch.setattr(scanners, "time", SimpleNamespace(time_ns=lambda: now * 1_000_000))

    async def reader(item, payload):
        nonlocal now
        calls.append(payload["asset"])
        # Another millisecond passes during acquisition. The new release
        # belongs to the next run, even if read by the second worker.
        now = CUTOFF + 1
        first = {"eventTimeMs": CUTOFF - 999, "availableAtMs": CUTOFF,
                 "revision": 1, "values": {"score": 50}}
        revised = {**first, "revision": 2, "availableAtMs": now, "values": {"score": 5}}
        return {"observations": [first, revised]}

    ext, (request,) = await live_screens(reader)
    first = await ext.scanners.run(request)
    assert first["throughMs"] == CUTOFF
    assert all(r["matched"] and r["reading"]["revision"] == 1 for r in first["rows"])
    second = await ext.scanners.run(request)
    assert second["throughMs"] == CUTOFF + 1 and second["receiptId"] != first["receiptId"]
    for row in second["rows"]:
        assert not row["matched"]
        assert row["reading"] == {"state": "expired", "value": None, "revision": 2,
                                  "eventTimeMs": CUTOFF - 999, "visibleAtMs": CUTOFF + 1}
    assert len(calls) == len(set(calls)) == 24


@pytest.mark.asyncio
async def test_http_disconnect_stops_readers_and_frees_the_entry_before_returning():
    started = asyncio.Event()
    pending = set()

    async def reader(item, payload):
        asset = payload["asset"]
        pending.add(asset)
        try:
            if len(pending) == 2:
                started.set()
            await asyncio.Event().wait()
        finally:
            pending.discard(asset)

    ext, (request,) = await live_screens(reader)
    app = FastAPI()
    app.state.unified_plugin_runtime = SimpleNamespace(providers=SimpleNamespace(extensions=ext))
    guard = app.state.unified_management_guard = LocalManagementGuard(["http://127.0.0.1:5173"])
    app.include_router(create_unified_router())
    headers = {"host": "127.0.0.1", "content-type": "application/json",
               **guard.trusted_headers(user_action="scan")}
    scope = {"type": "http", "method": "POST", "scheme": "http", "query_string": b"",
             "path": "/api/v2/plugins/manage/unified/extensions/scan",
             "server": ("127.0.0.1", 80), "client": ("127.0.0.1", 37500),
             "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()]}
    sent = False
    replies = []

    async def receive():
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": json.dumps(request).encode(), "more_body": False}
        await started.wait()
        return {"type": "http.disconnect"}

    async def send(msg):
        replies.append(msg)

    async with asyncio.timeout(5):
        await app(scope, receive, send)
    assert started.is_set() and replies[0]["status"] == 499
    assert not pending and not ext._reads and not ext._running and not ext._cache and not ext.scanners.jobs


def test_author_preflight_reports_platform_checks_without_running_an_entry(tmp_path, monkeypatch):
    from app.plugins.lifecycle import restricted_node
    from scripts import plugin_author

    monkeypatch.setenv(restricted_node.NODE_ENV, "node.exe")
    result = plugin_author.scan_support()
    assert result["contract"] == "scanner/1" and result["protocol"] == "candlescope.unified-entry/1"
    node = result["node-module"]
    assert not node["binaryVerified"] and node["reason"] == restricted_node.UNAVAILABLE
    assert node["permissions"] == [] and node["expectedSha256"] == restricted_node.NODE_SHA256
    invalid = tmp_path / "node.exe"
    invalid.write_bytes(b"fixture")
    monkeypatch.setattr(restricted_node, "host_executable", lambda: invalid)
    assert plugin_author.scan_support()["node-module"]["reason"] == restricted_node.UNQUALIFIED
