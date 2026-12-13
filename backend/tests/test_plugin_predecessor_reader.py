"""The read-only Platform v2 predecessor reader (ADR-PLUGIN-001 Q4, P4).

The marketplace migration and its rollback read a retired v2 install through
this reader. It must show what the v2 installer's recovery would have written
back for a cut-off change, and never change a file: nothing in the product may
write v2 state any more, and the v2 installer itself is gone.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from app.plugin_installer_v2.registry import ActivationRegistry, load_activation_registry
from app.plugin_lifecycle.predecessor import (
    ALL_PLUGINS,
    PredecessorError,
    PredecessorReader,
    grant_record_sha256,
)
from app.plugin_security_v2.grants import GrantDocument
from app.plugin_security_v2.storage import atomic_write_json, read_json
from tests.plugin_platform_bundle_testkit import build_hello_platform_bundle
from tests.plugin_predecessor_testkit import (
    V2_HOST_VERSION,
    grants_path,
    install_v2,
    leave_interrupted,
    leave_interrupted_restore,
    leave_interrupted_uninstall,
    leave_interrupted_upgrade,
    registry_path,
    state_documents,
    transaction_path,
)


def _tree(root: Path) -> dict[str, str]:
    return {
        path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def _reader(root: Path) -> PredecessorReader:
    return PredecessorReader(root, host_version=V2_HOST_VERSION)


def _assert_reader_shows(
    root: Path, plugin_id: str, documents: tuple[dict[str, Any], dict[str, Any]]
) -> None:
    """The reader shows ``documents`` (what recovery writes back) and changes nothing."""

    reader = _reader(root)
    before = _tree(root)
    shown = reader.state(plugin_id)
    listed = reader.registry().by_id()[plugin_id]
    assert _tree(root) == before, "reading must not change a file"
    assert reader.transaction_path.is_file()
    registry, grants = documents
    expected_activation = ActivationRegistry.from_wire(registry).by_id()[plugin_id]
    expected_grant = GrantDocument.from_wire(grants).by_id()[plugin_id]
    assert shown.activation == expected_activation == listed
    assert shown.grant == expected_grant
    assert shown.grant_sha256 == grant_record_sha256(expected_grant)


def _finish_journal(root: Path) -> None:
    """What an older app's v2 installer did with a pending journal at startup."""

    journal = read_json(transaction_path(root), "journal")
    target = journal["recoveryTarget"]
    atomic_write_json(registry_path(root), target["registry"])
    atomic_write_json(grants_path(root), target["grants"])
    transaction_path(root).unlink()


def test_an_interrupted_upgrade_shows_the_grants_recovery_restores(tmp_path: Path) -> None:
    first = build_hello_platform_bundle(tmp_path / "first", version="0.1.0")
    second = build_hello_platform_bundle(tmp_path / "second", version="0.2.0")
    root = tmp_path / "platform"
    installed = install_v2(root, first.bundle)
    before = state_documents(root)

    leave_interrupted_upgrade(root, second.bundle)
    # The cut-off upgrade already rewrote the grants; recovery puts them back.
    assert state_documents(root)[1] != before[1]
    assert state_documents(root)[0] == before[0]

    _assert_reader_shows(root, installed.plugin_id, before)


def test_an_interrupted_restore_shows_its_target_not_the_registry_on_disk(tmp_path: Path) -> None:
    initial = build_hello_platform_bundle(tmp_path / "initial", version="0.1.0")
    update = build_hello_platform_bundle(tmp_path / "update", version="0.2.0")
    root = tmp_path / "platform"
    installed = install_v2(root, initial.bundle)
    savepoint = state_documents(root)
    install_v2(root, update.bundle)

    leave_interrupted_restore(root, installed.plugin_id, savepoint)
    on_disk = load_activation_registry(registry_path(root)).by_id()[installed.plugin_id]
    assert on_disk.version == "0.2.0"

    reader = _reader(root)
    assert reader.state(installed.plugin_id).activation == installed
    _assert_reader_shows(root, installed.plugin_id, savepoint)


def test_a_journal_nobody_can_vouch_for_blocks_what_it_cannot_vouch_for(tmp_path: Path) -> None:
    bundle = build_hello_platform_bundle(tmp_path / "bundle", version="0.1.0")
    root = tmp_path / "platform"
    installed = install_v2(root, bundle.bundle)
    registry, grants = state_documents(root)
    journal = leave_interrupted(
        root,
        operation="uninstall",
        plugin_id="acme.other-plugin",
        before=(registry, grants),
        # A non-restore journal must recover to its before state; this one does not.
        target=({**registry, "plugins": []}, grants),
    )
    journal["recoveryTarget"]["registryPresent"] = False
    atomic_write_json(transaction_path(root), journal)
    reader = _reader(root)
    before = _tree(root)

    view = reader.view()
    assert view.blocked == "acme.other-plugin"
    with pytest.raises(PredecessorError) as blocked:
        reader.state("acme.other-plugin")
    assert blocked.value.code == "PLUGIN_PREDECESSOR_TRANSACTION_UNRESOLVED"
    assert "activation-grant-transaction-v1.json" in blocked.value.message
    # Another plugin still reads; the listing shows what is on disk.
    assert reader.state(installed.plugin_id).activation is not None
    assert installed.plugin_id in reader.registry().by_id()

    # A journal whose before state no longer matches the other plugins on disk
    # (an older registry copied back after a crash) vouches for none of them:
    # a successor of a plugin missing from that copy must not install fresh.
    registry_bytes = registry_path(root).read_bytes()
    registry_path(root).write_text(json.dumps({**registry, "plugins": []}), encoding="utf-8")
    assert reader.view().blocked == ALL_PLUGINS
    with pytest.raises(PredecessorError):
        reader.state(installed.plugin_id)
    assert reader.registry().plugins == ()  # the listing still answers
    registry_path(root).write_bytes(registry_bytes)

    # So does a journal too damaged to compare: a wrongly typed field …
    transaction_path(root).write_text(
        json.dumps({**journal, "operation": ["uninstall"]}), encoding="utf-8"
    )
    assert reader.view().blocked == ALL_PLUGINS
    assert installed.plugin_id in reader.registry().by_id()

    # … or text that is not JSON.
    transaction_path(root).write_text("{not json", encoding="utf-8")
    assert reader.view().blocked == ALL_PLUGINS
    with pytest.raises(PredecessorError):
        reader.state(installed.plugin_id)
    atomic_write_json(transaction_path(root), journal)
    assert _tree(root) == before


def test_the_static_check_binds_the_installation_to_its_record(tmp_path: Path) -> None:
    bundle = build_hello_platform_bundle(tmp_path / "bundle", version="0.1.0")
    root = tmp_path / "platform"
    installed = install_v2(root, bundle.bundle)
    reader = _reader(root)
    record = reader.state(installed.plugin_id).activation
    before = _tree(root)

    verified = reader.verify_static(record)
    assert verified.sha256 == bundle.bundle.sha256
    assert _tree(root) == before

    # Every immutable identity field of the record must match the installation.
    for spoofed in (
        replace(record, name="Spoofed Name"),
        replace(record, version="9.9.9"),
        replace(record, publisher="someone-else"),
        replace(record, required_permissions=("notifications.show",)),
        replace(record, manifest_sha256="sha256:" + "0" * 64),
    ):
        with pytest.raises(PredecessorError) as mismatch:
            reader.verify_static(spoofed)
        assert mismatch.value.code == "PLUGIN_PREDECESSOR_UNVERIFIED"

    content = reader.installation_path(record) / "content"
    changed = next(path for path in sorted(content.rglob("*")) if path.is_file() and path.name != "bundle.json")
    changed.write_bytes(changed.read_bytes() + b"\n# changed")
    with pytest.raises(PredecessorError) as failure:
        reader.verify_static(record)
    assert failure.value.code == "PLUGIN_PREDECESSOR_UNVERIFIED"
    assert failure.value.plugin_id == installed.plugin_id


def test_reading_an_install_without_settings_or_private_files_creates_nothing(tmp_path: Path) -> None:
    root = tmp_path / "platform"
    root.mkdir()
    reader = PredecessorReader(root, host_version="0.4.0")
    assert reader.registry().plugins == ()
    assert reader.state("acme.plugin").activation is None
    assert reader.settings_records("acme.plugin", "publisher-key:k") == []
    assert reader.private_storage_export("acme.plugin", "publisher-key:k") is None
    assert list(root.iterdir()) == []


def test_a_listing_without_a_pending_journal_reads_only_the_registry(tmp_path: Path) -> None:
    bundle = build_hello_platform_bundle(tmp_path / "bundle", version="0.1.0")
    root = tmp_path / "platform"
    installed = install_v2(root, bundle.bundle)
    grants_path(root).write_text("{damaged", encoding="utf-8")
    reader = _reader(root)

    # The marketplace catalog lists releases even when the grant file is damaged …
    assert installed.plugin_id in reader.registry().by_id()
    # … while a migration, which carries the grant, refuses to guess.
    with pytest.raises(PredecessorError) as failure:
        reader.state(installed.plugin_id)
    assert failure.value.code == "PLUGIN_PREDECESSOR_UNREADABLE"


@pytest.mark.parametrize("operation", ["restore", "uninstall"])
def test_a_journal_pending_at_startup_is_shown_not_replayed(
    tmp_path: Path, operation: str
) -> None:
    from app.plugin_core_v2 import PluginCenter

    initial = build_hello_platform_bundle(tmp_path / "initial", version="0.1.0")
    update = build_hello_platform_bundle(tmp_path / "update", version="0.2.0")
    root = tmp_path / "platform"
    installed = install_v2(root, initial.bundle)
    savepoint = state_documents(root)
    install_v2(root, update.bundle)
    if operation == "restore":
        leave_interrupted_restore(root, installed.plugin_id, savepoint)
        shown_version = "0.1.0"
    else:
        leave_interrupted_uninstall(root, installed.plugin_id)
        assert installed.plugin_id not in {
            item["pluginId"] for item in state_documents(root)[1]["plugins"]
        }
        shown_version = "0.2.0"
    state_files = (transaction_path(root), registry_path(root), grants_path(root))
    before = {path.name: path.read_bytes() for path in state_files}

    # An upgraded app starts its plugin center on this data folder.
    platform = PluginCenter(root=root, host_version=V2_HOST_VERSION)
    asyncio.run(platform.start())
    assert {path.name: path.read_bytes() for path in state_files} == before

    listed = {item["id"]: item for item in platform.catalog()["plugins"]}
    assert listed[installed.plugin_id]["version"] == shown_version
    detail = platform.management_detail(installed.plugin_id)
    assert detail["permissions"] and detail["permissions"][0]["pluginId"] == installed.plugin_id
    # GET /manage/permissions answers from the same view.
    assert [item["pluginId"] for item in platform.permission_summary(installed.plugin_id)] == [
        installed.plugin_id
    ]
    assert detail["rollback"] == {
        "available": False,
        "reason": "PLUGIN_PLATFORM_PACKAGE_UPDATE_REQUIRED",
    }


def test_a_transaction_finishing_mid_read_is_read_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import app.plugin_lifecycle.predecessor as predecessor_module

    first = build_hello_platform_bundle(tmp_path / "first", version="0.1.0")
    second = build_hello_platform_bundle(tmp_path / "second", version="0.2.0")
    root = tmp_path / "platform"
    installed = install_v2(root, first.bundle)
    leave_interrupted_upgrade(root, second.bundle)
    reader = _reader(root)
    original = predecessor_module._read_json
    finished: list[bool] = []

    def finish_first(path: Path, label: str, *, maximum_bytes: int):
        if path == reader.transaction_path and not finished:
            finished.append(True)
            _finish_journal(root)  # an older app completes the journal now
        return original(path, label, maximum_bytes=maximum_bytes)

    monkeypatch.setattr(predecessor_module, "_read_json", finish_first)
    view = reader.view()
    assert finished and not reader.transaction_path.exists()
    assert view.blocked is None
    assert view.registry.by_id()[installed.plugin_id].version == "0.1.0"
