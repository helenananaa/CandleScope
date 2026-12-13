"""The plugin center's owner and HTTP API, without eager product-root imports.

Platform v2 no longer installs or runs packages (ADR-PLUGIN-001 P4): what is
left lists a retired v2 install read-only and owns the signed marketplace that
migrates it to a unified package.
"""

from __future__ import annotations

from importlib import import_module
from typing import Any

__all__ = [
    "CorePluginError",
    "DisabledCorePluginPlatform",
    "PluginCenter",
    "build_plugin_center_from_environment",
    "build_management_guard_from_environment",
    "create_core_plugin_router",
]

_EXPORTS = {
    "CorePluginError": (".errors", "CorePluginError"),
    "DisabledCorePluginPlatform": (".disabled", "DisabledCorePluginPlatform"),
    "PluginCenter": (".center", "PluginCenter"),
    "build_plugin_center_from_environment": (
        ".bootstrap",
        "build_plugin_center_from_environment",
    ),
    "build_management_guard_from_environment": (
        ".bootstrap",
        "build_management_guard_from_environment",
    ),
    "create_core_plugin_router": (".api", "create_core_plugin_router"),
}


def __getattr__(name: str) -> Any:
    target = _EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attribute = target
    value = getattr(import_module(module_name, __name__), attribute)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted({*globals(), *__all__})
