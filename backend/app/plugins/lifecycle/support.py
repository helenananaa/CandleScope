"""Read-only facts shared between author checks and the managed desktop."""
import platform
import sys

from candlescope_plugin_sdk.platform_v2 import canonical_sha256
from candlescope_plugin_sdk.unified.composition import LOCK_SCHEMA
from candlescope_plugin_sdk.unified.manifest import (
    CONTRIBUTION_KINDS,
    INDICATOR,
    SCANNER,
    SERIES_EXPORT,
    SERIES_PROVIDER,
)
from candlescope_plugin_sdk.unified.public_api import API, CAPABILITIES, FORMULA, TYPES
from candlescope_plugin_sdk.unified.rolling import OPERATIONS

from app.plugins.security.sandbox import restricted_runtime_profile

from . import restricted_node
from .package_sets import MAX_CHANGES
from .store import ACTIVATED_API_VERSIONS, LifecycleError


def contracts():
    value = {
        "schema": "candlescope.plugin-features/1", "hostApiVersions": sorted(ACTIVATED_API_VERSIONS),
        "protocol": "candlescope.unified-entry/1", "publicApi": API,
        "capabilities": {name: list(versions) for name, versions in CAPABILITIES.items()},
        "contributions": sorted(CONTRIBUTION_KINDS), "optionalServices": ["exact", "stable-range"],
        "window": {"version": 1, "operations": list(OPERATIONS), "maxLength": TYPES["WindowLength"]["range"][1]},
        "program": {"version": 2, "ops": list(FORMULA["arity"]), "maxSteps": TYPES["Instructions"]["list"][-1],
                    "maxLength": TYPES["ProgramLength"]["range"][1], "work": FORMULA["windowWork"]},
        "sets": {"lock": LOCK_SCHEMA, "maxChanges": MAX_CHANGES},
        "node": {"version": restricted_node.NODE_VERSION, "sha256": restricted_node.NODE_SHA256,
                 "contributions": [SERIES_PROVIDER, INDICATOR, SCANNER, SERIES_EXPORT], "permissions": [],
                 "timing": "published", "marketplace": False},
    }
    return {**value, "fingerprint": canonical_sha256(value)}


def support():
    node = restricted_runtime_profile("node-module").to_wire()
    node.update(version=restricted_node.NODE_VERSION, source=restricted_node.resolve_host()[0])
    try:
        restricted_node.verify_executable()
    except LifecycleError as exc:
        node.update(binaryVerified=False, reason=str(exc))
    else:
        node.update(binaryVerified=True, reason=None)
    py = restricted_runtime_profile("python-module").to_wire()
    py.update(version=platform.python_version())
    return {"platform": sys.platform, "architecture": platform.machine(), "contracts": contracts(),
            "runtimes": {"python-module": py, "node-module": node}, "executionTested": False}
