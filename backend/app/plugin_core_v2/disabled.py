"""The Plugin Platform v2 owner when nothing of v2 runs (ADR-PLUGIN-001 P4).

Kept apart from ``runtime`` so the plugin center can answer without importing
the retired v2 installer, supervisor or market runtime.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Any

from .errors import core_error

CATALOG_SCHEMA_VERSION = "candlescope.plugin-catalog/2"
UI_SCHEMA_VERSION = "candlescope.plugin-ui/1"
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

    def __init__(self, *, notices: Iterable[dict[str, Any]] = ()) -> None:
        self.v1_compatibility: Any | None = None
        self.notices = tuple(dict(item) for item in notices)

    def bind_v1_compatibility(self, compatibility: Any) -> None:
        if not callable(getattr(compatibility, "public_catalog", None)):
            raise TypeError("v1 compatibility bridge must expose public_catalog()")
        if (
            self.v1_compatibility is not None
            and self.v1_compatibility is not compatibility
        ):
            raise core_error(
                "PLUGIN_CORE_V1_COMPATIBILITY_ALREADY_BOUND",
                "the v1 compatibility bridge is already bound",
            )
        self.v1_compatibility = compatibility

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        return None

    def bind_market_data(self, port: Any) -> None:
        return None

    def bind_symbol_refresher(
        self,
        refresher: Callable[[str], Any],
        *,
        evictor: Callable[[str], None] | None = None,
    ) -> None:
        return None

    def publish_event(self, event_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return {
            "eventId": event_id,
            "sequence": 0,
            "matchedSubscriptions": 0,
            "dropped": 0,
            "platformStarted": False,
        }

    def catalog(self) -> dict[str, Any]:
        return {
            "schemaVersion": CATALOG_SCHEMA_VERSION,
            "platform": {
                "enabled": False,
                "started": False,
                "status": "disabled",
                "registryRevision": 0,
                **({"notices": list(self.notices)} if self.notices else {}),
            },
            "plugins": [],
            "compatibility": (
                self.v1_compatibility.public_catalog()
                if self.v1_compatibility is not None
                else _empty_v1_compatibility_catalog()
            ),
        }

    def ui_snapshot(self) -> dict[str, Any]:
        return {
            "schemaVersion": UI_SCHEMA_VERSION,
            "registryRevision": 0,
            "views": [],
            "chartLayers": [],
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
