"""Marketplace receipt and data-source isolation at the real guarded HTTP boundary."""
from __future__ import annotations

import json
import shutil
from contextlib import asynccontextmanager

import httpx
import pytest
from fastapi import FastAPI

from app.data_sources import credentials
from app.data_sources.registry import plugin_sources
from app.plugins.center.api import create_core_plugin_router
from app.plugins.center.center import PluginCenter
from app.plugins.lifecycle import PackageStore, build_package
from app.plugins.lifecycle.bundle import BUNDLE_SCHEMA
from app.plugins.lifecycle.runtime import UnifiedRuntime
from app.plugins.security.management import LocalManagementGuard
from tests.plugin_marketplace_testkit import (
    MARKETPLACE_ID, MARKETPLACE_TEST_NOW, PUBLISHER_ID, SOURCE_ORIGIN, SignedMarketplaceBuilder,
)
from tests.test_market_repository import Static
from tests.test_plugin_provider_credentials import KEY, _Transport, _Vault, _key_store
from tests.test_unified_extensions import MARKET, response, target, windows
from tests.test_unified_marketplace import MANAGE, sha, signed_package
from tests.test_unified_providers import EXAMPLES, SDK


def publish(tmp_path, builder, static, name, version, update=None):
    directory = tmp_path / (name + version)
    shutil.copytree(EXAMPLES / name, directory, ignore=shutil.ignore_patterns("README*", "__pycache__"))
    path = directory / "manifest.json"
    raw = json.loads(path.read_bytes())
    raw["version"] = version
    if update:
        update(raw)
    manifest = json.dumps(raw).encode()
    path.write_bytes(manifest)
    inventory = directory / "sbom/cyclonedx.json"
    inventory.parent.mkdir(exist_ok=True)
    sbom = json.dumps({"bomFormat": "CycloneDX", "metadata": {"component": {
        "name": raw["id"], "version": version, "licenses": [{"expression": "GPL-3.0-only"}]}},
        "components": []}).encode()
    inventory.write_bytes(sbom)
    output = tmp_path / f"{name}-{version}.cspkg"
    package = build_package(directory, output,
                            python_sdk=SDK if any(e["kind"] == "sidecar" for e in raw["entries"]) else None,
                            signer=builder.publisher_private_key.bundle_signer(PUBLISHER_ID))
    url = SOURCE_ORIGIN + "/artifacts/" + output.name
    static.files[url] = output.read_bytes()
    builder.add_release_statement({
        "pluginId": raw["id"], "version": version, "publisherId": PUBLISHER_ID,
        "artifact": {"packageFormat": BUNDLE_SCHEMA, "fileName": output.name, "url": url, "size": package.size,
                     "sha256": package.sha256, "manifestSha256": sha(manifest), "sbomSha256": sha(sbom)},
        "publishedAt": "2026-07-20T00:00:00Z", "licenseExpression": "GPL-3.0-only", "dependencies": [],
        "sha256Sums": f"{package.sha256.removeprefix('sha256:')}  {output.name}\n",
    })
    return package


def data_release(tmp_path, builder, static, version, **options):
    package, content = signed_package(tmp_path, builder, version, **options)
    static.files[builder.releases[-1]["artifact"]["url"]] = content
    return package


@asynccontextmanager
async def shop(tmp_path, builder, static, *, vault=None, now=None):
    app = FastAPI()
    center = PluginCenter(
        root=tmp_path / "market", host_version="1.2.0", marketplace_enabled=True,
        marketplace_roots=(builder.root,), marketplace_now_provider=now or (lambda: MARKETPLACE_TEST_NOW),
        marketplace_fetcher=static,
    )
    runtime = UnifiedRuntime(app, PackageStore(tmp_path / "store"))
    center.marketplace.bind_unified(runtime)
    center.marketplace.auto._vault = vault or _Vault()
    app.state.plugin_platform_v2 = center
    guard = app.state.plugin_platform_v2_management_guard = LocalManagementGuard(["http://127.0.0.1:5173"])
    app.include_router(create_core_plugin_router())
    await runtime.prepare_startup()
    await runtime.start()
    try:
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 43212))
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
            async def post(path, body=None, *, ok=True):
                result = await client.post(MANAGE + "/" + path, headers=guard.trusted_headers(user_action="review"),
                                           json={} if body is None else body)
                assert result.is_success == ok, result.text
                return result.json()

            yield center, runtime, post
    finally:
        await center.stop()
        await runtime.stop()
        credentials.activate(None)


async def install(post, plugin, version):
    await post(MARKETPLACE_ID + "/refresh")
    approval = (await post(plugin + "/prepare", {"version": version}))["candidate"]["unifiedApproval"]
    await post(plugin + "/apply")
    return await post(plugin + "/activate", approval)


@windows
@pytest.mark.anyio
async def test_approved_scope_uses_an_isolated_credential_and_never_inherits_a_local_key(tmp_path):
    builder, static = SignedMarketplaceBuilder.create(), Static()
    pkg = publish(tmp_path, builder, static, "social-data", "1.0.0")
    pid = pkg.manifest.id
    static.append(builder)
    async with shop(tmp_path, builder, static) as (center, runtime, post):
        vendor = _Transport(response())
        runtime.capabilities.network.transport = vendor
        runtime.capabilities.network.resolver = lambda *q: ("93.184.216.34",)
        keys, _ = _key_store(tmp_path)
        await post(MARKETPLACE_ID + "/refresh")
        plan = (await post(pid + "/prepare", {"version": "1.0.0"}))["candidate"]
        approval = plan["unifiedApproval"]
        scope = approval["scopes"]["secrets.use/1"]
        assert scope["sources"][0]["credentials"][0]["domains"] == ["signals.example.com"]
        await post(pid + "/apply")
        await post(pid + "/activate", {**approval, "scopes": {}}, ok=False)
        assert not runtime.store.snapshot()["plugins"]
        await post(pid + "/activate", approval)
        source, = plugin_sources(pid)
        record = runtime.store.snapshot()["plugins"][pid]
        namespace = record["marketplace"]["isolationId"]
        assert source.id == f"{pid}:local.{namespace}.series.social"
        assert runtime.packages[pid]["storage"].name == namespace and not vendor.requests
        keys.save(source.id, "apiKey", KEY)
        host = runtime.providers.extensions
        entry = next(row for row in await host.catalog() if row["id"] == "social")
        data = await host.query({**target(entry), "market": MARKET})
        assert data["result"]["observations"][0]["values"]["mentions"] == 0
        assert dict(vendor.requests[0].headers)["authorization"] == "Bearer " + KEY
        assert KEY not in json.dumps(center.marketplace.status())


@windows
@pytest.mark.anyio
@pytest.mark.parametrize(("template", "permission"), [
    ("range-channel", "indicator.input/1"), ("live-feed", "network.wss/1"),
])
async def test_new_scoped_releases_are_reviewable_and_installable(tmp_path, template, permission):
    builder, static = SignedMarketplaceBuilder.create(), Static()
    package = publish(tmp_path, builder, static, template, "1.0.0")
    static.append(builder)
    pid = package.manifest.id
    async with shop(tmp_path, builder, static) as (center, runtime, post):
        result = await install(post, pid, "1.0.0")
        assert result["observation"]["healthy"] and not runtime.errors
        candidate = center.marketplace.status()["candidates"][0]
        assert candidate["unifiedApproval"]["scopes"][permission]
        assert runtime.store.snapshot()["plugins"][pid]["marketplace"]["scopeSha256"]


@windows
@pytest.mark.anyio
async def test_marketplace_install_grants_only_the_source_gateway_and_no_implicit_sharing(tmp_path):
    from tests.test_extension_services import BOARD, decision, network_pair, read

    provider, consumer = network_pair(tmp_path)
    builder, static = SignedMarketplaceBuilder.create(), Static()
    source_spec, view_spec = [json.loads((p / "manifest.json").read_bytes()) for p in (provider, consumer)]
    for name, spec in (("social-data", source_spec), ("funding-board", view_spec)):
        publish(tmp_path, builder, static, name, spec["version"], lambda raw: raw.update(spec))
    static.append(builder)
    async with shop(tmp_path, builder, static) as (_, runtime, post):
        vendor = _Transport(response())
        runtime.capabilities.network.transport = vendor
        runtime.capabilities.network.resolver = lambda *q: ("93.184.216.34",)
        keys, _ = _key_store(tmp_path)
        await install(post, source_spec["id"], source_spec["version"])
        await install(post, BOARD, view_spec["version"])
        source, = plugin_sources(source_spec["id"])
        assert not list(plugin_sources(BOARD))
        keys.save(source.id, "apiKey", KEY)
        host = runtime.providers.extensions
        items, links = await host.discovery()
        assert not vendor.requests and not links[0]["approved"]
        assert all(item["pluginId"] != BOARD for item in items)
        await host.services.review(decision(links[0]))
        via = await host.query(read(await host.catalog()))
        assert len(vendor.requests) == 1
        assert dict(vendor.requests[0].headers)["authorization"] == "Bearer " + KEY
        assert via["result"]["observations"][0]["values"] == {"mentions": 0}
        assert KEY not in json.dumps(via)
        keys.save(source.id, "apiKey", KEY + "-rotated")
        items, links = await host.discovery()
        assert not links[0]["approved"] and all(item["pluginId"] != BOARD for item in items)
        assert len(vendor.requests) == 1
