"""The retired `.csext` store: staging, approval and integrity checks.

The product no longer runs `.csext` extensions. `plugins.lifecycle.legacy_extensions`
still reads this store to list old installs and to stage appearance-only packages
for review (ADR-PLUGIN-001), so its validation stays covered. The last case boots
the current app over a profile with an approved executable `.csext`: the old
install stays inert and listed, and its management routes answer 410.
"""
from __future__ import annotations

import io
import json
import subprocess
import sys
import zipfile

import pytest
from tests.plugin_signing_testkit import sign_fixture

from app.plugins.trusted_extensions.store import ExtensionStore


def bundle(*, extension_id="example.skin", version="1.0.0", entries=None, extra=None, **fields):
    manifest = {"schema": "candlescope.extension/1", "id": extension_id,
                "name": "Example", "version": version, "apiVersion": 1,
                "trust": "full-trust" if entries else "theme",
                "theme": {"base": "light", "tokens": {"bg-primary": "#ffffff"}}, **fields}
    if entries:
        manifest["entries"] = entries
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("extension.json", json.dumps(manifest))
        for name, content in (extra or {}).items():
            archive.writestr(name, content)
    data = stream.getvalue()
    # ZipInfo normalizes Windows separators; preserve malicious wire names for validation.
    for name in extra or {}:
        if "\\" in name:
            data = data.replace(name.replace("\\", "/").encode(), name.encode())
    return data


def enable(store, data):
    review = store.stage(data)
    store.change("activate", review["manifest"]["id"], review["digest"],
                 f"{review['manifest']['trust']}:{review['digest']}")
    return review


def test_stage_is_inert_and_approval_is_bound_to_package_and_trust(tmp_path):
    store = ExtensionStore(tmp_path)
    review = store.stage(bundle(entries={"frontend": "main.mjs"}, extra={"main.mjs": "throw new Error('not executed')"}))
    assert store.plan()["active"] == []
    with pytest.raises(ValueError, match="Approval"):
        store.change("activate", "example.skin", review["digest"], "full-trust:wrong-digest")
    with pytest.raises(ValueError, match="Approval"):
        store.change("activate", "example.skin", review["digest"], f"theme:{review['digest']}")
    assert store.plan()["active"] == []


@pytest.mark.parametrize("filename", ["../outside.txt", "/absolute.txt", "C:/outside.txt", "a/../../outside", "a\\b", "NUL.txt", "a/CON", "a./b"])
def test_rejects_unsafe_archive_paths(tmp_path, filename):
    with pytest.raises(ValueError):
        ExtensionStore(tmp_path).stage(bundle(extra={filename: "unsafe"}))
    assert not (tmp_path / "outside.txt").exists()


def test_data_themes_cannot_request_code_or_css_injection(tmp_path):
    store = ExtensionStore(tmp_path)
    with pytest.raises(ValueError, match="full-trust"):
        store.stage(bundle(entries={"frontend": "main.mjs"}, extra={"main.mjs": ""}, trust="theme"))
    with pytest.raises(ValueError):
        store.stage(bundle(theme={"base": "dark", "tokens": {"bg-primary": "red; } body { display:none"}}))


def test_asset_ticket_survives_theme_switch_but_not_disable_reenable(tmp_path):
    store = ExtensionStore(tmp_path)
    review = enable(store, bundle(extra={"note.txt": "hello"}))
    plan = store.plan()
    ticket = plan["active"][0]["assetBase"].split("/")[-2]
    assert store.asset(ticket, "note.txt") == b"hello"
    store.change("theme", "example.skin")
    assert store.asset(ticket, "note.txt") == b"hello"
    store.change("disable", "example.skin")
    with pytest.raises(ValueError):
        store.asset(ticket, "note.txt")
    store.change("activate", "example.skin", review["digest"], f"theme:{review['digest']}")
    with pytest.raises(ValueError):
        store.asset(ticket, "note.txt")
    assert store.catalog()["theme"] is None


def test_integrity_and_explicit_rollback(tmp_path):
    store = ExtensionStore(tmp_path)
    first = enable(store, bundle())
    second = enable(store, bundle(version="2.0.0"))
    assert first["digest"] in store.catalog()["plugins"][0]["history"]
    store.change("activate", "example.skin", first["digest"], f"theme:{first['digest']}")
    assert store.plan()["active"][0]["manifest"]["version"] == "1.0.0"
    store._archive(first["digest"]).write_bytes(store._archive(second["digest"]).read_bytes())
    assert "integrity" in store.catalog()["plugins"][0]["error"]
    assert store.plan()["active"] == []


def test_dependencies_block_disable_and_incompatible_upgrade(tmp_path):
    store = ExtensionStore(tmp_path)
    dependent = bundle(extension_id="example.child", dependencies={"example.skin": "1.0.0"})
    with pytest.raises(ValueError, match="dependency"):
        enable(store, dependent)
    enable(store, bundle())
    enable(store, dependent)
    assert [item["manifest"]["id"] for item in store.plan()["active"]] == ["example.skin", "example.child"]
    with pytest.raises(ValueError, match="dependent"):
        store.change("disable", "example.skin")
    with pytest.raises(ValueError, match="dependent"):
        enable(store, bundle(version="2.0.0"))
    store.change("disable-all", "")
    assert store.plan()["active"] == []


def test_local_offline_boot_keeps_network_guard_and_protects_extension_management(tmp_path, signed_plugin_host):
    from app.plugins.lifecycle import PackageStore, build_package
    from tests.source_checkout_testkit import BACKEND_ROOT, source_checkout_environment
    store = ExtensionStore(tmp_path / "plugins")
    enable(store, bundle(entries={"backend": "main.py"}, extra={"main.py":
        "import socket\ndef prepare(ctx):\n    try:\n        socket.getaddrinfo('example.com', 443)\n    except OSError:\n        ctx.replace_service('extension_offline_probe', 'guarded')\n    else:\n        raise RuntimeError('Network guard must precede extension startup')\n"}))
    unified = PackageStore(tmp_path / "plugins" / "unified")
    example = BACKEND_ROOT.parent / "examples" / "unified-plugins" / "startup-takeover"
    source = tmp_path / "startup.cspkg"
    build_package(example, source, signer=sign_fixture)
    approved = unified.stage(source)
    unified.activate(approved.sha256, expected_revision=0, acknowledgement=f"full-trust:{approved.sha256}")
    script = f"from app.plugins import trust\nfrom pathlib import Path\ntrust.HOST_POLICY = Path({str(signed_plugin_host)!r})\n" + """
from fastapi.testclient import TestClient
from app.main import app
class Peer:
    def __init__(self, app): self.app = app
    async def __call__(self, scope, receive, send):
        if scope.get('type') in {'http', 'websocket'}:
            scope = {**scope, 'client': ('127.0.0.1', 50000)}
        await self.app(scope, receive, send)
with TestClient(Peer(app), base_url='http://127.0.0.1:18080') as client:
    assert not hasattr(app.state, 'extension_offline_probe')
    assert client.get('/health').json()['local_offline']['network']['installed']
    bound_replay = app.state.data_manager_core.replay.service
    assert type(bound_replay).__name__ == 'TakeoverReplayService'
    assert bound_replay is app.state.replay_runtime.service
    assert client.get('/api/v1/replay/capabilities').json()['startupTakeover'] == 'example.startup-takeover'
    assert not app.state.unified_plugin_runtime.errors
    route = '/api/v2/plugins/manage/extensions'
    assert client.get(route).status_code == 403
    headers = app.state.unified_management_guard.trusted_headers()
    assert client.get(route, headers=headers).status_code == 410
    assert client.get(route + '/plan', headers=headers).status_code == 410
    assert client.get(route + '/desktop', headers=headers).status_code == 410
    result = client.get('/api/v2/plugins/manage/unified/legacy-extensions', headers=headers)
    assert result.status_code == 200, result.text
    assert len(result.json()) == 1 and not result.json()[0]['appearanceOnly']
    assert client.get('/api/v2/plugins/manage/catalog', headers=headers).status_code == 403
assert not hasattr(app.state, 'extension_offline_probe')
"""
    environment = source_checkout_environment()
    environment.update({
        "CANDLESCOPE_RUNTIME_MODE": "LOCAL_OFFLINE", "BACKTEST_ENABLED": "0", "REPLAY_ENABLED": "1",
        "CANDLE_DATA_DIR": str(tmp_path / "data"),
        "CANDLESCOPE_LOCAL_DATA_DIR": str(tmp_path / "local-data"),
        "CANDLESCOPE_PLUGIN_PLATFORM_V2_ROOT": str(tmp_path / "plugins"),
        "CANDLESCOPE_PLUGIN_PLATFORM_V2_ENABLED": "1", "CANDLESCOPE_EXTENSIONS_SAFE_MODE": "0",
        "CANDLESCOPE_DESKTOP_PLUGIN_SESSION": "s" * 48, "CANDLESCOPE_DESKTOP_PLUGIN_CSRF": "c" * 48,
        "CANDLESCOPE_PLUGIN_PLATFORM_V2_MANAGEMENT_ORIGINS": "http://127.0.0.1:15173",
    })
    result = subprocess.run([sys.executable, "-c", script], cwd=BACKEND_ROOT,
        env=environment, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
