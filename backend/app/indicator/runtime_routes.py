"""Strict language-to-runtime routing for Indicator script plugins."""

from __future__ import annotations

from app.core.config import runtime_environment

import json
import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any



INDICATOR_RUNTIME_ROUTES_SCHEMA_VERSION = 1
INDICATOR_RUNTIME_ROUTES_ENV = "CANDLESCOPE_INDICATOR_RUNTIME_ROUTES"
BUNDLED_INDICATOR_RUNTIME_ROUTES_ENV = "CANDLESCOPE_BUNDLED_INDICATOR_RUNTIME_ROUTES"
MAX_INDICATOR_RUNTIME_ROUTES_BYTES = 1024 * 1024
MAX_INDICATOR_RUNTIME_ROUTES = 128

ROUTE_MODE_SIDECAR = "sidecar"
# Modes of the deleted in-process script runtime. Route files from that time are
# refused, never read as sidecar routes.
RETIRED_ROUTE_MODES = frozenset({"legacy", "shadow"})

# Where load_indicator_runtime_routes_from_environment found the routes file.
ROUTE_SOURCE_PROFILE = "profile"
ROUTE_SOURCE_OVERRIDE = "override"
ROUTE_SOURCE_PACKAGED = "packaged"

_IDENTIFIER = re.compile(r"^[a-z0-9](?:[a-z0-9._-]{0,62}[a-z0-9])?$")


class IndicatorRuntimeRoutesError(RuntimeError):
    """An explicitly configured Indicator runtime route file is invalid."""


class IndicatorRuntimeRoutesRetiredModeError(IndicatorRuntimeRoutesError):
    """A route still uses a mode of the deleted in-process script runtime."""

    # The routes file that held it, set when routes load from the environment:
    # ROUTE_SOURCE_PROFILE, ROUTE_SOURCE_OVERRIDE or ROUTE_SOURCE_PACKAGED.
    source: str | None = None


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"non-standard JSON constant is not allowed: {value}")


def _unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON object key: {key}")
        result[key] = value
    return result


def _mapping(value: Any, label: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise IndicatorRuntimeRoutesError(f"{label} must be a JSON object")
    return value


def _only_keys(value: Mapping[str, Any], allowed: set[str], label: str) -> None:
    unknown = sorted(set(value) - allowed)
    if unknown:
        raise IndicatorRuntimeRoutesError(
            f"{label} contains unsupported fields: {', '.join(unknown)}"
        )


def _identifier(value: Any, label: str) -> str:
    if not isinstance(value, str) or not _IDENTIFIER.fullmatch(value):
        raise IndicatorRuntimeRoutesError(
            f"{label} must be a lowercase plugin identifier"
        )
    return value


@dataclass(frozen=True, slots=True)
class IndicatorRuntimeRoute:
    """One immutable language route selected for the application lifetime."""

    language: str
    mode: str
    runtime_id: str

    def __post_init__(self) -> None:
        language = _identifier(self.language, "route.language")
        if language == "pyne":
            raise IndicatorRuntimeRoutesError("unsupported script language: pyne")
        if isinstance(self.mode, str) and self.mode in RETIRED_ROUTE_MODES:
            raise IndicatorRuntimeRoutesRetiredModeError(
                f"route mode {self.mode!r} for language {language!r} was retired "
                "with the in-process script runtime: give the route \"mode\": "
                "\"sidecar\" and the \"runtimeId\" of an enabled script runtime, "
                "or remove the routes file to use the built-in routes"
            )
        if self.mode != ROUTE_MODE_SIDECAR:
            raise IndicatorRuntimeRoutesError("route.mode must be sidecar")
        runtime_id = _identifier(self.runtime_id, "route.runtimeId")
        object.__setattr__(self, "language", language)
        object.__setattr__(self, "runtime_id", runtime_id)

    def to_wire(self) -> dict[str, Any]:
        return {
            "language": self.language,
            "mode": self.mode,
            "runtimeId": self.runtime_id,
        }


@dataclass(frozen=True, slots=True)
class IndicatorRuntimeRoutes:
    """Validated runtime routing table with no implicit language fallback."""

    routes: tuple[IndicatorRuntimeRoute, ...]
    source: Path | None = None

    def __post_init__(self) -> None:
        routes = tuple(self.routes)
        if not routes:
            raise IndicatorRuntimeRoutesError("routes must not be empty")
        if len(routes) > MAX_INDICATOR_RUNTIME_ROUTES:
            raise IndicatorRuntimeRoutesError(
                f"routes exceeds {MAX_INDICATOR_RUNTIME_ROUTES} entries"
            )
        if not all(isinstance(route, IndicatorRuntimeRoute) for route in routes):
            raise IndicatorRuntimeRoutesError("routes contains an invalid route")
        languages = [route.language for route in routes]
        if len(set(languages)) != len(languages):
            raise IndicatorRuntimeRoutesError(
                "routes must not contain duplicate languages"
            )
        object.__setattr__(self, "routes", routes)
        if self.source is not None:
            object.__setattr__(
                self,
                "source",
                Path(self.source).expanduser().resolve(strict=False),
            )

    @classmethod
    def first_party_sidecar_default(cls) -> "IndicatorRuntimeRoutes":
        """Phase 8 default: first-party languages are managed plugins."""
        return cls(
            (
                IndicatorRuntimeRoute(
                    "pine",
                    ROUTE_MODE_SIDECAR,
                    "candlescope.pine-compat",
                ),
                IndicatorRuntimeRoute(
                    "python",
                    ROUTE_MODE_SIDECAR,
                    "candlescope.python-indicator",
                ),
            )
        )


    def for_language(self, language: str) -> IndicatorRuntimeRoute:
        normalized = _identifier(language, "language")
        for route in self.routes:
            if route.language == normalized:
                return route
        raise IndicatorRuntimeRoutesError(
            f"no Indicator runtime route is configured for language {normalized!r}"
        )

    def to_wire(self) -> dict[str, Any]:
        return {
            "schemaVersion": INDICATOR_RUNTIME_ROUTES_SCHEMA_VERSION,
            "routes": [route.to_wire() for route in self.routes],
        }


def default_indicator_runtime_routes_path(
    environ: Mapping[str, str] | None = None,
) -> Path:
    """The profile's plugins/ folder: the data directory, else the platform default."""
    env = runtime_environment() if environ is None else environ
    if env.get("CANDLE_DATA_DIR"):
        plugins = Path(env["CANDLE_DATA_DIR"]).expanduser() / "plugins"
    elif os.name == "nt" and env.get("LOCALAPPDATA"):
        plugins = Path(env["LOCALAPPDATA"]) / "CandleScope" / "plugins"
    else:
        xdg_data = env.get("XDG_DATA_HOME")
        base = Path(xdg_data).expanduser() if xdg_data else Path.home() / ".local" / "share"
        plugins = base / "candlescope" / "plugins"
    return plugins / "indicator-runtime-routes.json"


def load_indicator_runtime_routes(
    path: Path,
    *,
    allow_missing: bool = False,
) -> IndicatorRuntimeRoutes:
    route_path = Path(path).expanduser().resolve(strict=False)
    if not route_path.exists():
        if allow_missing:
            return IndicatorRuntimeRoutes.first_party_sidecar_default()
        raise IndicatorRuntimeRoutesError(
            f"Indicator runtime routes file does not exist: {route_path}"
        )
    if not route_path.is_file():
        raise IndicatorRuntimeRoutesError(
            f"Indicator runtime routes path is not a file: {route_path}"
        )
    try:
        size = route_path.stat().st_size
        if size > MAX_INDICATOR_RUNTIME_ROUTES_BYTES:
            raise IndicatorRuntimeRoutesError(
                "Indicator runtime routes file exceeds the 1 MiB limit"
            )
        raw = route_path.read_text(encoding="utf-8")
        data = json.loads(
            raw,
            object_pairs_hook=_unique_json_object,
            parse_constant=_reject_json_constant,
        )
    except IndicatorRuntimeRoutesError:
        raise
    except (OSError, UnicodeError, ValueError, json.JSONDecodeError) as exc:
        raise IndicatorRuntimeRoutesError(
            f"failed to read Indicator runtime routes {route_path}: {exc}"
        ) from exc

    root = _mapping(data, "routes file")
    _only_keys(root, {"schemaVersion", "routes"}, "routes file")
    if root.get("schemaVersion") != INDICATOR_RUNTIME_ROUTES_SCHEMA_VERSION:
        raise IndicatorRuntimeRoutesError("routes file schemaVersion must be 1")
    raw_routes = root.get("routes")
    if isinstance(raw_routes, (str, bytes)) or not isinstance(raw_routes, Sequence):
        raise IndicatorRuntimeRoutesError("routes must be a JSON array")
    # Pyne was refused before these modes were: a file that still routes it gets
    # that refusal, not advice to convert its other routes to sidecar.
    if any(isinstance(item, Mapping) and item.get("language") == "pyne" for item in raw_routes):
        raise IndicatorRuntimeRoutesError("unsupported script language: pyne")

    routes: list[IndicatorRuntimeRoute] = []
    for index, raw_route in enumerate(raw_routes):
        route = _mapping(raw_route, f"routes[{index}]")
        _only_keys(
            route,
            {"language", "mode", "runtimeId"},
            f"routes[{index}]",
        )
        routes.append(
            IndicatorRuntimeRoute(
                language=route.get("language"),
                mode=route.get("mode"),
                runtime_id=route.get("runtimeId"),
            )
        )
    return IndicatorRuntimeRoutes(tuple(routes), source=route_path)


def load_indicator_runtime_routes_from_environment(
    environ: Mapping[str, str] | None = None,
) -> IndicatorRuntimeRoutes:
    env = runtime_environment() if environ is None else environ
    override = env.get(INDICATOR_RUNTIME_ROUTES_ENV)
    if override is not None and not override.strip():
        raise IndicatorRuntimeRoutesError(
            f"{INDICATOR_RUNTIME_ROUTES_ENV} must not be empty"
        )
    path = (
        Path(override).expanduser()
        if override is not None
        else default_indicator_runtime_routes_path(env)
    )
    # Explicit environment/profile routes remain authoritative. Package-owned
    # defaults are used only for a profile that has no route configuration.
    if override is None and not path.exists():
        bundled = env.get(BUNDLED_INDICATOR_RUNTIME_ROUTES_ENV)
        if bundled is not None:
            if not bundled.strip():
                raise IndicatorRuntimeRoutesError(f"{BUNDLED_INDICATOR_RUNTIME_ROUTES_ENV} must not be empty")
            return _load_from(Path(bundled), ROUTE_SOURCE_PACKAGED, allow_missing=False)
    source = ROUTE_SOURCE_PROFILE if override is None else ROUTE_SOURCE_OVERRIDE
    return _load_from(path, source, allow_missing=override is None)


def _load_from(path: Path, source: str, *, allow_missing: bool) -> IndicatorRuntimeRoutes:
    try:
        return load_indicator_runtime_routes(path, allow_missing=allow_missing)
    except IndicatorRuntimeRoutesRetiredModeError as exc:
        # The fix depends on which file it is; the path itself is not shown.
        exc.source = source
        raise


__all__ = [
    "INDICATOR_RUNTIME_ROUTES_ENV",
    "INDICATOR_RUNTIME_ROUTES_SCHEMA_VERSION",
    "IndicatorRuntimeRoute",
    "IndicatorRuntimeRoutes",
    "IndicatorRuntimeRoutesError",
    "IndicatorRuntimeRoutesRetiredModeError",
    "RETIRED_ROUTE_MODES",
    "ROUTE_MODE_SIDECAR",
    "ROUTE_SOURCE_OVERRIDE",
    "ROUTE_SOURCE_PACKAGED",
    "ROUTE_SOURCE_PROFILE",
    "default_indicator_runtime_routes_path",
    "load_indicator_runtime_routes",
    "load_indicator_runtime_routes_from_environment",
]
