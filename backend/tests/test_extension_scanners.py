"""P7 uses the normal installer, active contributions and public release snapshots."""
from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from fastapi import FastAPI

from app.plugins.capabilities.series.contract import ExtensionError
from app.plugins.lifecycle import LifecycleError, build_package
from app.plugins.lifecycle import restricted_node
from app.plugins.lifecycle.runtime import UnifiedRuntime
from scripts import plugin_author
from scripts.plugin_signing import SigningKey
from tests.test_local_publishers import independent, request, stage
from tests.test_plugin_provider_credentials import _Vault
from tests.test_unified_extensions import windows
from tests.test_unified_providers import SDK

TS = "lab.activity-ts"
PY = "lab.activity-py"


def qualify_node():
    try:
        restricted_node.verify_executable()
    except LifecycleError as error:
        pytest.skip(str(error))


def activate(runtime, tmp_path, pid, key, *, version="0.1.0", modify=None):
    directory = tmp_path / f"{pid}-{version}"
    template = "activity-scan-ts" if pid == TS else "activity-scan"
    plugin_author.run_command(SimpleNamespace(
        destination=directory, template=template, plugin_id=pid,
        command="scaffold", name="Activity scan", peer_id=None,
    ))
    manifest = directory / "manifest.json"
    content = json.loads(manifest.read_bytes())
    content["version"] = version
    if modify:
        modify(content)
    manifest.write_text(json.dumps(content), encoding="utf8")
    path = tmp_path / (directory.name + ".cspkg")
    build_package(directory, path, signer=key.bundle_signer("publisher." + pid), python_sdk=None if pid == TS else SDK)
    review = stage(runtime.store, path)
    from candlescope_plugin_sdk.unified import Manifest
    runtime.validate_activation(Manifest.from_wire(review["manifest"]))
    args = request(review, key if review["localReview"]["requiresFingerprint"] else None)
    runtime.store.activate(review["packageSha256"], **args)


@asynccontextmanager
async def active(tmp_path, *ids):
    if TS in ids:
        qualify_node()
    runtime = UnifiedRuntime(FastAPI(), independent(tmp_path / "profile", _Vault()))
    try:
        await runtime.start()
        for pid in ids:
            activate(runtime, tmp_path, pid, SigningKey.generate())
        await runtime.reconcile()
        assert not runtime.errors
        yield runtime, runtime.providers.extensions
    finally:
        await runtime.stop()


def descriptor(items, pid):
    return next(row for row in items if row["pluginId"] == pid and row["id"] == "scores")


def direct(row, asset):
    return {**{k: row[k] for k in ("pluginId", "id", "instanceId", "credentialRevision")},
            "mode": "live", "market": {"exchange": "binance", "marketType": "spot", "symbol": asset + "USDT"}}


@windows
@pytest.mark.asyncio
async def test_typescript_uses_the_installed_restricted_entry_and_exits_cleanly(tmp_path):
    async with active(tmp_path, TS) as (runtime, ext):
        sidecar = runtime.running[(TS, "source")].executor
        assert sidecar.node_copy.is_file()
        policy = sidecar.transport
        row = descriptor(await ext.catalog(), TS)
        assert (await ext.query(direct(row, "BTC")))["result"]["observations"][-1]["values"] == {"score": 72}
        assert row["archive"] and not row["archive"]["approved"]
        runtime.store.disable(TS, expected_revision=runtime.store.snapshot()["revision"])
        await runtime.reconcile()
        assert not await ext.catalog()
        assert not runtime.quarantined, runtime.errors
        assert not sidecar.node_copy.exists(), (runtime.errors, sidecar.context.cleanups, policy.fatal_error)
        assert not ext._reads and not ext._running
        assert policy.process is None or policy.process.returncode is not None


async def scanning(ext, pid):
    return next(row for row in ext.scanners.catalog(await ext.catalog()) if row["pluginId"] == pid)


def query(screen, research=False, **kwargs):
    c = screen["configuration"]
    return {**{k: screen[k] for k in ("pluginId", "id", "instanceId", "credentialRevision")},
            **{k: c[k] for k in ("assets", "operator", "threshold")},
            "mode": "research" if research else "live",
            **({"fromMs": 1735894800000, "throughMs": 1737277200000, "approvalId": screen["approvalId"]}
               if research else {}), **kwargs}


async def review(ext, pid, approved=True):
    row = descriptor(await ext.catalog(), pid)
    await ext.review_history({**{k: row[k] for k in ("pluginId", "id", "instanceId")},
                              "sha256": row["archive"]["sha256"], "approved": approved})
    return await scanning(ext, pid)


@windows
@pytest.mark.asyncio
async def test_same_live_and_as_of_results_in_both_languages_over_guarded_http(tmp_path, monkeypatch):
    import httpx
    from app.plugins.lifecycle.api import create_unified_router
    from app.plugins.security.management import LocalManagementGuard

    async with active(tmp_path, PY, TS) as (runtime, ext):
        app = FastAPI()
        guard = app.state.unified_management_guard = LocalManagementGuard(["http://127.0.0.1:5173"])
        app.state.unified_plugin_runtime = runtime
        app.include_router(create_unified_router())
        base = "/api/v2/plugins/manage/unified/extensions"
        headers = guard.trusted_headers(user_action="scan")
        original = ext._invoke
        calls = []
        peak = active_calls = 0

        async def observed(item, payload):
            nonlocal active_calls, peak
            calls.append((item.plugin_id, payload))
            active_calls += 1
            peak = max(active_calls, peak)
            try:
                return await original(item, payload)
            finally:
                active_calls -= 1

        monkeypatch.setattr(ext, "_invoke", observed)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 37500)),
                                     base_url="http://127.0.0.1") as client:
            async def scan(body, status=200):
                r = await client.post(base + "/scan", headers=headers, json=body)
                assert r.status_code == status, r.text
                return r.json()

            catalog = (await client.post(base, json={}, headers=headers)).json()
            assert len(catalog["contributions"]) == 4 and len(catalog["scanners"]) == 2
            assert not calls
            live = []
            archived = []
            for pid in (PY, TS):
                screen = next(s for s in catalog["scanners"] if s["pluginId"] == pid)
                assert not screen["approvalId"]
                body = query(screen)
                assert (await client.post(base + "/scan", json=body)).status_code == 403
                for invalid in ({"assets": []}, {"assets": ["BTC", "BTC"]}, {"assets": ["XRP"]},
                                {"threshold": True}, {"operator": "exec"}, {"instanceId": "old"},
                                {"mode": "strategy"}, {"tokens": {}}, {"field": "private"}):
                    await scan({**body, **invalid}, 409)
                await scan(query(screen, True, approvalId="old"), 409)
                report = await scan(body)
                assert report["field"] == "score" and report["unit"] == "pts"
                assert [r["asset"] for r in report["rows"] if r["matched"]] == ["BTC", "ETH", "SOL"]
                assert [r["reading"]["value"] for r in report["rows"]] == [72, 54, 87, 0, None, 23]
                assert report["rows"][4]["reading"]["state"] == "missing"
                live.append([r["reading"] for r in report["rows"]])
                filtered = await scan(query(screen, assets=["DOT", "ADA"], operator="lte", threshold=0))
                assert [row["matched"] for row in filtered["rows"]] == [False, True]
                reviewed = await review(ext, pid)
                history = query(reviewed, True)
                result = await scan(history)
                assert result == await scan(history)
                assert result["archiveSha256"] == descriptor(await ext.catalog(), pid)["archive"]["sha256"]
                assert [r["before"]["value"] for r in result["rows"]] == [60, 32, 63, 19, 25, 32]
                assert [r["reading"]["value"] for r in result["rows"]] == [76, 59, 37, 0, None, None]
                assert result["rows"][-1]["reading"]["state"] == "withdrawn"
                assert all(len(r["samples"]) == 17 for r in result["rows"])
                archived.append([{k: v for k, v in row.items() if k != "snapshotId"} for row in result["rows"]])
                for offset, expected in ((-1, [60, 32]), (0, [54, 32]), (60000, [54, 48])):
                    end = 1736497800000 + offset
                    at = await scan({**history, "throughMs": end, "assets": ["BTC", "ETH"]})
                    assert [r["reading"]["value"] for r in at["rows"]] == expected
                out = await scan({**history, "fromMs": history["fromMs"] - 1})
                assert all(r == {"asset": r["asset"], "error": "NO_COVERAGE", "matched": False} for r in out["rows"])
                for invalid in ({"approvalId": "stale"}, {"fromMs": False}, {"throughMs": history["fromMs"]},
                                {"throughMs": 9_000_000_000_000_000}, {"archive": {}}, {"credentialRevision": "x"}):
                    await scan({**history, **invalid}, 409)
                await review(ext, pid, False)
                await scan(history, 409)
                fresh = await review(ext, pid)
                await scan(history, 409)
                assert await scan(query(fresh, True)) == result
            assert live[0] == live[1] and archived[0] == archived[1]
            assert len(calls) == 12 and peak <= 2
            assert all(set(payload) == {"operation", "asset"} for _, payload in calls)
            assert not ext.scanners.jobs and not ext._reads and not ext._running
