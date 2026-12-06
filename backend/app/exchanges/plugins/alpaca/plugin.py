from __future__ import annotations

from typing import Any

from app.data_engine.history import get_history_calendar_registry
from app.data_engine.series_identity import KlineSeriesIdentity
from app.exchanges.plugin import BuiltinExchangePlugin
from app.exchanges.rate_limits import RateLimitPolicy, RateLimitRule, effective_rate_limit_capacity

from .adapter import ASSETS_PATH, BARS_PATH, LATEST_BARS_PATH, AlpacaExchangeAdapter
from .identity import identity_is_supported
from .pagination import AlpacaHistoricalPaginationPolicy
from .protocol import AlpacaExchangeProtocol
from .symbols import AlpacaSymbolNormalizer
from .timeline import ALPACA_CALENDAR_ID, calendar


def _register_calendar() -> None:
    registry = get_history_calendar_registry()
    if registry.get(ALPACA_CALENDAR_ID) is None:
        registry.register(ALPACA_CALENDAR_ID, calendar())


def _positive_int(value: Any, default: int) -> int:
    try:
        return max(1, int(value))
    except (TypeError, ValueError):
        return default


class AlpacaPlugin(BuiltinExchangePlugin):
    def __init__(self) -> None:
        _register_calendar()
        super().__init__(
            AlpacaExchangeAdapter(),
            protocol=AlpacaExchangeProtocol(),
            normalizer_factory=self._normalizer,
            symbol_normalizer=AlpacaSymbolNormalizer(),
            rate_limit_policy_factory=self._rate_limit_policy,
            pagination_policy_factory=self._pagination_policy,
        )

    @staticmethod
    def _normalizer(config: Any, descriptor: Any) -> Any:
        from .normalizer import AlpacaNormalizer

        return AlpacaNormalizer(config, descriptor)

    @staticmethod
    def _pagination_policy(config: Any | None = None) -> AlpacaHistoricalPaginationPolicy:
        del config
        return AlpacaHistoricalPaginationPolicy()

    @staticmethod
    def _rate_limit_policy(config: Any | None = None) -> RateLimitPolicy:
        """Market data and trading (the asset catalog) are separate 200/min budgets."""
        concurrency = _positive_int(getattr(config, "fetch_alpaca_concurrency", 2), 2)
        try:
            backoff = max(0.0, float(getattr(config, "fetch_429_backoff_seconds", 60.0)))
        except (TypeError, ValueError):
            backoff = 60.0
        safety = getattr(config, "fetch_rate_limit_safety_factor", 0.8)

        def bucket(name: str, endpoint: str, key: str, per_minute: Any) -> RateLimitRule:
            return RateLimitRule(
                name=name,
                endpoint=endpoint,
                bucket_key=key,
                capacity=effective_rate_limit_capacity(_positive_int(per_minute, 200), safety),
                refill_interval_seconds=60.0,
                max_concurrency=concurrency,
                cooldown_seconds=max(60.0, backoff),
            )

        data_per_minute = getattr(config, "fetch_alpaca_data_requests_per_minute", 200)
        return RateLimitPolicy(
            default_concurrency=concurrency,
            default_delay_seconds=0.0,
            default_retry_429_backoff_seconds=max(60.0, backoff),
            endpoint_rules=(
                bucket("alpaca_stock_bars", BARS_PATH, "alpaca:market-data:key", data_per_minute),
                bucket("alpaca_latest_bars", LATEST_BARS_PATH, "alpaca:market-data:key", data_per_minute),
                bucket("alpaca_assets", ASSETS_PATH, "alpaca:trading:key", 200),
            ),
        )

    def supports_history_identity(
        self,
        *,
        market_type: str,
        interval: str,
        identity: KlineSeriesIdentity,
    ) -> bool:
        if not identity_is_supported(identity, market_type=market_type):
            return False
        channel = self.capabilities().channel_capability("kline", market_type)
        return bool(channel is not None and channel.history and interval in channel.params.get("interval", ()))


def create_plugin() -> AlpacaPlugin:
    return AlpacaPlugin()


__all__ = ["AlpacaPlugin", "create_plugin"]
