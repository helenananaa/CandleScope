"""Tell installs that used the retired Platform v2 Paper or Live Broker features.

ADR-PLUGIN-001 Q2 retired both. Nothing starts them any more; their state and
audit files stay where they were. This module only looks: it reads the old
switches and checks whether the Broker ever wrote its state, and never writes.
"""

from __future__ import annotations

import json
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
# Paper state larger than this certainly holds accounts, so it is not read.
MAX_PAPER_STATE_BYTES = 64 * 1024 * 1024


def _switched_on(value: str | None) -> bool:
    # The old bootstrap refused anything else; a value it would have refused
    # never started the feature, so it is not reported either.
    return value is not None and value.strip().lower() in {"1", "true", "yes", "on"}


def retired_trading_notice(
    environ: Mapping[str, str], platform_root: Path | None
) -> dict[str, Any] | None:
    """The public notice for this install, or None when it never used either feature.

    Evidence of use is a retired switch that is still set, Broker state (written
    only after the Broker first started), or Paper state that holds accounts
    (only a started Paper runtime adds them; the old kill-switch command could
    write the file with none). ``platform_root`` is None when the folder could
    not be worked out; then only the switches are checked.

    ``paths`` are relative to the platform root, because the catalog that carries
    the notice is public; ``retired_trading_log_line`` names the full folders.
    """

    switches = sorted(name for name in RETIRED_TRADING_ENVS if _switched_on(environ.get(name)))
    broker_used = platform_root is not None and _exists(
        platform_root / "live-broker-v1" / "broker-state-v1.json", file=True
    )
    paper_used = platform_root is not None and _paper_has_accounts(
        platform_root / "paper-v1" / "paper-state-v1.json"
    )
    if not switches and not broker_used and not paper_used:
        return None
    paths = ["live-broker-v1"] if broker_used else []
    if platform_root is not None and _exists(platform_root / "paper-v1", file=False):
        paths.append("paper-v1")
    # Paper orders and the Live control changes were audited in the platform's
    # shared log, not in their own folders.
    if platform_root is not None and _exists(platform_root / "audit-v2" / "events", file=False):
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


def retired_trading_log_line(notice: Mapping[str, Any], platform_root: Path | None) -> str:
    """The startup log line, with the full folders the public notice leaves out."""

    if platform_root is None:
        kept = "the plugin platform folder could not be worked out"
    else:
        kept = ", ".join(str(platform_root / item) for item in notice["paths"]) or "nothing on disk"
    switches = ", ".join(notice["switches"]) or "none"
    return f"{notice['code']}: {notice['message']} Kept: {kept}. Switches still set: {switches}."


def _exists(path: Path, *, file: bool) -> bool:
    try:
        return path.is_file() if file else path.is_dir()
    except OSError:
        return False


def _paper_has_accounts(path: Path) -> bool:
    try:
        if not path.is_file():
            return False
        if path.stat().st_size > MAX_PAPER_STATE_BYTES:
            return True
        value = json.loads(path.read_bytes())
    except (OSError, ValueError, RecursionError):
        # Unreadable or damaged state (deep nesting included) is not evidence either
        # way; the file stays as it is.
        return False
    accounts = value.get("accounts") if isinstance(value, dict) else None
    return isinstance(accounts, dict) and bool(accounts)
