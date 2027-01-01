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


def activate(runtime, tmp_path, pid, key, *, version="0.1.0", script=None, fixture=None):
    directory = tmp_path / f"{pid}-{version}"
    template = "activity-scan-ts" if pid == TS else "activity-scan"
    plugin_author.run_command(SimpleNamespace(
        destination=directory, template=template, plugin_id=pid,
        command="scaffold", name="Activity scan", peer_id=None,
    ))
    manifest = directory / "manifest.json"
    content = json.loads(manifest.read_bytes())
    content["version"] = version
    if script is not None:
        (directory / ("source.mts" if pid == TS else "source.py")).write_text(script, encoding="utf8")
    if fixture is not None:
        (directory / "activity.json").write_text(json.dumps(fixture), encoding="utf8")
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



def test_node_runtime_does_not_trust_path_or_unreviewed_capabilities(tmp_path, monkeypatch):
    from candlescope_plugin_sdk.unified import Manifest

    monkeypatch.setenv(restricted_node.NODE_ENV, "node.exe")
    assert restricted_node.host_executable() is None
    with pytest.raises(LifecycleError, match=restricted_node.UNAVAILABLE):
        restricted_node.verify_executable()
    target = tmp_path / "node.exe"
    target.write_bytes(b"not an interpreter")
    monkeypatch.setattr(restricted_node, "host_executable", lambda: target)
    with pytest.raises(LifecycleError, match=restricted_node.UNQUALIFIED):
        restricted_node.verify_executable()
    monkeypatch.setattr(restricted_node, "NODE_SIZE", target.stat().st_size)
    with pytest.raises(LifecycleError, match=restricted_node.UNQUALIFIED):
        restricted_node.verify_executable(tmp_path / "copy.exe")
    folder = tmp_path / "contract"
    plugin_author.run_command(SimpleNamespace(command="scaffold", destination=folder, template="activity-scan-ts",
                                              name="Node", plugin_id=TS, peer_id=None))
    raw = json.loads((folder / "manifest.json").read_bytes())
    checked = Manifest.from_wire(raw)
    restricted_node.validate_scope(checked)
    with pytest.raises(LifecycleError, match=restricted_node.SCOPE):
        UnifiedRuntime.validate_marketplace_scope(checked)
    for changed in (
        {"permissions": [{"id": "network.connect/1", "scope": {"hosts": ["example.com"]}}]},
        {"commands": [{"id": "probe", "title": "Probe", "entryId": "source"}]},
        {"entries": [*raw["entries"], {"id": "other", "kind": "sidecar", "path": "other.py", "runtime": "python-module"}]},
        {"entries": [raw["entries"][0], {**raw["entries"][1], "path": "main.js"}]},
    ):
        with pytest.raises(LifecycleError, match=restricted_node.SCOPE):
            restricted_node.validate_scope(Manifest.from_wire({**raw, **changed}))


@windows
@pytest.mark.asyncio
async def test_no_fallback_when_node_changes_after_review(tmp_path, monkeypatch):
    qualify_node()
    runtime = UnifiedRuntime(FastAPI(), independent(tmp_path / "profile", _Vault()))
    try:
        await runtime.start()
        activate(runtime, tmp_path, TS, SigningKey.generate())
        target = tmp_path / "node.exe"
        target.write_bytes(b"not the reviewed build")
        monkeypatch.setenv(restricted_node.NODE_ENV, str(target))
        await runtime.reconcile()
        assert restricted_node.UNQUALIFIED in runtime.errors[TS]
        assert not runtime.running and not runtime.providers.extensions.scanners.entries
        assert not await runtime.providers.extensions.catalog()
    finally:
        await runtime.stop()


@windows
@pytest.mark.asyncio
async def test_scanner_releases_cancelled_slots_and_respects_vendor_failures(tmp_path, monkeypatch):
    from app.plugins.capabilities.series import scanners

    async with active(tmp_path, TS) as (_, ext):
        body = query(await scanning(ext, TS))
        entered = asyncio.Event()
        blocked = asyncio.Event()
        calls = []
        actual = ext._invoke

        async def stall(item, payload):
            calls.append(payload["asset"])
            if len(calls) == 2:
                entered.set()
            await blocked.wait()
            return await actual(item, payload)

        monkeypatch.setattr(ext, "_invoke", stall)
        async with asyncio.timeout(10):
            task = asyncio.create_task(ext.scanners.run(body))
            await entered.wait()
            assert len(ext._running) == 2 and len(calls) == 2
            with pytest.raises(ExtensionError, match="BUSY"):
                await ext.scanners.run(body)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert not ext._reads and not ext.scanners.jobs and not ext._running
            with monkeypatch.context() as patch:
                patch.setattr(scanners, "SCAN_TIMEOUT", 0.15)
                with pytest.raises(ExtensionError, match="TIMEOUT"):
                    await ext.scanners.run(body)
            assert not ext._reads and not ext.scanners.jobs and not ext._running

        for reason in ("RATE_LIMITED", "CREDENTIAL_MISSING", "AUTH_REFUSED"):
            calls.clear()

            async def refuse(item, payload):
                calls.append(payload["asset"])
                return {"error": reason}

            monkeypatch.setattr(ext, "_invoke", refuse)
            result = await ext.scanners.run(body)
            assert 1 <= len(calls) <= 2
            assert [r["asset"] for r in result["rows"]] == body["assets"]
            assert {r["error"] for r in result["rows"]} == {reason, "NOT_REQUESTED"}
            assert all(not r["matched"] and "reading" not in r for r in result["rows"])
            assert not ext._cache and not ext.scanners.jobs

        async def partial(item, payload):
            if payload["asset"] == "SOL":
                raise RuntimeError("private upstream text")
            if payload["asset"] == "DOT":
                return {"observations": [{"values": {}}]}
            return await actual(item, payload)

        monkeypatch.setattr(ext, "_invoke", partial)
        report = await ext.scanners.run(body)
        assert report["rows"][2]["error"] == "SERVICE_UNAVAILABLE"
        assert report["rows"][4]["error"] == "INVALID_DATA"
        assert report["rows"][3]["reading"]["value"] == 0
        assert "private" not in json.dumps(report)
        monkeypatch.setattr(ext, "_invoke", actual)
        assert all("reading" in r for r in (await ext.scanners.run(body))["rows"])
        assert not ext._reads and not ext.scanners.jobs and not ext._running


@windows
@pytest.mark.asyncio
async def test_disabled_or_replaced_scanner_cannot_publish_a_late_result(tmp_path, monkeypatch):
    async with active(tmp_path, TS) as (runtime, ext):
        old = query(await scanning(ext, TS))
        archive = query(await review(ext, TS), True)
        entered, release = asyncio.Event(), asyncio.Event()

        async def delayed(item, payload):
            entered.set()
            await release.wait()
            return {"observations": []}

        monkeypatch.setattr(ext, "_invoke", delayed)
        async with asyncio.timeout(12):
            job = asyncio.create_task(ext.scanners.run(old))
            await entered.wait()
            runtime.store.disable(TS, expected_revision=runtime.store.snapshot()["revision"])
            release.set()
            with pytest.raises(ExtensionError, match="ACTIVATION_CHANGED"):
                await job
            with pytest.raises(ExtensionError, match="ACTIVATION_CHANGED"):
                await ext.scanners.run(archive)
            await runtime.reconcile()
        assert not ext.scanners.jobs and not ext.scanners.entries and not ext._reads and not ext._cache



@windows
@pytest.mark.usefixtures("signed_plugin_host")
@pytest.mark.asyncio
async def test_service_screen_requires_the_current_p6_grant_and_remains_live_only(tmp_path):
    import shutil

    from tests.plugin_signing_testkit import sign_fixture
    from tests.test_extension_services import BOARD, decision
    from tests.test_unified_providers import EXAMPLES, approve, owner, provider_package

    dest = tmp_path / "consumer"
    shutil.copytree(EXAMPLES / "funding-board", dest)
    path = dest / "manifest.json"
    manifest = json.loads(path.read_bytes())
    manifest["contributions"].append({
        "id": "scan", "kind": "scanner/1", "entryId": "data",
        "configuration": {"title": "Zero or below", "indicator": "histogram", "assets": ["BTC", "ETH", "ADA", "DOT"],
                          "operator": "lte", "threshold": 0, "modes": ["live"]},
    })
    path.write_text(json.dumps(manifest), encoding="utf8")
    build_package(dest, tmp_path / "consumer.cspkg", signer=sign_fixture)
    async with owner(tmp_path) as runtime:
        approve(runtime.store, tmp_path / "consumer.cspkg")
        approve(runtime.store, provider_package(tmp_path, "funding-rates"))
        await runtime.reconcile()
        assert not runtime.errors
        ext = runtime.providers.extensions
        visible, links = await ext.discovery()
        assert not ext.scanners.catalog(visible)
        await ext.services.review(decision(links[0]))
        screen = await scanning(ext, BOARD)
        assert not screen["approvalId"]
        with pytest.raises(ExtensionError, match="MODE_UNSUPPORTED"):
            await ext.scanners.run(query(screen, True, approvalId="local"))
        with pytest.raises(ExtensionError, match="INVALID_MARKET"):
            await ext.scanners.run(query(screen, assets=["SOL"]))
        body = query(screen)
        report = await ext.scanners.run(body)
        assert [r["asset"] for r in report["rows"] if r["matched"]] == ["ETH", "ADA"]
        assert report["field"] == "rate" and report["unit"] == "%"
        assert "contracts" not in json.dumps(report) and "credentialRevision" not in json.dumps(report)
        _, links = await ext.discovery()
        await ext.services.review(decision(links[0], False))
        assert not ext.scanners.catalog(await ext.catalog())
        _, links = await ext.discovery()
        await ext.services.review(decision(links[0]))
        with pytest.raises(ExtensionError, match="SERVICE_APPROVAL"):
            await ext.scanners.run(body)
        assert await ext.scanners.run(query(await scanning(ext, BOARD)))


@windows
@pytest.mark.asyncio
async def test_upgrades_and_rollback_keep_only_reproducible_data_not_old_access(tmp_path):
    qualify_node()
    runtime = UnifiedRuntime(FastAPI(), independent(tmp_path / "profile", _Vault()))
    key = SigningKey.generate()
    try:
        await runtime.start()
        activate(runtime, tmp_path, TS, key)
        await runtime.reconcile()
        ext = runtime.providers.extensions
        first = query(await review(ext, TS), True)
        original = await ext.scanners.run(first)
        activate(runtime, tmp_path, TS, key, version="0.1.1")
        await runtime.reconcile()
        assert not runtime.errors
        with pytest.raises(ExtensionError, match="ACTIVATION_CHANGED"):
            await ext.scanners.run(first)
        assert not (await scanning(ext, TS))["approvalId"]
        second = query(await review(ext, TS), True)
        changed = await ext.scanners.run(second)
        assert changed["receiptId"] != original["receiptId"]
        assert changed["archiveSha256"] == original["archiveSha256"]
        previous = runtime.store.review(original["packageSha256"])
        assert previous["localReview"]["rollback"]
        runtime.store.activate(previous["packageSha256"],
                               **request(previous, key if previous["localReview"]["requiresFingerprint"] else None))
        await runtime.reconcile()
        assert not runtime.errors and not (await scanning(ext, TS))["approvalId"]
        restored = await ext.scanners.run(query(await review(ext, TS), True))
        assert restored["receiptId"] == original["receiptId"] and restored["rows"] == original["rows"]
        assert restored["instanceId"] != original["instanceId"]
        assert restored["generation"] > changed["generation"]
        with pytest.raises(ExtensionError, match="ACTIVATION_CHANGED"):
            await ext.scanners.run(first)
    finally:
        await runtime.stop()


@windows
@pytest.mark.asyncio
async def test_node_cancellation_reaches_the_sdk_and_the_next_call_can_complete(tmp_path):
    qualify_node()
    runtime = UnifiedRuntime(FastAPI(), independent(tmp_path / "profile", _Vault()))
    try:
        await runtime.start()
        # Wait for the first handler, even if RPC admission reorders reads.
        # The other observations report sidecar state, not host task state.
        activate(runtime, tmp_path, TS, SigningKey.generate(), script="""
import { serveSeries } from './candlescope.mts';
const started = Promise.withResolvers<void>();
let pending = 0;
let aborted = 0;
await serveSeries('source', async (_source, asset, signal) => {
  if (['child', 'worker', 'fs.write', 'addons'].some(scope => process.permission.has(scope))) {
    throw Error('Unexpected capability');
  }
  if (asset === 'BTC') {
    pending++;
    started.resolve();
    await new Promise<void>(resolve => signal.addEventListener('abort', () => {
      pending--;
      aborted++;
      resolve();
    }, { once: true }));
    return [];
  }
  await started.promise;
  const now = Date.now();
  return [{ eventTimeMs: now, availableAtMs: now, revision: 1, values: {
    score: asset === 'ETH' ? pending : aborted,
  } }];
});
""")
        await runtime.reconcile()
        assert not runtime.errors
        ext = runtime.providers.extensions
        source = descriptor(await ext.catalog(), TS)
        job = asyncio.create_task(ext.query(direct(source, "BTC")))
        try:
            async with asyncio.timeout(10):
                seen = await ext.query(direct(source, "ETH"))
                assert seen["result"]["observations"][0]["values"]["score"] == 1
                job.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await job
                transport = runtime.running[(TS, "source")].executor.transport
                while transport._cancel_tasks:
                    await asyncio.sleep(0.01)
                next_read = await ext.query(direct(source, "ADA"))
                assert next_read["result"]["observations"][0]["values"]["score"] == 1
                assert not ext._reads and not ext._running
        finally:
            job.cancel()
            await asyncio.gather(job, return_exceptions=True)
    finally:
        await runtime.stop()


@windows
@pytest.mark.asyncio
async def test_same_invalid_batches_and_future_data_in_each_installed_language(tmp_path):
    import time

    qualify_node()
    now = time.time_ns() // 1_000_000
    stamp = now - 60_000
    point = {"eventTimeMs": stamp, "availableAtMs": stamp, "revision": 1, "values": {"score": 52}}
    fixture = {
        "BTC": [point, point],
        "ETH": [{**point, "availableAtMs": stamp - 1}],
        "SOL": [{**point, "values": {"private": "untrusted"}}],
        "ADA": [{**point, "revision": i} for i in range(4097)],
        "DOT": [{**point, "availableAtMs": now + 86_400_000}],
        "BNB": [point],
    }
    scripts = {
        TS: """
import { readFileSync } from 'node:fs';
import { serveSeries } from './candlescope.mts';
const data = JSON.parse(readFileSync('activity.json', 'utf8'));
await serveSeries('source', (_source, asset) => data[asset]);
""",
        PY: """
import json
from pathlib import Path
from candlescope_plugin_sdk.unified.study import StudyPlugin
data = json.loads(Path("activity.json").read_bytes())

class Sample(StudyPlugin):
    def read(self, source, asset):
        return data[asset]

raise SystemExit(Sample("source", publisher="example", license="GPL-3.0-only").serve())
""",
    }
    runtime = UnifiedRuntime(FastAPI(), independent(tmp_path / "profile", _Vault()))
    try:
        await runtime.start()
        for pid, script in scripts.items():
            activate(runtime, tmp_path, pid, SigningKey.generate(), script=script, fixture=fixture)
        await runtime.reconcile()
        assert not runtime.errors
        ext = runtime.providers.extensions
        for pid in scripts:
            report = await ext.scanners.run(query(await scanning(ext, pid)))
            rows = report["rows"]
            assert [row.get("error") for row in rows] == ["INVALID_DATA"] * 4 + [None, None]
            assert rows[4]["reading"]["state"] == "unreleased"
            assert rows[5]["reading"]["value"] == 52 and rows[5]["matched"]
            assert "untrusted" not in json.dumps(report)
            assert not ext._running and not ext._reads and not ext.scanners.jobs
    finally:
        await runtime.stop()
