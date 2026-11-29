from __future__ import annotations

from app.data_engine.series_identity import KlineSeriesIdentity
from app.data_engine.bar_basis import native_bar_spec
from app.data_engine.interval_policy import parse_interval_spec


def default_history_declined(*, exchange: str, market_type: str) -> bool:
    """Whether the exchange's plugin never serves its default series for this market.

    A contract v2 provider market with its own identity (ADR-DATA-002 D6a)
    refuses requests for the exchange's default (crypto) series, so repairing
    one could never succeed. Plugins without the hook serve their default.
    """
    from .registry import get_exchange_registry

    try:
        plugin = get_exchange_registry().get_plugin(exchange)
    except KeyError:
        return False
    serves = getattr(plugin, "serves_default_history_identity", None)
    if not callable(serves):
        return False
    try:
        return not serves(market_type=market_type)
    except Exception:
        return False


def supports_history_identity(
    *,
    exchange: str,
    market_type: str,
    interval: str,
    identity: KlineSeriesIdentity,
) -> bool:
    """Return whether an installed plugin owns this non-legacy history identity."""

    spec = parse_interval_spec(interval)
    required = native_bar_spec(exchange, market_type, spec.canonical if spec else interval, "history").required_identity
    if required is not None and identity != required:
        return False
    if identity.is_legacy_default_for(exchange):
        return not default_history_declined(exchange=exchange, market_type=market_type)
    from .registry import bootstrap_default_adapters, get_exchange_registry

    bootstrap_default_adapters()
    try:
        plugin = get_exchange_registry().get_plugin(exchange)
    except KeyError:
        return False
    if required is not None:
        return True
    validator = getattr(plugin, "supports_history_identity", None)
    if not callable(validator):
        return False
    try:
        return bool(validator(
            market_type=market_type,
            interval=interval,
            identity=identity,
        ))
    except Exception:
        return False


__all__ = ["default_history_declined", "supports_history_identity"]
