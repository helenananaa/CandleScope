from __future__ import annotations

import asyncio
from typing import Any

import aiohttp
import pytest
from ccxt.pro.binance import binance as CcxtBinanceSpot

from app.data_engine.ingestion.config import IngestionConfig
from app.data_engine.ingestion.models import StreamDescriptor, StreamType
from app.exchanges.ccxt_ext.binance_spot import CandleScopeBinanceSpot
from app.exchanges.ccxt_ext.profiles import BinanceSpotCcxtProfile
from app.exchanges.ccxt_ext import connector as ccxt_connector


def _refuse_connector(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ccxt_connector, "_status", ccxt_connector.ConnectorStatus(
        version="0.0.0", source_commit=None,
        problems=("ccxt 0.0.0 is outside >=4.5.60,<4.6",),
    ))


class _Client:
    url = "wss://stream.binance.com/ws"


def test_spot_hook_refuses_a_connector_outside_the_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    _refuse_connector(monkeypatch)

    with pytest.raises(ccxt_connector.CcxtCompatibilityError, match=r">=4\.5\.60,<4\.6"):
        CandleScopeBinanceSpot()


def test_spot_hook_preserves_raw_payload_before_projection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured = []
    monkeypatch.setattr(CcxtBinanceSpot, "handle_message", lambda *_args: "projected")
    driver = CandleScopeBinanceSpot(raw_event_sink=captured.append)
    payload = {
        "e": "depthUpdate",
        "E": 1_700_000_000_010,
        "s": "BTCUSDT",
        "U": 120,
        "u": 124,
        "b": [["100", "3"]],
        "a": [["101", "4"]],
    }

    assert driver.handle_message(_Client(), payload) == "projected"
    assert captured[0].channel == "depth"
    assert captured[0].symbol == "BTCUSDT"
    assert captured[0].market_type == "spot"
    assert "pu" not in captured[0].payload


def test_spot_profile_support_and_symbol_resolution_are_narrow() -> None:
    profile = BinanceSpotCcxtProfile()
    spot = StreamDescriptor(
        "BTCUSDT",
        StreamType.FULL_DEPTH,
        exchange="binance",
        market_type="spot",
        update_interval_ms=100,
    )
    futures = StreamDescriptor(
        "BTCUSDT",
        StreamType.FULL_DEPTH,
        exchange="binance",
        market_type="futures",
        update_interval_ms=100,
    )
    exchange = type(
        "Exchange",
        (),
        {
            "markets": {
                "BTC/USDT": {
                    "id": "BTCUSDT",
                    "symbol": "BTC/USDT",
                    "spot": True,
                },
                "BTC/USDT:USDT": {
                    "id": "BTCUSDT",
                    "symbol": "BTC/USDT:USDT",
                    "spot": False,
                },
            }
        },
    )()

    assert profile.supports(spot) is True
    assert profile.supports(futures) is False
    assert profile.resolve_symbol(exchange, spot) == "BTC/USDT"
    assert profile.runtime_key(IngestionConfig())[:2] == ("binance", "spot")


def test_spot_close_releases_owned_rest_session() -> None:
    async def run() -> None:
        driver = CandleScopeBinanceSpot()
        driver.open()
        assert isinstance(driver.session, aiohttp.ClientSession)
        session = driver.session

        await driver.close()

        assert session.closed is True
        assert driver.session is None

    asyncio.run(run())


def test_spot_profile_uses_official_standard_tls_stream_with_proxy() -> None:
    exchange = BinanceSpotCcxtProfile().create_exchange(
        IngestionConfig(proxy_mode="custom", http_proxy="http://127.0.0.1:7890"),
        raw_event_sink=None,
        lifecycle_sink=None,
    )
    assert exchange.urls["api"]["ws"]["spot"] == "wss://stream.binance.com:443/ws"
    assert exchange.urls["api"]["ws"]["future"] == "wss://fstream.binance.com/ws"
    assert exchange.urls["test"]["ws"]["spot"] == "wss://stream.testnet.binance.vision/ws"
    assert exchange.httpsProxy == "http://127.0.0.1:7890"
    assert exchange.wssProxy == "http://127.0.0.1:7890"
    assert exchange.timeout == 30_000


def test_spot_profile_uses_explicit_aggregate_trade_and_depth_rate() -> None:
    calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []

    class Exchange:
        async def watch_trades(self, *args: Any, **kwargs: Any) -> None:
            calls.append(("trades", args, kwargs))

        async def watch_order_book(self, *args: Any, **kwargs: Any) -> None:
            calls.append(("depth", args, kwargs))

    profile = BinanceSpotCcxtProfile()
    trade = StreamDescriptor(
        "BTCUSDT", StreamType.AGG_TRADE, exchange="binance", market_type="spot"
    )
    depth = StreamDescriptor(
        "BTCUSDT",
        StreamType.FULL_DEPTH,
        exchange="binance",
        market_type="spot",
        update_interval_ms=100,
    )

    async def run() -> None:
        await profile.watch(Exchange(), trade, "BTC/USDT")
        await profile.watch(Exchange(), depth, "BTC/USDT")

    asyncio.run(run())

    assert calls[0] == (
        "trades",
        ("BTC/USDT",),
        {"params": {"name": "aggTrade"}},
    )
    assert calls[1] == (
        "depth",
        ("BTC/USDT",),
        {"limit": 100, "params": {"watchOrderBookRate": 100}},
    )
