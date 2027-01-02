"""Strict, immutable metadata shared by all unified plugin execution realms."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from ..platform_v2.json_codec import JsonLimits, canonical_dumps, loads_strict
from . import public_api as api

MANIFEST_SCHEMA = api.ENUMS["ManifestSchema"][0]
MAX_MANIFEST_BYTES = 256 * 1024
MAX_ENTRIES = api.TYPES["Entries"]["list"][-1]
MAX_DEPENDENCIES = api.TYPES["Dependencies"]["map"][-1]
MAX_PERMISSIONS = api.TYPES["Permissions"]["list"][-1]
MAX_COMMANDS = api.TYPES["Commands"]["list"][-1]
MAX_CONTRIBUTIONS = api.TYPES["Contributions"]["list"][-1]
MAX_API_VERSION = 2
# Version 1 manifests keep their exact meaning and wire shape. Version 2 adds
# contributions and scoped capability permissions.
SUPPORTED_API_VERSIONS = frozenset(api.ENUMS["ApiVersion"])
# Capabilities a contribution can offer the host. The host validates each
# configuration against its own contract.
SERIES_PROVIDER = api.KINDS["SERIES_PROVIDER"]
SERIES_EXPORT = api.KINDS["SERIES_EXPORT"]
SERIES_IMPORT = api.KINDS["SERIES_IMPORT"]
METHOD = api.KINDS["METHOD"]
METHOD_USE = api.KINDS["METHOD_USE"]
WORKSPACE = api.KINDS["WORKSPACE"]
METHOD_KINDS = frozenset({METHOD, METHOD_USE, WORKSPACE})
SERVICE_KINDS = frozenset({SERIES_EXPORT, SERIES_IMPORT}) | METHOD_KINDS
INDICATOR = api.KINDS["INDICATOR"]
SCANNER = api.KINDS["SCANNER"]
PRACTICE_ACCOUNT = api.KINDS["PRACTICE_ACCOUNT"]
PRACTICE_TICKET = api.KINDS["PRACTICE_TICKET"]
PRACTICE_KINDS = frozenset({PRACTICE_ACCOUNT, PRACTICE_TICKET})
EVENT_SOURCE = api.KINDS["EVENT_SOURCE"]
PANEL = api.KINDS["PANEL"]
CHART_LAYER = api.KINDS["CHART_LAYER"]
MENU_ITEM = api.KINDS["MENU_ITEM"]
PRESENTATION_KINDS = frozenset({EVENT_SOURCE, PANEL, CHART_LAYER, MENU_ITEM})
DECLARATIVE_KINDS = PRESENTATION_KINDS | (SERVICE_KINDS - {METHOD}) | PRACTICE_KINDS | {SCANNER}
CONTRIBUTION_KINDS = frozenset(api.KINDS.values())
_COMMAND_EXAMPLE_LIMITS = JsonLimits(
    max_message_bytes=8192, max_depth=8, max_container_items=256
)
_CONFIGURATION_LIMITS = JsonLimits(
    max_message_bytes=65536, max_depth=8, max_container_items=512
)
_SCOPE_LIMITS = JsonLimits(
    max_message_bytes=16384, max_depth=6, max_container_items=256
)
_PERMISSION = re.compile(r"[a-z][a-z0-9.-]*/[1-9][0-9]*")

ID_PATTERN = api.TYPES["Identifier"]["pattern"]
# Exact SemVer pins only. Ranges and dependency fetching belong to a future,
# separately specified resolver; install must never guess a compatible version.
VERSION_PATTERN = (
    r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)"
    r"(?:-(?:(?:0|[1-9][0-9]*|[0-9]*[A-Za-z-][0-9A-Za-z-]*)"
    r"(?:\.(?:0|[1-9][0-9]*|[0-9]*[A-Za-z-][0-9A-Za-z-]*))*))?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
)
PATH_PATTERN = r"[A-Za-z0-9_./-]{1,180}"
KINDS = frozenset(api.ENUMS["EntryKind"])
RUNTIMES = frozenset(api.ENUMS["Runtime"])
_HOST_KINDS = frozenset({"frontend", "backend", "desktop"})
STARTUP_TARGETS = {
    "backend": frozenset({"data-engine", "replay", "alert-delivery", "indicator-range", "market-storage", "local-data"}),
    "frontend": frozenset({"shell"}),
}
_DEVICE = re.compile(r"(?:con|prn|aux|nul|com[0-9]|lpt[0-9])(?:\..*)?", re.IGNORECASE)


class ManifestError(ValueError):
    """Metadata is unsupported; no import, migration or execution is permitted."""


def _wire_object(value, record, label):
    fields = api.RECORDS[record]
    optional = {k for k, v in fields.items() if v.startswith("?")}
    return _object(value, fields.keys() - optional, optional, label)


def _object(value: Any, required: set[str], optional: set[str], label: str) -> dict:
    if not isinstance(value, dict) or any(not isinstance(key, str) for key in value):
        raise ManifestError(f"{label} must be an object with string keys")
    if set(value) - required - optional or required - set(value):
        raise ManifestError(f"{label} has missing or unsupported fields")
    return value


def _text(value: Any, label: str, maximum: int = 128) -> str:
    if (
        not isinstance(value, str)
        or not 1 <= len(value) <= maximum
        or value != value.strip()
        or any(ord(char) < 32 or ord(char) == 127 for char in value)
        or any(0xD800 <= ord(char) <= 0xDFFF for char in value)
    ):
        raise ManifestError(f"{label} must be bounded text without control characters")
    return value


def identifier(value: Any, label: str) -> str:
    value = _text(value, label)
    if value == "candlescope.pyne":
        raise ManifestError("Pyne is retired and cannot be installed or activated")
    if re.fullmatch(ID_PATTERN, value) is None:
        raise ManifestError(f"{label} is not a plugin or entry identifier")
    return value


def version(value: Any, label: str) -> str:
    value = _text(value, label)
    if re.fullmatch(VERSION_PATTERN, value) is None:
        raise ManifestError(f"{label} must be an exact SemVer version")
    return value


def package_path(value: Any) -> str:
    value = _text(value, "entry.path", 180)
    if re.fullmatch(PATH_PATTERN, value) is None:
        raise ManifestError("entry.path must be a portable relative package path")
    for part in value.split("/"):
        if part in {"", ".", ".."} or part.endswith(".") or _DEVICE.fullmatch(part):
            raise ManifestError("entry.path contains an unsafe path component")
    return value


@dataclass(frozen=True, slots=True)
class Entry:
    id: str
    kind: str
    path: str
    runtime: str | None = None
    startup: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        identifier(self.id, "entry.id")
        if not isinstance(self.kind, str) or self.kind not in KINDS:
            raise ManifestError("entry.kind is unsupported")
        package_path(self.path)
        allowed = STARTUP_TARGETS.get(self.kind, frozenset())
        if (
            not isinstance(self.startup, tuple)
            or any(not isinstance(target, str) or target not in allowed for target in self.startup)
            or len(set(self.startup)) != len(self.startup)
        ):
            raise ManifestError("unsupported or duplicate startup target")
        if self.path.casefold().endswith(".pyne"):
            raise ManifestError("Pyne is retired; legacy scripts cannot be plugin entrypoints")
        if self.kind == "sidecar":
            if isinstance(self.runtime, str) and self.runtime.casefold() in {
                "pyne",
                "candlescope.pyne",
            }:
                raise ManifestError("Pyne is retired; no runtime migration is supported")
            if not isinstance(self.runtime, str) or self.runtime not in RUNTIMES:
                raise ManifestError("sidecar requires an explicit supported runtime")
        elif self.runtime is not None:
            raise ManifestError("only sidecar entries declare a runtime")
        suffix = {
            "frontend": ".mjs",
            "desktop": ".mjs",
            "backend": ".py",
            "sandbox-view": ".html",
            "data": ".json",
        }.get(self.kind)
        if suffix and not self.path.endswith(suffix):
            raise ManifestError(f"{self.kind} entry requires a {suffix} path")

    @classmethod
    def from_wire(cls, raw: Any) -> Entry:
        data = _wire_object(raw, "Entry", "entry")
        if "runtime" in data and data["runtime"] is None:
            raise ManifestError("entry.runtime cannot be null")
        startup = data.get("startup", [])
        if not isinstance(startup, list) or len(startup) > 6:
            raise ManifestError("entry.startup must be a bounded array of targets")
        return cls(data["id"], data["kind"], data["path"], data.get("runtime"), tuple(startup))

    def to_wire(self) -> dict[str, Any]:
        result = {"id": self.id, "kind": self.kind, "path": self.path}
        if self.runtime is not None:
            result["runtime"] = self.runtime
        if self.startup:
            result["startup"] = list(self.startup)
        return result


@dataclass(frozen=True, slots=True)
class Command:
    id: str
    title: str
    entry_id: str
    example_json: str | None = None

    def __post_init__(self) -> None:
        identifier(self.id, "command.id")
        _text(self.title, "command.title", 200)
        identifier(self.entry_id, "command.entryId")
        if self.example_json is not None and (
            not isinstance(self.example_json, str) or not isinstance(
                loads_strict(self.example_json, limits=_COMMAND_EXAMPLE_LIMITS), dict
            )
        ):
            raise ManifestError("command.exampleInput must be a bounded object")

    @classmethod
    def from_wire(cls, raw: Any) -> Command:
        data = _wire_object(raw, "Command", "command")
        example_json = None
        if "exampleInput" in data:
            if not isinstance(data["exampleInput"], dict):
                raise ManifestError("command.exampleInput must be a bounded object")
            example_json = canonical_dumps(
                data["exampleInput"], limits=_COMMAND_EXAMPLE_LIMITS
            )
        return cls(data["id"], data["title"], data["entryId"], example_json)

    def to_wire(self) -> dict[str, Any]:
        command = {"id": self.id, "title": self.title, "entryId": self.entry_id}
        if self.example_json is not None:
            command["exampleInput"] = loads_strict(
                self.example_json, limits=_COMMAND_EXAMPLE_LIMITS
            )
        return command


def _bounded_object(value: Any, limits: JsonLimits, label: str) -> str:
    """The canonical JSON of a bounded object; the manifest stays immutable."""
    if not isinstance(value, dict):
        raise ManifestError(f"{label} must be a bounded object")
    try:
        return canonical_dumps(value, limits=limits)
    except ValueError as exc:
        raise ManifestError(f"{label} must be a bounded object") from exc


@dataclass(frozen=True, slots=True)
class Contribution:
    """One executable or host-rendered contribution (hostApiVersion 2)."""

    id: str
    kind: str
    entry_id: str
    configuration_json: str

    def __post_init__(self) -> None:
        identifier(self.id, "contribution.id")
        if not isinstance(self.kind, str) or self.kind not in CONTRIBUTION_KINDS:
            raise ManifestError("contribution.kind is unsupported")
        identifier(self.entry_id, "contribution.entryId")
        if not isinstance(self.configuration_json, str) or not isinstance(
            loads_strict(self.configuration_json, limits=_CONFIGURATION_LIMITS), dict
        ):
            raise ManifestError("contribution.configuration must be a bounded object")

    @property
    def configuration(self) -> dict[str, Any]:
        return loads_strict(self.configuration_json, limits=_CONFIGURATION_LIMITS)

    @classmethod
    def from_wire(cls, raw: Any) -> Contribution:
        data = _wire_object(raw, "Contribution", "contribution")
        return cls(
            data["id"],
            data["kind"],
            data["entryId"],
            _bounded_object(data["configuration"], _CONFIGURATION_LIMITS, "contribution.configuration"),
        )

    def to_wire(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "entryId": self.entry_id,
            "configuration": self.configuration,
        }


@dataclass(frozen=True, slots=True)
class Manifest:
    id: str
    name: str
    version: str
    trust: str
    entries: tuple[Entry, ...]
    dependencies: tuple[tuple[str, str], ...] = ()
    permissions: tuple[str, ...] = ()
    host_api_version: int = 1
    commands: tuple[Command, ...] = ()
    # (permission id, canonical scope JSON) for scoped permissions (version 2).
    permission_scopes: tuple[tuple[str, str], ...] = ()
    contributions: tuple[Contribution, ...] = ()
    requires: tuple[tuple[str, str], ...] = ()
    optional: tuple[tuple[str, str], ...] = ()

    def compatibility(self):
        return api.negotiate(dict(self.requires), dict(self.optional))

    def missing_capabilities(self) -> str | None:
        missing = self.compatibility()["missing"]
        if missing:
            return "CAPABILITY_REQUIRED: " + ", ".join(f"{name}/{major}" for name, major in missing.items())
        return None

    def __post_init__(self) -> None:
        identifier(self.id, "plugin.id")
        _text(self.name, "plugin.name", 200)
        version(self.version, "plugin.version")
        if not isinstance(self.trust, str) or self.trust not in {"restricted", "full-trust"}:
            raise ManifestError("trust must be restricted or full-trust")
        if (
            type(self.host_api_version) is not int
            or self.host_api_version not in SUPPORTED_API_VERSIONS
        ):
            raise ManifestError("unsupported hostApiVersion")
        if self.host_api_version < 2 and (self.requires or self.optional):
            raise ManifestError("capability negotiation requires hostApiVersion 2")
        for attr in ("requires", "optional"):
            pairs = getattr(self, attr)
            if (not isinstance(pairs, tuple)
                    or not all(isinstance(p, tuple) and len(p) == 2 and all(type(k) is str for k in p) for p in pairs)
                    or len(dict(pairs)) != len(pairs) or not api.valid_wire("Capabilities", dict(pairs))):
                raise ManifestError(f"invalid {attr} capability versions")
            object.__setattr__(self, attr, tuple(sorted(pairs)))
        if set(dict(self.requires)) & set(dict(self.optional)):
            raise ManifestError("overlapping capability requirements")
        entries = tuple(self.entries)
        if not 1 <= len(entries) <= MAX_ENTRIES or any(not isinstance(e, Entry) for e in entries):
            raise ManifestError("entries must contain 1 to 32 validated entries")
        if len({e.id for e in entries}) != len(entries):
            raise ManifestError("duplicate entry id")
        if self.trust == "restricted" and any(e.kind in _HOST_KINDS for e in entries):
            raise ManifestError("in-process host entries require full-trust")
        dependencies = tuple(tuple(pair) for pair in self.dependencies)
        if len(dependencies) > MAX_DEPENDENCIES or any(len(pair) != 2 for pair in dependencies):
            raise ManifestError("dependencies must contain at most 32 exact pins")
        for dep_id, dep_version in dependencies:
            identifier(dep_id, "dependency.id")
            version(dep_version, "dependency.version")
            if dep_id == self.id:
                raise ManifestError("a plugin cannot depend on itself")
        if len({dep_id for dep_id, _ in dependencies}) != len(dependencies):
            raise ManifestError("duplicate dependency id")
        permissions = tuple(self.permissions)
        if len(permissions) > MAX_PERMISSIONS:
            raise ManifestError("at most 64 permission declarations are allowed")
        for permission in permissions:
            _text(permission, "permission", 128)
            if _PERMISSION.fullmatch(permission) is None:
                raise ManifestError("permissions require explicit versioned capability ids")
        if len(set(permissions)) != len(permissions):
            raise ManifestError("duplicate permission declaration")
        scopes = tuple(tuple(pair) for pair in self.permission_scopes)
        if any(len(pair) != 2 for pair in scopes):
            raise ManifestError("permission scopes must pair an id with a scope")
        if scopes and self.host_api_version < 2:
            raise ManifestError("scoped permissions require hostApiVersion 2")
        for permission, scope in scopes:
            if permission not in permissions:
                raise ManifestError("a permission scope must belong to a declared permission")
            if not isinstance(scope, str) or not isinstance(
                loads_strict(scope, limits=_SCOPE_LIMITS), dict
            ):
                raise ManifestError("permission.scope must be a bounded object")
        if len({permission for permission, _ in scopes}) != len(scopes):
            raise ManifestError("duplicate permission declaration")
        commands = tuple(self.commands)
        if len(commands) > MAX_COMMANDS or any(not isinstance(c, Command) for c in commands):
            raise ManifestError("commands must contain at most 16 validated commands")
        if len({command.id for command in commands}) != len(commands):
            raise ManifestError("duplicate command id")
        callable_entries = {entry.id for entry in entries if entry.kind in {"backend", "sidecar"}}
        if any(command.entry_id not in callable_entries for command in commands):
            raise ManifestError("command must target a backend or sidecar entry in the same package")
        contributions = tuple(self.contributions)
        if contributions and self.host_api_version < 2:
            raise ManifestError("contributions require hostApiVersion 2")
        if len(contributions) > MAX_CONTRIBUTIONS or any(
            not isinstance(item, Contribution) for item in contributions
        ):
            raise ManifestError("contributions must contain at most 16 validated contributions")
        if len({item.id for item in contributions}) != len(contributions):
            raise ManifestError("duplicate contribution id")
        sidecars = {entry.id for entry in entries if entry.kind == "sidecar"}
        if any(item.kind in PRACTICE_KINDS for item in contributions):
            from .practice import validate_practice

            if (self.trust != "restricted" or permissions or scopes or dependencies or commands
                    or len(entries) != 1 or entries[0].kind != "data" or entries[0].id in {"theme", "layout"}):
                raise ManifestError("practice packages require one isolated data entry and no privileges")
            validate_practice(contributions, entries[0].id)
        if "network.wss/1" in permissions:
            from .wss import validate_wss
            validate_wss(self.permission_scope("network.wss/1"), contributions, entries, self.trust)
        services = tuple(item for item in contributions if item.kind not in PRESENTATION_KINDS | PRACTICE_KINDS
                         and item.kind not in (SERIES_EXPORT, SCANNER, METHOD_USE, WORKSPACE))
        imported = {item.id for item in services if item.kind == SERIES_IMPORT}
        if "indicator.input/1" in permissions or any(
            item.kind in (SERIES_PROVIDER, SERIES_IMPORT, INDICATOR) for item in contributions
        ):
            from .series import validate_extensions

            validate_extensions(services, permissions, self.permission_scope, entries)
            plans = [item.configuration["input"].get("window") for item in services if item.kind == INDICATOR]
            graphs = [plan for plan in plans if isinstance(plan, dict) and plan["version"] == 2]
            if graphs and dict(self.requires).get("programs") != "1":
                raise ManifestError("programs must explicitly require the programs/1 capability")
        projections = set()
        if any(item.kind in METHOD_KINDS for item in contributions):
            from .methods import validate_methods

            versions = dict(self.requires)
            validate_methods(self.id, entries, contributions, dict(dependencies), permissions, commands,
                             surfaces=self.trust == "restricted" and versions.get("workspace") == "2"
                             and versions.get("isolated-views") == "1")
        if any(item.kind in SERVICE_KINDS for item in contributions):
            from .services import validate_services

            projections = validate_services(self.id, self.trust, entries, contributions, dict(dependencies))
        candles = {item.id for item in contributions if item.kind == INDICATOR
                   and item.configuration["input"]["type"] == "candles"}
        if candles:
            if (self.trust != "restricted" or permissions or scopes or commands
                    or any(entry.kind != "data" or entry.id in {"theme", "layout"} for entry in entries)
                    or any(item.entry_id not in {e.id for e in entries} for item in contributions)
                    or len(candles) != len(contributions)):
                raise ManifestError("candle indicators require only inert data and no privileges")
            projections.update(candles)
        if any(item.entry_id not in sidecars and item.id not in projections and item.id not in imported
               for item in services):
            raise ManifestError("contribution must target a sidecar entry in the same package")
        if any(item.kind in PRESENTATION_KINDS for item in contributions):
            from .presentation import validate_presentations

            validate_presentations(contributions, entries)
            if not services and permissions:
                raise ManifestError("declarative presentations cannot use host permissions")
        if imported and permissions and not any(item.entry_id in sidecars for item in services):
            raise ManifestError("service imports do not grant sidecar permissions")
        from .outputs import expand_outputs

        effective = expand_outputs(contributions)
        if any(item.kind == SCANNER for item in contributions):
            from .scanners import validate_scanners

            validate_scanners(self.trust, effective)
        object.__setattr__(self, "entries", entries)
        object.__setattr__(self, "dependencies", tuple(sorted(dependencies)))
        object.__setattr__(self, "permissions", tuple(sorted(permissions)))
        object.__setattr__(self, "permission_scopes", tuple(sorted(scopes)))
        object.__setattr__(self, "commands", commands)
        object.__setattr__(self, "contributions", contributions)

    def permission_scope(self, permission: str) -> dict[str, Any] | None:
        """The declared scope of ``permission``, or None when it has none."""
        for item, scope in self.permission_scopes:
            if item == permission:
                return loads_strict(scope, limits=_SCOPE_LIMITS)
        return None

    @classmethod
    def from_wire(cls, raw: Any) -> Manifest:
        if isinstance(raw, dict):
            language = raw.get("language")
            plugin = raw.get("plugin")
            if (
                isinstance(language, str)
                and language.casefold() in {"pyne", "pyne_chart_v1", "pyne_order_dsl"}
            ) or (isinstance(plugin, dict) and plugin.get("id") == "candlescope.pyne"):
                raise ManifestError(
                    "Pyne is retired; preserve the original script without executing it"
                )
            if raw.get("schema") != MANIFEST_SCHEMA:
                raise ManifestError(
                    "unsupported plugin schema; update the plugin package explicitly"
                )
        data = _wire_object(raw, "Manifest", "manifest")
        entries, dependencies, permissions = (
            data["entries"],
            data.get("dependencies", {}),
            data.get("permissions", []),
        )
        if not isinstance(entries, list) or not 1 <= len(entries) <= MAX_ENTRIES:
            raise ManifestError("entries must be a bounded array")
        if not isinstance(dependencies, dict) or len(dependencies) > MAX_DEPENDENCIES:
            raise ManifestError("dependencies must be a bounded object")
        if not isinstance(permissions, list) or len(permissions) > MAX_PERMISSIONS:
            raise ManifestError("permissions must be a bounded array")
        commands = data.get("commands", [])
        if not isinstance(commands, list) or len(commands) > MAX_COMMANDS:
            raise ManifestError("commands must be a bounded array")
        # Version 1 hosts refuse the field itself, even when it is empty.
        if "contributions" in data and data["hostApiVersion"] != 2:
            raise ManifestError("contributions require hostApiVersion 2")
        contributions = data.get("contributions", [])
        if not isinstance(contributions, list) or len(contributions) > MAX_CONTRIBUTIONS:
            raise ManifestError("contributions must be a bounded array")
        for field in ("requires", "optional"):
            if field in data and (data["hostApiVersion"] != 2 or not api.valid_wire("Capabilities", data[field])):
                raise ManifestError(f"invalid {field} capabilities for hostApiVersion")
        ids, scopes = [], []
        for permission in permissions:
            if isinstance(permission, dict):
                item = _wire_object(permission, "Scope", "permission")
                ids.append(item["id"])
                scopes.append(
                    (item["id"], _bounded_object(item["scope"], _SCOPE_LIMITS, "permission.scope"))
                )
            else:
                ids.append(permission)
        return cls(
            id=data["id"],
            name=data["name"],
            version=data["version"],
            trust=data["trust"],
            entries=tuple(Entry.from_wire(entry) for entry in entries),
            dependencies=tuple(dependencies.items()),
            requires=tuple(data.get("requires", {}).items()),
            optional=tuple(data.get("optional", {}).items()),
            permissions=tuple(ids),
            host_api_version=data["hostApiVersion"],
            commands=tuple(Command.from_wire(command) for command in commands),
            permission_scopes=tuple(scopes),
            contributions=tuple(Contribution.from_wire(item) for item in contributions),
        )

    @classmethod
    def from_json(cls, payload: str | bytes) -> Manifest:
        return cls.from_wire(
            loads_strict(
                payload,
                limits=JsonLimits(
                    max_message_bytes=MAX_MANIFEST_BYTES,
                    max_depth=12,
                    max_container_items=1024,
                    max_string_bytes=4096,
                ),
            )
        )

    def to_wire(self) -> dict[str, Any]:
        manifest = {
            "schema": MANIFEST_SCHEMA,
            "id": self.id,
            "name": self.name,
            "version": self.version,
            "hostApiVersion": self.host_api_version,
            "trust": self.trust,
            "entries": [entry.to_wire() for entry in self.entries],
            "dependencies": dict(self.dependencies),
            "permissions": self.permissions_to_wire(),
        }
        if self.requires:
            manifest["requires"] = dict(self.requires)
        if self.optional:
            manifest["optional"] = dict(self.optional)
        if self.commands:
            manifest["commands"] = [command.to_wire() for command in self.commands]
        if self.contributions:
            manifest["contributions"] = [item.to_wire() for item in self.contributions]
        return manifest

    def permissions_to_wire(self) -> list[Any]:
        """Declared permissions in id order: a scoped one as ``{id, scope}``."""
        scopes = dict(self.permission_scopes)
        return [
            {"id": permission, "scope": loads_strict(scopes[permission], limits=_SCOPE_LIMITS)}
            if permission in scopes
            else permission
            for permission in self.permissions
        ]
