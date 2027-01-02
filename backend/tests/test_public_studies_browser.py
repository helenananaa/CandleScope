"""Opt-in Windows path: Chrome, guarded HTTP, two signed AppContainer sidecars.

Only prices, vendor transport and credential vault are fixtures. Run with
CANDLESCOPE_TEST_PLUGIN_STUDIES_BROWSER=1 after installing frontend dependencies.
"""
from __future__ import annotations

import asyncio
import json
import math
import os
import socket
import sys
from pathlib import Path

import pytest
import uvicorn
from app.data_sources import credentials
from app.plugins.capabilities.gateway.network import PinnedHttpResponse
from app.plugins.lifecycle import build_package
from app.plugins.lifecycle.api import create_unified_router
from app.plugins.security.management import LocalManagementGuard
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from tests.plugin_signing_testkit import sign_fixture
from tests.test_plugin_provider_credentials import KEY, _key_store, _Transport
from tests.test_unified_providers import EXAMPLES, SDK, approve, owner


@pytest.mark.skipif(
    sys.platform != "win32" or os.environ.get("CANDLESCOPE_TEST_PLUGIN_STUDIES_BROWSER") != "1",
    reason="requires Windows AppContainer, Chrome, Node and frontend dependencies",
)
@pytest.mark.usefixtures("signed_plugin_host")
@pytest.mark.anyio
async def test_browser_signed_studies(tmp_path, record_property):
    days = []
    for i in range(96):
        t = (1_704_067_200 + i * 86400) * 1000
        index = {0: 0, 2: None, 95: 63}.get(i, round(55 + 22 * math.sin(i / 6) + 7 * math.sin(i)))
        days.append({"periodEnd": t, "published": t + 1000, "index": index,
                     "posts": 100 + (i * 17) % 91 + 400 * (i % 11 == 0), "revision": 1})
    reply = PinnedHttpResponse(200, (("content-type", "application/json"),), json.dumps({"days": days}).encode())
    vendor = _Transport(reply, reply)
    async with owner(tmp_path, vendor) as runtime:
        for name in ("social-data", "close-average"):
            output = tmp_path / f"{name}.cspkg"
            package = build_package(EXAMPLES / name, output, python_sdk=SDK, signer=sign_fixture)
            record_property(f"{name}_content", package.content_sha256)
            approve(runtime.store, output)
        await runtime.reconcile()
        assert not runtime.errors
        try:
            keys, _ = _key_store(tmp_path)
            keys.save("example.social-data:series.social", "apiKey", KEY)
            result = await _run_browser(tmp_path / "browser", runtime)
            assert result["tickCalls"] == len(result["tickMs"]) == 3
            for key in ("previewMs", "firstAverageMs", "tickMs", "tickCalls", "requests"):
                record_property(key, result[key])
            record_property("vendorRequests", len(vendor.requests))
            ext = runtime.providers.extensions
            assert not await ext.catalog()
            assert not ext._running and not ext._reads and not ext._cache
            assert len(vendor.requests) == 2
            assert all(dict(req.headers)["authorization"] == f"Bearer {KEY}" for req in vendor.requests)
        finally:
            credentials.activate(None)


@pytest.mark.skipif(
    sys.platform != "win32" or os.environ.get("CANDLESCOPE_TEST_PLUGIN_STUDIES_BROWSER") != "1",
    reason="requires Windows AppContainer, Chrome, Node and frontend dependencies",
)
@pytest.mark.usefixtures("signed_plugin_host")
@pytest.mark.anyio
@pytest.mark.parametrize("project", ["public-releases", "layered-releases", "shared-releases", "rolling-channel", "adaptive-study"])
async def test_browser_release_history(tmp_path, monkeypatch, record_property, project):
    import hashlib

    from tests.test_extension_consumers import training_service
    from tests.test_unified_providers import provider_package

    async with owner(tmp_path) as runtime:
        candle = project in ("rolling-channel", "adaptive-study")
        if candle:
            path = tmp_path / "host-only.cspkg"
            build_package(EXAMPLES / project, path, signer=sign_fixture)
            approve(runtime.store, path)
        else:
            approve(runtime.store, provider_package(tmp_path, project))
        if project == "shared-releases":
            path = tmp_path / "consumer.cspkg"
            build_package(EXAMPLES / "release-desk", path, signer=sign_fixture)
            approve(runtime.store, path)
        await runtime.reconcile()
        assert not runtime.errors
        service = await training_service(tmp_path / "replay.db", monkeypatch)
        try:
            from tests import test_replay_v2_training_phase3 as training_fixture
            run = (await service.training.create_run(await training_fixture._request(
                service, display_interval="1m"
            )))["run"]
            session = run["adapter_session_id"]
            b = await service.training.store.history_binding(session_id=session, track_id="track-1")
            digest = "" if candle else hashlib.sha256((EXAMPLES / project / "releases.json").read_bytes()).hexdigest()
            result = await _run_browser(tmp_path / "browser", runtime, replay=service, release={
                "digest": digest, "project": project, "clock": {"runId": b["run_id"], "sessionId": session,
                    "trackId": b["track_id"], "dataEpoch": b["session_data_epoch"],
                    "cursorMs": b["virtual_time_ms"], "sourceSequence": b["source_sequence"]},
            })
            assert result["live"] == 0 and result["writes"] == (0 if candle else 2)
            if candle:
                assert result["reads"] == 0
            record_property("releaseReads", result["reads"])
            record_property("releaseFirstMs", result["firstMs"])
        finally:
            await service.shutdown(step_timeout=2)


@pytest.mark.skipif(
    sys.platform != "win32" or os.environ.get("CANDLESCOPE_TEST_PLUGIN_STUDIES_BROWSER") != "1",
    reason="requires Windows AppContainer, Chrome, Node and frontend dependencies",
)
@pytest.mark.usefixtures("signed_plugin_host")
@pytest.mark.anyio
async def test_browser_public_presentations(tmp_path, monkeypatch, record_property):
    import hashlib

    from tests import test_replay_v2_training_phase3 as training_fixture
    from tests.test_extension_consumers import training_service
    from tests.test_extension_presentations import calendar
    from tests.test_unified_providers import provider_package

    async with owner(tmp_path) as runtime:
        approve(runtime.store, calendar(tmp_path))
        approve(runtime.store, provider_package(tmp_path, "market-heatmap"))
        await runtime.reconcile()
        assert not runtime.errors
        service = await training_service(tmp_path / "replay.db", monkeypatch)
        try:
            run = (await service.training.create_run(await training_fixture._request(
                service, display_interval="1m"
            )))["run"]
            session = run["adapter_session_id"]
            b = await service.training.store.history_binding(session_id=session, track_id="track-1")
            digest = hashlib.sha256((EXAMPLES / "economic-calendar" / "events.json").read_bytes()).hexdigest()
            result = await _run_browser(tmp_path / "browser", runtime, replay=service, presentations={
                "digest": digest, "clock": {"runId": b["run_id"], "sessionId": session,
                    "trackId": b["track_id"], "dataEpoch": b["session_data_epoch"],
                    "cursorMs": b["virtual_time_ms"], "sourceSequence": b["source_sequence"]},
            })
            assert result["cells"] == 12 and result["peak"] == 2
            assert result["replayReads"] == 3 and result["liveReads"] == 1
            assert not runtime.providers.extensions._reads
            assert not runtime.providers.extensions._running
            for name, value in result.items():
                record_property(name, value)
        finally:
            await service.shutdown(step_timeout=2)


@pytest.mark.skipif(
    sys.platform != "win32" or os.environ.get("CANDLESCOPE_TEST_PLUGIN_STUDIES_BROWSER") != "1",
    reason="requires Windows AppContainer, Chrome, Node and frontend dependencies",
)
@pytest.mark.usefixtures("signed_plugin_host")
@pytest.mark.anyio
async def test_browser_shared_series(tmp_path, record_property):
    from tests.test_extension_services import board
    from tests.test_unified_providers import provider_package

    async with owner(tmp_path) as runtime:
        approve(runtime.store, board(tmp_path))
        approve(runtime.store, provider_package(tmp_path, "funding-rates"))
        await runtime.reconcile()
        assert not runtime.errors
        result = await _run_browser(tmp_path / "browser", runtime, services=True)
        assert result["reads"] == 4 and result["points"] == 42 and result["ticks"] == 1000
        ext = runtime.providers.extensions
        assert not ext.services.waiters and not ext._reads and not ext._running
        assert not any(link.token for link in ext.services.links.values())
        for name, value in result.items():
            record_property(name, value)


@pytest.mark.skipif(
    sys.platform != "win32" or os.environ.get("CANDLESCOPE_TEST_PLUGIN_STUDIES_BROWSER") != "1",
    reason="requires Windows AppContainer, Chrome, Node and frontend dependencies",
)
@pytest.mark.anyio
async def test_browser_scanners(tmp_path, record_property, monkeypatch):
    from tests.test_extension_scanners import TS, active

    async with active(tmp_path, TS) as (runtime, ext):
        calls = []
        original = ext._invoke

        async def count(item, payload):
            calls.append(payload["asset"])
            return await original(item, payload)

        monkeypatch.setattr(ext, "_invoke", count)
        result = await _run_browser(tmp_path / "browser", runtime, scanners=True)
        assert result["requests"] == 22 and result["aborted"]
        assert sorted(calls) == sorted(["BTC", "ETH", "SOL", "ADA", "DOT", "BNB"])
        assert not ext.scanners.jobs and not ext._reads and not ext._running and not ext._cache
        for name, value in {**result, "sidecarReads": len(calls)}.items():
            record_property(name, value)


@pytest.mark.skipif(
    sys.platform != "win32" or os.environ.get("CANDLESCOPE_TEST_PLUGIN_STUDIES_BROWSER") != "1",
    reason="requires Windows Chrome, Node and frontend dependencies",
)
@pytest.mark.anyio
async def test_browser_practice(tmp_path, record_property):
    from tests.test_extension_practice import session

    async with session(tmp_path) as (runtime, desk):
        result = await _run_browser(tmp_path / "browser", runtime, practice=True)
        assert result["denied"] == 403 and result["aborted"] and result["previews"] == 1
        assert not desk.waiters and not desk.grants
        assert not desk.journal.store.fills(desk.journal.book.account_id)
        assert not desk.journal.store.orders(desk.journal.book.account_id)
        assert not desk.journal.store.all("SELECT 1 FROM exercise_records WHERE event='pending'")
        for name, value in result.items():
            record_property(name, value)


@pytest.mark.skipif(
    sys.platform != "win32" or os.environ.get("CANDLESCOPE_TEST_PLUGIN_STUDIES_BROWSER") != "1",
    reason="requires Windows AppContainer, Chrome, Node and frontend dependencies",
)
@pytest.mark.usefixtures("signed_plugin_host")
@pytest.mark.anyio
async def test_browser_chart_layers(tmp_path, record_property):
    async with owner(tmp_path) as runtime:
        for name in ("range-channel", "paged-activity"):
            output = tmp_path / f"{name}.cspkg"
            package = build_package(EXAMPLES / name, output, python_sdk=SDK, signer=sign_fixture)
            record_property(f"{name}_content", package.content_sha256)
            approve(runtime.store, output)
        await runtime.reconcile()
        assert not runtime.errors, runtime.errors
        result = await _run_browser(tmp_path / "browser", runtime, layers=True)
        assert result["rangePages"] == 2 and result["mainLines"] == 3
        assert result["oldSpacing"] > 0 and result["zoomedSpacing"] != result["oldSpacing"]
        ext = runtime.providers.extensions
        assert not await ext.catalog()
        assert not ext._running and not ext._reads and not ext._cache and not ext._baselines
        for name, value in result.items():
            record_property(name, value)


@pytest.mark.skipif(
    sys.platform != "win32" or os.environ.get("CANDLESCOPE_TEST_PLUGIN_STUDIES_BROWSER") != "1",
    reason="requires Windows AppContainer, Chrome, Node and frontend dependencies",
)
@pytest.mark.anyio
async def test_browser_surface_workspaces(tmp_path, record_property):
    from tests.test_workspace_methods import session

    async with session(tmp_path, pair=("research-board", "research-source")) as (runtime, host):
        result = await _run_browser(tmp_path / "browser", runtime, workspaces=True, surfaces=True)
        assert result["market"] == ["ETHUSDT"]
        assert result["commands"] == 0 and result["leases"] == 2 and result["renewals"] >= 1
        assert not host.services.waiters and not host._running
        assert not any(link.methods.feeds or link.token for link in host.services.links.values())
        for name, value in result.items():
            record_property(name, value)


@pytest.mark.skipif(
    sys.platform != "win32" or os.environ.get("CANDLESCOPE_TEST_PLUGIN_STUDIES_BROWSER") != "1",
    reason="requires Windows AppContainer, Chrome, Node and frontend dependencies",
)
@pytest.mark.anyio
async def test_browser_workspaces(tmp_path, record_property):
    from tests.test_workspace_methods import session

    async with session(tmp_path) as (runtime, host):
        result = await _run_browser(tmp_path / "browser", runtime, workspaces=True)
        assert result["samples"] == 1
        assert result["commands"] == 1 and result["leases"] == 1 and result["renewals"] >= 1
        assert not host.services.waiters and not host._running
        assert not any(link.methods.feeds or link.token for link in host.services.links.values())
        for name, value in result.items():
            record_property(name, value)


@pytest.mark.skipif(
    sys.platform != "win32" or os.environ.get("CANDLESCOPE_TEST_PLUGIN_STUDIES_BROWSER") != "1",
    reason="requires Windows AppContainer, Chrome, Node and frontend dependencies",
)
@pytest.mark.anyio
async def test_browser_market_updates(tmp_path, record_property):
    from tests.plugin_marketplace_testkit import INDEX_URL
    from tests.test_market_access import SignedMarketplaceBuilder, Static, publish, shop

    author, remote = SignedMarketplaceBuilder.create(), Static()
    pid = "example.range-channel"
    publish(tmp_path, author, remote, "range-channel", "1.0.0")
    indexes = [remote.append(author)]
    current = publish(tmp_path, author, remote, "range-channel", "1.0.1")
    indexes.append(remote.append(author))

    def widen(manifest):
        manifest["permissions"][0]["scope"]["fields"].insert(0, "open")
        manifest["contributions"][0]["configuration"]["input"]["fields"].insert(0, "open")

    publish(tmp_path, author, remote, "range-channel", "1.0.2", widen)
    indexes.extend([remote.append(author), remote.append(author, revocations=[{
        "scope": "release", "subject": current.sha256, "effectiveAt": "2026-07-22T01:30:00Z",
        "reasonCode": "MALICIOUS_RELEASE",
    }])])
    fetch = remote.get

    def successive(url, *, maximum):
        if url == INDEX_URL:
            remote.files[url] = indexes.pop(0)
        return fetch(url, maximum=maximum)

    remote.get = successive
    async with shop(tmp_path, author, remote) as (center, runtime, _):
        result = await _run_browser(tmp_path / "browser", runtime, marketplace=center)
        assert not indexes and pid in runtime.marketplace_blocked and pid not in runtime.packages
        assert runtime.store.snapshot()["plugins"][pid]["version"] == "1.0.1"
        assert not center.marketplace.status()["automaticUpdates"]
        assert not center.marketplace.auto.vault.records
        for name, value in result.items():
            record_property(name, value)


@pytest.mark.skipif(
    sys.platform != "win32" or os.environ.get("CANDLESCOPE_TEST_PLUGIN_STUDIES_BROWSER") != "1",
    reason="requires Windows AppContainer, Chrome, Node and frontend dependencies",
)
@pytest.mark.anyio
async def test_browser_market_recovery(tmp_path, record_property):
    from tests.test_market_auto import PLUGIN_ID, data_release, enrolled, policy

    async with enrolled(tmp_path) as (center, runtime, post, vendor, static, vault):
        data_release(tmp_path, vendor, static, "1.2.0", data="not JSON")
        static.append(vendor)
        result = await _run_browser(tmp_path / "browser", runtime, marketplace=center, recovery=True)
        assert result["restored"] == "1.0.0"
        assert runtime.packages[PLUGIN_ID]["identity"].plugin_version == "1.0.0"
        assert not policy(center)["enabled"] and not vault.records
        assert (await post("updates/check"))["results"] == []
        record_property("restored", result["restored"])


async def _run_browser(output, runtime, *, replay=None, release=None, presentations=None, marketplace=None,
                       recovery=False,
                       services=False, scanners=False, practice=False, layers=False, workspaces=False, sets=None, surfaces=False):
    dist = output / "dist"
    dist.mkdir(parents=True)
    with socket.socket() as sock, socket.socket() as api_sock:
        sock.bind(("127.0.0.1", 0))
        origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
        guard = LocalManagementGuard([origin])
        app = FastAPI(docs_url=None, openapi_url=None)
        app.state.unified_plugin_runtime = runtime
        app.state.replay_service = replay
        app.state.unified_management_guard = guard
        separate_api = bool(marketplace or workspaces or sets)
        if separate_api:
            from fastapi.middleware.cors import CORSMiddleware

            # Just like the installed desktop, the renderer and backend use
            # separate loopback ports. Browsers omit Origin on same-origin GET.
            api_sock.bind(("127.0.0.1", 0))
            app.add_middleware(CORSMiddleware, allow_origins=[origin], allow_methods=["GET", "POST"],
                               allow_headers=["Content-Type", "X-CandleScope-Plugin-Session", "X-CandleScope-CSRF",
                                              "X-CandleScope-User-Action"])
        if marketplace:
            from app.plugins.center.api import create_core_plugin_router

            app.state.plugin_platform_v2 = marketplace
            app.state.plugin_platform_v2_management_guard = guard
            app.include_router(create_core_plugin_router())
        base = "/api/v2/plugins/manage/unified"
        for route in create_unified_router().routes:
            if surfaces and route.path in {base + "/realm", base + "/check", base + "/report",
                                           "/api/v2/plugins/unified-assets/{ticket}/{name:path}"}:
                app.router.routes.append(route)
            if route.path in {base, base + "/sets", base + "/stage", base + "/archives", base + "/diagnostics",
                              base + "/extensions", base + "/extensions/read", base + "/change",
                              base + "/extensions/history", base + "/extensions/replay", base + "/extensions/events",
                              base + "/extensions/service", base + "/extensions/scan", base + "/extensions/practice",
                              base + "/extensions/service/read", base + "/extensions/service/command",
                              base + "/extensions/practice/status", base + "/extensions/practice/decision"}:
                app.router.routes.append(route)
        if sets:
            app.mount("/artifacts", StaticFiles(directory=sets["dir"]))
        app.mount("/", StaticFiles(directory=dist))
        headers = guard.trusted_headers()
        session = {
            "origin": origin,
            "session": {
                "sessionToken": headers["X-CandleScope-Plugin-Session"],
                "csrfToken": headers["X-CandleScope-CSRF"],
                "revision": runtime.store.snapshot()["revision"],
                **({"sets": {"api": f"http://127.0.0.1:{api_sock.getsockname()[1]}", "key": sets["key"]}}
                   if sets else {}),
                **({"release": release} if release else {}),
                **({"presentations": presentations} if presentations else {}),
                **({"services": True} if services else {}),
                **({"scanners": True} if scanners else {}),
                **({"practice": True} if practice else {}),
                **({"layers": True} if layers else {}),
                **({"surfaces": True} if surfaces else {}),
                **({"workspaces": f"http://127.0.0.1:{api_sock.getsockname()[1]}"} if workspaces else {}),
                **({"recovery": True} if recovery else {}),
                **({"marketplace": f"http://127.0.0.1:{api_sock.getsockname()[1]}"} if marketplace else {}),
            },
        }
        server = uvicorn.Server(uvicorn.Config(
            app, log_level="error", lifespan="off", access_log=False, ws="none",
        ))
        task = asyncio.create_task(server.serve(sockets=[sock, api_sock] if separate_api else [sock]))
        try:
            async with asyncio.timeout(10):
                while not server.started:
                    if task.done():
                        await task
                        pytest.fail("Test server stopped during startup")
                    await asyncio.sleep(0.01)
            process = await asyncio.create_subprocess_exec(
                "node", "scripts/frontend-script-integration.mjs", "--plugin-studies", "--out", str(output),
                cwd=Path(__file__).resolve().parents[2] / "frontend",
                env={**os.environ, "CANDLESCOPE_STUDY_TEST_SESSION": json.dumps(session),
                     "CANDLESCOPE_TEST_CHECK_TIMEOUT_MS": "120000"},
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
            )
            try:
                logs, _ = await asyncio.wait_for(process.communicate(), 240)
            finally:
                if process.returncode is None:
                    process.kill()
                    await process.wait()
            assert process.returncode == 0, logs.decode(errors="replace")[-3000:]
            receipt = json.loads((output / "result.json").read_bytes())
            assert receipt["passed"] and not receipt["exceptions"]
            assert not receipt["remainingWorkers"]
            return receipt["result"]["result"]["value"]
        finally:
            server.should_exit = True
            await task


@pytest.mark.skipif(
    sys.platform != "win32" or os.environ.get("CANDLESCOPE_TEST_PLUGIN_STUDIES_BROWSER") != "1",
    reason="requires Windows, Chrome, Node and frontend dependencies",
)
@pytest.mark.anyio
async def test_browser_package_sets(tmp_path, record_property):
    from app.plugins.lifecycle.runtime import UnifiedRuntime

    from tests.test_local_publishers import SigningKey, _Vault, independent, signed

    key = SigningKey.generate()
    packages = tmp_path / "packages"
    packages.mkdir()
    for version in ("1.0.0", "1.1.0"):
        for pid in ("demo.alpha", "demo.beta"):
            signed(tmp_path, key, id=pid, version=version).rename(packages / f"{pid}-{version}.cspkg")
    vault = _Vault()
    store = independent(tmp_path / "s", vault)
    runtime = UnifiedRuntime(FastAPI(), store)
    await runtime.start()
    try:
        receipt = await _run_browser(tmp_path / "browser", runtime,
                                     sets={"dir": packages, "key": key.pin()["keyId"]})
        assert receipt["changes"] == 3 and len(vault.records) == 2
        assert all(p["version"] == "1.0.0" for p in store.snapshot()["plugins"].values())
        assert set(runtime.packages) == {"demo.alpha", "demo.beta"} and not runtime.errors
        assert not store.archives._leases
        record_property("composition", receipt["checked"])
    finally:
        await runtime.stop()
