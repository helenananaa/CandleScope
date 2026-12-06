from __future__ import annotations

from typing import Any

from app.data_engine.history import get_history_calendar_registry
from app.data_engine.ingestion.models import StreamType
from app.data_engine.series_identity import KlineSeriesIdentity
from app.exchanges.plugin import BuiltinExchangePlugin
from app.exchanges.rate_limits import RateLimitPolicy, RateLimitRule, effective_rate_limit_capacity

from .adapter import (
    ASSETS_PATH,
    BARS_PATH,
    LATEST_BARS_PATH,
    AlpacaExchangeAdapter,
    configured_alpaca_credentials,
)
from .identity import MARKET_TYPE, identity_is_supported
from .pagination import AlpacaHistoricalPaginationPolicy
from .protocol import AlpacaExchangeProtocol
from .symbols import AlpacaSymbolNormalizer
from .timeline import ALPACA_CALENDAR_ID, LIVE_INTERVALS, calendar


def _register_calendar() -> None:
    registry = get_history_calendar_registry()
    if registry.get(ALPACA_CALENDAR_ID) is None:
        registry.register(ALPACA_CALENDAR_ID, calendar())


# The Basic plan's budgets (ADR-DATA-002 §7.6). Constants, not settings: the
# backfill and catalog callers pass different config objects, and whichever
# runs first sizes the shared bucket.
REQUESTS_PER_MINUTE = 200
SAFETY_FACTOR = 0.8
CONCURRENCY = 2
COOLDOWN_SECONDS = 60.0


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
        del config

        def bucket(name: str, endpoint: str, key: str) -> RateLimitRule:
            return RateLimitRule(
                name=name,
                endpoint=endpoint,
                bucket_key=key,
                capacity=effective_rate_limit_capacity(REQUESTS_PER_MINUTE, SAFETY_FACTOR),
                refill_interval_seconds=60.0,
                max_concurrency=CONCURRENCY,
                cooldown_seconds=COOLDOWN_SECONDS,
            )

        return RateLimitPolicy(
            default_concurrency=CONCURRENCY,
            default_delay_seconds=0.0,
            default_retry_429_backoff_seconds=COOLDOWN_SECONDS,
            endpoint_rules=(
                bucket("alpaca_stock_bars", BARS_PATH, "alpaca:market-data:key"),
                bucket("alpaca_latest_bars", LATEST_BARS_PATH, "alpaca:market-data:key"),
                bucket("alpaca_assets", ASSETS_PATH, "alpaca:trading:key"),
            ),
        )

    @staticmethod
    def supports_provider_stream(descriptor: Any) -> bool:
        """Live IEX bars (D7b): intraday K-lines up to 30m."""
        return (
            getattr(descriptor, "stream_type", None) == StreamType.KLINE
            and str(getattr(descriptor, "market_type", "")).strip().lower() == MARKET_TYPE
            and str(getattr(descriptor, "interval", "")) in LIVE_INTERVALS
        )

    @staticmethod
    def provider_stream_enabled(config: Any, descriptor: Any) -> bool:
        del descriptor
        key_id, secret_key = configured_alpaca_credentials(config)
        return bool(getattr(config, "alpaca_ws_enabled", True) and key_id and secret_key)

    def create_stream_session(self, config: Any, descriptor: Any) -> Any | None:
        if not self.supports_provider_stream(descriptor) or not self.provider_stream_enabled(config, descriptor):
            return None
        from .iex_session import AlpacaLiveSession

        return AlpacaLiveSession(config=config, descriptor=descriptor)

    @staticmethod
    def provider_stream_snapshot() -> dict[str, Any]:
        from .iex_stream import get_shared_alpaca_iex_pool

        return get_shared_alpaca_iex_pool().snapshot()

    def supports_realtime_identity(
        self,
        *,
        market_type: str,
        interval: str,
        identity: KlineSeriesIdentity,
    ) -> bool:
        """Live bars (D7b1): a catalog stock identity on an IEX-built interval."""
        return identity_is_supported(identity, market_type=market_type) and interval in LIVE_INTERVALS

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
