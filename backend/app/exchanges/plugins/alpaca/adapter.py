from __future__ import annotations

from typing import Any

from app.data_engine.bar_basis import NativeBarSpec
from app.data_engine.ingestion.config import IngestionConfig
from app.data_engine.ingestion.models import StreamType
from app.data_engine.market_data import DeliveryClass, MarketChannel, TransportMode
from app.exchanges.catalog_http import fetch_catalog_json
from app.exchanges.models import (
    ExchangeCapabilities,
    ExchangeMarket,
    HistoryAvailabilityPolicy,
    HistoryCadence,
    HistoryEmptyPageSemantics,
    MarketChannelCapability,
    SymbolInfo,
)
from app.exchanges.ws_protocol import WsSubscriptionMode, WsSubscriptionSpec

from .identity import MARKET_TYPE, PROVIDER_ID
from .symbols import parse_assets_payload
from .timeline import ALPACA_CALENDAR_ID, BUILT_FROM, HISTORY_START_MS, INTERVALS, LIVE_INTERVALS


BARS_PATH = "/v2/stocks/bars"
LATEST_BARS_PATH = "/v2/stocks/bars/latest"
ASSETS_PATH = "/v2/assets"
MAX_PAGE_SIZE = 10_000
DATA_BASE_URL = "https://data.alpaca.markets"
LIVE_TRADING_BASE_URL = "https://api.alpaca.markets"
PAPER_TRADING_BASE_URL = "https://paper-api.alpaca.markets"
EVIDENCE = "https://docs.alpaca.markets/reference/stockbars"
STREAM_EVIDENCE = "https://docs.alpaca.markets/docs/real-time-stock-pricing-data"
STREAM_SYMBOL_LIMIT = 30


class AlpacaConfigurationError(RuntimeError):
    """Alpaca is built in but has no usable key pair."""


def configured_alpaca_credentials(config: Any | None) -> tuple[str, str]:
    """The Key ID and Secret saved in Settings → Data sources, else the environment."""
    from app.data_sources.credentials import resolve_secret

    return (
        resolve_secret(PROVIDER_ID, "keyId", getattr(config, "alpaca_api_key_id", "")),
        resolve_secret(PROVIDER_ID, "secretKey", getattr(config, "alpaca_api_secret_key", "")),
    )


def auth_headers(key_id: str, secret_key: str) -> dict[str, str]:
    return {
        "APCA-API-KEY-ID": key_id,
        "APCA-API-SECRET-KEY": secret_key,
        # As for Twelve Data: an incompatible optional Brotli decoder on some
        # Windows installs must not break a valid response.
        "Accept-Encoding": "gzip, deflate",
    }


def alpaca_auth_headers(config: Any | None) -> dict[str, str]:
    key_id, secret_key = configured_alpaca_credentials(config)
    if not key_id or not secret_key:
        raise AlpacaConfigurationError(
            "Alpaca API key is not configured; add the Key ID and Secret in Settings → "
            "Data sources or set INGESTION_ALPACA_API_KEY_ID and INGESTION_ALPACA_API_SECRET_KEY "
            "on the backend"
        )
    return auth_headers(key_id, secret_key)


def data_base_urls(config: Any | None) -> list[str]:
    return list(getattr(config, "alpaca_data_http_base_urls", None) or [DATA_BASE_URL])


def trading_base_url(config: Any | None) -> str:
    """Paper keys (``PK…``) are accepted only by the paper trading host."""
    configured = str(getattr(config, "alpaca_trading_http_base_url", "") or "").strip()
    if configured:
        return configured
    key_id, _secret = configured_alpaca_credentials(config)
    return PAPER_TRADING_BASE_URL if key_id.startswith("PK") else LIVE_TRADING_BASE_URL


def _protocol_version(interval: str) -> str:
    base = BUILT_FROM.get(interval)
    return "alpaca/stock-bars/1" if base is None else f"alpaca/stock-bars/built-from-{base}/1"


def _live_protocol_version(interval: str) -> str:
    return "alpaca/iex-bars/1" if interval == "1m" else "alpaca/iex-bars/built-from-1m/1"


class AlpacaExchangeAdapter:
    id = PROVIDER_ID
    name = "Alpaca"
    # The catalog needs the user's key; load it when someone opens it.
    eager_catalog_refresh = False

    def capabilities(self) -> ExchangeCapabilities:
        fields = (
            "interval", "open_time", "close_time", "open", "high", "low", "close",
            "volume", "is_closed",
        )
        return ExchangeCapabilities(
            exchange=self.id,
            name=self.name,
            capability_schema_version=3,
            markets=[
                ExchangeMarket(
                    market_type=MARKET_TYPE,
                    product_type=MARKET_TYPE,
                    label="Stock",
                    calendar_id=ALPACA_CALENDAR_ID,
                    timezone="UTC",
                ),
            ],
            channels=[
                MarketChannelCapability(
                    channel=MarketChannel.KLINE,
                    market_types=(MARKET_TYPE,),
                    # Live bars from IEX (D7b): forming only, replaced by SIP history.
                    realtime=True,
                    realtime_transports=(TransportMode.PLUGIN_STREAM,),
                    history=True,
                    history_transports=(TransportMode.REST_HISTORY,),
                    connection_model="plugin_sidecar",
                    delivery=DeliveryClass.APPEND,
                    snapshot=True,
                    sequence="timestamp",
                    resync="replace_snapshot",
                    params={"interval": list(INTERVALS)},
                    available_fields=fields,
                    limits={"rest.max_limit": MAX_PAGE_SIZE, "websocket.max_symbols": STREAM_SYMBOL_LIMIT},
                    known_limitations=(
                        "Intraday bars are regular-session only",
                        "The free plan cannot read the latest 15 minutes of SIP data",
                        "Live bars come from IEX and stay forming until SIP history replaces them",
                    ),
                    history_policy=HistoryAvailabilityPolicy(
                        cadence=HistoryCadence.SCHEDULED,
                        empty_page_semantics=HistoryEmptyPageSemantics.AUTHORITATIVE_RANGE_EMPTY,
                        calendar_id=ALPACA_CALENDAR_ID,
                        timezone="UTC",
                        max_page_size=MAX_PAGE_SIZE,
                        available_from_ms=HISTORY_START_MS,
                    ),
                ),
            ],
            native_intervals=list(INTERVALS),
            native_bar_specs=[
                NativeBarSpec(
                    PROVIDER_ID, MARKET_TYPE, "kline", "history", interval, interval,
                    "declared", EVIDENCE, protocol_version=_protocol_version(interval),
                    calendar_id=ALPACA_CALENDAR_ID,
                )
                for interval in INTERVALS
            ] + [
                NativeBarSpec(
                    PROVIDER_ID, MARKET_TYPE, "kline", "realtime", interval, interval,
                    "declared", STREAM_EVIDENCE, protocol_version=_live_protocol_version(interval),
                    calendar_id=ALPACA_CALENDAR_ID,
                )
                for interval in LIVE_INTERVALS
            ],
            supports_multi_symbol_ticker=False,
            supports_symbol_search=True,
            ws_connection_model="plugin_sidecar",
            protocol_features=[
                "ws.iex_minute_bars",
                # Live K-lines are previews from a partial feed that history
                # replaces; practice matching uses closed bars only.
                "kline.realtime_previews",
                # Live K-line updates arrive about once a minute (chart freshness).
                "ws.kline.minute_cadence",
                "auth.api_key_headers",
                "pagination.reverse_time",
                "price_adjustment.raw",
                "feed.sip",
            ],
            limits={"rest.kline.max_limit": MAX_PAGE_SIZE},
            known_limitations=[
                "Live K-lines (1m to 30m) come from IEX, about 2.5% of US volume; they stay "
                "forming and SIP history replaces them 16 minutes later",
                "Live 1h and coarser K-lines are not offered yet",
                "The free plan allows one stream connection and 30 live symbols per account",
                "History stops 16 minutes before now; a daily bar appears after the "
                "following New York midnight",
                "Intraday bars are regular-session only; the closing auction print "
                "falls in the 16:00 minute and is not in them",
                "Daily volume includes extended-hours trades",
                "1h, 2h and 4h bars are built from regular-session 30-minute bars on the "
                "9:30 grid; weekly and monthly bars from daily bars",
                "ETFs are listed as stocks; OTC assets are not listed",
            ],
        )

    def discovery_ready(self) -> bool:
        """Both keys are set: the background sweep loads the catalog, and saving
        a key in Settings retries a catalog that failed without them."""
        key_id, secret_key = configured_alpaca_credentials(IngestionConfig())
        return bool(key_id and secret_key)

    async def list_symbols(
        self,
        market_type: str = "",
        *,
        config: IngestionConfig | None = None,
    ) -> list[SymbolInfo]:
        if market_type and str(market_type).strip().lower() != MARKET_TYPE:
            return []
        cfg = config or IngestionConfig()
        payload = await fetch_catalog_json(
            exchange=self.id,
            market_type=MARKET_TYPE,
            base_urls=[trading_base_url(cfg)],
            path=ASSETS_PATH,
            params={"status": "active", "asset_class": "us_equity"},
            headers=alpaca_auth_headers(cfg),
            timeout_seconds=float(getattr(cfg, "http_timeout", 8)),
            proxy=getattr(cfg, "http_proxy", None),
            config=cfg,
        )
        return parse_assets_payload(payload)

    def get_http_base_urls(self, market_type: str = MARKET_TYPE, config: Any | None = None) -> list[str]:
        del market_type
        return data_base_urls(config)

    def get_ws_base_urls(self, market_type: str = MARKET_TYPE, config: Any | None = None) -> list[str]:
        del market_type, config
        return []

    def get_rest_path(self, stream_type: Any, market_type: str = MARKET_TYPE) -> str | None:
        del market_type
        return BARS_PATH if stream_type == StreamType.KLINE else None

    def build_http_params(self, req: Any) -> dict[str, Any]:
        del req
        raise NotImplementedError("AlpacaExchangeProtocol owns REST parameters")

    def build_ws_subscription(self, descriptor: Any) -> WsSubscriptionSpec:
        del descriptor
        return WsSubscriptionSpec(mode=WsSubscriptionMode.PATH)

    def supports_ws_streaming(self, market_type: str = MARKET_TYPE) -> bool:
        del market_type
        return False

    def get_multi_symbol_ticker_stream_name(self, market_type: str = MARKET_TYPE) -> None:
        del market_type
        return None

    def extract_http_rows(self, payload: Any, stream_type: Any) -> list[Any]:
        del payload, stream_type
        raise NotImplementedError("AlpacaExchangeProtocol owns REST rows")


__all__ = [
    "ASSETS_PATH",
    "AlpacaConfigurationError",
    "AlpacaExchangeAdapter",
    "BARS_PATH",
    "LATEST_BARS_PATH",
    "MAX_PAGE_SIZE",
    "alpaca_auth_headers",
    "auth_headers",
    "configured_alpaca_credentials",
    "data_base_urls",
    "trading_base_url",
]
