"""Tell installs that used the retired Platform v2 Paper or Live Broker features.

ADR-PLUGIN-001 Q2 retired both. Nothing starts them any more; their state and
audit files stay where they were. This module only looks: it reads the old
switches and checks whether the Broker ever wrote its state, and never writes.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

PAPER_TRADING_ENV = "CANDLESCOPE_PLUGIN_PLATFORM_V2_PAPER_TRADING_ENABLED"
LIVE_BROKER_FOUNDATION_ENV = (
    "CANDLESCOPE_PLUGIN_PLATFORM_V2_LIVE_BROKER_FOUNDATION_ENABLED"
)
LIVE_ACCOUNT_READONLY_ENV = "CANDLESCOPE_PLUGIN_PLATFORM_V2_LIVE_ACCOUNT_READONLY_ENABLED"
LIVE_RECONCILIATION_SHADOW_ENV = (
    "CANDLESCOPE_PLUGIN_PLATFORM_V2_LIVE_RECONCILIATION_SHADOW_ENABLED"
)
LIVE_NATIVE_CONTROL_ENV = "CANDLESCOPE_PLUGIN_PLATFORM_V2_LIVE_NATIVE_CONTROL_ENABLED"
LIVE_TESTNET_EXECUTION_ENV = (
    "CANDLESCOPE_PLUGIN_PLATFORM_V2_LIVE_TESTNET_EXECUTION_ENABLED"
)
RETIRED_TRADING_ENVS = (
    PAPER_TRADING_ENV,
    LIVE_BROKER_FOUNDATION_ENV,
    LIVE_ACCOUNT_READONLY_ENV,
    LIVE_RECONCILIATION_SHADOW_ENV,
    LIVE_NATIVE_CONTROL_ENV,
    LIVE_TESTNET_EXECUTION_ENV,
)
RETIRED_TRADING_CODE = "PLUGIN_TRADING_FOUNDATION_RETIRED"


def _switched_on(value: str | None) -> bool:
    # The old bootstrap refused anything else; a value it would have refused
    # never started the feature, so it is not reported either.
    return value is not None and value.strip().lower() in {"1", "true", "yes", "on"}


def retired_trading_notice(
    environ: Mapping[str, str], platform_root: Path
) -> dict[str, Any] | None:
    """The public notice for this install, or None when it never used either feature.

    The Broker state file is written only after the Broker first started, so it
    also catches an install whose switch has since been removed. The Paper state
    file alone is not used: an agent-control command could write it without Paper
    ever being switched on.

    ``paths`` are relative to the platform root, because the catalog that carries
    the notice is public; ``retired_trading_log_line`` names the full folders.
    """

    switches = sorted(name for name in RETIRED_TRADING_ENVS if _switched_on(environ.get(name)))
    broker_used = _exists(platform_root / "live-broker-v1" / "broker-state-v1.json", file=True)
    if not switches and not broker_used:
        return None
    paths = ["live-broker-v1"] if broker_used else []
    if _exists(platform_root / "paper-v1", file=False):
        paths.append("paper-v1")
        # Paper wrote its order events to the platform's shared audit log, not to paper-v1.
        if _exists(platform_root / "audit-v2" / "events", file=False):
            paths.append("audit-v2/events")
    return {
        "code": RETIRED_TRADING_CODE,
        "message": (
            "Platform v2 Paper trading and the Live Broker are retired and no longer "
            "start. Their state and audit files are kept on disk."
        ),
        "switches": switches,
        "paths": paths,
    }


def retired_trading_log_line(notice: Mapping[str, Any], platform_root: Path) -> str:
    """The startup log line, with the full folders the public notice leaves out."""

    kept = ", ".join(str(platform_root / item) for item in notice["paths"]) or "nothing on disk"
    switches = ", ".join(notice["switches"]) or "none"
    return f"{notice['code']}: {notice['message']} Kept: {kept}. Switches still set: {switches}."


def _exists(path: Path, *, file: bool) -> bool:
    try:
        return path.is_file() if file else path.is_dir()
    except OSError:
        return False
