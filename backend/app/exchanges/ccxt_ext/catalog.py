"""Pinned CCXT exchange catalog and capability projection.

The catalog is intentionally built without network access.  It reflects the
exact CCXT package pinned by CandleScope and turns CCXT's ``has``/``features``
metadata into the narrower public-market-data contract that CandleScope can
actually deliver through the generic provider.
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, replace
from functools import lru_cache
from pathlib import Path
from typing import Any

import ccxt
import ccxt.pro as ccxtpro

from app.data_engine.market_data.models import (
    DeliveryClass,
    MarketChannel,
    TransportMode,
)
from app.exchanges.okx_intervals import OKX_FUNDING_HISTORY_LIMIT, OKX_OI_HISTORY_LIMIT, OKX_OI_HISTORY_PERIODS
from app.exchanges.models import (
    CRYPTO_24X7_CALENDAR_ID,
    CapabilityRole,
    ExchangeCapabilities,
    ExchangeMarket,
    HistoryAvailabilityPolicy,
    HistoryCadence,
    HistoryEmptyPageSemantics,
    MarketChannelCapability,
)
from app.exchanges.roles import GATE_OI_GRID, OPEN_INTEREST_NATIVE_GRID

from .connector import connector_status, installed_version, require_compatible_connector
from app.exchanges.trade_candles import supports_trade_candles, trade_candle_profile


BYBIT_METRIC_HISTORY_LIMIT = 200
BYBIT_OI_HISTORY_PERIODS = ("5m", "15m", "30m", "1h", "4h", "1d")


_PUBLIC_METHODS = (
    "fetchOHLCV",
    "fetchTrades",
    "fetchOrderBook",
    "fetchTicker",
    "watchOHLCV",
    "watchTrades",
    "watchOrderBook",
    "watchTicker",
    "fetchMarkPrice",
    "watchMarkPrice",
    "fetchFundingRate",
    "fetchFundingRateHistory",
    "watchFundingRate",
    "fetchOpenInterest",
    "fetchOpenInterestHistory",
    "fetchLiquidations",
    "watchLiquidations",
    "fetchMarkOHLCV",
    "fetchIndexOHLCV",
    "fetchPremiumIndexOHLCV",
)
_BASE_MARKET_TYPES = ("spot", "swap", "future", "option")
_CONTRACT_MARKET_TYPES = frozenset({"swap", "future"})
_NON_24X7_EXCHANGES = frozenset({"alpaca"})
_UNKNOWN_CALENDAR_ID = "history.calendar.unknown"


@dataclass(frozen=True, slots=True)
class CcxtCatalogEntry:
    """Static, network-free metadata for one pinned CCXT exchange class."""

    exchange_id: str
    name: str
    pro: bool
    market_types: tuple[str, ...]
    timeframes: tuple[str, ...]
    methods: tuple[tuple[str, bool], ...]
    rate_limit_ms: int
    history_limit: int

    def supports(self, method: str) -> bool:
        return dict(self.methods).get(method, False)

    @property
    def has_realtime(self) -> bool:
        return self.pro and any(
            self.supports(method)
            for method in (
                "watchOHLCV",
                "watchTrades",
                "watchOrderBook",
                "watchTicker",
                "watchMarkPrice",
                "watchFundingRate",
                "watchLiquidations",
            )
        )


def assert_supported_ccxt_version() -> None:
    """Refuse a CCXT build outside the connector contract (``connector.py``)."""

    require_compatible_connector()


# A host may ship the catalog it computed at build time for the same CCXT
# version, so that starting does not construct every exchange class.
PRECOMPUTED_CATALOG_ENV = "CANDLESCOPE_CCXT_CATALOG"


def ccxt_catalog_document(entries: tuple[CcxtCatalogEntry, ...] | None = None) -> dict[str, Any]:
    """Serialize the catalog for ``CANDLESCOPE_CCXT_CATALOG``."""

    return {
        "ccxt_version": installed_version(),
        "entries": [asdict(entry) for entry in (get_ccxt_catalog() if entries is None else entries)],
    }


def _precomputed_ccxt_catalog(path: str) -> tuple[CcxtCatalogEntry, ...]:
    document = json.loads(Path(path).read_text(encoding="utf-8"))
    version = installed_version()
    if document.get("ccxt_version") != version:
        raise RuntimeError(
            f"Precomputed CCXT catalog {path} is for ccxt=={document.get('ccxt_version')}, "
            f"not {version}",
        )
    return tuple(
        CcxtCatalogEntry(
            exchange_id=str(item["exchange_id"]),
            name=str(item["name"]),
            pro=bool(item["pro"]),
            market_types=tuple(item["market_types"]),
            timeframes=tuple(item["timeframes"]),
            methods=tuple((str(name), bool(supported)) for name, supported in item["methods"]),
            rate_limit_ms=int(item["rate_limit_ms"]),
            history_limit=int(item["history_limit"]),
        )
        for item in document["entries"]
    )


@lru_cache(maxsize=1)
def get_ccxt_catalog() -> tuple[CcxtCatalogEntry, ...]:
    """Return the deterministic catalog for the installed CCXT package."""

    assert_supported_ccxt_version()
    precomputed = os.environ.get(PRECOMPUTED_CATALOG_ENV, "").strip()
    if precomputed:
        return _precomputed_ccxt_catalog(precomputed)
    pro_ids = frozenset(ccxtpro.exchanges)
    entries: list[CcxtCatalogEntry] = []
    for exchange_id in ccxt.exchanges:
        exchange_class = getattr(ccxt, exchange_id)
        exchange = exchange_class()
        pro_exchange = (
            getattr(ccxtpro, exchange_id)()
            if exchange_id in pro_ids
            else None
        )
        methods = tuple(
            (
                name,
                _supported(
                    (
                        pro_exchange.has.get(name)
                        if name.startswith("watch") and pro_exchange is not None
                        else exchange.has.get(name)
                    )
                ),
            )
            for name in _PUBLIC_METHODS
        )
        entries.append(
            CcxtCatalogEntry(
                exchange_id=exchange_id,
                name=str(exchange.name or exchange_id),
                pro=exchange_id in pro_ids,
                market_types=_market_types(exchange),
                timeframes=tuple(
                    str(value)
                    for value in (exchange.timeframes or {}).keys()
                    if str(value).strip()
                ),
                methods=methods,
                rate_limit_ms=max(1, int(exchange.rateLimit or 1000)),
                history_limit=_history_limit(exchange),
            )
        )
    return tuple(entries)


def get_ccxt_catalog_entry(exchange_id: str) -> CcxtCatalogEntry:
    normalized = str(exchange_id or "").strip().lower()
    for entry in get_ccxt_catalog():
        if entry.exchange_id == normalized:
            return entry
    raise KeyError(f"Unknown pinned CCXT exchange: {exchange_id}")


def ccxt_catalog_summary() -> dict[str, Any]:
    # A refused connector lists no exchanges; the summary still answers.
    status = connector_status()
    catalog = get_ccxt_catalog() if status.compatible else ()
    return {
        "version": status.version,
        "connector": status.to_dict(),
        "rest_exchange_ids": len(catalog),
        "pro_exchange_ids": sum(entry.pro for entry in catalog),
        "watch_ohlcv": sum(entry.supports("watchOHLCV") for entry in catalog),
        "watch_trades": sum(entry.supports("watchTrades") for entry in catalog),
        "watch_order_book": sum(
            entry.supports("watchOrderBook") for entry in catalog
        ),
        "watch_ticker": sum(entry.supports("watchTicker") for entry in catalog),
        "watch_mark_price": sum(
            entry.supports("watchMarkPrice") for entry in catalog
        ),
        "watch_funding_rate": sum(
            entry.supports("watchFundingRate") for entry in catalog
        ),
        "watch_liquidations": sum(
            entry.supports("watchLiquidations") for entry in catalog
        ),
        "fetch_funding_rate_history": sum(
            entry.supports("fetchFundingRateHistory") for entry in catalog
        ),
        "fetch_open_interest": sum(
            entry.supports("fetchOpenInterest") for entry in catalog
        ),
        "fetch_open_interest_history": sum(
            entry.supports("fetchOpenInterestHistory") for entry in catalog
        ),
    }


def build_ccxt_capabilities(entry: CcxtCatalogEntry) -> ExchangeCapabilities:
    """Project CCXT metadata into CandleScope's fail-closed capability schema."""

    markets = [
        ExchangeMarket(
            market_type=market_type,
            product_type=_product_type(market_type),
            label=_market_label(market_type),
            contract_family=_contract_family(market_type),
            calendar_id=(
                _UNKNOWN_CALENDAR_ID
                if entry.exchange_id in _NON_24X7_EXCHANGES
                else CRYPTO_24X7_CALENDAR_ID
            ),
            timezone="UTC",
        )
        for market_type in entry.market_types
    ]
    channels: list[MarketChannelCapability] = []
    market_types = tuple(entry.market_types)

    # CCXT 4.5.60 inherits spot's 1s enum on binanceusdm, but fetchOHLCV
    # executes ordinary /fapi/v1/klines, which rejects 1s. Continuous-contract
    # candles are a different dataset and are not an alternative execution route.
    # Keep the installed ordinary K-line profile conservative for both purposes;
    # do not infer ordinary WS support from the continuous-contract channel.
    kline_intervals = tuple(
        interval for interval in entry.timeframes
        if not (entry.exchange_id in {"binanceusdm", "binancecoinm"} and interval == "1s")
    )

    fetch_ohlcv = entry.supports("fetchOHLCV")
    watch_ohlcv = entry.supports("watchOHLCV") and entry.pro
    if market_types and (fetch_ohlcv or watch_ohlcv):
        realtime_transports: list[TransportMode] = []
        if watch_ohlcv:
            realtime_transports.append(TransportMode.PLUGIN_STREAM)
        if fetch_ohlcv:
            realtime_transports.append(TransportMode.REST_POLL)
        calendar_id = (
            _UNKNOWN_CALENDAR_ID
            if entry.exchange_id in _NON_24X7_EXCHANGES
            else CRYPTO_24X7_CALENDAR_ID
        )
        channels.append(
            MarketChannelCapability(
                channel=MarketChannel.KLINE,
                market_types=market_types,
                realtime=True,
                history=fetch_ohlcv,
                realtime_transports=tuple(realtime_transports),
                history_transports=(TransportMode.REST_HISTORY,) if fetch_ohlcv else (),
                delivery=DeliveryClass.LATEST,
                snapshot=True,
                sequence="timestamp",
                params={"interval": list(kline_intervals)},
                available_fields=(
                    "interval",
                    "open_time",
                    "close_time",
                    "open",
                    "high",
                    "low",
                    "close",
                    "volume",
                    "is_closed",
                ),
                unavailable_fields=(
                    "quote_volume",
                    "trades",
                    "taker_buy_base",
                    "taker_buy_quote",
                ),
                connection_model="plugin_sidecar" if watch_ohlcv else "polling_only",
                limits={"history.max_limit": entry.history_limit},
                known_limitations=(
                    "Forming-bar closure is inferred from the next CCXT candle boundary",
                ),
                history_policy=(
                    HistoryAvailabilityPolicy(
                        cadence=HistoryCadence.EVENT_DRIVEN if entry.exchange_id == "upbit" else HistoryCadence.REGULAR,
                        empty_page_semantics=(
                            HistoryEmptyPageSemantics.AUTHORITATIVE_RANGE_EMPTY
                        ),
                        calendar_id=calendar_id,
                        timezone="UTC",
                        max_page_size=entry.history_limit,
                    )
                    if fetch_ohlcv
                    else None
                ),
            )
        )

        if entry.exchange_id == "gate" and "spot" in market_types:
            # Gate supports native 1s REST candles, but its WS candlesticks
            # channel rejects 1s. Keep the override scoped to spot.
            kline = channels.pop()
            channels.append(replace(
                kline, market_types=("spot",),
                params={"interval": ["1s", *entry.timeframes]},
                known_limitations=(*kline.known_limitations, "1s updates use REST polling"),
            ))
            other_markets = tuple(value for value in market_types if value != "spot")
            if other_markets:
                channels.append(replace(kline, market_types=other_markets))

    fetch_trades = entry.supports("fetchTrades")
    watch_trades = entry.supports("watchTrades") and entry.pro
    if market_types and (fetch_trades or watch_trades):
        trade_transports: list[TransportMode] = []
        if watch_trades:
            trade_transports.append(TransportMode.PLUGIN_STREAM)
        if fetch_trades:
            trade_transports.append(TransportMode.REST_POLL)
        channels.append(
            MarketChannelCapability(
                channel=MarketChannel.TRADE,
                market_types=market_types,
                realtime=True,
                realtime_transports=tuple(trade_transports),
                delivery=DeliveryClass.APPEND,
                sequence="none",
                available_fields=(
                    "trade_id",
                    "price",
                    "quantity",
                    "trade_time_ms",
                    "side",
                    "is_buyer_maker",
                ),
                connection_model="plugin_sidecar" if watch_trades else "polling_only",
                known_limitations=(
                    "Trade identifiers are exchange-owned and are not assumed contiguous",
                ),
            )
        )

    fetch_book = entry.supports("fetchOrderBook")
    watch_book = entry.supports("watchOrderBook") and entry.pro
    if market_types and (fetch_book or watch_book):
        book_transports: list[TransportMode] = []
        if watch_book:
            book_transports.append(TransportMode.PLUGIN_STREAM)
        if fetch_book:
            book_transports.append(TransportMode.REST_SNAPSHOT)
        channels.append(
            MarketChannelCapability(
                channel=MarketChannel.DEPTH,
                market_types=market_types,
                realtime=True,
                realtime_transports=tuple(book_transports),
                delivery=DeliveryClass.SNAPSHOT,
                snapshot=True,
                sequence="none",
                resync="replace_snapshot",
                params={"depth_levels": [5, 10, 20]},
                update_intervals_ms=(
                    ()
                    if watch_book
                    else (max(1000, entry.rate_limit_ms),)
                ),
                available_fields=(
                    "depth_levels",
                    "update_interval_ms",
                    "last_update_id",
                    "bids",
                    "asks",
                ),
                connection_model="plugin_sidecar" if watch_book else "polling_only",
                known_limitations=(
                    "CCXT manages the incremental book and CandleScope receives bounded snapshots",
                    "Local snapshot revisions are not exchange sequence numbers",
                ),
            )
        )

    fetch_ticker = entry.supports("fetchTicker")
    watch_ticker = entry.supports("watchTicker") and entry.pro
    if market_types and (fetch_ticker or watch_ticker):
        ticker_transports: list[TransportMode] = []
        if watch_ticker:
            ticker_transports.append(TransportMode.PLUGIN_STREAM)
        if fetch_ticker:
            ticker_transports.append(TransportMode.REST_POLL)
        channels.append(
            MarketChannelCapability(
                channel=MarketChannel.TICKER,
                market_types=market_types,
                realtime=True,
                realtime_transports=tuple(ticker_transports),
                delivery=DeliveryClass.LATEST,
                snapshot=True,
                available_fields=(
                    "last_price",
                    "open_price",
                    "high_price",
                    "low_price",
                    "volume",
                    "quote_volume",
                    "bid_price",
                    "ask_price",
                ),
                connection_model="plugin_sidecar" if watch_ticker else "polling_only",
            )
        )

    contract_market_types = tuple(
        market_type
        for market_type in market_types
        if market_selection_parts(market_type)[0] in _CONTRACT_MARKET_TYPES
    )
    fetch_mark = entry.supports("fetchMarkPrice")
    watch_mark = entry.supports("watchMarkPrice") and entry.pro
    if contract_market_types and (fetch_mark or watch_mark):
        transports: list[TransportMode] = []
        if watch_mark:
            transports.append(TransportMode.PLUGIN_STREAM)
        if fetch_mark:
            transports.append(TransportMode.REST_POLL)
        for channel, fields, limitations in (
            (MarketChannel.MARK_PRICE, ("mark_price",), ()),
            (
                MarketChannel.INDEX_PRICE,
                ("index_price",),
                ("Index price availability is revalidated from each CCXT result",),
            ),
        ):
            channels.append(
                MarketChannelCapability(
                    channel=channel,
                    market_types=contract_market_types,
                    realtime=True,
                    realtime_transports=tuple(transports),
                    delivery=DeliveryClass.LATEST,
                    snapshot=True,
                    available_fields=fields,
                    connection_model=(
                        "plugin_sidecar" if watch_mark else "polling_only"
                    ),
                    known_limitations=limitations,
                )
            )

    metric_market_types = contract_market_types
    if entry.exchange_id == "gate":
        # The pinned OI and funding methods reject delivery contracts.
        metric_market_types = tuple(
            market_type for market_type in contract_market_types
            if market_selection_parts(market_type)[0] == "swap"
        )
    fetch_funding = entry.supports("fetchFundingRate")
    fetch_funding_history = entry.supports("fetchFundingRateHistory")
    watch_funding = entry.supports("watchFundingRate") and entry.pro
    funding_realtime = watch_funding or fetch_funding
    if metric_market_types and (funding_realtime or fetch_funding_history):
        transports: list[TransportMode] = []
        if watch_funding:
            transports.append(TransportMode.PLUGIN_STREAM)
        if fetch_funding:
            transports.append(TransportMode.REST_POLL)
        channels.append(
            MarketChannelCapability(
                channel=MarketChannel.FUNDING_RATE,
                market_types=metric_market_types,
                realtime=funding_realtime,
                history=fetch_funding_history,
                realtime_transports=tuple(transports),
                history_transports=(
                    (TransportMode.REST_HISTORY,) if fetch_funding_history else ()
                ),
                delivery=DeliveryClass.LATEST,
                snapshot=True,
                available_fields=("funding_rate", "next_funding_time_ms"),
                connection_model=(
                    "plugin_sidecar"
                    if watch_funding
                    else "polling_only"
                ),
                known_limitations=(
                    "Funding timestamps and future rates vary by exchange",
                ),
                history_policy=(
                    HistoryAvailabilityPolicy(
                        cadence=HistoryCadence.SCHEDULED,
                        empty_page_semantics=HistoryEmptyPageSemantics.INCONCLUSIVE,
                        calendar_id=CRYPTO_24X7_CALENDAR_ID,
                        timezone="UTC",
                        max_page_size={
                            "okx": OKX_FUNDING_HISTORY_LIMIT,
                            "bybit": BYBIT_METRIC_HISTORY_LIMIT,
                        }.get(entry.exchange_id, entry.history_limit),
                    )
                    if fetch_funding_history
                    else None
                ),
            )
        )

    fetch_open_interest = entry.supports("fetchOpenInterest")
    fetch_open_interest_history = entry.supports("fetchOpenInterestHistory")
    oi_history_periods = {
        "okx": OKX_OI_HISTORY_PERIODS,
        "bybit": BYBIT_OI_HISTORY_PERIODS,
    }.get(entry.exchange_id)
    if metric_market_types and (
        fetch_open_interest or fetch_open_interest_history
    ):
        channels.append(
            MarketChannelCapability(
                channel=MarketChannel.OPEN_INTEREST,
                market_types=metric_market_types,
                realtime=fetch_open_interest,
                history=fetch_open_interest_history,
                realtime_transports=(
                    (TransportMode.REST_POLL,) if fetch_open_interest else ()
                ),
                history_transports=(
                    (TransportMode.REST_HISTORY,)
                    if fetch_open_interest_history
                    else ()
                ),
                delivery=DeliveryClass.LATEST,
                snapshot=True,
                available_fields=("open_interest", "open_interest_value"),
                connection_model="polling_only",
                params=({"period": oi_history_periods}
                        if fetch_open_interest_history and oi_history_periods else {}),
                known_limitations=(
                    "Pinned CCXT exposes open interest through REST for this exchange",
                ),
                history_policy=(
                    HistoryAvailabilityPolicy(
                        cadence=HistoryCadence.REGULAR,
                        empty_page_semantics=HistoryEmptyPageSemantics.INCONCLUSIVE,
                        calendar_id=CRYPTO_24X7_CALENDAR_ID,
                        timezone="UTC",
                        max_page_size={
                            "okx": OKX_OI_HISTORY_LIMIT,
                            "bybit": BYBIT_METRIC_HISTORY_LIMIT,
                        }.get(entry.exchange_id, entry.history_limit),
                    )
                    if fetch_open_interest_history
                    else None
                ),
            )
        )

    roles: list[CapabilityRole] = []
    gate_oi_markets = tuple(
        market_type for market_type in metric_market_types
        if market_type in {"swap.linear", "swap.inverse"}
    )
    if entry.exchange_id == "gate" and fetch_open_interest_history and gate_oi_markets:
        # Gate's 5m open-interest history sits on a fixed sample grid, so a
        # bounded page can prove which samples are missing.
        roles.append(CapabilityRole(OPEN_INTEREST_NATIVE_GRID, gate_oi_markets, GATE_OI_GRID))

    fetch_liquidations = entry.supports("fetchLiquidations")
    watch_liquidations = entry.supports("watchLiquidations") and entry.pro
    if contract_market_types and (fetch_liquidations or watch_liquidations):
        transports: list[TransportMode] = []
        if watch_liquidations:
            transports.append(TransportMode.PLUGIN_STREAM)
        if fetch_liquidations:
            transports.append(TransportMode.REST_POLL)
        channels.append(
            MarketChannelCapability(
                channel=MarketChannel.LIQUIDATION,
                market_types=contract_market_types,
                realtime=True,
                realtime_transports=tuple(transports),
                delivery=DeliveryClass.APPEND,
                sequence="none",
                available_fields=(
                    "side",
                    "price",
                    "quantity",
                    "trade_time_ms",
                ),
                connection_model=(
                    "plugin_sidecar" if watch_liquidations else "polling_only"
                ),
                known_limitations=(
                    "Public liquidation feeds can be lossy and have no contiguous sequence",
                ),
            )
        )

    return ExchangeCapabilities(
        exchange=entry.exchange_id,
        name=entry.name,
        plugin_api_version="1.0",
        # Schema v2+ requires at least one routable market/channel.  Keep a
        # pinned CCXT ID visible under the compatible v1 envelope when CCXT
        # itself declares no public market family, rather than inventing one.
        capability_schema_version=3 if markets else 1,
        markets=markets,
        channels=channels,
        roles=roles,
        native_intervals=["1s", *kline_intervals] if entry.exchange_id == "gate" else list(kline_intervals),
        supports_multi_symbol_ticker=False,
        supports_symbol_search=True,
        ws_connection_model=(
            "plugin_sidecar" if entry.has_realtime else "polling_only"
        ),
        protocol_features=[
            "provider.ccxt_unified",
            f"ccxt.version.{installed_version()}",
            "capability.runtime_market_validation",
            "orderbook.ccxt_managed_snapshot",
            "derivatives.ccxt_unified",
        ],
        limits={
            "trade_candles.markets": [market for market in entry.market_types if supports_trade_candles(entry.exchange_id, market)],
            "trade_candles.retention_ms": {
                market: trade_candle_profile(entry.exchange_id, market).retention_ms
                for market in entry.market_types if supports_trade_candles(entry.exchange_id, market)
            },
            "ccxt.version": installed_version(),
            "ccxt.pro": entry.pro,
            "ccxt.rate_limit_ms": entry.rate_limit_ms,
            "rest.kline.max_limit": entry.history_limit,
        },
        known_limitations=[
            "Capability availability is derived from pinned CCXT metadata and revalidated after load_markets",
            "Strict exchange sequence/checksum order books require a dedicated raw profile",
        ],
    )


def market_selection_parts(market_type: str) -> tuple[str, str | None]:
    normalized = str(market_type or "spot").strip().lower()
    base, separator, subtype = normalized.partition(".")
    if base == "futures":
        base = "swap"
    if base not in _BASE_MARKET_TYPES:
        raise ValueError(f"Unsupported CCXT market type: {market_type}")
    if separator:
        if base not in _CONTRACT_MARKET_TYPES or subtype not in {"linear", "inverse"}:
            raise ValueError(f"Unsupported CCXT market subtype: {market_type}")
        return base, subtype
    return base, None


def market_matches_selection(market: dict[str, Any], market_type: str) -> bool:
    base, subtype = market_selection_parts(market_type)
    if not bool(market.get(base)):
        return False
    if subtype is not None and not bool(market.get(subtype)):
        return False
    return True


def _market_types(exchange: Any) -> tuple[str, ...]:
    features = exchange.features if isinstance(exchange.features, dict) else {}
    selections: list[str] = []
    for base in _BASE_MARKET_TYPES:
        # ``features`` inherits templates for market families an exchange does
        # not actually expose.  CCXT's top-level ``has`` flag is the safe
        # family gate; feature metadata only refines supported subtypes.
        if not _supported(exchange.has.get(base)):
            continue
        value = features.get(base)
        if base in _CONTRACT_MARKET_TYPES and isinstance(value, dict):
            subtypes = [
                subtype
                for subtype in ("linear", "inverse")
                if value.get(subtype) is not None
            ]
            if subtypes:
                selections.extend(f"{base}.{subtype}" for subtype in subtypes)
            elif value:
                selections.append(base)
            continue
        selections.append(base)

    if selections:
        return tuple(dict.fromkeys(selections))
    return ()


def _history_limit(exchange: Any) -> int:
    limits: list[int] = []
    features = exchange.features if isinstance(exchange.features, dict) else {}
    for market_type in _market_types(exchange):
        base, subtype = market_selection_parts(market_type)
        value = features.get(base)
        if subtype is not None and isinstance(value, dict):
            value = value.get(subtype)
        if not isinstance(value, dict):
            continue
        fetch = value.get("fetchOHLCV")
        if not isinstance(fetch, dict):
            continue
        limit = fetch.get("limit")
        if isinstance(limit, int) and not isinstance(limit, bool) and limit > 0:
            limits.append(limit)
    return max(1, min(limits or [500]))


def _supported(value: Any) -> bool:
    return value is True or value == "emulated"


def _product_type(market_type: str) -> str:
    base, _subtype = market_selection_parts(market_type)
    return {
        "spot": "spot",
        "swap": "perpetual",
        "future": "delivery_future",
        "option": "option",
    }[base]


def _contract_family(market_type: str) -> str | None:
    base, subtype = market_selection_parts(market_type)
    if base not in _CONTRACT_MARKET_TYPES:
        return None
    return subtype or "exchange_default"


def _market_label(market_type: str) -> str:
    base, subtype = market_selection_parts(market_type)
    label = {
        "spot": "Spot",
        "swap": "Perpetual Swap",
        "future": "Delivery Future",
        "option": "Option",
    }[base]
    return f"{label} ({subtype.title()})" if subtype else label
