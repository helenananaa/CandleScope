"""The settings store a retired Platform v2 install left, read for migration."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from candlescope_plugin_sdk.platform_v2 import normalize_json

from app.plugin_security_v2.storage import read_json

from .errors import core_error


SETTINGS_STORE_SCHEMA_VERSION = 1


def _publisher_hash(identity: str) -> str:
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class SettingsRecord:
    plugin_id: str
    publisher_identity_hash: str
    contribution_id: str
    schema_sha256: str
    value: dict[str, Any]
    updated_at: str

    @property
    def key(self) -> tuple[str, str, str]:
        return (self.publisher_identity_hash, self.plugin_id, self.contribution_id)

    def to_wire(self) -> dict[str, Any]:
        return {
            "pluginId": self.plugin_id,
            "publisherIdentityHash": self.publisher_identity_hash,
            "contributionId": self.contribution_id,
            "schemaSha256": self.schema_sha256,
            "value": dict(self.value),
            "updatedAt": self.updated_at,
        }

    @classmethod
    def from_wire(cls, value: Any) -> "SettingsRecord":
        fields = {
            "pluginId",
            "publisherIdentityHash",
            "contributionId",
            "schemaSha256",
            "value",
            "updatedAt",
        }
        if not isinstance(value, dict) or set(value) != fields:
            raise core_error(
                "PLUGIN_SETTINGS_STORE_INVALID", "settings record shape is invalid"
            )
        if not all(
            isinstance(value[key], str) and value[key] for key in fields - {"value"}
        ) or not isinstance(value["value"], dict):
            raise core_error(
                "PLUGIN_SETTINGS_STORE_INVALID", "settings record values are invalid"
            )
        return cls(
            value["pluginId"],
            value["publisherIdentityHash"],
            value["contributionId"],
            value["schemaSha256"],
            normalize_json(value["value"], path="settings.value"),
            value["updatedAt"],
        )


class PluginSettingsStore:
    """Read the settings a retired v2 plugin saved, for the marketplace migration.

    Nothing writes this file any more (ADR-PLUGIN-001 P4).
    """

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path).expanduser().resolve(strict=False)

    def _load(self) -> tuple[int, dict[tuple[str, str, str], SettingsRecord]]:
        if not self.path.exists():
            return 0, {}
        value = read_json(self.path, "plugin settings store")
        if (
            not isinstance(value, dict)
            or set(value) != {"schemaVersion", "revision", "records"}
            or value["schemaVersion"] != SETTINGS_STORE_SCHEMA_VERSION
            or isinstance(value["revision"], bool)
            or not isinstance(value["revision"], int)
            or value["revision"] < 0
            or not isinstance(value["records"], list)
        ):
            raise core_error(
                "PLUGIN_SETTINGS_STORE_INVALID", "settings store schema is invalid"
            )
        records = tuple(SettingsRecord.from_wire(item) for item in value["records"])
        by_key = {item.key: item for item in records}
        if len(by_key) != len(records) or list(by_key) != sorted(by_key):
            raise core_error(
                "PLUGIN_SETTINGS_STORE_INVALID",
                "settings records must be sorted and unique",
            )
        return value["revision"], by_key

    def export_for_migration(
        self, plugin_id: str, publisher_identity: str
    ) -> list[dict[str, Any]]:
        prefix = (_publisher_hash(publisher_identity), plugin_id)
        _, records = self._load()
        return [record.to_wire() for key, record in records.items() if key[:2] == prefix]
