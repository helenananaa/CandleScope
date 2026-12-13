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
    """The notice for this install, or None when it never used either feature.

    The Broker state file is written only after the Broker first started, so it
    also catches an install whose switch has since been removed. The Paper state
    file is not used: an agent-control command could write it without Paper ever
    being switched on.
    """

    switches = sorted(name for name in RETIRED_TRADING_ENVS if _switched_on(environ.get(name)))
    broker = platform_root / "live-broker-v1"
    try:
        broker_used = (broker / "broker-state-v1.json").is_file()
    except OSError:
        broker_used = False
    if not switches and not broker_used:
        return None
    paths = [str(broker)] if broker_used else []
    paper = platform_root / "paper-v1"
    try:
        if paper.is_dir():
            paths.append(str(paper))
    except OSError:
        pass
    return {
        "code": RETIRED_TRADING_CODE,
        "message": (
            "Platform v2 Paper trading and the Live Broker are retired and no longer "
            "start. Their state and audit files are kept on disk."
        ),
        "switches": switches,
        "paths": paths,
    }
