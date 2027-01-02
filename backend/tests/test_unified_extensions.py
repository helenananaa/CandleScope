"""Signed public extension examples through the same owner as market providers."""
from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI

from app.data_sources import credentials
from app.data_sources.registry import plugin_sources
from app.plugins.capabilities.gateway.network import PinnedHttpResponse
from app.plugins.capabilities.series.contract import ExtensionError, observations
from app.plugins.lifecycle.api import create_unified_router
from app.plugins.lifecycle.providers import entry_calls, provider_contributions
from app.plugins.capabilities.series.runtime import MAX_CONCURRENT
from app.plugins.lifecycle import build_package, grants
from app.plugins.security.management import LocalManagementGuard
from tests.test_plugin_provider_credentials import KEY, _key_store, _Transport
from tests.test_unified_providers import EXAMPLES, SDK, approve, owner, provider_package

pytestmark = pytest.mark.usefixtures("signed_plugin_host")
windows = pytest.mark.skipif(sys.platform != "win32", reason="restricted Python requires AppContainer")
MARKET = {"exchange": "binance", "marketType": "spot", "symbol": "BTCUSDT"}
SOURCE = "example.social-data:series.social"


@pytest.mark.parametrize("name", ["social-data", "close-average"])
def test_standalone_build_includes_the_selected_sdk_without_touching_author_files(tmp_path, name):
    source = tmp_path / "independent"
    shutil.copytree(EXAMPLES / name, source)
    before = {p.name: p.read_bytes() for p in source.iterdir() if p.is_file()}
    script = Path(__file__).resolve().parents[1] / "scripts" / "unified_plugin.py"
    output = tmp_path / "first.cspkg"
    command = [sys.executable, "-B", str(script), "build", str(source), str(output), "--include-python-sdk"]
    built = subprocess.run(command, capture_output=True, text=True, cwd=tmp_path, timeout=30, check=True)
    assert json.loads(built.stdout)["executorsAttached"] is False
    with zipfile.ZipFile(output) as package:
        assert "candlescope_plugin_sdk/unified/study.py" in package.namelist()
        assert not any("__pycache__" in f or f.endswith(".pyc") for f in package.namelist())
    second = tmp_path / "second.cspkg"
    build_package(source, second, python_sdk=SDK)
    assert output.read_bytes() == second.read_bytes()
    assert not (source / "candlescope_plugin_sdk").exists()
    assert {p.name: p.read_bytes() for p in source.iterdir() if p.is_file()} == before
    (source / "candlescope_plugin_sdk.py").write_text("raise RuntimeError()")
    with pytest.raises(ValueError, match="already supplies"):
        build_package(source, tmp_path / "collision.cspkg", python_sdk=SDK)


def target(item):
    return {**{key: item[key] for key in ("pluginId", "id", "instanceId", "credentialRevision")},
            "mode": "live"}


def response(posts=0, status=200):
    body = {"days": [
        {"periodEnd": 10, "published": 20, "revision": 1, "posts": posts, "index": 55},
        {"periodEnd": 20, "published": 30, "revision": 1, "posts": 100, "index": None},
    ]}
    return PinnedHttpResponse(status, (("content-type", "application/json"),), json.dumps(body).encode())


@windows
@pytest.mark.anyio
async def test_signed_native_average_guarded_live_and_revoked(tmp_path):
    async with owner(tmp_path) as runtime:
        stage = approve(runtime.store, provider_package(tmp_path, "close-average"))
        await runtime.reconcile()
        assert not runtime.errors
        spec = runtime.running[(stage.manifest.id, "study")].executor.transport.process_spec
        assert spec.trust_level == "untrusted" and spec.sandbox_policy
        app = FastAPI()
        app.state.unified_plugin_runtime = runtime
        guard = LocalManagementGuard(["http://127.0.0.1:15173"])
        app.state.unified_management_guard = guard
        app.include_router(create_unified_router())
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 12345)),
            base_url="http://127.0.0.1:18080",
        ) as client:
            url = "/api/v2/plugins/manage/unified/extensions"
            assert (await client.post(url, json={})).status_code == 403
            headers = guard.trusted_headers(user_action="read-extension")
            found = await client.post(url, json={}, headers=headers)
            assert found.status_code == 200, found.text
            item, = found.json()["contributions"]
            assert item["modes"] == ["live"]
            request = {**target(item), "close": [1, 2, 3, 4], "params": {"period": 2}}
            assert (await client.post(url + "/read", json=request)).status_code == 403

            async def query(**changes):
                return (await client.post(url + "/read", json={**request, **changes}, headers=headers)).json()

            assert (await query())["result"] == {"values": [None, 1.5, 2.5, 3.5]}
            assert (await query(mode="replay"))["detail"]["code"] == "MODE_UNSUPPORTED"
            assert (await query(params={"period": True}))["detail"]["code"] == "INVALID_PARAMETERS"
            assert (await query(close=[1] * 2049))["detail"]["code"] == "INVALID_CLOSE_WINDOW"
            runtime.store.disable(stage.manifest.id, expected_revision=1)
            assert (await query())["detail"]["code"] == "ACTIVATION_CHANGED"
            await runtime.reconcile()
            assert await runtime.providers.extensions.catalog() == []


@windows
@pytest.mark.anyio
async def test_real_series_sidecar_uses_host_secret_shares_reads_and_invalidates_keys(tmp_path):
    transport = _Transport(response(), response(42), response(status=429), response(25))
    try:
        async with owner(tmp_path, transport) as runtime:
            stage = approve(runtime.store, provider_package(tmp_path, "social-data"))
            assert entry_calls(provider_contributions(stage.manifest), "source") == MAX_CONCURRENT
            await runtime.reconcile()
            assert not runtime.errors
            ext = runtime.providers.extensions
            assert [item.id for item in plugin_sources(stage.manifest.id)] == [SOURCE]
            vault, _ = _key_store(tmp_path)
            source, mentions, sentiment = await ext.catalog()
            assert {item["configuration"]["plot"] for item in (mentions, sentiment)} == {"histogram", "line"}
            with pytest.raises(ExtensionError, match="CREDENTIAL_MISSING"):
                await ext.query({**target(source), "market": MARKET})
            vault.save(SOURCE, "apiKey", KEY)
            source, *_ = await ext.catalog()
            body = {**target(source), "market": MARKET}
            one, two = await asyncio.gather(ext.query(body), ext.query(body))
            assert one == two == await ext.query(body)
            assert one["result"]["asset"] == "bitcoin"
            assert one["result"]["observations"][0]["values"]["mentions"] == 0
            assert one["result"]["observations"][1]["values"]["sentiment"] is None
            assert KEY not in json.dumps(one)
            ids = [mentions["signalId"], sentiment["signalId"]]
            current, previous, _ = await ext.alert_read(ids, MARKET, 30, 20)
            assert current == {ids[0]: 100, ids[1]: None}
            assert previous == {ids[0]: 0, ids[1]: 55}
            assert "history" not in mentions and "history" not in sentiment
            with pytest.raises(ExtensionError, match="EVIDENCE_REQUIRED"):
                ext.prepare(ids[0], MARKET, 20, 30)
            assert len(transport.requests) == 1
            assert dict(transport.requests[0].headers)["authorization"] == f"Bearer {KEY}"
            # A key change for an unrelated source must not spend our credits.
            vault.save("twelvedata", "apiKey", "demo")
            assert await ext.query(body) == one
            assert len(transport.requests) == 1
            with pytest.raises(ExtensionError, match="NO_COVERAGE"):
                await ext.query({**body, "market": {**MARKET, "exchange": "other"}})
            vault.save(SOURCE, "apiKey", KEY + "two")
            with pytest.raises(ExtensionError, match="ACTIVATION_CHANGED"):
                await ext.query(body)
            source, *_ = await ext.catalog()
            body.update(target(source))
            updated = await ext.query(body)
            assert updated["result"]["observations"][0]["values"]["mentions"] == 42
            body["market"] = {**MARKET, "symbol": "ETHUSDT"}
            with pytest.raises(ExtensionError, match="RATE_LIMITED"):
                await ext.query(body)
            assert (await ext.query(body))["result"]["asset"] == "ethereum"
            vault.remove(SOURCE, "apiKey")
            with pytest.raises(ExtensionError, match="ACTIVATION_CHANGED"):
                await ext.query(body)
            source, *_ = await ext.catalog()
            with pytest.raises(ExtensionError, match="CREDENTIAL_MISSING"):
                await ext.query({**target(source), "market": MARKET})
            assert len(transport.requests) == 4
            runtime.store.disable(stage.manifest.id, expected_revision=1)
            await runtime.reconcile()
            assert not plugin_sources(stage.manifest.id)
            assert not ext._reads and not ext._running and not ext._cache
    finally:
        credentials.activate(None)


@windows
@pytest.mark.anyio
async def test_upgrade_rollback_and_restart_require_new_live_handles(tmp_path):
    async with owner(tmp_path) as runtime:
        previous = approve(runtime.store, provider_package(tmp_path, "close-average"))
        await runtime.reconcile()
        ext = runtime.providers.extensions
        first, = await ext.catalog()
        request = {**target(first), "close": [2, 4], "params": {"period": 2}}
        assert (await ext.query(request))["result"]["values"] == [None, 3]
        approve(runtime.store, provider_package(tmp_path, "close-average", "1.1.0"))
        with pytest.raises(ExtensionError, match="ACTIVATION_CHANGED"):
            await ext.query(request)
        await runtime.reconcile()
        upgraded, = await ext.catalog()
        assert upgraded["instanceId"] != first["instanceId"]
        assert upgraded["identity"]["version"] == "1.1.0"
        runtime.store.activate(
            previous.sha256, expected_revision=runtime.store.snapshot()["revision"],
            acknowledgement=grants.acknowledgement(previous.manifest, previous.sha256),
        )
        await runtime.reconcile()
        restored, = await ext.catalog()
        assert restored["identity"]["version"] == "1.0.0"
        with pytest.raises(ExtensionError, match="ACTIVATION_CHANGED"):
            await ext.query(request)
    async with owner(tmp_path) as runtime:
        ext = runtime.providers.extensions
        restarted, = await ext.catalog()
        assert restarted["instanceId"] != restored["instanceId"]
        assert restarted["identity"] == restored["identity"]
        with pytest.raises(ExtensionError, match="ACTIVATION_CHANGED"):
            await ext.query({**request, **target(restored)})
        assert (await ext.query({**request, **target(restarted)}))["result"]["values"] == [None, 3]


def sample(**fields):
    return {"eventTimeMs": 10, "availableAtMs": 15, "revision": 1, "values": {"count": 0}, **fields}


def series_config(**extra):
    return {
        "fields": [{"id": "count", "unit": "posts"}], "timing": "published", "cacheTtlSeconds": 15,
        "bindings": [{**MARKET, "asset": "bitcoin"}], **extra,
    }


@pytest.mark.parametrize("row", [
    sample(values={"count": True}), sample(values={"count": float("nan")}),
    sample(values={"wrong": 1}), sample(availableAtMs=None), sample(eventTimeMs=-1),
    sample(revision=False), sample(availableAtMs=9), sample(extra=1),
])
def test_rejects_ambiguous_observations(row):
    with pytest.raises(ExtensionError, match="INVALID_DATA"):
        observations({"observations": [row]}, series_config(), 100)


def test_publication_order_revisions_cutoff_and_unverified_dates():
    original = sample()
    revised = sample(availableAtMs=40, revision=2, values={"count": None})
    rows = {"observations": [revised, original]}
    assert observations(rows, series_config(), 14) == []
    assert observations(rows, series_config(), 15) == [original]
    assert observations(rows, series_config(), 40) == [original, revised]
    assert observations(rows, series_config(), 39) == [original]
    for other in [original, sample(revision=2, availableAtMs=11)]:
        with pytest.raises(ExtensionError, match="INVALID_DATA"):
            observations({"observations": [original, other]}, series_config(), 40)
    research = sample(availableAtMs=None)
    assert observations({"observations": [research]}, series_config(timing="period-end"), 10) == [research]
    with pytest.raises(ExtensionError, match="INVALID_DATA"):
        observations(rows, series_config(timing="period-end"), 40)


def live_runtime(invoke):
    from types import SimpleNamespace
    from app.plugins.capabilities.series.runtime import ExtensionRuntime

    ext = ExtensionRuntime(invoke, lambda item, snapshot: {"generation": 1}, lambda: {})
    ext.register([SimpleNamespace(
        plugin_id="example.data", id="data", kind="series-provider/1", instance="new", entrypoint_id="source",
        configuration=series_config(),
    )])
    return ext


@pytest.mark.anyio
async def test_multiple_waiters_release_only_the_last_read_and_removal_cancels_work():
    running = asyncio.Event()
    stopped = asyncio.Event()
    calls = []

    async def invoke(item, payload):
        calls.append(payload)
        running.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    ext = live_runtime(invoke)
    item, = await ext.catalog()
    body = {**target(item), "market": MARKET}
    a = asyncio.create_task(ext.query(body))
    b = asyncio.create_task(ext.query(body))
    await asyncio.wait_for(running.wait(), 2)
    async with asyncio.timeout(3):
        while next(iter(ext._reads.values())).waiters != 2:
            await asyncio.sleep(0)
        a.cancel()
        with pytest.raises(asyncio.CancelledError):
            await a
        assert not stopped.is_set()
        await ext.remove(item["pluginId"])
        with pytest.raises(ExtensionError, match="ACTIVATION_CHANGED"):
            await b
    assert calls == [{"operation": "series.read", "asset": "bitcoin"}]
    assert stopped.is_set() and not ext._cache and not ext._reads and not ext._running
    assert await ext.catalog() == []


@pytest.mark.anyio
async def test_last_reader_disconnect_and_errors_do_not_poison_retry():
    running = asyncio.Event()
    stopped = asyncio.Event()
    calls = []

    async def invoke(item, payload):
        calls.append(payload)
        if len(calls) == 1:
            running.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()
        if len(calls) == 2:
            raise ValueError("upstream sensitive message")
        if len(calls) == 3:
            return {"observations": [sample(availableAtMs=None)]}
        return {"observations": [sample()]}

    ext = live_runtime(invoke)
    item, = await ext.catalog()
    body = {**target(item), "market": MARKET}
    task = asyncio.create_task(ext.query(body))
    await asyncio.wait_for(running.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert stopped.is_set() and not ext._reads and not ext._running
    for code in ["SERVICE_UNAVAILABLE", "INVALID_DATA"]:
        with pytest.raises(ExtensionError, match=code) as exc:
            await ext.query(body)
        assert "sensitive" not in str(exc.value)
        assert not ext._cache
    assert (await ext.query(body))["result"]["observations"] == [sample()]
    assert len(calls) == 4


@pytest.mark.anyio
async def test_expiry_and_credential_change_during_network_read(monkeypatch):
    from app.plugins.capabilities.series import runtime as module
    from types import SimpleNamespace

    now = 100
    epoch = "old"
    calls = 0
    entered, proceed = asyncio.Event(), asyncio.Event()
    monkeypatch.setattr(module, "time", SimpleNamespace(
        time_ns=lambda: now * 1_000_000_000, monotonic=lambda: now,
    ))
    monkeypatch.setattr(module, "credential_epoch", lambda source: epoch)

    async def invoke(item, payload):
        nonlocal calls
        calls += 1
        if calls == 2:
            entered.set()
            await proceed.wait()
        return {"observations": [sample(values={"count": calls})]}

    ext = live_runtime(invoke)
    ext._items["example.data", "data"].configuration["credentials"] = [{"id": "key"}]
    item, = await ext.catalog()
    query = {**target(item), "market": MARKET}
    first = await ext.query(query)
    now += 14
    assert await ext.query(query) == first
    assert calls == 1
    now += 1
    pending = asyncio.create_task(ext.query(query))
    await asyncio.wait_for(entered.wait(), 2)
    epoch = "new"
    proceed.set()
    with pytest.raises(ExtensionError, match="ACTIVATION_CHANGED"):
        await pending
    assert not ext._cache
    fresh = await ext.query({**query, "credentialRevision": epoch})
    assert fresh["result"]["observations"][0]["values"] == {"count": 3}


@pytest.mark.anyio
async def test_entry_full_timeout_and_recovery_release_all_slots(monkeypatch):
    from app.plugins.capabilities.series import runtime as module

    blocked = True
    started = asyncio.Queue()

    async def invoke(item, payload):
        if blocked:
            started.put_nowait(payload["asset"])
            await asyncio.Event().wait()
        return {"observations": [sample()]}

    ext = live_runtime(invoke)
    markets = [{**MARKET, "symbol": f"MARKET{i}"} for i in range(MAX_CONCURRENT + 1)]
    ext._items["example.data", "data"].configuration["bindings"] = [
        {**market, "asset": market["symbol"]} for market in markets
    ]
    item, = await ext.catalog()
    requests = [{**target(item), "market": market} for market in markets]
    tasks = [asyncio.create_task(ext.query(body)) for body in requests[:-1]]
    try:
        async with asyncio.timeout(3):
            for _ in tasks:
                await started.get()
        with pytest.raises(ExtensionError, match="BUSY"):
            await ext.query(requests[-1])
        assert started.empty()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    assert not ext._running and not ext._reads and not ext._cache
    with monkeypatch.context() as ctx:
        ctx.setattr(module, "CALL_TIMEOUT_SECONDS", 0.01)
        with pytest.raises(ExtensionError, match="TIMEOUT"):
            await ext.query(requests[-1])
    assert not ext._running and not ext._reads and not ext._cache
    blocked = False
    assert (await ext.query(requests[-1]))["result"]["observations"] == [sample()]
    await ext.remove(item["pluginId"])
    assert not ext._running and not ext._reads and not ext._cache
