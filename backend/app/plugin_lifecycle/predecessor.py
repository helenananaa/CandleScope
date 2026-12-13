"""Read a retired Platform v2 install without changing it (ADR-PLUGIN-001 Q4, P4b).

The marketplace still migrates a signed v2 predecessor to its unified successor
and can roll that migration back. Both only need to *read* what v2 left on disk:
the activation registry, the publisher grants, the installation it points at,
and the plugin's settings and private files. The v2 installer did that through
code that also recovers and writes; nothing in the product may write v2 state
any more, so this reader gives the same view without touching a file.

An interrupted v2 activation/grant transaction left a journal. The installer
would have finished it by writing the journal's recovery target. The reader
checks the journal exactly as the installer did and then *shows* that target.
A journal the installer would have refused blocks its plugin: migrating from a
state nobody can vouch for could treat the signed successor as a fresh install
and leave the plugin's settings and private files behind.
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from candlescope_plugin_sdk.platform_v2 import (
    PlatformContractError,
    canonical_dumps,
    loads_strict,
)

from app.plugin_installer_v2.bundle import (
    ContentRecord,
    VerifiedPlatformBundle,
    inspect_platform_bundle,
)
from app.plugin_installer_v2.errors import PlatformInstallerBaseError
from app.plugin_installer_v2.installer import (
    _PLUGIN_ID,
    _STATE_TRANSACTION_ID,
    MAX_STATE_JSON_BYTES,
    MAX_STATE_TRANSACTION_JSON_BYTES,
    STATE_TRANSACTION_SCHEMA_VERSION,
    InstallationReceipt,
)
from app.plugin_installer_v2.registry import (
    REGISTRY_FILE_NAME,
    ActivationRecord,
    ActivationRegistry,
    load_activation_registry,
)
from app.plugin_lifecycle.paths import is_link
from app.plugin_security_v2.grants import GrantDocument, PluginGrantRecord
from app.plugin_security_v2.storage import read_json

logger = logging.getLogger(__name__)

GRANTS_FILE_NAME = "platform-grants-v2.json"
TRANSACTION_FILE_NAME = "activation-grant-transaction-v1.json"
SETTINGS_FILE_NAME = "plugin-settings-v1.json"
_TRANSACTION_KEYS = {
    "schemaVersion",
    "transactionId",
    "operation",
    "pluginId",
    "createdAt",
    "beforeRegistryPresent",
    "beforeRegistry",
    "beforeGrantsPresent",
    "beforeGrants",
    "afterRegistry",
    "recoveryTarget",
}
_RECOVERY_KEYS = {"registryPresent", "registry", "grantStorePresent", "grants"}
# Every plugin is blocked when a journal is too damaged to say which one it was for.
ALL_PLUGINS = "*"
_SNAPSHOT_ATTEMPTS = 4


class PredecessorError(Exception):
    """The predecessor cannot be read as the migration needs it."""

    def __init__(self, code: str, message: str, *, plugin_id: str | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.plugin_id = plugin_id

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": self.message,
            **({"pluginId": self.plugin_id} if self.plugin_id else {}),
        }


@dataclass(frozen=True, slots=True)
class PredecessorState:
    """One plugin's activation and publisher grant, as v2 last committed them."""

    plugin_id: str
    activation: ActivationRecord | None
    grant: PluginGrantRecord | None

    @property
    def grant_sha256(self) -> str:
        return grant_record_sha256(self.grant)


@dataclass(frozen=True, slots=True)
class PredecessorView:
    registry: ActivationRegistry
    grants: GrantDocument
    # A plugin whose interrupted transaction cannot be shown, ALL_PLUGINS, or None.
    blocked: str | None = None
    blocked_reason: str | None = None


def grant_record_sha256(record: PluginGrantRecord | None) -> str:
    """The digest the v2 installer recorded for a grant (a migration compares it)."""

    payload = canonical_dumps(
        record.to_wire(
            include_authorization_identity=record.authorization_identity is not None
        )
        if record is not None
        else None
    )
    return f"sha256:{hashlib.sha256(payload.encode('utf-8')).hexdigest()}"


def _read_json(path: Path, label: str, *, maximum_bytes: int) -> Any:
    if is_link(path) or not path.is_file():
        raise PredecessorError(
            "PLUGIN_PREDECESSOR_UNREADABLE", f"{label} must be a regular file"
        )
    size = path.stat().st_size
    if not 0 < size <= maximum_bytes:
        raise PredecessorError("PLUGIN_PREDECESSOR_UNREADABLE", f"{label} has an invalid size")
    try:
        return loads_strict(path.read_bytes())
    except PlatformContractError as exc:
        raise PredecessorError(
            "PLUGIN_PREDECESSOR_UNREADABLE", f"{label} is not valid JSON: {exc}"
        ) from exc


def _hash_path(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
            size += len(chunk)
    return f"sha256:{digest.hexdigest()}", size


def _grants_without(document: GrantDocument, plugin_id: str) -> dict[str, Any]:
    return {
        item.plugin_id: item.to_wire(
            include_authorization_identity=document.schema_version >= 2
        )
        for item in document.plugins
        if item.plugin_id != plugin_id
    }


def _activations_without(registry: ActivationRegistry, plugin_id: str) -> dict[str, Any]:
    return {
        item.plugin_id: item.to_wire()
        for item in registry.plugins
        if item.plugin_id != plugin_id
    }


class PredecessorReader:
    """Read-only access to one Platform v2 root."""

    def __init__(self, root: Path | str, *, host_version: str) -> None:
        if not isinstance(host_version, str) or not host_version.strip():
            raise ValueError("host version must be a non-empty string")
        self.root = Path(root).expanduser().resolve(strict=False)
        self.host_version = host_version.strip()
        self.registry_path = self.root / REGISTRY_FILE_NAME
        self.grants_path = self.root / GRANTS_FILE_NAME
        self.transaction_path = self.root / TRANSACTION_FILE_NAME

    # -- registry and grants --------------------------------------------------

    def _load_registry(self) -> ActivationRegistry:
        try:
            return load_activation_registry(self.registry_path)
        except (PlatformInstallerBaseError, PlatformContractError, OSError) as exc:
            # The message reaches the public marketplace catalog: no paths in it.
            logger.warning("[plugins] %s is unreadable: %s", self.registry_path, exc)
            raise PredecessorError(
                "PLUGIN_PREDECESSOR_UNREADABLE",
                "the previous plugin platform's activation registry is unreadable "
                f"({type(exc).__name__})",
            ) from exc

    def _load_grants(self) -> GrantDocument:
        if not self.grants_path.exists():
            return GrantDocument()
        try:
            # Read exactly as the v2 Grant Store read its own file.
            return GrantDocument.from_wire(read_json(self.grants_path, "Grant Store"))
        except Exception as exc:  # the security and grant models raise their own types
            logger.warning("[plugins] %s is unreadable: %s", self.grants_path, exc)
            raise PredecessorError(
                "PLUGIN_PREDECESSOR_UNREADABLE",
                f"the previous plugin platform's grants are unreadable ({type(exc).__name__})",
            ) from exc

    def _signature(self) -> tuple[Any, ...]:
        values: list[Any] = []
        for path in (self.transaction_path, self.registry_path, self.grants_path):
            try:
                stat = path.lstat()
            except FileNotFoundError:
                values.append(None)
            except OSError as exc:
                values.append(("error", exc.errno))
            else:
                values.append((stat.st_ino, stat.st_size, stat.st_mtime_ns))
        return tuple(values)

    def view(self) -> PredecessorView:
        """The registry and grants v2 last committed, interrupted work included.

        The three files are read as one snapshot: if any of them changes while it
        is read (an older CandleScope finishing a transaction on the same data
        folder), the read starts again instead of mixing revisions or reporting a
        journal that just completed as damaged.
        """

        for _attempt in range(_SNAPSHOT_ATTEMPTS):
            before = self._signature()
            try:
                view = self._view_once()
            except PredecessorError:
                if self._signature() != before:
                    continue
                raise
            if self._signature() == before:
                return view
        raise PredecessorError(
            "PLUGIN_PREDECESSOR_BUSY",
            "the previous plugin platform's files kept changing while they were read",
        )

    def _view_once(self) -> PredecessorView:
        # The journal is read first: if something finished it meanwhile, the
        # registry read next already holds its recovery target.
        journal_present = self.transaction_path.exists()
        transaction = None
        failure: PredecessorError | None = None
        if journal_present:
            try:
                transaction = _read_json(
                    self.transaction_path,
                    "activation/grant transaction journal",
                    maximum_bytes=MAX_STATE_TRANSACTION_JSON_BYTES,
                )
            except (PredecessorError, OSError) as exc:
                failure = (
                    exc
                    if isinstance(exc, PredecessorError)
                    else PredecessorError("PLUGIN_PREDECESSOR_UNREADABLE", str(exc))
                )
        registry = self._load_registry()
        grants = self._load_grants()
        if not journal_present:
            return PredecessorView(registry, grants)
        if failure is None:
            try:
                return self._recovered(transaction, registry, grants)
            except PredecessorError as exc:
                failure = exc
        # _recovered() names the journal's plugin only when every other plugin's
        # activation and grant still match what the journal recorded before it.
        return PredecessorView(
            registry,
            grants,
            blocked=failure.plugin_id or ALL_PLUGINS,
            blocked_reason=failure.message,
        )

    def _recovered(
        self,
        transaction: Any,
        current_registry: ActivationRegistry,
        current_grants: GrantDocument,
    ) -> PredecessorView:
        scope: str | None = None

        def invalid(message: str) -> PredecessorError:
            return PredecessorError(
                "PLUGIN_PREDECESSOR_TRANSACTION_UNRESOLVED", message, plugin_id=scope
            )

        if (
            not isinstance(transaction, Mapping)
            or set(transaction) != _TRANSACTION_KEYS
            or transaction.get("schemaVersion") != STATE_TRANSACTION_SCHEMA_VERSION
            or not isinstance(transaction.get("operation"), str)
            or transaction["operation"] not in {"install", "restore", "rollback", "uninstall"}
            or not isinstance(transaction.get("transactionId"), str)
            or _STATE_TRANSACTION_ID.fullmatch(transaction["transactionId"]) is None
            or not isinstance(transaction.get("pluginId"), str)
            or _PLUGIN_ID.fullmatch(transaction["pluginId"]) is None
            or not isinstance(transaction.get("createdAt"), str)
            or not isinstance(transaction.get("beforeRegistryPresent"), bool)
            or not isinstance(transaction.get("beforeGrantsPresent"), bool)
            or not isinstance(transaction.get("recoveryTarget"), Mapping)
            or set(transaction["recoveryTarget"]) != _RECOVERY_KEYS
            or not isinstance(transaction["recoveryTarget"].get("registryPresent"), bool)
            or not isinstance(transaction["recoveryTarget"].get("grantStorePresent"), bool)
        ):
            raise invalid("the interrupted activation/grant journal has an invalid schema")
        plugin_id = transaction["pluginId"]
        target = transaction["recoveryTarget"]
        try:
            before_registry = ActivationRegistry.from_wire(transaction["beforeRegistry"])
            before_grants = GrantDocument.from_wire(transaction["beforeGrants"])
            after_value = transaction["afterRegistry"]
            after_registry = (
                ActivationRegistry.from_wire(after_value) if after_value is not None else None
            )
            recovery_registry = ActivationRegistry.from_wire(target["registry"])
            recovery_grants = GrantDocument.from_wire(target["grants"])
        except Exception as exc:  # the v2 models raise their own error types
            raise invalid(f"the interrupted journal's state is invalid: {exc}") from exc
        if _activations_without(current_registry, plugin_id) == _activations_without(
            before_registry, plugin_id
        ) and _grants_without(current_grants, plugin_id) == _grants_without(
            before_grants, plugin_id
        ):
            # Only the journal's plugin can be in doubt; the others read as on disk.
            scope = plugin_id
        if (
            (not target["registryPresent"] and bool(recovery_registry.plugins))
            or (not target["grantStorePresent"] and bool(recovery_grants.plugins))
            or _activations_without(recovery_registry, plugin_id)
            != _activations_without(before_registry, plugin_id)
            or _grants_without(recovery_grants, plugin_id)
            != _grants_without(before_grants, plugin_id)
            or (
                transaction["operation"] != "restore"
                and (
                    target["registryPresent"] != transaction["beforeRegistryPresent"]
                    or recovery_registry.to_wire() != before_registry.to_wire()
                    or target["grantStorePresent"] != transaction["beforeGrantsPresent"]
                    or recovery_grants.to_wire() != before_grants.to_wire()
                )
            )
        ):
            raise invalid("the interrupted journal's recovery target is invalid")
        allowed = [before_registry.to_wire(), recovery_registry.to_wire()]
        if after_registry is not None:
            allowed.append(after_registry.to_wire())
        if current_registry.to_wire() not in allowed:
            raise invalid("the activation registry changed after the interrupted transaction")
        if _grants_without(current_grants, plugin_id) != _grants_without(
            before_grants, plugin_id
        ):
            raise invalid("other plugins' grants changed after the interrupted transaction")
        return PredecessorView(
            recovery_registry if target["registryPresent"] else ActivationRegistry(),
            recovery_grants if target["grantStorePresent"] else GrantDocument(),
        )

    def registry(self) -> ActivationRegistry:
        """Every v2 record, for listing; a blocked transaction shows what is on disk.

        Without a pending journal a listing needs only the registry, so a grant
        file problem cannot take the marketplace catalog down with it.
        """

        if not self.transaction_path.exists():
            return self._load_registry()
        return self.view().registry

    def state(self, plugin_id: str) -> PredecessorState:
        view = self.view()
        if view.blocked in {plugin_id, ALL_PLUGINS}:
            raise PredecessorError(
                "PLUGIN_PREDECESSOR_TRANSACTION_UNRESOLVED",
                "The previous plugin platform left an unfinished change for this plugin "
                "that cannot be checked "
                f"({view.blocked_reason}). The plugin keeps its previous version; its "
                "settings and files are not migrated until "
                f"{self.transaction_path.name} in {self.root} is resolved.",
                plugin_id=plugin_id,
            )
        return PredecessorState(
            plugin_id,
            view.registry.by_id().get(plugin_id),
            view.grants.by_id().get(plugin_id),
        )

    # -- the installation a record points at ---------------------------------

    def installation_path(self, record: ActivationRecord) -> Path:
        return self.root / "installations" / record.plugin_id / record.installation_id

    def verify_static(self, record: ActivationRecord) -> VerifiedPlatformBundle:
        """Check the preserved installation is the one the record names; run nothing."""

        installation = self.installation_path(record)
        try:
            if is_link(installation) or not installation.is_dir():
                raise PredecessorError(
                    "PLUGIN_PREDECESSOR_UNVERIFIED",
                    "the previous installation must be a real directory",
                )
            bundle = inspect_platform_bundle(
                installation / "bundle.cspkg", host_version=self.host_version
            )
            receipt = InstallationReceipt.from_wire(
                _read_json(
                    installation / "receipt.json",
                    "installation receipt",
                    maximum_bytes=MAX_STATE_JSON_BYTES,
                )
            )
            receipt.assert_bundle(bundle)
            required = tuple(item.id for item in bundle.manifest.permissions.required)
            if (
                installation.name != bundle.installation_id
                or installation.parent.name != bundle.manifest.plugin.id
                or record.installation_id != bundle.installation_id
                or record.bundle_sha256 != bundle.sha256
                or record.manifest_sha256 != bundle.manifest_sha256
                or record.name != bundle.manifest.plugin.name
                or record.version != bundle.manifest.plugin.version
                or record.publisher != bundle.manifest.plugin.publisher
                or record.plugin_id != bundle.manifest.plugin.id
                or record.required_permissions != required
            ):
                raise PredecessorError(
                    "PLUGIN_PREDECESSOR_UNVERIFIED",
                    "the activation does not match its preserved installation",
                )
            self._verify_content(
                installation / "content", bundle.envelope.contents, bundle.envelope_sha256
            )
            return bundle
        except PredecessorError as exc:
            exc.plugin_id = record.plugin_id
            raise
        except (PlatformInstallerBaseError, PlatformContractError, OSError, ValueError) as exc:
            raise PredecessorError(
                "PLUGIN_PREDECESSOR_UNVERIFIED",
                f"the previous installation cannot be verified: {exc}",
                plugin_id=record.plugin_id,
            ) from exc

    @staticmethod
    def _verify_content(
        content: Path, records: Sequence[ContentRecord], envelope_sha256: str
    ) -> None:
        expected = {"bundle.json", *(item.path for item in records)}
        actual: set[str] = set()
        for candidate in content.rglob("*"):
            if is_link(candidate):
                raise PredecessorError(
                    "PLUGIN_PREDECESSOR_UNVERIFIED",
                    "the previous installation's content contains a link",
                )
            if candidate.is_file():
                actual.add(candidate.relative_to(content).as_posix())
            elif not candidate.is_dir():
                raise PredecessorError(
                    "PLUGIN_PREDECESSOR_UNVERIFIED",
                    "the previous installation's content contains a non-regular file",
                )
        if actual != expected:
            raise PredecessorError(
                "PLUGIN_PREDECESSOR_UNVERIFIED",
                "the previous installation's content does not match its bundle",
            )
        if _hash_path(content / "bundle.json")[0] != envelope_sha256:
            raise PredecessorError(
                "PLUGIN_PREDECESSOR_UNVERIFIED",
                "the previous installation's bundle descriptor changed",
            )
        for record in records:
            target = content.joinpath(*PurePosixPath(record.path).parts)
            if _hash_path(target) != (record.sha256, record.size):
                raise PredecessorError(
                    "PLUGIN_PREDECESSOR_UNVERIFIED",
                    f"the previous installation's content changed: {record.path}",
                )

    # -- what the migration copies --------------------------------------------

    @staticmethod
    def sandbox_key(plugin_id: str, version: str, publisher_identity: str) -> str:
        """The folder v2 gave a plugin's sandboxed private files (per major version)."""

        major = version.split(".", 1)[0]
        return hashlib.sha256(
            f"{publisher_identity}\0{plugin_id}\0{major}".encode("utf-8")
        ).hexdigest()[:20]

    def sandbox_directory(self, plugin_id: str, version: str, publisher_identity: str) -> Path:
        return (
            self.root
            / "sandbox-v2"
            / "private"
            / self.sandbox_key(plugin_id, version, publisher_identity)
        )

    def settings_records(self, plugin_id: str, publisher_identity: str) -> list[dict[str, Any]]:
        from app.plugin_core_v2.services import PluginSettingsStore

        return PluginSettingsStore(self.root / SETTINGS_FILE_NAME).export_for_migration(
            plugin_id, publisher_identity
        )

    def private_storage_export(
        self, plugin_id: str, publisher_identity: str
    ) -> dict[str, Any] | None:
        from app.plugin_core_v2.private_storage import PluginPrivateStorage, StorageNamespace

        if not (self.root / "private").is_dir():
            return None
        return PluginPrivateStorage(self.root / "private").export_for_migration(
            StorageNamespace(plugin_id, publisher_identity)
        )
