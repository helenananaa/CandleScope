"""The CCXT connector's compatibility contract (ADR-DATA-002 §7.3, D6c).

CCXT runs inside the host process as one connector with two contributions:
public market data (``CcxtProvider``) and read-only accounts
(``app.readonly_accounts``). It still ships with the application. The host
declares here which connector builds it accepts, checks the installed build once
per process, and every CCXT entry point asks this module before using CCXT.

A build outside the contract is refused: the CCXT venues are not registered and
account sync refuses to connect, while the rest of the backend starts. Nothing
falls back to plain CCXT or to the retired native venue clients.

Packaging still pins one exact wheel (``backend/ccxt-fork.lock.json``,
``scripts/verify_ccxt_runtime.py``). Runtime accepts a range, so a rebuilt fork
of a newer CCXT patch release with the same K-line contract loads; diagnostics
then show that it is not the qualified build, and qualification evidence, which
is bound to an exact version, stops applying.
"""

from __future__ import annotations

import importlib.resources
import json
import logging
import re
import threading
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType
from typing import Any

logger = logging.getLogger("exchanges.ccxt.connector")

CONNECTOR_ID = "ccxt"

# The build the release lock pins and the retained qualifications were recorded
# with. ``SUPPORTED_CCXT_VERSION`` in ``binance_usdm`` is this value.
QUALIFIED_VERSION = "4.5.60"
MINIMUM_VERSION = (4, 5, 60)
VERSION_BELOW = (4, 6, 0)
ACCEPTED_RANGE = ">=4.5.60,<4.6"

# K-line payload schemas the fork emits (``fork_kline`` parses them).
USDM_KLINE_SCHEMA = "candlescope.binance.usdm.kline.v1"
SPOT_KLINE_SCHEMA = "candlescope.binance.spot.kline.v1"
OKX_KLINE_SCHEMA = "candlescope.okx.kline.v1"
KLINE_SCHEMAS = frozenset({USDM_KLINE_SCHEMA, SPOT_KLINE_SCHEMA, OKX_KLINE_SCHEMA})

# The contract each fork client class must declare through
# ``candlescope_kline_contract()``. Binance spot clients declare the USD-M
# contract id; their payloads carry the spot schema.
REQUIRED_KLINE_CONTRACTS: Mapping[str, str] = {
    "binance": USDM_KLINE_SCHEMA,
    "binanceusdm": USDM_KLINE_SCHEMA,
    "okx": OKX_KLINE_SCHEMA,
}
_COMMON_FORK_METHODS = ("candlescope_kline_contract", "fetch_candlescope_klines")
REQUIRED_FORK_METHODS: Mapping[str, tuple[str, ...]] = {
    "binance": (*_COMMON_FORK_METHODS, "parse_candlescope_ws_kline"),
    "binanceusdm": (*_COMMON_FORK_METHODS, "parse_candlescope_ws_kline"),
    "okx": (*_COMMON_FORK_METHODS, "parse_candlescope_ws_klines"),
}

LOCK_PATH = Path(__file__).resolve().parents[3] / "ccxt-fork.lock.json"
BUILD_RESOURCE = "candlescope_build.json"

_VERSION = re.compile(r"(\d+)\.(\d+)\.(\d+)")


class CcxtCompatibilityError(RuntimeError):
    """Raised when the installed CCXT build is outside the connector contract."""


@dataclass(frozen=True)
class ConnectorStatus:
    """What the installed CCXT build is and whether the host accepts it."""

    version: str | None
    source_commit: str | None
    kline_contracts: Mapping[str, str] = field(default_factory=dict)
    qualified: bool = False
    problems: tuple[str, ...] = ()
    connector_id: str = CONNECTOR_ID
    accepted: str = ACCEPTED_RANGE
    qualified_version: str = QUALIFIED_VERSION

    @property
    def compatible(self) -> bool:
        return not self.problems

    def to_dict(self) -> dict[str, Any]:
        return {
            "connector_id": self.connector_id,
            "status": "loaded" if self.compatible else "refused",
            "version": self.version,
            "source_commit": self.source_commit,
            "accepted": self.accepted,
            "qualified_version": self.qualified_version,
            "qualified": self.qualified,
            "kline_contracts": dict(self.kline_contracts),
            "problems": list(self.problems),
        }


def parse_version(value: object) -> tuple[int, int, int] | None:
    match = _VERSION.fullmatch(str(value or "").strip())
    if match is None:
        return None
    return tuple(int(part) for part in match.groups())  # type: ignore[return-value]


def version_accepted(value: object) -> bool:
    parsed = parse_version(value)
    return parsed is not None and MINIMUM_VERSION <= parsed < VERSION_BELOW


def _read_lock(path: Path) -> dict[str, Any] | None:
    try:
        lock = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return lock if isinstance(lock, dict) else None


def _read_build(module: ModuleType) -> dict[str, Any] | None:
    try:
        build = json.loads(
            importlib.resources.files(module).joinpath(BUILD_RESOURCE).read_text(encoding="utf-8")
        )
    except (FileNotFoundError, ModuleNotFoundError, OSError, TypeError, ValueError):
        return None
    return build if isinstance(build, dict) else None


def inspect_connector(
    ccxt_module: ModuleType | None = None,
    *,
    lock_path: Path | None = None,
) -> ConnectorStatus:
    """Check the installed CCXT against the contract; never raises."""

    if ccxt_module is None:
        try:
            import ccxt as ccxt_module  # noqa: PLC0415 - the one place the host probes CCXT
        except Exception as exc:  # pragma: no cover - depends on the environment
            return ConnectorStatus(
                version=None,
                source_commit=None,
                problems=(f"ccxt cannot be imported: {type(exc).__name__}",),
            )
    version = getattr(ccxt_module, "__version__", None)
    version = str(version) if version is not None else None
    problems: list[str] = []
    if not version_accepted(version):
        problems.append(f"ccxt {version or 'without a version'} is outside {ACCEPTED_RANGE}")

    build = _read_build(ccxt_module)
    source_commit = None
    if build is None:
        problems.append("the CandleScope fork build record is missing (plain CCXT)")
    else:
        source_commit = build.get("source_commit") if isinstance(build.get("source_commit"), str) else None
        if not source_commit:
            problems.append("the fork build record names no source commit")
        if build.get("upstream_version") != version:
            problems.append(
                f"the fork build record is for ccxt {build.get('upstream_version')}, not {version}"
            )
        if build.get("schema") != USDM_KLINE_SCHEMA:
            problems.append(f"the fork build record declares schema {build.get('schema')!r}")

    contracts: dict[str, str] = {}
    for exchange_id, schema in REQUIRED_KLINE_CONTRACTS.items():
        exchange_class = getattr(ccxt_module, exchange_id, None)
        missing = [
            name for name in REQUIRED_FORK_METHODS[exchange_id]
            if not callable(getattr(exchange_class, name, None))
        ]
        if exchange_class is None or missing:
            problems.append(f"{exchange_id} lacks the fork K-line API ({', '.join(missing) or 'class'})")
            continue
        try:
            contract = exchange_class().candlescope_kline_contract()
        except Exception as exc:
            problems.append(f"{exchange_id} K-line contract failed: {type(exc).__name__}")
            continue
        declared = contract.get("schema") if isinstance(contract, dict) else None
        if isinstance(declared, str):
            contracts[exchange_id] = declared
        if declared != schema:
            problems.append(f"{exchange_id} declares K-line schema {declared!r}, not {schema!r}")
        if not isinstance(contract, dict) or contract.get("upstream") != version:
            upstream = contract.get("upstream") if isinstance(contract, dict) else None
            problems.append(f"{exchange_id} K-line contract is for ccxt {upstream}, not {version}")

    lock = _read_lock(LOCK_PATH if lock_path is None else lock_path)
    qualified = bool(
        not problems
        and lock is not None
        and lock.get("upstream_version") == version
        and lock.get("source_commit") == source_commit
    )
    return ConnectorStatus(
        version=version,
        source_commit=source_commit,
        kline_contracts=contracts,
        qualified=qualified,
        problems=tuple(problems),
    )


_status_lock = threading.Lock()
_status: ConnectorStatus | None = None


def connector_status() -> ConnectorStatus:
    """The installed connector's status, checked once per process."""

    global _status
    if _status is None:
        with _status_lock:
            if _status is None:
                status = inspect_connector()
                if status.compatible:
                    if not status.qualified:
                        logger.warning(
                            "CCXT connector %s (fork %s) is accepted but is not the qualified build %s",
                            status.version, (status.source_commit or "")[:12], QUALIFIED_VERSION,
                        )
                else:
                    logger.error(
                        "CCXT connector refused; CCXT exchanges are not loaded: %s",
                        "; ".join(status.problems),
                    )
                _status = status
    return _status


def reset_connector_status() -> None:
    """Forget the cached status (tests that swap the CCXT build)."""

    global _status
    with _status_lock:
        _status = None


def require_compatible_connector() -> ConnectorStatus:
    """Return the status, or raise when the host refuses the installed build."""

    status = connector_status()
    if not status.compatible:
        raise CcxtCompatibilityError(
            f"CCXT connector refused (accepts {ACCEPTED_RANGE} with the CandleScope "
            f"K-line contract): {'; '.join(status.problems)}"
        )
    return status


def installed_version() -> str:
    """The installed CCXT version once accepted (catalog and evidence keys)."""

    return str(require_compatible_connector().version)


__all__ = [
    "ACCEPTED_RANGE",
    "CONNECTOR_ID",
    "CcxtCompatibilityError",
    "ConnectorStatus",
    "KLINE_SCHEMAS",
    "LOCK_PATH",
    "OKX_KLINE_SCHEMA",
    "QUALIFIED_VERSION",
    "REQUIRED_KLINE_CONTRACTS",
    "SPOT_KLINE_SCHEMA",
    "USDM_KLINE_SCHEMA",
    "connector_status",
    "inspect_connector",
    "installed_version",
    "parse_version",
    "require_compatible_connector",
    "reset_connector_status",
    "version_accepted",
]
