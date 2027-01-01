"""Environment bootstrap for the plugin center (ADR-PLUGIN-001 P4).

Platform v2 no longer runs: the product builds ``PluginCenter``, which lists what
a v2 install left read-only and owns the signed marketplace, and a management
guard that does not depend on it. The v2 trust, startup-allowlist, Runtime
Registry and trust-UX switches belonged to running v2 packages and are ignored.
"""

from __future__ import annotations

from app.core.config import runtime_environment
from app.core.version import APP_VERSION

import logging
import os
from collections.abc import Mapping
from pathlib import Path

from app.plugins.security.management import LocalManagementGuard
from app.plugins.trust import PluginTrust
from app.plugins.marketplace import (
    MarketplaceError,
    MarketplaceRoot,
    load_marketplace_roots_bytes,
)

from app.plugins.lifecycle.retired_trading import (
    LIVE_ACCOUNT_READONLY_ENV,
    LIVE_BROKER_FOUNDATION_ENV,
    LIVE_NATIVE_CONTROL_ENV,
    LIVE_RECONCILIATION_SHADOW_ENV,
    LIVE_TESTNET_EXECUTION_ENV,
    PAPER_TRADING_ENV,
    retired_trading_log_line,
    retired_trading_notice,
)

from .center import PluginCenter
from .disabled import DisabledCorePluginPlatform
from .errors import core_error

logger = logging.getLogger(__name__)


PLUGIN_PLATFORM_V2_ENABLED_ENV = "CANDLESCOPE_PLUGIN_PLATFORM_V2_ENABLED"
PLUGIN_PLATFORM_V2_ROOT_ENV = "CANDLESCOPE_PLUGIN_PLATFORM_V2_ROOT"
PLUGIN_PLATFORM_V2_TRUST_ENV = "CANDLESCOPE_PLUGIN_PLATFORM_V2_TRUST"
PLUGIN_PLATFORM_V2_MANAGEMENT_ORIGINS_ENV = (
    "CANDLESCOPE_PLUGIN_PLATFORM_V2_MANAGEMENT_ORIGINS"
)
PLUGIN_PLATFORM_V2_STARTUP_ALLOWLIST_ENV = (
    "CANDLESCOPE_PLUGIN_PLATFORM_V2_STARTUP_ALLOWLIST"
)
# Q2 retired Paper and the Live Broker; the switch names stay readable for the
# startup notice and for the historical phase contracts that list them.
PLUGIN_PLATFORM_V2_PAPER_TRADING_ENV = PAPER_TRADING_ENV
PLUGIN_PLATFORM_V2_LIVE_BROKER_FOUNDATION_ENV = LIVE_BROKER_FOUNDATION_ENV
PLUGIN_PLATFORM_V2_LIVE_ACCOUNT_READONLY_ENV = LIVE_ACCOUNT_READONLY_ENV
PLUGIN_PLATFORM_V2_LIVE_RECONCILIATION_SHADOW_ENV = LIVE_RECONCILIATION_SHADOW_ENV
PLUGIN_PLATFORM_V2_LIVE_NATIVE_CONTROL_ENV = LIVE_NATIVE_CONTROL_ENV
PLUGIN_PLATFORM_V2_LIVE_TESTNET_EXECUTION_ENV = LIVE_TESTNET_EXECUTION_ENV
PLUGIN_PLATFORM_V2_MARKETPLACE_ENV = (
    "CANDLESCOPE_PLUGIN_PLATFORM_V2_MARKETPLACE_ENABLED"
)
PLUGIN_PLATFORM_V2_MARKETPLACE_ROOTS_ENV = (
    "CANDLESCOPE_PLUGIN_PLATFORM_V2_MARKETPLACE_ROOTS"
)
DEFAULT_MARKETPLACE_ROOTS = (
    Path(__file__).resolve().parents[2] / "official-marketplace-roots.json"
)


def _environment_bool(environ: Mapping[str, str], name: str, *, default: bool) -> bool:
    raw = environ.get(name)
    if raw is None:
        return default
    normalized = raw.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise core_error(
        "PLUGIN_CORE_ENVIRONMENT_INVALID",
        f"{name} must be one of 1/0, true/false, yes/no, or on/off",
    )


def retired_trading_notices_from_environment(
    environ: Mapping[str, str] | None = None,
) -> tuple[dict, ...]:
    """The retired-trading notice for this install; reads a few files, writes none.

    Startup runs it off the event loop: the data folder can sit on a slow share.
    """

    env = runtime_environment() if environ is None else environ
    configured = env.get(PLUGIN_PLATFORM_V2_ROOT_ENV)
    try:
        root: Path | None = (
            Path(configured).expanduser()
            if configured is not None and configured.strip()
            else default_platform_root(env)
        ).resolve()
    except (OSError, RuntimeError, ValueError):
        # Only a look for old files: a root that cannot be worked out (say, a removed
        # account's ~user) must not stop a platform that is switched off from starting.
        root = None
    notice = retired_trading_notice(env, root)
    if notice is None:
        return ()
    logger.warning("[startup] %s", retired_trading_log_line(notice, root))
    return (notice,)


def default_platform_root(environ: Mapping[str, str]) -> Path:
    if os.name == "nt" and environ.get("LOCALAPPDATA"):
        return Path(environ["LOCALAPPDATA"]) / "CandleScope" / "plugin-platform-v2"
    home = environ.get("HOME") or str(Path.home())
    return Path(home) / ".candlescope" / "plugin-platform-v2"


def marketplace_roots_from_environment(
    environ: Mapping[str, str],
) -> tuple[MarketplaceRoot, ...]:
    configured = environ.get(PLUGIN_PLATFORM_V2_MARKETPLACE_ROOTS_ENV)
    if configured is not None and not configured.strip():
        raise core_error(
            "PLUGIN_CORE_ENVIRONMENT_INVALID",
            f"{PLUGIN_PLATFORM_V2_MARKETPLACE_ROOTS_ENV} must not be empty",
        )
    path = (
        Path(configured).expanduser().resolve(strict=False)
        if configured is not None
        else DEFAULT_MARKETPLACE_ROOTS
    )
    try:
        if path.is_symlink() or not path.is_file():
            raise MarketplaceError(
                "PLUGIN_MARKETPLACE_ROOTS_INVALID",
                "marketplace roots must be a regular file",
            )
        roots = load_marketplace_roots_bytes(path.read_bytes())
        if roots:
            policy = PluginTrust.load()
            for root in roots:
                if root.key_id not in policy.market_keys or root.key_id in policy.revoked_keys:
                    raise MarketplaceError(
                        "PLUGIN_MARKETPLACE_ROOTS_INVALID",
                        "marketplace root is not an active host authority",
                    )
        return roots
    except (OSError, MarketplaceError, ValueError) as exc:
        raise core_error(
            "PLUGIN_CORE_MARKETPLACE_ROOTS_INVALID",
            "build-pinned marketplace roots could not be loaded",
            details={"errorType": type(exc).__name__},
        ) from exc


def build_plugin_center_from_environment(
    *,
    host_version: str,
    environ: Mapping[str, str] | None = None,
    notices: tuple[dict, ...] | None = None,
) -> PluginCenter | DisabledCorePluginPlatform:
    env = runtime_environment() if environ is None else environ
    # An install that turned Platform v2 off after using Paper or the Broker is
    # told too, so the notice comes first.
    if notices is None:
        notices = retired_trading_notices_from_environment(env)
    if not _environment_bool(env, PLUGIN_PLATFORM_V2_ENABLED_ENV, default=True):
        return DisabledCorePluginPlatform(notices=notices)
    root_value = env.get(PLUGIN_PLATFORM_V2_ROOT_ENV)
    if root_value is not None and not root_value.strip():
        raise core_error(
            "PLUGIN_CORE_ENVIRONMENT_INVALID",
            f"{PLUGIN_PLATFORM_V2_ROOT_ENV} must not be empty",
        )
    root = (
        Path(root_value).expanduser()
        if root_value is not None
        else default_platform_root(env)
    )
    return PluginCenter(
        root=root,
        host_version=host_version,
        marketplace_enabled=_environment_bool(
            env,
            PLUGIN_PLATFORM_V2_MARKETPLACE_ENV,
            default=False,
        ),
        marketplace_roots=marketplace_roots_from_environment(env),
        marketplace_switchable=PLUGIN_PLATFORM_V2_MARKETPLACE_ENV not in env,
        marketplace_host_version=APP_VERSION,
        notices=notices,
    )


def build_management_guard_from_environment(
    *,
    environ: Mapping[str, str] | None = None,
) -> LocalManagementGuard:
    """The guard on every plugin, data-source and account management route.

    Built on its own: switching the retired Platform v2 off must not take the
    management of unified plugins, data sources or read-only accounts with it.
    """

    env = runtime_environment() if environ is None else environ
    raw = env.get(
        PLUGIN_PLATFORM_V2_MANAGEMENT_ORIGINS_ENV,
        "http://127.0.0.1:15173",
    )
    origins = tuple(item.strip() for item in raw.split(",") if item.strip())
    if not origins:
        raise core_error(
            "PLUGIN_CORE_ENVIRONMENT_INVALID",
            "at least one exact loopback management origin is required",
        )
    return LocalManagementGuard(
        origins,
        session_token=env.get("CANDLESCOPE_DESKTOP_PLUGIN_SESSION"),
        csrf_token=env.get("CANDLESCOPE_DESKTOP_PLUGIN_CSRF"),
    )
