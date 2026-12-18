"""What the retired v2 installer left on disk, read-only (ADR-PLUGIN-001 P4).

Installation receipts and the limits of the activation/grant state journal. The
plugin center's predecessor reader checks a preserved v2 install against them;
nothing in the product writes either any more.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from .bundle import VerifiedPlatformBundle
from .errors import PlatformInstallerError, RuntimeProviderReceiptMismatchError
from .registry import RuntimeSupplyBinding

LEGACY_RECEIPT_SCHEMA_VERSION = 2
RECEIPT_SCHEMA_VERSION = 3
MANAGED_RUNTIME_RECEIPT_SCHEMA_VERSION = 4
STATE_TRANSACTION_SCHEMA_VERSION = 1
MAX_STATE_JSON_BYTES = 4 * 1024 * 1024
MAX_STATE_TRANSACTION_JSON_BYTES = 24 * 1024 * 1024
_STATE_TRANSACTION_ID = re.compile(r"^state-[0-9a-f]{32}$")
_PLUGIN_ID = re.compile(r"^[a-z0-9](?:[a-z0-9._-]{0,126}[a-z0-9])?$")
_RUNTIME_KIND = re.compile(r"^[a-z][a-z0-9-]{0,31}$")
_PROVIDER_VERSION = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+$")
_SHA256 = re.compile(r"^sha256:[0-9a-f]{64}$")


def _utc_now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _mapping(value: Any, label: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise PlatformInstallerError(f"{label} must be a JSON object")
    return value


@dataclass(frozen=True, slots=True)
class InstallationReceipt:
    installation_id: str
    bundle_sha256: str
    bundle_size: int
    envelope_sha256: str
    manifest_sha256: str
    manifest_contract_sha256: str
    plugin_id: str
    version: str
    publisher: str
    created_at: str
    wheels: tuple[dict[str, Any], ...]
    probe: dict[str, Any]
    runtime_providers: tuple[dict[str, Any], ...] = ()
    schema_version: int = RECEIPT_SCHEMA_VERSION

    @classmethod
    def from_bundle(
        cls,
        bundle: VerifiedPlatformBundle,
        *,
        probe: Mapping[str, Any],
        runtime_providers: Sequence[Mapping[str, Any]] | None = None,
    ) -> "InstallationReceipt":
        providers = (
            tuple(dict(item) for item in runtime_providers)
            if runtime_providers is not None
            else ()
        )
        return cls(
            installation_id=bundle.installation_id,
            bundle_sha256=bundle.sha256,
            bundle_size=bundle.size,
            envelope_sha256=bundle.envelope_sha256,
            manifest_sha256=bundle.manifest_sha256,
            manifest_contract_sha256=bundle.manifest.canonical_sha256,
            plugin_id=bundle.manifest.plugin.id,
            version=bundle.manifest.plugin.version,
            publisher=bundle.manifest.plugin.publisher,
            created_at=_utc_now(),
            wheels=tuple(item.to_wire() for item in bundle.wheels),
            probe=dict(probe),
            runtime_providers=providers,
            schema_version=(
                (
                    MANAGED_RUNTIME_RECEIPT_SCHEMA_VERSION
                    if any("runtimeSupply" in item for item in providers)
                    else RECEIPT_SCHEMA_VERSION
                )
                if runtime_providers is not None
                else LEGACY_RECEIPT_SCHEMA_VERSION
            ),
        )

    def to_wire(self) -> dict[str, Any]:
        return {
            "schemaVersion": self.schema_version,
            "installationId": self.installation_id,
            "bundleSha256": self.bundle_sha256,
            "bundleSize": self.bundle_size,
            "envelopeSha256": self.envelope_sha256,
            "manifestSha256": self.manifest_sha256,
            "manifestContractSha256": self.manifest_contract_sha256,
            "pluginId": self.plugin_id,
            "version": self.version,
            "publisher": self.publisher,
            "createdAt": self.created_at,
            "wheels": list(self.wheels),
            "probe": dict(self.probe),
            **(
                {"runtimeProviders": [dict(item) for item in self.runtime_providers]}
                if self.schema_version
                in {RECEIPT_SCHEMA_VERSION, MANAGED_RUNTIME_RECEIPT_SCHEMA_VERSION}
                else {}
            ),
        }

    @classmethod
    def from_wire(cls, value: Any) -> "InstallationReceipt":
        data = _mapping(value, "installation receipt")
        common = {
            "schemaVersion",
            "installationId",
            "bundleSha256",
            "bundleSize",
            "envelopeSha256",
            "manifestSha256",
            "manifestContractSha256",
            "pluginId",
            "version",
            "publisher",
            "createdAt",
            "wheels",
            "probe",
        }
        schema_version = data.get("schemaVersion")
        expected = (
            common | {"runtimeProviders"}
            if schema_version
            in {RECEIPT_SCHEMA_VERSION, MANAGED_RUNTIME_RECEIPT_SCHEMA_VERSION}
            else common
        )
        if (
            schema_version
            not in {
                LEGACY_RECEIPT_SCHEMA_VERSION,
                RECEIPT_SCHEMA_VERSION,
                MANAGED_RUNTIME_RECEIPT_SCHEMA_VERSION,
            }
            or set(data) != expected
        ):
            raise PlatformInstallerError("installation receipt schema is invalid")
        scalar_strings = [
            "installationId",
            "bundleSha256",
            "envelopeSha256",
            "manifestSha256",
            "manifestContractSha256",
            "pluginId",
            "version",
            "publisher",
            "createdAt",
        ]
        if not all(isinstance(data[key], str) and data[key] for key in scalar_strings):
            raise PlatformInstallerError(
                "installation receipt contains invalid strings"
            )
        if (
            isinstance(data["bundleSize"], bool)
            or not isinstance(data["bundleSize"], int)
            or data["bundleSize"] <= 0
        ):
            raise PlatformInstallerError("installation receipt bundleSize is invalid")
        if not isinstance(data["wheels"], list) or not all(
            isinstance(item, dict) for item in data["wheels"]
        ):
            raise PlatformInstallerError("installation receipt wheels are invalid")
        raw_providers = data.get("runtimeProviders", [])
        provider_keys = {
            "runtimeKind",
            "runtimeId",
            "providerVersion",
            "runtimeIdentity",
        }
        managed_provider_keys = provider_keys | {"runtimeSupply"}

        def provider_valid(item: Any) -> bool:
            if not isinstance(item, dict):
                return False
            expected_keys = (
                managed_provider_keys if "runtimeSupply" in item else provider_keys
            )
            if set(item) != expected_keys:
                return False
            if not all(
                isinstance(item[key], str) and item[key] for key in provider_keys
            ):
                return False
            if (
                _RUNTIME_KIND.fullmatch(item["runtimeKind"]) is None
                or _PLUGIN_ID.fullmatch(item["runtimeId"]) is None
                or _PROVIDER_VERSION.fullmatch(item["providerVersion"]) is None
                or _SHA256.fullmatch(item["runtimeIdentity"]) is None
            ):
                return False
            if "runtimeSupply" in item:
                try:
                    supply = RuntimeSupplyBinding.from_wire(
                        item["runtimeSupply"],
                        label="installation receipt runtimeSupply",
                    )
                except ValueError:
                    return False
                expected_supply_kind = {
                    "java-jar": "java",
                    "node-module": "node",
                    "wasm-component": "wasm",
                }.get(item["runtimeKind"])
                if (
                    expected_supply_kind != supply.runtime_kind
                    or supply.runtime_id != item["runtimeId"]
                ):
                    return False
            return True

        if (
            not isinstance(raw_providers, list)
            or (
                schema_version
                in {RECEIPT_SCHEMA_VERSION, MANAGED_RUNTIME_RECEIPT_SCHEMA_VERSION}
                and not raw_providers
            )
            or not all(provider_valid(item) for item in raw_providers)
            or (
                schema_version == RECEIPT_SCHEMA_VERSION
                and any("runtimeSupply" in item for item in raw_providers)
            )
            or (
                schema_version == MANAGED_RUNTIME_RECEIPT_SCHEMA_VERSION
                and not any("runtimeSupply" in item for item in raw_providers)
            )
            or [(item["runtimeKind"], item["runtimeId"]) for item in raw_providers]
            != sorted(
                {(item["runtimeKind"], item["runtimeId"]) for item in raw_providers}
            )
        ):
            raise PlatformInstallerError(
                "installation receipt runtimeProviders are invalid"
            )
        return cls(
            installation_id=data["installationId"],
            bundle_sha256=data["bundleSha256"],
            bundle_size=data["bundleSize"],
            envelope_sha256=data["envelopeSha256"],
            manifest_sha256=data["manifestSha256"],
            manifest_contract_sha256=data["manifestContractSha256"],
            plugin_id=data["pluginId"],
            version=data["version"],
            publisher=data["publisher"],
            created_at=data["createdAt"],
            wheels=tuple(dict(item) for item in data["wheels"]),
            probe=dict(_mapping(data["probe"], "installation receipt probe")),
            runtime_providers=tuple(dict(item) for item in raw_providers),
            schema_version=schema_version,
        )

    def assert_bundle(self, bundle: VerifiedPlatformBundle) -> None:
        actual = {
            "installationId": bundle.installation_id,
            "bundleSha256": bundle.sha256,
            "bundleSize": bundle.size,
            "envelopeSha256": bundle.envelope_sha256,
            "manifestSha256": bundle.manifest_sha256,
            "manifestContractSha256": bundle.manifest.canonical_sha256,
            "pluginId": bundle.manifest.plugin.id,
            "version": bundle.manifest.plugin.version,
            "publisher": bundle.manifest.plugin.publisher,
            "wheels": [item.to_wire() for item in bundle.wheels],
        }
        expected = {key: self.to_wire()[key] for key in actual}
        if expected != actual:
            raise PlatformInstallerError(
                "immutable installation receipt does not match its stored bundle",
                plugin_id=self.plugin_id,
            )

    def assert_runtime_providers(
        self,
        runtime_providers: Sequence[Mapping[str, Any]],
    ) -> None:
        if self.schema_version == LEGACY_RECEIPT_SCHEMA_VERSION:
            return
        actual = tuple(dict(item) for item in runtime_providers)
        if self.runtime_providers != actual:
            raise RuntimeProviderReceiptMismatchError(plugin_id=self.plugin_id)
