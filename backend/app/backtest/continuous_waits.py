"""Why a forward run waits: its external model can't be called yet, or no slot is free.

A waiting run is PAUSED with one of these codes as its error, so an older CandleScope
reads it as a paused run that can be resumed. It continues by itself. A run the user
paused has no code and stays paused.
"""
from __future__ import annotations

from collections.abc import Mapping

CONNECTIONS_OFF = "EXTERNAL_PROVIDER_DISABLED"
MODEL_NOT_CONNECTED = "EXTERNAL_CONNECTION"
NO_FREE_SLOT = "CONTINUOUS_CAPACITY"
# Not a wait: the connection can never serve the run again.
CONNECTION_REVOKED = "EXTERNAL_CONNECTION_REVOKED"

WAITING_CODES = (CONNECTIONS_OFF, MODEL_NOT_CONNECTED, NO_FREE_SLOT)
MODEL_CODES = frozenset({CONNECTIONS_OFF, MODEL_NOT_CONNECTED})
MESSAGES = {
    CONNECTIONS_OFF: "External model connections are off. Turn them on in Markets → Settings → AI MCP, "
                     "then restart CandleScope. The run continues once its model program connects.",
    MODEL_NOT_CONNECTED: "The model program is not connected. The run continues once it connects.",
    NO_FREE_SLOT: "The limit of forward runs at the same time is reached. "
                  "The run continues by itself when another one stops.",
    CONNECTION_REVOKED: "The model's connection was revoked, so this run ended.",
}


def waiting_error(code: str) -> dict[str, str]:
    return {"code": code, "message": MESSAGES[code]}


def failed_error(failure: BaseException) -> dict[str, str]:
    return {"code": str(getattr(failure, "code", "CONTINUOUS_START_FAILED"))[:64], "message": str(failure)[:256]}


def waiting_code(row: Mapping[str, object]) -> str | None:
    """The code of a run or preparation that waits; None when the user paused it or it doesn't wait."""
    error = row["error"]
    code = error.get("code") if isinstance(error, Mapping) else None
    return code if row["phase"] == "PAUSED" and code in WAITING_CODES else None
