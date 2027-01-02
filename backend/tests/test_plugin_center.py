"""The plugin center without Platform v2 running (ADR-PLUGIN-001 P4).

No v2 installer, activation writer or supervisor runs in the product. These
tests seed what an older app left on disk, then drive the center through the
same routes the desktop uses.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI

from app.plugins.center import PluginCenter, create_core_plugin_router
from app.plugins.center.bootstrap import marketplace_roots_from_environment
from app.plugins.center.private_storage import StorageNamespace
from app.plugins.lifecycle.store import PackageStore
from app.plugins.lifecycle.runtime import UnifiedRuntime
from app.plugins.security.management import LocalManagementGuard
from tests.plugin_marketplace_testkit import (
    MARKETPLACE_TEST_NOW,
    SignedMarketplaceBuilder,
    build_marketplace_bundle,
)
from tests.plugin_predecessor_testkit import seed_signed_v2_install
from tests.test_unified_marketplace import API, INDEX, MANAGE, signed_package

# What v2 owned; the center must never change any of it.
V2_STATE = (
    "platform-registry-v2.json",
    "platform-grants-v2.json",
    "plugin-settings-v1.json",
    "activation-grant-transaction-v1.json",
    "private",
    "sandbox-v2",
    "installations",
)


def _v2_state(root: Path) -> dict[str, str]:
    files: dict[str, str] = {}
    for name in V2_STATE:
        top = root / name
        for path in sorted([top, *top.rglob("*")] if top.is_dir() else [top]):
            if not path.is_file():
                continue
            # SQLite opens its WAL index to read a WAL database, read-only too; a
            # write would leave frames in the -wal file, so that must stay empty.
            if path.name.endswith("-shm"):
                continue
            if path.name.endswith("-wal"):
                assert path.stat().st_size == 0, f"{path} holds writes"
                continue
            files[path.relative_to(root).as_posix()] = hashlib.sha256(
                path.read_bytes()
            ).hexdigest()
    return files


def _seed_v2_install(root: Path, old, builder) -> tuple[str, StorageNamespace]:
    """What an older CandleScope left: an enabled v2 install, its signed grants,
    settings, host storage and sandbox files."""

    publisher = f"publisher-key:{builder.publisher['keyId']}"
    return publisher, seed_signed_v2_install(root, old, publisher)


@pytest.mark.asyncio
async def test_the_center_migrates_a_v2_install_and_rolls_back_without_writing_v2_state(
    tmp_path: Path,
) -> None:
    old = build_marketplace_bundle(tmp_path / "legacy").bundle
    plugin_id = old.manifest.plugin.id
    builder = SignedMarketplaceBuilder.create()
    builder.add_release(old)
    successor, successor_bytes = signed_package(tmp_path, builder, "0.3.0", plugin_id=plugin_id)
    root = tmp_path / "platform"
    _seed_v2_install(root, old, builder)
    before = _v2_state(root)

    center = PluginCenter(
        root=root,
        host_version="0.4.0",
        marketplace_enabled=True,
        marketplace_roots=(builder.root,),
        marketplace_now_provider=lambda: MARKETPLACE_TEST_NOW,
    )
    app = FastAPI()
    store = PackageStore(tmp_path / "unified")
    runtime = UnifiedRuntime(app, store)
    guard = LocalManagementGuard(
        ("http://127.0.0.1:5173",),
        session_token="center-migration-session-0123456789abcdef",
        csrf_token="center-migration-csrf-0123456789abcdef",
    )
    app.state.plugin_platform_v2 = center
    app.state.plugin_platform_v2_management_guard = guard
    app.state.unified_plugin_runtime = runtime
    app.include_router(create_core_plugin_router())
    center.marketplace.bind_unified(runtime)
    await runtime.prepare_startup()
    await center.start()
    await runtime.start()
    path = f"{MANAGE}/{plugin_id}"
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 43213))
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
            headers = guard.trusted_headers(user_action="marketplace-migration")

            async def get(endpoint):
                return await client.get(endpoint, headers=headers)

            async def post(endpoint, **kwargs):
                return await client.post(endpoint, headers=headers, **kwargs)

            # The plugin center lists the v2 install read-only.
            listed = (await client.get(f"{API}/catalog")).json()
            assert listed["platform"]["status"] == "ok"
            [entry] = listed["plugins"]
            assert (entry["id"], entry["available"], entry["unavailableReason"]) == (
                plugin_id,
                False,
                "PLUGIN_PLATFORM_PACKAGE_UPDATE_REQUIRED",
            )
            detail = await get(f"{API}/manage/{plugin_id}/detail")
            assert detail.status_code == 200, detail.text
            assert detail.json()["rollback"]["available"] is False
            permissions = await get(f"{API}/manage/permissions?plugin_id={plugin_id}")
            assert [item["pluginId"] for item in permissions.json()["grants"]] == [plugin_id]
            # Views, assets, endpoints and diagnostics of running v2 packages are gone.
            for removed in ("ui/snapshot", "manage/diagnostics", "manage/notifications"):
                assert (await get(f"{API}/{removed}")).status_code == 404, removed
            # Running or changing a v2 package gets the explicit "update required".
            for refused in (
                await post(f"{API}/manage/{plugin_id}/enable"),
                await post(f"{API}/manage/commands/{plugin_id}.hello/invoke", json={}),
                await post(f"{API}/manage/install"),
                await get(f"{API}/manage/settings/{plugin_id}.preferences"),
            ):
                assert refused.status_code == 410, refused.text
                assert refused.json()["detail"]["code"] == "PLUGIN_PLATFORM_PACKAGE_UPDATE_REQUIRED"

            index = await client.post(
                INDEX,
                content=builder.index_bytes(),
                headers={**headers, "Content-Type": "application/json"},
            )
            assert index.status_code == 200, index.text
            staged = await client.post(
                f"{path}/{successor.manifest.version}/artifact",
                content=successor_bytes,
                headers={
                    **headers,
                    "Content-Type": "application/vnd.candlescope.plugin+zip",
                    "X-CandleScope-Bundle-SHA256": successor.sha256,
                },
            )
            assert staged.status_code == 200, staged.text
            review = staged.json()["candidate"]["unifiedApproval"]
            assert (await post(f"{path}/apply")).status_code == 200
            activated = await post(f"{path}/activate", json=review)
            assert activated.status_code == 200, activated.text
            assert store.identity(plugin_id).package_sha256 == successor.sha256

            export = runtime.packages[plugin_id]["storage"] / "platform-v2"
            assert json.loads((export / "settings.json").read_bytes())["records"][0]["value"] == {
                "layout": "compact"
            }
            assert json.loads((export / "host-storage.json").read_bytes())["kv"] == [
                {"key": "account", "value": {"saved": 7}}
            ]
            assert (export / "sandbox" / "nested" / "state.bin").read_bytes() == b"original"
            # The migrated record leaves the read-only list.
            assert (await client.get(f"{API}/catalog")).json()["plugins"] == []

            marketplace_entry = (await client.get(f"{API}/marketplace/catalog")).json()["plugins"][0]
            approval = {
                key: marketplace_entry["legacyRollback"][key]
                for key in ("migrationGeneration", "registryRevision")
            }
            restored = await post(f"{path}/rollback-migration", json=approval)
            assert restored.status_code == 200, restored.text
            assert restored.json() == {
                "restoredVersion": old.manifest.plugin.version,
                "runtimeReady": False,
            }
            assert plugin_id not in runtime.packages and store.identity(plugin_id) is None
            assert [item["id"] for item in (await client.get(f"{API}/catalog")).json()["plugins"]] == [
                plugin_id
            ]
    finally:
        await center.stop()
        await runtime.stop()
    assert _v2_state(root) == before


@pytest.mark.asyncio
async def test_the_center_lists_a_v2_install_read_only_as_update_required(
    tmp_path: Path,
) -> None:
    old = build_marketplace_bundle(tmp_path / "legacy").bundle
    builder = SignedMarketplaceBuilder.create()
    builder.add_release(old)
    root = tmp_path / "platform"
    publisher, _namespace = _seed_v2_install(root, old, builder)
    plugin_id = old.manifest.plugin.id
    before = _v2_state(root)

    center = PluginCenter(root=root, host_version="0.4.0")
    await center.start()
    try:
        # The desktop's parsers are strict: this is the shape they read.
        [item] = center.catalog()["plugins"]
        assert item == {
            "id": plugin_id,
            "name": old.manifest.plugin.name,
            "version": old.manifest.plugin.version,
            "publisher": old.manifest.plugin.publisher,
            "state": "active",
            "enabled": True,
            "trustLevel": "untrusted",
            "available": False,
            "unavailableReason": "PLUGIN_PLATFORM_PACKAGE_UPDATE_REQUIRED",
            "permissions": {
                "activationReady": True,
                "requiredSatisfied": True,
                "permissions": [],
                "requiredPermissionIds": [],
            },
            "contributions": [],
            "runtime": {"entrypoints": []},
        }
        detail = center.management_detail(plugin_id)
        assert detail["plugin"] == item
        assert detail["health"] == {
            "available": False,
            "unavailableReason": "PLUGIN_PLATFORM_PACKAGE_UPDATE_REQUIRED",
            "entrypoints": [],
        }
        assert detail["rollback"] == {
            "available": False,
            "reason": "PLUGIN_PLATFORM_PACKAGE_UPDATE_REQUIRED",
        }
        [summary] = center.permission_summary()
        assert (summary["pluginId"], summary["publisherIdentity"], summary["bundleSha256"]) == (
            plugin_id,
            publisher,
            old.sha256,
        )
        health = center.health_summary()
        assert (health["installed"], health["runningEntrypoints"]) == (1, 0)
    finally:
        await center.stop()
    assert _v2_state(root) == before


@pytest.mark.asyncio
async def test_an_unreadable_predecessor_leaves_the_center_open_and_degraded(
    tmp_path: Path,
) -> None:
    root = tmp_path / "platform"
    root.mkdir()
    registry = root / "platform-registry-v2.json"
    registry.write_text('{"schemaVersion": 1}', encoding="utf-8")
    # A registry the backend may not read: the OS error text names its path.
    registry.chmod(0)
    try:
        center = PluginCenter(root=root, host_version="0.4.0", notices=({"code": "X"},))
        await center.start()
        catalog = center.catalog()
        # The public marketplace catalog relays the reader's error: it names no path.
        with pytest.raises(Exception) as failure:
            center.marketplace.public_catalog()
    finally:
        registry.chmod(0o600)
    assert str(tmp_path) not in str(failure.value)
    assert str(tmp_path) not in json.dumps(failure.value.to_dict())
    assert catalog["platform"]["status"] == "degraded"
    assert catalog["platform"]["notices"] == [{"code": "X"}]
    assert catalog["plugins"] == []
    assert center.health_summary()["status"] == "degraded"


def test_the_published_schema_declares_every_path_parameter() -> None:
    app = FastAPI()
    app.include_router(create_core_plugin_router())
    schema = app.openapi()
    undeclared = sorted(
        f"{method.upper()} {path} {{{name}}}"
        for path, operations in schema["paths"].items()
        for method, operation in operations.items()
        for name in re.findall(r"{([^}:]+)(?::[^}]*)?}", path)
        if name
        not in {item["name"] for item in operation.get("parameters", ()) if item["in"] == "path"}
    )
    assert undeclared == []
    # The retired management routes still answer, just unpublished.
    assert not any("/invoke" in path or path.endswith("/enable") for path in schema["paths"])


def test_shipped_marketplace_roots_load_from_the_backend_app_directory() -> None:
    # ADR-PLUGIN-001 P5 moved bootstrap.py into app/plugins/center; the shipped
    # official-marketplace-roots.json stays in app/, where packaging puts it.
    assert marketplace_roots_from_environment({}) == ()


def test_invalid_root_reports_only_safe_category_without_admitting_a_market(tmp_path):
    from app.plugins.center.disabled import DisabledCorePluginPlatform
    from app.plugins.center.errors import CorePluginError

    path = tmp_path / "private-config.json"
    path.write_bytes(b"not a market")
    with pytest.raises(CorePluginError) as exc:
        marketplace_roots_from_environment({"CANDLESCOPE_PLUGIN_PLATFORM_V2_MARKETPLACE_ROOTS": str(path)})
    rejected = DisabledCorePluginPlatform(startup_error=exc.value)
    overview = rejected.catalog()
    assert not overview["platform"]["enabled"] and overview["platform"]["startupIssue"] == "marketplace-source"
    assert "private-config" not in str(overview) and not hasattr(rejected, "marketplace")
    assert "startupIssue" not in DisabledCorePluginPlatform().catalog()["platform"]
    assert DisabledCorePluginPlatform(startup_error=ValueError()).catalog()["platform"]["startupIssue"] == "startup"
