"""What an older CandleScope left on disk for a Platform v2 plugin (ADR-PLUGIN-001 P4).

Nothing in the product writes Platform v2 state any more, and the v2 installer
is gone: the plugin center only reads that state. These helpers lay it out the
way the retired installer did (installations with their bundle, content and
receipt; the activation registry; grants through the Grant Store; the
activation/grant journal of a cut-off change), plus the settings, host storage
and sandbox files a running plugin would have saved.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.plugin_core_v2.private_storage import PluginPrivateStorage, StorageNamespace
from app.plugin_installer_v2.bundle import VerifiedPlatformBundle
from app.plugin_installer_v2.registry import (
    REGISTRY_FILE_NAME,
    ActivationRecord,
    ActivationRegistry,
    EntrypointActivation,
    load_activation_registry,
)
from app.plugin_installer_v2.state import STATE_TRANSACTION_SCHEMA_VERSION, InstallationReceipt
from app.plugin_lifecycle.predecessor import (
    GRANTS_FILE_NAME,
    TRANSACTION_FILE_NAME,
    PredecessorReader,
)
from app.plugin_security_v2.audit import AuditLog
from app.plugin_security_v2.grants import GrantDocument, GrantStore
from app.plugin_security_v2.storage import atomic_write_json, read_json

V2_HOST_VERSION = "0.4.0"
SETTINGS_FILE = "plugin-settings-v1.json"
MARKETPLACE_STATE_FILE = "marketplace-state-v1.json"


def registry_path(root: Path) -> Path:
    return root / REGISTRY_FILE_NAME


def grants_path(root: Path) -> Path:
    return root / GRANTS_FILE_NAME


def transaction_path(root: Path) -> Path:
    return root / TRANSACTION_FILE_NAME


def grant_store(root: Path) -> GrantStore:
    """The Grant Store as the retired platform configured it."""

    return GrantStore(
        grants_path(root),
        audit_log=AuditLog(root / "audit-v2" / "events"),
        available_restricted_permissions=("secrets.use",),
    )


def _now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _installed_python(installation: Path) -> Path:
    return (
        installation / "venv" / "Scripts" / "python.exe"
        if os.name == "nt"
        else installation / "venv" / "bin" / "python"
    )


def _receipt(bundle: VerifiedPlatformBundle) -> InstallationReceipt:
    """The receipt the installer wrote after its probe; only its shape matters here."""

    def digest(label: str) -> str:
        return "sha256:" + hashlib.sha256(f"{bundle.sha256}:{label}".encode()).hexdigest()

    return InstallationReceipt.from_bundle(
        bundle,
        probe={
            "schemaVersion": 1,
            "pluginId": bundle.manifest.plugin.id,
            "manifestContractSha256": bundle.manifest.canonical_sha256,
            "entrypoints": [
                {
                    "entrypointId": entrypoint.id,
                    "mode": "activated",
                    "descriptorSha256": digest(f"descriptor:{entrypoint.id}"),
                    "healthSha256": digest(f"health:{entrypoint.id}"),
                }
                for entrypoint in bundle.manifest.backend_entrypoints
            ],
            "semanticProbes": [],
        },
        runtime_providers=[
            {
                "providerVersion": "1.0.0",
                "runtimeId": "python-v2-compat",
                "runtimeIdentity": digest("python"),
                "runtimeKind": "python-module",
            }
        ],
    )


def install_v2(
    root: Path,
    bundle: VerifiedPlatformBundle,
    *,
    enabled: bool = True,
    publisher_identity: str | None = None,
) -> ActivationRecord:
    """What the v2 installer left after installing ``bundle`` (or upgrading to it).

    Python-module bundles only: the record launches the installation's venv,
    which a reader never runs. Grants are reviewed for ``publisher_identity``,
    by default the manifest's publisher, as for a local install. An upgrade
    keeps the earlier installation directory, as the installer did.
    """

    plugin_id = bundle.manifest.plugin.id
    installation = root / "installations" / plugin_id / bundle.installation_id
    if not installation.exists():
        bundle.extract_to(installation / "content")
        shutil.copyfile(bundle.path, installation / "bundle.cspkg")
        atomic_write_json(installation / "receipt.json", _receipt(bundle).to_wire())
        python = _installed_python(installation)
        python.parent.mkdir(parents=True)
        python.write_bytes(b"seeded v2 venv launcher; never executed")
    grant_store(root).reconcile(
        bundle.manifest,
        bundle_sha256=bundle.sha256,
        manifest_sha256=bundle.manifest_sha256,
        publisher_identity=publisher_identity or f"manifest:{bundle.manifest.plugin.publisher}",
    )
    record = ActivationRecord(
        plugin_id=plugin_id,
        name=bundle.manifest.plugin.name,
        version=bundle.manifest.plugin.version,
        publisher=bundle.manifest.plugin.publisher,
        installation_id=bundle.installation_id,
        bundle_sha256=bundle.sha256,
        manifest_sha256=bundle.manifest_sha256,
        activation_id=f"activation-{uuid.uuid4().hex}",
        activated_at=_now(),
        state="active" if enabled else "disabled",
        enabled=enabled,
        restart_required=True,
        required_permissions=tuple(item.id for item in bundle.manifest.permissions.required),
        entrypoints=tuple(
            EntrypointActivation(
                id=entrypoint.id,
                executable=_installed_python(installation),
                module=entrypoint.python_module,
                working_directory=installation,
                artifact_sha256=bundle.sha256,
            )
            for entrypoint in bundle.manifest.backend_entrypoints
        ),
    )
    path = registry_path(root)
    registry = load_activation_registry(path) if path.exists() else ActivationRegistry()
    atomic_write_json(path, registry.replace(plugin_id, record).to_wire())
    return record


def state_documents(root: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    """The registry and Grant Store documents on disk."""

    return read_json(registry_path(root), "registry"), read_json(grants_path(root), "grants")


def leave_interrupted(
    root: Path,
    *,
    operation: str,
    plugin_id: str,
    before: tuple[dict[str, Any], dict[str, Any]],
    after_registry: dict[str, Any] | None = None,
    target: tuple[dict[str, Any], dict[str, Any]] | None = None,
    on_disk: tuple[dict[str, Any], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """The journal of a v2 state change cut off before it finished.

    ``before`` is the registry and grants the change started from; ``target``
    what recovery writes back (the before state, except for a restore);
    ``on_disk`` what the change had already written when it stopped.
    """

    registry, grants = before
    target_registry, target_grants = target or before
    journal = {
        "schemaVersion": STATE_TRANSACTION_SCHEMA_VERSION,
        "transactionId": f"state-{uuid.uuid4().hex}",
        "operation": operation,
        "pluginId": plugin_id,
        "createdAt": _now(),
        "beforeRegistryPresent": True,
        "beforeRegistry": registry,
        "beforeGrantsPresent": True,
        "beforeGrants": grants,
        "afterRegistry": after_registry,
        "recoveryTarget": {
            "registryPresent": True,
            "registry": target_registry,
            "grantStorePresent": True,
            "grants": target_grants,
        },
    }
    atomic_write_json(transaction_path(root), journal)
    if on_disk is not None:
        atomic_write_json(registry_path(root), on_disk[0])
        atomic_write_json(grants_path(root), on_disk[1])
    return journal


def without_plugin(document: dict[str, Any], plugin_id: str) -> dict[str, Any]:
    return {
        **document,
        "plugins": [item for item in document["plugins"] if item["pluginId"] != plugin_id],
    }


def leave_interrupted_upgrade(root: Path, bundle: VerifiedPlatformBundle) -> None:
    """An upgrade to ``bundle`` cut off after its grant write, before its
    registry replace; recovery puts the grants back."""

    before = state_documents(root)
    install_v2(root, bundle)
    after_registry, after_grants = state_documents(root)
    leave_interrupted(
        root,
        operation="install",
        plugin_id=bundle.manifest.plugin.id,
        before=before,
        after_registry=after_registry,
        on_disk=(before[0], after_grants),
    )


def leave_interrupted_restore(
    root: Path, plugin_id: str, savepoint: tuple[dict[str, Any], dict[str, Any]]
) -> None:
    """A restore of ``savepoint`` (earlier state documents) cut off after its
    grant write, before its registry replace; recovery finishes the restore."""

    registry, grants = state_documents(root)
    saved_registry = ActivationRegistry.from_wire(savepoint[0]).by_id()
    saved_grants = GrantDocument.from_wire(savepoint[1]).by_id()
    target_registry = (
        ActivationRegistry.from_wire(registry).replace(plugin_id, saved_registry[plugin_id]).to_wire()
    )
    current_grants = GrantDocument.from_wire(grants)
    restored = {**current_grants.by_id(), plugin_id: saved_grants[plugin_id]}
    target_grants = GrantDocument(
        revision=current_grants.revision + 1,
        plugins=tuple(restored[key] for key in sorted(restored)),
    ).to_wire()
    leave_interrupted(
        root,
        operation="restore",
        plugin_id=plugin_id,
        before=(registry, grants),
        after_registry=target_registry,
        target=(target_registry, target_grants),
        on_disk=(registry, target_grants),
    )


def leave_interrupted_uninstall(root: Path, plugin_id: str) -> None:
    """What a v2 uninstall cut off after both its state writes leaves on disk.

    The registry and grants no longer list the plugin; the journal's recovery
    target still does, and the v2 installer would have written it back.
    """

    registry, grants = state_documents(root)
    leave_interrupted(
        root,
        operation="uninstall",
        plugin_id=plugin_id,
        before=(registry, grants),
        after_registry=without_plugin(registry, plugin_id),
        on_disk=(without_plugin(registry, plugin_id), without_plugin(grants, plugin_id)),
    )


def private_storage(root: Path) -> PluginPrivateStorage:
    return PluginPrivateStorage(root / "private")


def seed_signed_v2_install(
    root: Path, bundle: VerifiedPlatformBundle, publisher_identity: str
) -> StorageNamespace:
    """An enabled v2 install whose grants were reviewed for its signed publisher,
    with a saved setting, host storage and sandboxed private files."""

    install_v2(root, bundle, publisher_identity=publisher_identity)
    plugin_id = bundle.manifest.plugin.id
    namespace = StorageNamespace(plugin_id, publisher_identity)
    private_storage(root).kv_put(namespace, "account", {"saved": 7})
    atomic_write_json(
        root / SETTINGS_FILE,
        {
            "schemaVersion": 1,
            "revision": 1,
            "records": [
                {
                    "pluginId": plugin_id,
                    "publisherIdentityHash": hashlib.sha256(
                        publisher_identity.encode()
                    ).hexdigest(),
                    "contributionId": "preferences",
                    "schemaSha256": "sha256:" + hashlib.sha256(b"preferences").hexdigest(),
                    "value": {"layout": "compact"},
                    "updatedAt": "2026-07-23T02:00:00Z",
                }
            ],
        },
    )
    sandbox = sandbox_directory(root, bundle, publisher_identity)
    (sandbox / "nested").mkdir(parents=True)
    (sandbox / "nested" / "state.bin").write_bytes(b"original")
    return namespace


def sandbox_directory(
    root: Path, bundle: VerifiedPlatformBundle, publisher_identity: str
) -> Path:
    return (
        root
        / "sandbox-v2"
        / "private"
        / PredecessorReader.sandbox_key(
            bundle.manifest.plugin.id, bundle.manifest.plugin.version, publisher_identity
        )
    )


def leave_v2_candidate(
    root: Path, bundle: VerifiedPlatformBundle, *, marketplace_id: str, publisher_id: str
) -> None:
    """A v2 marketplace candidate an older app version prepared but never staged."""

    path = root / MARKETPLACE_STATE_FILE
    state = read_json(path, "marketplace state")
    state["candidates"].append(
        {
            "pluginId": bundle.manifest.plugin.id,
            "version": bundle.manifest.plugin.version,
            "marketplaceId": marketplace_id,
            "publisherId": publisher_id,
            "bundleSha256": bundle.sha256,
            "artifactFile": f"{bundle.sha256.removeprefix('sha256:')}.cspkg",
            "phase": "verified-staged",
            "preparedAt": "2026-07-23T02:00:00Z",
            "fromVersion": None,
            "permissionDiff": {"previous": [], "requested": []},
            "compatibility": {"hostVersion": V2_HOST_VERSION, "verified": True},
            "migration": {"required": False, "supported": True, "policy": "same-major-only"},
            "observation": {"status": "not-started", "observedAt": None, "detail": None},
        }
    )
    state["revision"] += 1
    atomic_write_json(path, state)
