"""The plugin center's owner when it is switched off (ADR-PLUGIN-001 P4)."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

CATALOG_SCHEMA_VERSION = "candlescope.plugin-catalog/2"
MANAGEMENT_DETAIL_SCHEMA_VERSION = "candlescope.plugin-management-detail/1"


def _empty_v1_compatibility_catalog() -> dict[str, Any]:
    return {
        "schemaVersion": "candlescope.v1-script-runtime-compatibility/1",
        "status": "unavailable",
        "kind": "script-runtime/1",
        "protocol": "candlescope.script-runtime/1",
        "renderProtocol": "candlescope.render/1",
        "import": {
            "status": "not-imported",
            "stateRevision": 0,
            "activeSnapshotRevision": None,
            "sourceSha256": None,
            "importedSourceSha256": None,
            "historyDepth": 0,
            "rollbackAvailable": False,
        },
        "contributions": [],
    }


class DisabledCorePluginPlatform:
    """Zero-state default until the v2 product root is explicitly enabled."""

    enabled = False

    def __init__(self, *, notices: Iterable[dict[str, Any]] = (), startup_error=None) -> None:
        self.notices = tuple(dict(item) for item in notices)
        self.startup_issue = None
        if startup_error is not None:
            self.startup_issue = ("marketplace-source" if getattr(startup_error, "code", None)
                                  == "PLUGIN_CORE_MARKETPLACE_ROOTS_INVALID" else "startup")

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        return None

    def catalog(self) -> dict[str, Any]:
        return {
            "schemaVersion": CATALOG_SCHEMA_VERSION,
            "platform": {
                "enabled": False,
                "started": False,
                "status": "disabled",
                "registryRevision": 0,
                **({"notices": list(self.notices)} if self.notices else {}),
                **({"startupIssue": self.startup_issue} if self.startup_issue else {}),
            },
            "plugins": [],
            "compatibility": _empty_v1_compatibility_catalog(),
        }

    def health_summary(self) -> dict[str, Any]:
        return {
            "status": "disabled",
            "enabled": False,
            "started": False,
            "installed": 0,
            "activeRecords": 0,
            "runningEntrypoints": 0,
            "subscriptions": 0,
            "jobs": 0,
            "failedPlugins": 0,
        }
