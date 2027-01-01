"""P6 service grants are distinct from a package grant and from mandatory pins."""
from __future__ import annotations

import asyncio
import json
import shutil
from dataclasses import replace

import httpx
import pytest
from fastapi import FastAPI

from app.data_sources import credentials
from app.plugins.capabilities.series.contract import ExtensionError
from app.plugins.lifecycle.runtime import UnifiedRuntime
from app.plugins.lifecycle.store import LifecycleError
from app.plugins.lifecycle import build_package
from app.plugins.lifecycle.api import create_unified_router
from app.plugins.security.management import LocalManagementGuard
from tests.plugin_signing_testkit import sign_fixture
from tests.test_plugin_provider_credentials import KEY, _Transport, _key_store
from tests.test_unified_extensions import SOURCE, response, windows
from tests.test_unified_providers import EXAMPLES, SDK, approve, owner, provider_package

pytestmark = pytest.mark.usefixtures("signed_plugin_host")
PROVIDER = "example.funding-rates"
BOARD = "example.funding-board"
MARKET = {"exchange": "binance", "marketType": "spot", "symbol": "BTCUSDT"}
URL = "/api/v2/plugins/manage/unified/extensions"


def board(tmp_path, *, extra_bindings=(), **changes):
    folder = tmp_path / "funding-board"
    shutil.copytree(EXAMPLES / "funding-board", folder)
    path = folder / "manifest.json"
    raw = json.loads(path.read_bytes())
    raw["contributions"][0]["configuration"].update(changes)
    raw["contributions"][0]["configuration"]["bindings"].extend(extra_bindings)
    path.write_text(json.dumps(raw), encoding="utf8")
    output = tmp_path / "board.cspkg"
    build_package(folder, output, signer=sign_fixture)
    return output


def decision(link, approved=True):
    return {**{k: link[k] for k in ("pluginId", "id", "reviewId")}, "approved": approved}


def read(entries, plugin=BOARD):
    source = next(r for r in entries if r["pluginId"] == plugin and r["kind"] == "series-provider/1")
    return {**{k: source[k] for k in ("pluginId", "id", "instanceId", "credentialRevision")},
            "market": MARKET, "mode": "live"}


def test_hard_and_optional_cycle_is_rejected_before_mutating_the_registry(tmp_path):
    from candlescope_plugin_sdk.unified import PlanError
    from app.plugins.lifecycle import PackageStore

    store = PackageStore(tmp_path / "unified")
    approve(store, board(tmp_path))
    source = tmp_path / "provider"
    shutil.copytree(EXAMPLES / "funding-rates", source)
    path = source / "manifest.json"
    raw = json.loads(path.read_bytes())
    raw["dependencies"] = {BOARD: "0.1.0"}
    path.write_text(json.dumps(raw), encoding="utf8")
    out = tmp_path / "cycle.cspkg"
    build_package(source, out, signer=sign_fixture, python_sdk=SDK)
    before = store.snapshot()
    with pytest.raises(PlanError, match="cycle"):
        approve(store, out)
    assert store.snapshot() == before
    assert store.identity(BOARD) and not store.identity(PROVIDER)


@windows
@pytest.mark.anyio
async def test_optional_service_through_guarded_http_and_restart(tmp_path):
    async with owner(tmp_path) as runtime:
        approve(runtime.store, board(tmp_path))
        await runtime.reconcile()
        assert not runtime.errors and not runtime.running
        app = FastAPI()
        app.state.unified_plugin_runtime = runtime
        guard = app.state.unified_management_guard = LocalManagementGuard(["http://127.0.0.1:15173"])
        app.include_router(create_unified_router())
        headers = guard.trusted_headers(user_action="service-review")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 3210)),
                                     base_url="http://127.0.0.1:18080") as client:
            async def post(path="", body=None):
                return await client.post(URL + path, json=body or {}, headers=headers)
            empty = (await post()).json()
            assert not empty["contributions"] and "presentations" not in empty
            assert empty["services"][0]["reason"] == "SERVICE_UNAVAILABLE"
            approve(runtime.store, provider_package(tmp_path, "funding-rates"))
            await runtime.reconcile()
            assert not runtime.errors and len(runtime.running) == 1
            listing = (await post()).json()
            link, = listing["services"]
            assert not link["approved"] and link["reason"] is None
            assert link["provider"]["pluginId"] == PROVIDER and link["consumer"]["pluginId"] == BOARD
            ext = runtime.providers.extensions
            assert len(listing["contributions"]) == 1 and not ext._reads and not ext._cache
            assert (await client.post(URL + "/service", json=decision(link))).status_code == 403
            assert (await post("/service", {**decision(link), "field": "contracts"})).status_code == 409
            assert (await post("/service", decision(empty["services"][0]))).status_code == 409
            assert (await post("/service", decision(link))).json() == {"approved": True}
            assert (await post("/service", decision(link))).status_code == 409
            active = (await post()).json()
            assert len(active["presentations"]) == 2 and len(active["contributions"]) == 3
            assert not ext._cache
            current = active["services"][0]
            assert current["approved"]
            for item in active["contributions"] + active["presentations"]:
                if item["pluginId"] == BOARD:
                    assert item["modes"] == ["live"] and "signalId" not in item
                    assert "credentials" not in json.dumps(item)
            body = read(active["contributions"])
            first = (await post("/read", body)).json()["result"]
            assert first["observations"][-1]["values"] == {"rate": 0.012}
            assert "contracts" not in json.dumps(first) and len(first["observations"]) == 42
            tile = (await post("/read", {**body, "panelId": "board"})).json()["result"]
            assert tile["value"] == 0.012 and tile["observedAtMs"] == first["observedAtMs"]
            for change in (
                {"mode": "replay"}, {"mode": "alert"}, {"market": {**MARKET, "symbol": "XRPUSDT"}},
                {"panelId": "wrong"}, {"instanceId": "stale"}, {"credentialRevision": ""},
                {"field": "contracts"}, {"pluginId": PROVIDER},
            ):
                assert (await post("/read", {**body, **change})).status_code == 409, change
            assert (await post("/service", decision(current, False))).is_success
            assert (await post("/read", body)).status_code == 409
            updated = (await post()).json()
            assert "presentations" not in updated
            assert (await post("/service", decision(updated["services"][0]))).is_success
            assert (await post("/read", body)).status_code == 409
    async with owner(tmp_path) as restarted:
        ext = restarted.providers.extensions
        listing, links = await ext.discovery()
        assert len(listing) == 1 and len(links) == 1 and not links[0]["approved"]
        assert not ext._cache and not ext._running
        with pytest.raises(ExtensionError, match="ACTIVATION_CHANGED"):
            await ext.services.review(decision(current))


@windows
@pytest.mark.anyio
@pytest.mark.parametrize("change,reason", [
    ({"version": "2.0.0"}, "SERVICE_VERSION"), ({"unit": "bps"}, "SERVICE_SCOPE"),
    ({"service": "settlements"}, "SERVICE_UNAVAILABLE"),
    ({"provider": "other.author"}, "SERVICE_UNAVAILABLE"),
])
async def test_binding_cannot_infer_rights_from_an_installed_provider(tmp_path, change, reason):
    async with owner(tmp_path) as runtime:
        approve(runtime.store, provider_package(tmp_path, "funding-rates"))
        approve(runtime.store, board(tmp_path, **change))
        await runtime.reconcile()
        ext = runtime.providers.extensions
        rows, links = await ext.discovery()
        assert len(rows) == 1 and links[0]["reason"] == reason
        with pytest.raises(ExtensionError, match=reason):
            await ext.services.review(decision(links[0]))
        assert not ext._reads and not ext._cache


@windows
@pytest.mark.anyio
async def test_revoking_an_import_releases_its_waiter_but_preserves_other_readers(tmp_path, monkeypatch):
    async with owner(tmp_path) as runtime:
        path = provider_package(tmp_path, "funding-rates")
        approve(runtime.store, path)
        approve(runtime.store, board(tmp_path))
        await runtime.reconcile()
        ext = runtime.providers.extensions
        _, links = await ext.discovery()
        await ext.services.review(decision(links[0]))
        listing, links = await ext.discovery()
        direct, via = read(listing, PROVIDER), read(listing)
        entered, released = asyncio.Event(), asyncio.Event()
        invoke = ext._invoke
        calls = []

        async def delayed(item, body):
            calls.append((item.plugin_id, body))
            entered.set()
            await released.wait()
            return await invoke(item, body)

        monkeypatch.setattr(ext, "_invoke", delayed)
        async with asyncio.timeout(12):
            a = asyncio.create_task(ext.query(direct))
            await entered.wait()
            b = asyncio.create_task(ext.query(via))
            while not any(r.waiters == 2 for r in ext._reads.values()):
                await asyncio.sleep(0.01)
            await ext.services.review(decision(links[0], False))
            with pytest.raises(ExtensionError, match="ACTIVATION_CHANGED|SERVICE_APPROVAL"):
                await b
            released.set()
            assert "contracts" in (await a)["result"]["observations"][-1]["values"]
            assert calls == [(PROVIDER, {"operation": "series.read", "asset": "BTC"})]
        assert not ext._running and not ext._reads and not ext.services.waiters
        _, links = await ext.discovery()
        await ext.services.review(decision(links[0]))
        via = read(await ext.catalog())
        runtime.store.disable(PROVIDER, expected_revision=runtime.store.snapshot()["revision"])
        with pytest.raises(ExtensionError):
            await ext.query(via)
        await runtime.reconcile()
        rows, links = await ext.discovery()
        assert not rows and links[0]["reason"] == "SERVICE_UNAVAILABLE"
        assert runtime.store.identity(BOARD) and not ext._cache
        approve(runtime.store, path)
        await runtime.reconcile()
        rows, links = await ext.discovery()
        assert len(rows) == 1 and not links[0]["approved"] and not links[0]["reason"]
        await ext.services.review(decision(links[0]))
        with pytest.raises(ExtensionError, match="SERVICE_APPROVAL"):
            await ext.query(via)
        new_read = read(await ext.catalog())
        assert (await ext.query(new_read))["result"]["asset"] == "BTC"
        runtime.store.uninstall(BOARD, expected_revision=runtime.store.snapshot()["revision"])
        await runtime.reconcile()
        assert not ext.services.links
        assert (await ext.query(read(await ext.catalog(), PROVIDER)))["result"]["asset"] == "BTC"


@windows
@pytest.mark.anyio
async def test_two_explicit_markets_share_one_settlement_without_early_or_stale_values(tmp_path):
    from app.plugins.capabilities.series.projection import Timeline

    # An author can publish the same reference rate against two chart markets.
    # The fixture adds one explicit binding to each of the signed examples.
    other = {"exchange": "sample", "marketType": "perpetual", "symbol": "BTC-PERP"}
    source = tmp_path / "two-markets"
    shutil.copytree(EXAMPLES / "funding-rates", source)
    path = source / "manifest.json"
    raw = json.loads(path.read_bytes())
    raw["contributions"][0]["configuration"]["bindings"].append({**other, "asset": "BTC"})
    path.write_text(json.dumps(raw), encoding="utf8")
    out = tmp_path / "provider.cspkg"
    build_package(source, out, signer=sign_fixture, python_sdk=SDK)
    async with owner(tmp_path) as runtime:
        approve(runtime.store, out)
        installed = approve(runtime.store, board(tmp_path, extra_bindings=[{**other, "asset": "BTC"}]))
        panel = next(c.configuration for c in installed.manifest.contributions if c.id == "board")
        await runtime.reconcile()
        ext = runtime.providers.extensions
        _, links = await ext.discovery()
        await ext.services.review(decision(links[0]))
        via = read(await ext.catalog())
        spot, contract = await asyncio.gather(ext.query(via), ext.query({**via, "market": other}))
        assert spot == contract and len(ext._cache) == 1
        with pytest.raises(ExtensionError, match="NO_COVERAGE"):
            await ext.query({**via, "market": {**other, "symbol": MARKET["symbol"]}})
        snapshot = spot["result"]
        rows = snapshot["observations"]
        width = 8 * 3600 * 1000
        last = rows[-1]["availableAtMs"]
        assert last % width == 0 and last <= snapshot["observedAtMs"]
        assert len(rows) == 42
        assert all(r["availableAtMs"] == r["eventTimeMs"] == last - i * width
                   for i, r in enumerate(reversed(rows)))
        timeline = Timeline.build(rows, panel)
        assert timeline.at(last, last - 1).value == rows[-2]["values"]["rate"]
        assert timeline.at(last, last).value == 0.012
        assert timeline.at(last + width - 1, last + width).value == 0.012
        assert timeline.at(last + width, last + width).state == "expired"


@windows
@pytest.mark.anyio
async def test_shared_reader_budgets_and_client_cancellation(tmp_path, monkeypatch):
    from app.plugins.capabilities.series import services

    async with owner(tmp_path) as runtime:
        approve(runtime.store, provider_package(tmp_path, "funding-rates"))
        approve(runtime.store, board(tmp_path))
        await runtime.reconcile()
        ext = runtime.providers.extensions
        _, links = await ext.discovery()
        await ext.services.review(decision(links[0]))
        via = read(await ext.catalog())
        release = asyncio.Event()
        invoke = ext._invoke
        calls = []

        async def delayed(item, body):
            calls.append(item.id)
            await release.wait()
            return await invoke(item, body)

        monkeypatch.setattr(ext, "_invoke", delayed)
        assert services.MAX_SHARED_WAITERS == 64 and services.MAX_LINK_WAITERS == 8
        async with asyncio.timeout(12):
            readers = [asyncio.create_task(ext.query(via)) for _ in range(services.MAX_LINK_WAITERS)]
            try:
                while not any(r.waiters == len(readers) for r in ext._reads.values()):
                    await asyncio.sleep(0.01)
                with pytest.raises(ExtensionError, match="BUSY"):
                    await ext.query(via)
                leaving = readers.pop()
                leaving.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await leaving
                assert ext.services.waiters == len(readers)
                with monkeypatch.context() as guard:
                    guard.setattr(services, "MAX_SHARED_WAITERS", len(readers))
                    with pytest.raises(ExtensionError, match="BUSY"):
                        await ext.query(via)
                release.set()
                replies = await asyncio.gather(*readers)
                assert len(calls) == 1
                assert all(r["result"]["observations"][-1]["values"] == {"rate": 0.012} for r in replies)
                assert not ext.services.waiters and not ext._reads and not ext._running
                assert not next(iter(ext.services.links.values())).jobs
            finally:
                release.set()
                await asyncio.gather(*readers, return_exceptions=True)


def network_pair(tmp_path):
    producer = tmp_path / "social"
    shutil.copytree(EXAMPLES / "social-data", producer)
    spec = json.loads((producer / "manifest.json").read_bytes())
    spec["contributions"].append({
        "kind": "series-export/1", "entryId": "source", "id": "activity",
        "configuration": {"source": "social", "consumers": [BOARD], "assets": ["bitcoin"],
                          "mode": "live", "title": "Public activity", "field": "mentions", "license": "redistributable"},
    })
    (producer / "manifest.json").write_text(json.dumps(spec), encoding="utf8")
    customer = tmp_path / "consumer"
    shutil.copytree(EXAMPLES / "funding-board", customer)
    spec = json.loads((customer / "manifest.json").read_bytes())
    spec["contributions"] = spec["contributions"][:2]
    spec["contributions"][0]["configuration"].update(
        provider="example.social-data", service="activity", version="1.0.0",
        field="mentions", unit="posts", bindings=[{**MARKET, "asset": "bitcoin"}])
    spec["contributions"][1]["configuration"]["input"]["field"] = "mentions"
    (customer / "manifest.json").write_text(json.dumps(spec), encoding="utf8")
    return producer, customer


@windows
@pytest.mark.anyio
async def test_consumer_of_networked_data_is_never_a_credential_or_network_principal(tmp_path):
    """Use the existing P1 credential path, no new handle, credential store or vendor adapter."""
    producer, customer = network_pair(tmp_path)
    package = build_package(producer, tmp_path / "social.cspkg", signer=sign_fixture, python_sdk=SDK)
    # P13 permits the producer's explicit host scopes, never bare permissions.
    UnifiedRuntime.validate_marketplace_scope(package.manifest)
    with pytest.raises(LifecycleError, match="explicitly scoped"):
        UnifiedRuntime.validate_marketplace_scope(replace(package.manifest, permission_scopes=()))
    receiver = build_package(customer, tmp_path / "customer.cspkg", signer=sign_fixture)
    UnifiedRuntime.validate_marketplace_scope(receiver.manifest)
    assert not receiver.manifest.permissions and not receiver.manifest.permission_scopes
    transport = _Transport(response(), response(42))
    try:
        async with owner(tmp_path, transport) as runtime:
            approve(runtime.store, tmp_path / "customer.cspkg")
            approve(runtime.store, tmp_path / "social.cspkg")
            await runtime.reconcile()
            assert not runtime.errors
            assert set(runtime.running) == {("example.social-data", "source")}
            ext = runtime.providers.extensions
            vault, _ = _key_store(tmp_path)
            vault.save(SOURCE, "apiKey", KEY)
            _, links = await ext.discovery()
            await ext.services.review(decision(links[0]))
            items, links = await ext.discovery()
            direct, via = read(items, "example.social-data"), read(items)
            raw, public = await asyncio.gather(ext.query(direct), ext.query(via))
            assert raw["result"]["observedAtMs"] == public["result"]["observedAtMs"]
            assert public["result"]["observations"][0]["values"] == {"mentions": 0}
            assert len(transport.requests) == 1
            assert dict(transport.requests[0].headers)["authorization"] == "Bearer " + KEY
            wire = json.dumps([links, public, [r for r in items if r["pluginId"] == BOARD]])
            assert all(token not in wire for token in (KEY, "apiKey", "sentiment", "ethereum", "authorization"))
            vault.save("twelvedata", "apiKey", "other")
            assert await ext.query(via) == public
            vault.save(SOURCE, "apiKey", KEY + "-rotated")
            with pytest.raises(ExtensionError, match="SERVICE_APPROVAL"):
                await ext.query(via)
            assert len(transport.requests) == 1
            items, fresh = await ext.discovery()
            assert not fresh[0]["approved"] and all(item["pluginId"] != BOARD for item in items)
            with pytest.raises(ExtensionError, match="ACTIVATION_CHANGED"):
                await ext.services.review(decision(links[0]))
            await ext.services.review(decision(fresh[0]))
            new = await ext.query(read(await ext.catalog()))
            assert new["result"]["observations"][0]["values"] == {"mentions": 42}
            assert len(transport.requests) == 2
            assert dict(transport.requests[-1].headers)["authorization"] == "Bearer " + KEY + "-rotated"
    finally:
        credentials.activate(None)


@windows
@pytest.mark.anyio
async def test_version_range_preserves_compatibility_but_never_carries_consent(tmp_path):
    async with owner(tmp_path) as rt:
        approve(rt.store, board(tmp_path, beforeVersion="0.2.0"))
        ext = rt.providers.extensions
        for version in ("0.1.0", "0.1.1", "0.2.0"):
            approve(rt.store, provider_package(tmp_path, "funding-rates", version))
            await rt.reconcile()
            assert not rt.errors
            _, (link,) = await ext.discovery()
            assert not link["approved"]
            if version == "0.2.0":
                assert link["reason"] == "SERVICE_VERSION"
            else:
                assert link["reason"] is None
                await ext.services.review(decision(link))
                assert len((await ext.query(read(await ext.catalog())))["result"]["observations"]) == 42
