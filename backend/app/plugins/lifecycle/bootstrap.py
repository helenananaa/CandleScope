"""Application composition hooks for the unified owner; legacy migration is separate."""

from __future__ import annotations

import os
import platform
import re
import sys

from app.plugins.security.errors import PlatformSecurityError
from app.plugins.security.management import LocalManagementGuard

from .pine import bind_strategy_runtime
from .runtime import UnifiedRuntime
from .publisher_preview import preview_authority
from .script_runtime import bundled_scripts
from .store import PackageStore


def prepare_unified(app, *, store=None):
    from pathlib import Path

    if store is None:
        from app.plugins.center.bootstrap import default_platform_root

        configured = os.environ.get("CANDLESCOPE_PLUGIN_PLATFORM_V2_ROOT")
        root = Path(configured) if configured else default_platform_root(os.environ)
        store = PackageStore(root / "unified", local_publishers=preview_authority(os.environ, root))
    safe = (
        os.environ.get("CANDLESCOPE_EXTENSIONS_SAFE_MODE") == "1"
        or os.environ.get("CANDLESCOPE_PLUGIN_PLATFORM_V2_ENABLED", "1") == "0"
    )
    app.state.unified_management_guard = None
    session = os.environ.get("CANDLESCOPE_DESKTOP_PLUGIN_SESSION")
    csrf = os.environ.get("CANDLESCOPE_DESKTOP_PLUGIN_CSRF")
    if (
        session
        and csrf
        and os.environ.get("CANDLESCOPE_PLUGIN_PLATFORM_V2_ENABLED", "1") != "0"
    ):
        origins = os.environ.get(
            "CANDLESCOPE_PLUGIN_PLATFORM_V2_MANAGEMENT_ORIGINS",
            "http://127.0.0.1:15173",
        )
        app.state.unified_management_guard = LocalManagementGuard(
            (origin.strip() for origin in origins.split(",") if origin.strip()),
            session_token=session,
            csrf_token=csrf,
        )
    # The desktop only supplies the separate decision credential to its own
    # preview backend. Do not propagate it to any subsequently spawned worker.
    key = os.environ.pop("CANDLESCOPE_DESKTOP_EXERCISE_KEY", "")
    qualified = (not safe and session and csrf and key not in (session, csrf)
                 and sys.platform == "win32" and platform.machine().lower() in {"amd64", "x86_64"}
                 and re.fullmatch("[0-9a-f]{64}", key) and getattr(store, "local_publishers", None))
    app.state.unified_plugin_runtime = UnifiedRuntime(
        app, store, safe_mode=safe, practice_key=key if qualified else None,
    )
    app.state.unified_plugin_runtime.script_host_disabled = os.environ.get(
        "CANDLESCOPE_PLUGIN_HOST_ENABLED", "1"
    ).lower() in {"0", "false", "off"}
    bind_strategy_runtime(app.state.unified_plugin_runtime, required=True)


async def activate_unified(app):
    runtime = getattr(app.state, "unified_plugin_runtime", None)
    if runtime:
        try:
            await runtime.start()
        except Exception as exc:  # noqa: BLE001 -- a plugin must not prevent recovery startup
            await runtime.stop()
            runtime.errors["runtime"] = str(exc)


async def prepare_unified_startup(app):
    runtime = getattr(app.state, "unified_plugin_runtime", None)
    if not runtime:
        return
    target = os.environ.get("CANDLESCOPE_DISABLE_UNIFIED_PLUGIN")
    try:
        await runtime.prepare_startup(
            recovery_target=target, bundled=bundled_scripts(os.environ)
        )
    except (OSError, ValueError, PlatformSecurityError) as exc:
        await runtime.stop()
        runtime.safe_mode = True
        runtime.errors["recovery" if target is not None else "runtime"] = str(exc)


async def stop_unified(app):
    runtime = getattr(app.state, "unified_plugin_runtime", None)
    if runtime:
        await runtime.stop()
