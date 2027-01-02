"""The plugin center's owner once Platform v2 no longer runs (ADR-PLUGIN-001 P4, Q4).

It lists what a retired v2 install left, read-only and marked "update required",
serves that record's detail and permissions, and owns the signed marketplace that
migrates a v2 predecessor to its unified successor and can roll that back. It
builds no v2 installer, activation writer or supervisor and writes no v2 state:
everything about the predecessor comes from ``PredecessorReader``.

Every route the product no longer serves sees a switched-off v2 platform, which
is what this class inherits from.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Iterable
from datetime import datetime
from pathlib import Path
from typing import Any

from app.plugins.legacy_v2.registry import ActivationRecord, ActivationRegistry
from app.plugins.lifecycle.predecessor import PredecessorError, PredecessorReader
from app.plugins.marketplace import MarketplaceRoot, PluginMarketplaceService
from app.plugins.security.grants import GrantDocument, summarize_grants

from .disabled import (
    CATALOG_SCHEMA_VERSION,
    MANAGEMENT_DETAIL_SCHEMA_VERSION,
    DisabledCorePluginPlatform,
)
from .errors import core_error

logger = logging.getLogger(__name__)

UPDATE_REQUIRED = "PLUGIN_PLATFORM_PACKAGE_UPDATE_REQUIRED"
# The v2 Grant Store's policy: provider keys were the one restricted permission left.
AVAILABLE_RESTRICTED_PERMISSIONS = ("secrets.use",)


def _permission_summary(
    record: ActivationRecord, summary: dict[str, Any] | None
) -> dict[str, Any]:
    return {
        "activationReady": bool(summary is not None and summary["activationReady"]),
        "requiredSatisfied": bool(summary is not None and summary["requiredSatisfied"]),
        "permissions": [
            {
                "permissionId": item["permissionId"],
                "kind": item["kind"],
                "decision": item["decision"],
                "hasGrantedScope": item["grantedScope"] is not None,
            }
            for item in (summary["permissions"] if summary is not None else ())
        ],
        "requiredPermissionIds": list(record.required_permissions),
    }


class PluginCenter(DisabledCorePluginPlatform):
    enabled = True

    def __init__(
        self,
        *,
        root: Path | str,
        host_version: str,
        marketplace_enabled: bool = False,
        marketplace_switchable: bool = True,
        marketplace_host_version: str | None = None,
        marketplace_roots: Iterable[MarketplaceRoot] = (),
        notices: Iterable[dict[str, Any]] = (),
        marketplace_fetcher: Any | None = None,
        marketplace_now_provider: Callable[[], datetime] | None = None,
    ) -> None:
        super().__init__(notices=notices)
        self.root = Path(root).expanduser().resolve(strict=False)
        self.host_version = host_version
        self.predecessor = PredecessorReader(self.root, host_version=host_version)
        self.marketplace = PluginMarketplaceService(
            root=self.root,
            predecessor=self.predecessor,
            # The legacy reader retains its own compatibility version. Unified
            # release minimum versions are measured against the running app.
            host_version=marketplace_host_version or host_version,
            roots=tuple(marketplace_roots),
            enabled=marketplace_enabled,
            switchable=marketplace_switchable,
            fetcher=marketplace_fetcher,
            now_provider=marketplace_now_provider,
        )
        self._registry = ActivationRegistry()
        self._grants = GrantDocument()
        self._records: dict[str, ActivationRecord] = {}
        self._failure: dict[str, Any] | None = None
        self._started = False
        self._lock = asyncio.Lock()

    @property
    def failure(self) -> dict[str, Any] | None:
        """Why the previous plugin platform could not be read, if it could not."""

        return self._failure

    async def start(self) -> None:
        async with self._lock:
            if self._started:
                return
            await asyncio.to_thread(self.marketplace.recover_legacy_migrations)
            await asyncio.to_thread(self.marketplace.enforce_trust_policy)
            await self._refresh()
            self._started = True
            self.marketplace.auto.start(self)

    async def stop(self) -> None:
        await self.marketplace.auto.stop()
        async with self._lock:
            self._started = False

    async def reconcile_plugin(self, plugin_id: str) -> None:
        """Read the predecessor again after a marketplace change to ``plugin_id``."""

        async with self._lock:
            await self._refresh()

    async def _refresh(self) -> None:
        try:
            view = await asyncio.to_thread(self.predecessor.view)
        except PredecessorError as exc:
            # The center still opens and says it is degraded; a migration that
            # needs the predecessor refuses with the same error on its own.
            logger.warning("[plugins] previous plugin platform unreadable: %s", exc.message)
            self._failure = exc.to_dict()
            self._registry = ActivationRegistry()
            self._grants = GrantDocument()
            self._records = {}
            return
        fenced = await asyncio.to_thread(self.marketplace.legacy_fences)
        self._failure = None
        self._registry = view.registry
        self._grants = view.grants
        self._records = {
            record.plugin_id: record
            for record in view.registry.plugins
            if record.plugin_id not in fenced
        }

    def _summaries(self, document: GrantDocument, plugin_id: str | None = None):
        return summarize_grants(
            document,
            available_restricted_permissions=AVAILABLE_RESTRICTED_PERMISSIONS,
            plugin_id=plugin_id,
        )

    def _plugin(self, record: ActivationRecord, summary: dict[str, Any] | None) -> dict[str, Any]:
        entrypoints = sorted(
            (
                {
                    "entrypointId": activation.id,
                    "state": "unavailable",
                    "generation": 0,
                    "runtimeKind": activation.runtime_kind,
                    "runtimeId": activation.runtime_id,
                    "artifactSha256": activation.artifact_sha256,
                    "runtimeSupply": activation.runtime_supply.to_wire(),
                }
                for activation in record.entrypoints
                if activation.runtime_supply is not None
            ),
            key=lambda item: item["entrypointId"],
        )
        return {
            "id": record.plugin_id,
            "name": record.name,
            "version": record.version,
            "publisher": record.publisher,
            "state": record.state,
            "enabled": record.enabled,
            "trustLevel": "untrusted",
            "available": False,
            "unavailableReason": UPDATE_REQUIRED,
            "permissions": _permission_summary(record, summary),
            "contributions": [],
            "runtime": {"entrypoints": entrypoints},
        }

    def catalog(self) -> dict[str, Any]:
        summaries = {item["pluginId"]: item for item in self._summaries(self._grants)}
        return {
            "schemaVersion": CATALOG_SCHEMA_VERSION,
            "platform": {
                "enabled": True,
                "started": self._started,
                "status": "degraded" if self._failure is not None else "ok",
                "registryRevision": self._registry.revision,
                **({"notices": list(self.notices)} if self.notices else {}),
            },
            "plugins": [
                self._plugin(self._records[plugin_id], summaries.get(plugin_id))
                for plugin_id in sorted(self._records)
            ],
            "compatibility": super().catalog()["compatibility"],
        }

    def permission_summary(self, plugin_id: str | None = None) -> tuple[dict[str, Any], ...]:
        return self._summaries(self.predecessor.view().grants, plugin_id)

    def management_detail(self, plugin_id: str) -> dict[str, Any]:
        record = self._records.get(plugin_id)
        if record is None:
            raise core_error(
                "PLUGIN_CORE_PLUGIN_NOT_FOUND",
                "plugin is not present in the activation registry",
                plugin_id=plugin_id,
            )
        summaries = self._summaries(self._grants, plugin_id)
        plugin = self._plugin(record, summaries[0] if summaries else None)
        return {
            "schemaVersion": MANAGEMENT_DETAIL_SCHEMA_VERSION,
            "plugin": plugin,
            "permissions": [
                {
                    "pluginId": item["pluginId"],
                    "activationReady": item["activationReady"],
                    "requiredSatisfied": item["requiredSatisfied"],
                    "permissions": [
                        {
                            "permissionId": permission["permissionId"],
                            "kind": permission["kind"],
                            "decision": permission["decision"],
                            "requestedScope": permission["requestedScope"],
                            "grantedScope": permission["grantedScope"],
                        }
                        for permission in item["permissions"]
                    ],
                }
                for item in summaries
            ],
            "health": {
                "available": False,
                "unavailableReason": UPDATE_REQUIRED,
                "entrypoints": plugin["runtime"]["entrypoints"],
            },
            "update": {**self.marketplace.update_status(plugin_id)},
            "rollback": {"available": False, "reason": UPDATE_REQUIRED},
            "dataRetention": {
                "retainedOnDisable": True,
                "retainedOnUninstall": True,
                "automaticDeletion": False,
                "storage": {"available": False, "reason": "PLUGIN_BUNDLE_UNAVAILABLE"},
            },
        }

    def health_summary(self) -> dict[str, Any]:
        return {
            "status": "degraded" if self._failure is not None else "ok",
            "enabled": True,
            "started": self._started,
            "installed": len(self._records),
            "activeRecords": sum(
                1 for record in self._records.values() if record.state == "active"
            ),
            "runningEntrypoints": 0,
            "subscriptions": 0,
            "jobs": 0,
            "failedPlugins": 0,
        }
