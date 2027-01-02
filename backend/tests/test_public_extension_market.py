"""Independent activation and quarantine on the same guarded marketplace as installed releases."""
from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from app.plugins.center.api import create_core_plugin_router
from app.plugins.center.center import PluginCenter
from app.plugins.lifecycle import PackageStore, build_package
from app.plugins.lifecycle.runtime import UnifiedRuntime
from app.plugins.marketplace import MarketplaceError, load_marketplace_roots_bytes
from app.plugins.security.management import LocalManagementGuard
from scripts import plugin_market
from scripts.plugin_signing import SigningKey
from tests.test_unified_providers import EXAMPLES
from tests.test_unified_extensions import windows

ORIGIN = "https://catalog.example.invalid"
MARKET = "example.exchange"
BOARD = "example.funding-board"
PUBLISHER = "studio.metrics"
API = "/api/v2/plugins/manage/marketplace"


def distribution(tmp_path, monkeypatch, *, consumer=None):
    root_key, author = SigningKey.generate(), SigningKey.generate()
    keys = {"curator": root_key, "author": author}
    monkeypatch.setattr(plugin_market, "read_key", keys.__getitem__)
    public = tmp_path / "index.pub"
    public.write_text(json.dumps(root_key.pin()), encoding="utf8")
    config = tmp_path / "roots.json"
    common = {"market_id": MARKET, "roots": config}
    plugin_market.run_command(SimpleNamespace(command="market-root", public=public, index_url=ORIGIN + "/index.json",
                                              output=config, market_id=MARKET, offline_only=True))
    roots = load_marketplace_roots_bytes(config.read_bytes())
    path = tmp_path / "board.cspkg"
    proposal = tmp_path / "proposal.json"
    pkg = build_package(consumer or EXAMPLES / "funding-board", path, signer=author.bundle_signer(PUBLISHER))
    release = SimpleNamespace(command="market-release", package=path, key="author", display_name="Funding",
                              output=proposal, url=ORIGIN + "/board.cspkg")
    info = plugin_market.run_command(release)
    assert info["packageSha256"] == pkg.sha256
    index = SimpleNamespace(command="market-index", key="curator", days=30, previous=None,
                            revoke_release=[], reason="WITHDRAWN", output=tmp_path / "index.json",
                            add=[(proposal, BOARD, PUBLISHER, info["fingerprint"])], **common)
    first = plugin_market.run_command(index)
    checked = plugin_market.run_command(SimpleNamespace(command="market-verify", index=index.output, **common))
    assert first == checked and checked["sequence"] == 1
    revoked = SimpleNamespace(**{**vars(index), "previous": index.output, "output": tmp_path / "revoked.json",
                                 "revoke_release": [pkg.sha256], "add": []})
    second = plugin_market.run_command(revoked)
    assert second["sequence"] == 2 and second["revocations"] == 1
    return roots, index, revoked, release, pkg


def test_read_only_release_lookups_still_apply_scheduled_revocations(tmp_path, monkeypatch):
    roots, index, revoked, _, pkg = distribution(tmp_path, monkeypatch)
    verify = plugin_market.models.verify_marketplace_index
    first = verify(index.output.read_bytes(), root=roots[0])
    second = verify(revoked.output.read_bytes(), root=roots[0])
    release = first.release_by_identity()[BOARD, "0.1.0"]
    assert release.artifact.sha256 == pkg.sha256
    assert first.release_by_identity() is first.release_by_identity()
    with pytest.raises(TypeError):
        first.publisher_by_id()[PUBLISHER] = None
    with pytest.raises(TypeError):
        first.release_by_identity()[release.identity] = None
    assert not first.is_revoked(release)
    effective = second.revocations[0].effective_datetime
    assert not second.is_revoked(release, now=effective - timedelta(microseconds=1))
    assert second.is_revoked(release, now=effective)
    assert replace(first, host_revocations=frozenset([release.leaf_sha256])).is_revoked(release)


def test_two_roles_verified_before_writing_any_index(tmp_path, monkeypatch):
    roots, index, revoke, release, pkg = distribution(tmp_path, monkeypatch)
    fresh = tmp_path / "new.json"
    data = index.output.read_bytes()
    with pytest.raises(ValueError, match="publisher"):
        plugin_market.run_command(SimpleNamespace(**{**vars(release), "key": "curator", "output": fresh}))
    wrong = [(*index.add[0][:3], roots[0].key_id)]
    for changes in ({"key": "author"}, {"days": 91}, {"add": wrong}, {"revoke_release": ["sha256:" + "0" * 64]}):
        with pytest.raises(ValueError):
            plugin_market.run_command(SimpleNamespace(**{**vars(index), **changes, "output": fresh}))
        assert not fresh.exists()
    with pytest.raises(FileExistsError):
        plugin_market.run_command(index)
    assert index.output.read_bytes() == data
    raw = json.loads(release.output.read_bytes())
    malformed = json.loads(release.output.read_bytes())
    del malformed["statement"]["artifact"]["sha256"]
    release.output.write_text(json.dumps(malformed), encoding="utf8")
    with pytest.raises(ValueError, match="reviewed"):
        plugin_market.run_command(SimpleNamespace(**{**vars(index), "output": fresh, "revoke_release": [pkg.sha256]}))
    assert not fresh.exists()
    release.output.write_text(json.dumps(raw), encoding="utf8")
    with monkeypatch.context() as guard:
        guard.setattr(plugin_market.models, "MAX_INDEX_BYTES", 100)
        with pytest.raises(ValueError, match="too large"):
            plugin_market.run_command(SimpleNamespace(**{**vars(index), "output": fresh}))
        assert not fresh.exists()
    raw["statement"]["version"] = "0.2.0"
    release.output.write_text(json.dumps(raw), encoding="utf8")
    with pytest.raises(MarketplaceError):
        plugin_market.run_command(SimpleNamespace(**{**vars(index), "output": fresh}))
    assert not fresh.exists()


@pytest.mark.asyncio
async def test_session_switch_does_not_grant_a_package_or_allow_cached_execution_when_off(tmp_path, monkeypatch):
    roots, index, revoked, release, pkg = distribution(tmp_path, monkeypatch)
    clock = datetime.now(UTC)
    app = FastAPI()
    platform = PluginCenter(root=tmp_path / "platform", host_version="1.2.0", marketplace_roots=roots,
                            marketplace_now_provider=lambda: clock)
    market = platform.marketplace
    runtime = UnifiedRuntime(app, PackageStore(tmp_path / "unified"))
    market.bind_unified(runtime)
    app.state.plugin_platform_v2 = platform
    guard = app.state.plugin_platform_v2_management_guard = LocalManagementGuard(["http://127.0.0.1:5173"])
    app.include_router(create_core_plugin_router())
    await runtime.prepare_startup()
    await runtime.start()
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 41111)),
                                     base_url="http://127.0.0.1") as client:
            async def post(path, **kwargs):
                headers = guard.trusted_headers(user_action="market-review")
                headers.update(kwargs.pop("headers", {}))
                return await client.post(API + "/" + path, headers=headers, **kwargs)

            async def upload(file):
                return await post(MARKET + "/index", content=file.read_bytes(), headers={"Content-Type": "application/json"})

            def decision(enabled):
                return {"accessId": market.status()["accessId"], "enabled": enabled}

            enable = decision(True)
            assert (await client.post(API + "/session", json=enable)).status_code == 403
            assert (await upload(index.output)).status_code == 404
            assert not (await post("session", json={**enable, "enabled": 1})).is_success
            assert (await post("session", json=enable)).is_success
            assert not (await post("session", json=enable)).is_success
            assert not (await upload(revoked.output)).is_success
            assert (await upload(index.output)).is_success
            assert not runtime.packages
            assert market.public_catalog()["plugins"][0]["installable"]
            assert market.public_catalog()["plugins"][0]["marketplaceId"] == MARKET
            assert market.public_catalog()["marketplaces"][0]["offlineOnly"]
            for route, body in ((MARKET + "/refresh", {}), (BOARD + "/prepare", {"version": "0.1.0"})):
                result = await post(route, json=body)
                assert result.json()["detail"]["code"] == "PLUGIN_MARKETPLACE_OFFLINE_ONLY"
            artifact = await post(BOARD + "/0.1.0/artifact", content=release.package.read_bytes(), headers={
                "X-CandleScope-Bundle-SHA256": pkg.sha256, "Content-Type": "application/octet-stream"})
            assert artifact.is_success, artifact.text
            staged = artifact.json()["candidate"]
            overview = staged["compatibility"]["overview"]
            assert overview["pluginId"] == BOARD and overview["packageSha256"] == pkg.sha256
            assert overview["services"] == [{"provider": "example.funding-rates", "version": "0.1.0"}]
            assert len(overview["features"]) == 4
            assert "configuration" not in str(overview)
            from app.plugins.marketplace import MarketplaceError
            from app.plugins.marketplace import service as service_module
            from candlescope_plugin_sdk.platform_v2 import JsonLimits

            original = market.state_path.read_bytes()
            invalid = market._state()
            invalid["candidates"][0]["compatibility"]["overview"]["version"] = "0.0.0"
            with pytest.raises(MarketplaceError):
                market._commit_state(invalid)
            valid = market._state()
            with monkeypatch.context() as patch:
                patch.setattr(service_module, "_STATE_LIMITS", JsonLimits(max_message_bytes=128))
                with pytest.raises(MarketplaceError):
                    market._commit_state(valid)
            assert market.state_path.read_bytes() == original
            approval = staged["unifiedApproval"]
            assert len(approval["contributions"]) == 4 and not approval["permissions"]
            assert (await post(BOARD + "/apply")).is_success
            assert not runtime.packages
            wrong = {**approval, "contributions": approval["contributions"][:-1]}
            assert not (await post(BOARD + "/activate", json=wrong)).is_success
            activation = await post(BOARD + "/activate", json=approval)
            assert activation.is_success, activation.text
            assert market.public_catalog()["plugins"][0]["blockedBy"] == "current"
            ext = runtime.providers.extensions
            items, links = await ext.discovery()
            assert not items and links[0]["reason"] == "SERVICE_UNAVAILABLE"
            assert links[0]["consumer"]["publisherId"] == PUBLISHER
            snapshot = runtime.store.snapshot()
            identity = runtime.packages[BOARD]["identity"]
            with monkeypatch.context() as check:
                check.setattr(runtime.store, "snapshot", lambda: pytest.fail("re-read registry on the event loop"))
                assert runtime.providers._dependency_current(identity, snapshot)
                assert not runtime.providers._dependency_current(identity, {
                    **snapshot, "marketplaceMigrations": {BOARD: {"generation": "pending"}},
                })
                # A multi-platform release may now require a newer host.
                def incompatible(_release):
                    raise MarketplaceError("PLUGIN_MARKETPLACE_HOST_VERSION_UNSUPPORTED", "update required")

                check.setattr(market, "_assert_minimum_host", incompatible)
                assert not runtime.providers._dependency_current(identity, snapshot)
            original = links[0]["reviewId"]
            off = await post("session", json=decision(False))
            assert off.json()["disabledPlugins"] == [BOARD]
            assert not runtime.packages and not ext.services.links
            assert market.status()["validCacheCount"] == 0 and not market.public_catalog()["plugins"]
            assert not (await post(BOARD + "/prepare", json={"version": "0.1.0"})).is_success
            assert runtime.store.snapshot()["plugins"][BOARD]["enabled"]
            assert (await post("session", json=decision(True))).is_success
            assert (await ext.discovery())[1][0]["reviewId"] != original
            clock += timedelta(days=31)
            await runtime.reconcile()
            assert not runtime.packages and not market.public_catalog()["plugins"]
            clock -= timedelta(days=31)
            await runtime.reconcile()
            assert BOARD in runtime.packages
            assert (await upload(revoked.output)).json()["disabledPlugins"] == [BOARD]
            assert not runtime.packages
            assert not (await upload(index.output)).is_success
            assert market.status()["candidates"][0]["phase"] == "quarantined"
            assert (await post("session", json=decision(False))).is_success
            assert (await post("session", json=decision(True))).is_success
            assert not runtime.packages
    finally:
        await runtime.stop()
    fresh = PluginCenter(root=platform.root, host_version="1.2.0", marketplace_roots=roots)
    assert not fresh.marketplace.enabled and not fresh.marketplace.public_catalog()["plugins"]
    locked = PluginCenter(root=platform.root, host_version="1.2.0", marketplace_roots=roots,
                          marketplace_switchable=False)
    assert "accessId" not in locked.marketplace.status()
    with pytest.raises(MarketplaceError):
        locked.marketplace.set_session_access(True, "anything")


@windows
@pytest.mark.asyncio
async def test_market_consumer_can_only_use_a_separately_approved_local_gateway(tmp_path, monkeypatch):
    from app.data_sources import credentials
    from app.data_sources.registry import plugin_sources
    from app.plugins.capabilities.series.contract import ExtensionError
    from app.plugins.lifecycle.capabilities import UnifiedCapabilities
    from app.plugins.security.audit import AuditLog
    from tests.test_extension_services import decision, network_pair, read
    from tests.test_local_publishers import independent, request, stage
    from tests.test_plugin_provider_credentials import KEY, PUBLIC_IP, _Transport, _Vault, _key_store
    from tests.test_unified_extensions import response
    from tests.test_unified_providers import SDK

    source = "example.social-data"
    producer, consumer = network_pair(tmp_path)
    roots, index, _, release, pkg = distribution(tmp_path, monkeypatch, consumer=consumer)
    market = PluginCenter(root=tmp_path / "platform", host_version="1.2.0",
                          marketplace_roots=roots, marketplace_enabled=True).marketplace
    publisher, vault = SigningKey.generate(), _Vault()
    store = independent(tmp_path / "local", vault)
    path = tmp_path / "provider.cspkg"
    build_package(producer, path, signer=publisher.bundle_signer("studio.source"), python_sdk=SDK)
    local = stage(store, path)
    store.activate(local["packageSha256"], **request(local, publisher))
    vendor = _Transport(response(11))
    runtime = UnifiedRuntime(FastAPI(), store)
    market.bind_unified(runtime)
    runtime._capabilities = UnifiedCapabilities(
        AuditLog(tmp_path / "audit" / "events"), current=runtime._capability_current,
        alive=runtime._capability_alive, snapshot=store.snapshot,
        network_resolver=lambda host, port: (PUBLIC_IP,), network_transport=vendor,
    )
    keys, _ = _key_store(tmp_path)
    try:
        await runtime.start()
        own, = plugin_sources(source)
        keys.save(own.id, "apiKey", KEY)
        market.import_index(index.output.read_bytes(), marketplace_id=MARKET)
        staged = market.prepare(BOARD, version="0.1.0", artifact_bytes=release.package.read_bytes())
        market.apply(BOARD)
        trial = market.begin_unified_activation(BOARD, staged["unifiedApproval"])
        await runtime.observe_marketplace(BOARD, pkg.sha256, trial["generation"])
        ext = runtime.providers.extensions
        _, pending = await ext.discovery()
        assert pending[0]["reason"] == "SERVICE_UNAVAILABLE"
        with pytest.raises(ExtensionError, match="SERVICE_UNAVAILABLE"):
            await ext.services.review(decision(pending[0]))
        market.finish_unified_activation(BOARD, trial["generation"], healthy=True, detail="observed")
        await runtime.reconcile()
        items, links = await ext.discovery()
        assert links[0]["provider"]["publisherKeyId"] == publisher.pin()["keyId"]
        assert links[0]["consumer"]["publisherId"] == PUBLISHER
        assert {(item["pluginId"], item["id"]) for item in items} == {
            (source, "social"), (source, "mentions"), (source, "sentiment"),
        }
        assert not plugin_sources(BOARD) and not vendor.requests
        await ext.services.review(decision(links[0]))
        items = await ext.catalog()
        via, direct = read(items), read(items, source)
        assert not plugin_sources(BOARD)
        answer = await ext.query(via)
        assert answer["result"]["observations"][0]["values"] == {"mentions": 11}
        assert len(vendor.requests) == 1 and KEY not in json.dumps(answer)
        assert dict(vendor.requests[0].headers)["authorization"] == "Bearer " + KEY

        market.set_session_access(False, market.status()["accessId"])
        with pytest.raises(ExtensionError):
            await ext.query(via)
        await runtime.reconcile()
        assert BOARD not in runtime.packages and source in runtime.packages
        assert (await ext.query(direct))["result"]["observations"][0]["values"]["mentions"] == 11
        market.set_session_access(True, market.status()["accessId"])
        await runtime.reconcile()
        _, links = await ext.discovery()
        assert not links[0]["approved"]
        await ext.services.review(decision(links[0]))
        via = read(await ext.catalog())
        store.revoke_local(source, expected_revision=store.snapshot()["revision"])
        with pytest.raises(ExtensionError):
            await ext.query(via)
        await runtime.reconcile()
        items, links = await ext.discovery()
        assert not items and links[0]["reason"] == "SERVICE_UNAVAILABLE"
        assert BOARD in runtime.packages and source not in runtime.packages
        assert not vault.records and not ext._cache and len(vendor.requests) == 1
    finally:
        await runtime.stop()
        credentials.activate(None)
