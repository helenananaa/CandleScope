"""P6 service grants are distinct from a package grant and from mandatory pins."""
from __future__ import annotations

import asyncio
import json
import shutil

import httpx
import pytest
from fastapi import FastAPI

from app.plugins.capabilities.series.contract import ExtensionError
from app.plugins.lifecycle import build_package
from app.plugins.lifecycle.api import create_unified_router
from app.plugins.security.management import LocalManagementGuard
from tests.plugin_signing_testkit import sign_fixture
from tests.test_unified_extensions import windows
from tests.test_unified_providers import EXAMPLES, approve, owner, provider_package

pytestmark = pytest.mark.usefixtures("signed_plugin_host")
PROVIDER = "example.funding-rates"
BOARD = "example.funding-board"
MARKET = {"exchange": "binance", "marketType": "spot", "symbol": "BTCUSDT"}
URL = "/api/v2/plugins/manage/unified/extensions"


def board(tmp_path, **changes):
    folder = tmp_path / "funding-board"
    shutil.copytree(EXAMPLES / "funding-board", folder)
    path = folder / "manifest.json"
    raw = json.loads(path.read_bytes())
    raw["contributions"][0]["configuration"].update(changes)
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
