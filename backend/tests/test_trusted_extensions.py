"""The retired `.csext` store: staging, approval and integrity checks.

The product no longer runs `.csext` extensions. `plugin_lifecycle.legacy_extensions`
still reads this store to list old installs and to stage appearance-only packages
for review (ADR-PLUGIN-001), so its validation stays covered.
"""
from __future__ import annotations

import io
import json
import zipfile

import pytest

from app.trusted_extensions.store import ExtensionStore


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
