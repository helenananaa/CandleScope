"""Pure series identity and execution-clock checks. No transport, database or plugin state."""
from __future__ import annotations


from candlescope_plugin_sdk.unified.alignment import InputError, visible_at

__all__ = ["InputError", "market_asset", "visible_at"]


def market_asset(config: dict, market: dict) -> str:
    if not isinstance(market, dict) or set(market) != {"exchange", "marketType", "symbol"}:
        raise InputError("INVALID_MARKET")
    if not all(isinstance(item, str) and 1 <= len(item) <= 80 for item in market.values()):
        raise InputError("INVALID_MARKET")
    for binding in config["bindings"]:
        if all(binding[key] == value for key, value in market.items()):
            return binding["asset"]
    raise InputError("NO_COVERAGE")
