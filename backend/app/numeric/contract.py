"""Pure series identity and execution-clock checks. No transport, database or plugin state."""
from __future__ import annotations


class InputError(ValueError):
    """Stable domain reason. Never include a provider payload."""


def visible_at(decision_ms: int, revealed_ms: int) -> int:
    if not all(type(t) is int and 0 <= t <= 2**53 - 1 for t in (decision_ms, revealed_ms)):
        raise InputError("INVALID_INPUT")
    return min(decision_ms, revealed_ms)


def market_asset(config: dict, market: dict) -> str:
    if not isinstance(market, dict) or set(market) != {"exchange", "marketType", "symbol"}:
        raise InputError("INVALID_MARKET")
    if not all(isinstance(item, str) and 1 <= len(item) <= 80 for item in market.values()):
        raise InputError("INVALID_MARKET")
    for binding in config["bindings"]:
        if all(binding[key] == value for key, value in market.items()):
            return binding["asset"]
    raise InputError("NO_COVERAGE")
