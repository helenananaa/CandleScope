"""The read-only Platform v2 predecessor reader (ADR-PLUGIN-001 Q4, P4b).

The marketplace migration and its rollback read a retired v2 install through
this reader. It must show exactly what the v2 installer would have recovered,
and never change a file: nothing in the product may write v2 state any more.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

import app.plugin_installer_v2.installer as installer_module
from app.plugin_installer_v2 import PlatformInstallerError, PlatformPluginInstaller
from app.plugin_installer_v2.registry import load_activation_registry
from app.plugin_lifecycle.predecessor import (
    ALL_PLUGINS,
    PredecessorError,
    PredecessorReader,
    grant_record_sha256,
)
from tests.plugin_platform_bundle_testkit import build_hello_platform_bundle


def _tree(root: Path) -> dict[str, str]:
    return {
        path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def _reader(installer: PlatformPluginInstaller) -> PredecessorReader:
    return PredecessorReader(installer.root, host_version=installer.host_version)


def _interrupt(installer: PlatformPluginInstaller, action) -> None:
    """Run one v2 state change and cut it off before its registry replace."""

    original_replace = installer_module._replace_file
    original_compensation = installer._compensate_state_transaction

    def fail_registry_replace(source: Path, destination: Path) -> None:
        if destination == installer.registry_path:
            raise OSError("simulated power loss before registry replace")
        original_replace(source, destination)

    installer_module._replace_file = fail_registry_replace
    installer._compensate_state_transaction = lambda **_kwargs: None  # type: ignore[method-assign]
    try:
        with pytest.raises(PlatformInstallerError, match="atomically write"):
            action()
    finally:
        installer_module._replace_file = original_replace
        installer._compensate_state_transaction = original_compensation  # type: ignore[method-assign]
    assert installer.state_transaction_path.is_file()


def _assert_reader_matches_recovery(
    root: Path, reader: PredecessorReader, plugin_id: str
) -> None:
    before = _tree(root)
    shown = reader.state(plugin_id)
    listed = reader.registry().by_id()[plugin_id]
    assert _tree(root) == before, "reading must not change a file"
    assert reader.transaction_path.is_file()

    # What the v2 installer writes when it recovers the same journal.
    recovered = PlatformPluginInstaller(root=root).capture_activation_state(plugin_id)
    assert shown.activation == recovered.activation == listed
    assert shown.grant == recovered.grant
    assert shown.grant_sha256 == recovered.grant_sha256 == grant_record_sha256(recovered.grant)


def test_an_interrupted_upgrade_shows_the_grants_recovery_restores(tmp_path: Path) -> None:
    first = build_hello_platform_bundle(tmp_path / "first", version="0.1.0")
    second = build_hello_platform_bundle(tmp_path / "second", version="0.2.0")
    root = tmp_path / "platform"
    installer = PlatformPluginInstaller(root=root)
    installed = installer.install(first.bundle.path, expected_sha256=first.bundle.sha256, enabled=True)
    grants_before = installer.grant_store.path.read_bytes()

    _interrupt(
        installer,
        lambda: installer.install(second.bundle.path, expected_sha256=second.bundle.sha256, enabled=True),
    )
    # The cut-off upgrade already rewrote the grants; recovery puts them back.
    assert installer.grant_store.path.read_bytes() != grants_before

    _assert_reader_matches_recovery(root, _reader(installer), installed.plugin_id)


def test_an_interrupted_restore_shows_its_target_not_the_registry_on_disk(tmp_path: Path) -> None:
    initial = build_hello_platform_bundle(tmp_path / "initial", version="0.1.0")
    update = build_hello_platform_bundle(tmp_path / "update", version="0.2.0")
    root = tmp_path / "platform"
    installer = PlatformPluginInstaller(root=root)
    installed = installer.install(initial.bundle.path, expected_sha256=initial.bundle.sha256, enabled=True)
    savepoint = installer.capture_activation_state(installed.plugin_id)
    upgraded = installer.install(update.bundle.path, expected_sha256=update.bundle.sha256, enabled=True)

    _interrupt(
        installer,
        lambda: installer.restore_activation_state(
            savepoint,
            expected_activation_id=upgraded.activation_id,
            expected_grant_record_sha256=upgraded.grant_record_sha256,
        ),
    )
    on_disk = load_activation_registry(installer.registry_path).by_id()[installed.plugin_id]
    assert on_disk.version == "0.2.0"

    reader = _reader(installer)
    assert reader.state(installed.plugin_id).activation == savepoint.activation
    _assert_reader_matches_recovery(root, reader, installed.plugin_id)


def test_a_journal_nobody_can_vouch_for_blocks_only_its_plugin(tmp_path: Path) -> None:
    bundle = build_hello_platform_bundle(tmp_path / "bundle", version="0.1.0")
    root = tmp_path / "platform"
    installer = PlatformPluginInstaller(root=root)
    installed = installer.install(bundle.bundle.path, expected_sha256=bundle.bundle.sha256, enabled=True)
    registry = json.loads(installer.registry_path.read_bytes())
    grants = json.loads(installer.grant_store.path.read_bytes())
    journal = {
        "schemaVersion": 1,
        "transactionId": f"state-{'b' * 32}",
        "operation": "uninstall",
        "pluginId": "acme.other-plugin",
        "createdAt": "2026-12-13T00:00:00Z",
        "beforeRegistryPresent": True,
        "beforeRegistry": registry,
        "beforeGrantsPresent": True,
        "beforeGrants": grants,
        "afterRegistry": None,
        # A non-restore journal must recover to its before state; this one does not.
        "recoveryTarget": {
            "registryPresent": False,
            "registry": {**registry, "plugins": []},
            "grantStorePresent": True,
            "grants": grants,
        },
    }
    installer.state_transaction_path.write_text(json.dumps(journal), encoding="utf-8")
    reader = _reader(installer)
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

    # A wrongly typed field blocks the plugin the journal names, not the listing.
    installer.state_transaction_path.write_text(
        json.dumps({**journal, "operation": ["uninstall"]}), encoding="utf-8"
    )
    assert reader.view().blocked == "acme.other-plugin"
    assert reader.state(installed.plugin_id).activation is not None

    installer.state_transaction_path.write_text("{not json", encoding="utf-8")
    assert reader.view().blocked == ALL_PLUGINS
    with pytest.raises(PredecessorError):
        reader.state(installed.plugin_id)
    installer.state_transaction_path.write_text(json.dumps(journal), encoding="utf-8")
    assert _tree(root) == before


def test_the_static_check_names_a_changed_installation(tmp_path: Path) -> None:
    bundle = build_hello_platform_bundle(tmp_path / "bundle", version="0.1.0")
    root = tmp_path / "platform"
    installer = PlatformPluginInstaller(root=root)
    installed = installer.install(bundle.bundle.path, expected_sha256=bundle.bundle.sha256, enabled=True)
    reader = _reader(installer)
    record = reader.state(installed.plugin_id).activation
    before = _tree(root)

    verified = reader.verify_static(record)
    assert verified.sha256 == bundle.bundle.sha256
    assert _tree(root) == before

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
    installer = PlatformPluginInstaller(root=root)
    installed = installer.install(bundle.bundle.path, expected_sha256=bundle.bundle.sha256, enabled=True)
    installer.grant_store.path.write_text("{damaged", encoding="utf-8")
    reader = _reader(installer)

    # The marketplace catalog lists releases even when the grant file is damaged …
    assert installed.plugin_id in reader.registry().by_id()
    # … while a migration, which carries the grant, refuses to guess.
    with pytest.raises(PredecessorError) as failure:
        reader.state(installed.plugin_id)
    assert failure.value.code == "PLUGIN_PREDECESSOR_UNREADABLE"
