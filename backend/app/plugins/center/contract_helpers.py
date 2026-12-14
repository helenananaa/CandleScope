"""Validation helpers shared by the plugin core and provider contracts."""

from __future__ import annotations

from typing import Any

from .errors import core_error


def _fail(message: str, *, plugin_id: str, contribution_id: str) -> None:
    raise core_error(
        "PLUGIN_CORE_CONTRIBUTION_INVALID",
        message,
        plugin_id=plugin_id,
        details={"contributionId": contribution_id},
    )


def _exact_keys(
    value: dict[str, Any],
    *,
    allowed: set[str] | frozenset[str],
    required: set[str] | frozenset[str] = frozenset(),
    label: str,
    plugin_id: str,
    contribution_id: str,
) -> None:
    missing = sorted(set(required) - set(value))
    unknown = sorted(set(value) - set(allowed))
    if missing or unknown:
        _fail(
            f"{label} has an invalid shape"
            + (f"; missing={missing}" if missing else "")
            + (f"; unknown={unknown}" if unknown else ""),
            plugin_id=plugin_id,
            contribution_id=contribution_id,
        )


def _bounded_int(
    value: Any,
    *,
    minimum: int,
    maximum: int,
    label: str,
    plugin_id: str,
    contribution_id: str,
) -> int:
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or not minimum <= value <= maximum
    ):
        _fail(
            f"{label} must be an integer from {minimum} to {maximum}",
            plugin_id=plugin_id,
            contribution_id=contribution_id,
        )
    return value
