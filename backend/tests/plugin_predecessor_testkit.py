"""What an older CandleScope left on disk for a Platform v2 plugin (ADR-PLUGIN-001 P4).

Nothing in the product writes Platform v2 state any more: the plugin center only
reads it. Tests that need a v2 predecessor write it with the v2 installer,
configured the way the retired platform built it, and add the settings,
host storage and sandbox files a running plugin would have saved.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from app.plugin_core_v2.private_storage import PluginPrivateStorage, StorageNamespace
from app.plugin_installer_v2 import PlatformPluginInstaller
from app.plugin_lifecycle.predecessor import PredecessorReader
from app.plugin_security_v2.audit import AuditLog
from app.plugin_security_v2.grants import GrantStore
from app.plugin_security_v2.storage import atomic_write_json, read_json

V2_HOST_VERSION = "0.4.0"
SETTINGS_FILE = "plugin-settings-v1.json"
MARKETPLACE_STATE_FILE = "marketplace-state-v1.json"


def v2_installer(root: Path) -> PlatformPluginInstaller:
    """The v2 installer as the retired platform configured it for a bundle no
    marketplace index vouched for yet: local trust, the manifest's publisher."""

    audit = AuditLog(root / "audit-v2" / "events")
    grants = GrantStore(
        root / "platform-grants-v2.json",
        audit_log=audit,
        available_restricted_permissions=("secrets.use",),
    )
    return PlatformPluginInstaller(
        root=root,
        host_version=V2_HOST_VERSION,
        audit_log=audit,
        grant_store=grants,
        execution_trust_resolver=lambda _bundle: "local-trusted",
    )


def private_storage(root: Path) -> PluginPrivateStorage:
    return PluginPrivateStorage(root / "private")


def seed_signed_v2_install(
    root: Path, bundle: Any, publisher_identity: str
) -> tuple[PlatformPluginInstaller, StorageNamespace]:
    """An enabled v2 install whose grants were reviewed for its signed publisher,
    with a saved setting, host storage and sandboxed private files."""

    installer = v2_installer(root)
    installer.install(bundle.path, expected_sha256=bundle.sha256, enabled=True)
    installer.grant_store.reconcile(
        bundle.manifest,
        bundle_sha256=bundle.sha256,
        manifest_sha256=bundle.manifest_sha256,
        publisher_identity=publisher_identity,
    )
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
    return installer, namespace


def sandbox_directory(root: Path, bundle: Any, publisher_identity: str) -> Path:
    return (
        root
        / "sandbox-v2"
        / "private"
        / PredecessorReader.sandbox_key(
            bundle.manifest.plugin.id, bundle.manifest.plugin.version, publisher_identity
        )
    )


def leave_v2_candidate(
    root: Path, bundle: Any, *, marketplace_id: str, publisher_id: str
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
