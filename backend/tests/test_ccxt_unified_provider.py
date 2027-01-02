from __future__ import annotations

import asyncio
import gc
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import aiohttp
import pytest

from app.exchanges.symbol_catalog import _catalog_refresh_requests
from app.data_engine.ingestion.config import IngestionConfig
from app.data_engine.ingestion.models import (
    SessionHealth,
    DataSource,
    RawMessage,
    StreamDescriptor,
    StreamType,
    TransportRequest,
)
from app.data_engine.ingestion.transport import TransportLayer
from app.data_engine.market_data.models import MarketChannel, TransportMode
from app.exchanges.ccxt_ext.catalog import (
    ccxt_catalog_summary,
    get_ccxt_catalog_entry,
)
from app.exchanges.ccxt_ext.generic import (
    CcxtUnifiedPlugin,
    CcxtUnifiedProfile,
    _create_exchange,
)
from app.exchanges.ccxt_ext.primary import OkxCombinedSummaryProfile
from app.exchanges.ccxt_ext.primary import create_binance_ccxt_plugin
from app.exchanges.ccxt_ext.provider import CcxtVenueBinding
from app.exchanges.ccxt_ext.runtime import CcxtRuntimePool, close_ccxt_exchange
from app.exchanges.ccxt_ext.session import CcxtProviderSession
from app.exchanges.ccxt_ext.unified import (
    CcxtUnifiedNormalizer,
    CcxtUnifiedOrderBookOutOfSync,
    CcxtUnifiedProjector,
)
from app.exchanges.registry import bootstrap_default_adapters, get_exchange_registry
from app.exchanges.symbols import normalize_symbol


@pytest.mark.parametrize("market_type", ["spot", "swap"])
def test_unified_okx_websocket_port_and_nonfatal_retirement_notice(market_type):
    driver = _create_exchange(get_ccxt_catalog_entry("okx"), IngestionConfig(),
                              market_type=market_type, websocket=True)
    assert driver.urls["api"]["ws"] == "wss://ws.okx.com/ws/v5"
    assert driver.urls["test"]["ws"] == "wss://wspap.okx.com/ws/v5"
    rejected = []
    client = type("Client", (), {"reject": lambda self, *args: rejected.append(args)})()
    driver.handle_message(client, {"event": "notice", "code": "64010"})
    assert rejected == []
    assert driver.handle_error_message(client, "pong") is True
    driver.handle_message(client, {"event": "error", "code": "60012", "msg": "Illegal request"})
    assert len(rejected) == 1


def _descriptor(
    stream_type: StreamType,
    *,
    market_type: str = "spot",
) -> StreamDescriptor:
    return StreamDescriptor(
        "BTC/USDT" if market_type == "spot" else "BTC/USDT:USDT",
        stream_type,
        interval="1m" if stream_type == StreamType.KLINE else None,
        depth_levels=5 if stream_type == StreamType.DEPTH else None,
        exchange="bybit",
        market_type=market_type,
    )


def test_pinned_catalog_registers_all_ids_with_ccxt_primary_venues() -> None:
    summary = ccxt_catalog_summary()
    assert summary == {
        "version": "4.5.60",
        "rest_exchange_ids": 105,
        "pro_exchange_ids": 77,
        "watch_ohlcv": 59,
        "watch_trades": 75,
        "watch_order_book": 76,
        "watch_ticker": 67,
        "watch_mark_price": 9,
        "watch_funding_rate": 9,
        "watch_liquidations": 10,
        "fetch_funding_rate_history": 50,
        "fetch_open_interest": 32,
        "fetch_open_interest_history": 15,
    }

    registry = bootstrap_default_adapters()
    assert len(registry.list_plugins()) == summary["rest_exchange_ids"] + 1
    assert registry.has("twelvedata")
    assert registry.get_plugin("binance").provider is registry.get_plugin("okx").provider
    assert registry.get_plugin("binance").provider is registry.get_provider("ccxt")
    assert registry.get_plugin("binance").protocol().__class__.__name__ == (
        "CcxtUnifiedProtocol"
    )
    assert "native_transport.retired" in (
        registry.get_plugin("okx").capabilities().protocol_features
    )
    assert isinstance(registry.get_plugin("bybit"), CcxtVenueBinding)
    assert registry.get_plugin("bybit").provider is registry.get_provider("ccxt")


def test_catalog_routes_market_families_and_capabilities_fail_closed() -> None:
    assert get_ccxt_catalog_entry("kraken").market_types == ("spot",)
    assert get_ccxt_catalog_entry("alpaca").market_types == ("spot",)
    assert set(get_ccxt_catalog_entry("bybit").market_types) == {
        "spot",
        "swap.linear",
        "swap.inverse",
        "future.linear",
        "future.inverse",
        "option",
    }
    assert get_ccxt_catalog_entry("aster").market_types == ()
    assert get_ccxt_catalog_entry("derive").market_types == ()
    unclassified = CcxtUnifiedPlugin(get_ccxt_catalog_entry("aster")).capabilities()
    assert unclassified.capability_schema_version == 1
    assert unclassified.markets == []
    assert unclassified.channels == []

    plugin = CcxtUnifiedPlugin(get_ccxt_catalog_entry("bybit"))
    capabilities = plugin.capabilities()
    depth = capabilities.channel_capability(MarketChannel.DEPTH, "spot")
    assert depth is not None
    assert depth.delivery.value == "snapshot"
    assert depth.delta is False
    assert depth.sequence == "none"
    assert depth.supports_transport(TransportMode.PLUGIN_STREAM)
    assert "orderbook.ccxt_managed_snapshot" in capabilities.protocol_features
    assert capabilities.channel_capability(MarketChannel.FULL_DEPTH, "spot") is None


def test_gate_metric_history_is_advertised_for_perpetuals_only() -> None:
    caps = CcxtUnifiedPlugin(get_ccxt_catalog_entry("gate")).capabilities()
    for channel in (MarketChannel.OPEN_INTEREST, MarketChannel.FUNDING_RATE):
        for swap in ("swap.linear", "swap.inverse"):
            capability = caps.channel_capability(channel, swap)
            assert capability is not None and capability.history
        for delivery in ("future.linear", "future.inverse"):
            assert caps.channel_capability(channel, delivery) is None


def test_gate_open_interest_uses_second_bounds_with_pinned_ccxt(monkeypatch: Any) -> None:
    from ccxt.async_support import gate

    start_s, end_s = 1_794_200_700, 1_794_202_800
    symbol = "BTC/USDT:USDT"
    exchange = gate()
    market = {
        "id": "BTC_USDT", "symbol": symbol, "swap": True, "linear": True,
        "settleId": "usdt",
    }
    exchange.markets = {symbol: market}
    calls = []

    async def load_markets():
        return exchange.markets

    async def fetch_stats(params):
        calls.append(params)
        return [
            {"time": start_s - 300, "open_interest": "10", "open_interest_usd": "20"},
            {"time": start_s, "open_interest": "11", "open_interest_usd": "22"},
            {"time": end_s, "open_interest": "12", "open_interest_usd": "24"},
            {"time": end_s + 300, "open_interest": "13", "open_interest_usd": "26"},
        ]

    monkeypatch.setattr(exchange, "load_markets", load_markets)
    monkeypatch.setattr(exchange, "publicFuturesGetSettleContractStats", fetch_stats)
    monkeypatch.setattr(
        "app.exchanges.ccxt_ext.generic._create_exchange", lambda *_args, **_kwargs: exchange,
    )
    config = IngestionConfig(proxy_mode="none")
    plugin = CcxtUnifiedPlugin(get_ccxt_catalog_entry("gate"))
    descriptor = StreamDescriptor(
        "BTC_USDT", StreamType.OPEN_INTEREST, interval="5m", exchange="gate",
        market_type="swap.linear",
    )

    async def run():
        try:
            rows = await plugin.fetch_history_with_config(
                TransportRequest(
                    descriptor, limit=30, start_ms=start_s * 1000 - 1,
                    end_ms=end_s * 1000 + 999, history=True,
                ),
                config,
            )
            empty = await plugin.fetch_history_with_config(
                TransportRequest(
                    descriptor, limit=30, start_ms=start_s * 1000 + 1,
                    end_ms=start_s * 1000 + 999, history=True,
                ),
                config,
            )
            assert empty == []
            return rows
        finally:
            await plugin.close_history_transport(config)

    rows = asyncio.run(run())
    assert calls == [{
        "contract": "BTC_USDT", "settle": "usdt", "interval": "5m",
        "limit": 8, "from": start_s, "to": end_s,
    }]
    normalizer = plugin.normalizer(config, descriptor)
    parsed = [normalizer.parse(row) for row in rows]
    assert [event.event_time_ms for event in parsed] == [start_s * 1000, end_s * 1000]
    assert [event.data["open_interest"] for event in parsed] == [11, 12]
    assert [event.data["open_interest_value"] for event in parsed] == [22, 24]


def test_generic_provider_flag_controls_websocket_routing() -> None:
    descriptor = _descriptor(StreamType.TRADE)

    assert TransportLayer(IngestionConfig()).supports_ws(descriptor) is True
    disabled = TransportLayer(
        IngestionConfig(ccxt_unified_stream_enabled=False),
    )
    assert disabled.supports_ws(descriptor) is False
    assert disabled.create_provider_session(descriptor) is None


def test_primary_venue_maps_futures_to_ccxt_linear_swap() -> None:
    registry = bootstrap_default_adapters()
    descriptor = StreamDescriptor(
        "BTCUSDT",
        StreamType.MARK_PRICE,
        exchange="binance",
        market_type="futures",
    )
    plugin = registry.get_plugin("binance")

    assert plugin.supports_provider_stream(descriptor) is True
    assert plugin.supports_provider_stream(
        StreamDescriptor(
            "BTCUSDT",
            StreamType.LIQUIDATION,
            exchange="binance",
            market_type="spot",
        )
    ) is False


def test_unified_derivatives_summary_keeps_mark_index_and_funding() -> None:
    descriptor = StreamDescriptor(
        "BTCUSDT",
        StreamType.MARK_PRICE,
        exchange="binance",
        market_type="futures",
    )
    projector = CcxtUnifiedProjector(
        exchange_id="binance",
        market_type="futures",
        descriptor=descriptor,
    )
    projected = projector.project(
        {
            "timestamp": 1_700_000_000_000,
            "markPrice": 101.5,
            "indexPrice": 101.0,
            "info": {"r": "0.0001", "T": 1_700_028_800_000},
        },
        received_at_ms=1_700_000_000_001,
    )
    event = CcxtUnifiedNormalizer(descriptor).parse(
        RawMessage(
            payload=projected[0].payload,
            source=DataSource.WEBSOCKET,
            stream_type=StreamType.MARK_PRICE,
            received_at_ms=1_700_000_000_001,
        )
    )

    assert event is not None
    assert event.data == {
        "mark_price": 101.5,
        "index_price": 101.0,
        "funding_rate": 0.0001,
        "next_funding_time_ms": 1_700_028_800_000,
    }


def test_okx_summary_profile_combines_three_ccxt_channels() -> None:
    class Exchange:
        markets = {
            "BTC/USDT:USDT": {
                "symbol": "BTC/USDT:USDT",
                "base": "BTC",
                "quote": "USDT",
                "swap": True,
            },
            "BTC/USDT": {
                "symbol": "BTC/USDT",
                "base": "BTC",
                "quote": "USDT",
                "spot": True,
            },
        }

        def market(self, symbol: str) -> dict[str, Any]:
            return self.markets[symbol]

        async def watch_mark_price(self, symbol: str) -> dict[str, Any]:
            assert symbol == "BTC/USDT:USDT"
            return {"markPrice": 101, "timestamp": 1000, "info": {"markPx": "101"}}

        async def watch_ticker(
            self,
            symbol: str,
            params: dict[str, Any],
        ) -> dict[str, Any]:
            assert (symbol, params) == ("BTC/USDT", {"channel": "index-tickers"})
            return {"indexPrice": 100, "timestamp": 1001, "info": {"idxPx": "100"}}

        async def watch_funding_rate(self, symbol: str) -> dict[str, Any]:
            assert symbol == "BTC/USDT:USDT"
            return {
                "fundingRate": 0.0001,
                "fundingTimestamp": 1002,
                "nextFundingTimestamp": 2000,
                "info": {"fundingRate": "0.0001"},
            }

    async def run() -> None:
        profile = OkxCombinedSummaryProfile(get_ccxt_catalog_entry("okx"))
        exchange = Exchange()
        descriptor = StreamDescriptor(
                "BTC-USDT-SWAP",
                StreamType.INDEX_PRICE,
                exchange="okx",
                market_type="futures",
            )
        assert profile.supports(descriptor) is True
        result: dict[str, Any] = {}
        for _attempt in range(3):
            result = await profile.watch(
                exchange,
                descriptor,
                "BTC/USDT:USDT",
            )
            if {"markPrice", "indexPrice", "fundingRate"}.issubset(result):
                break
        assert result["markPrice"] == 101
        assert result["indexPrice"] == 100
        assert result["fundingRate"] == 0.0001
        assert result["nextFundingTimestamp"] == 2000
        assert result["timestamp"] == 1001
        concurrent = await asyncio.gather(
            profile.watch(exchange, descriptor, "BTC/USDT:USDT"),
            profile.watch(exchange, descriptor, "BTC/USDT:USDT"),
        )
        assert all(
            {"markPrice", "indexPrice", "fundingRate"}.issubset(value)
            for value in concurrent
        )
        await profile.close()

    asyncio.run(run())


def test_okx_summary_runtime_pool_isolates_pending_tasks_by_symbol(monkeypatch) -> None:
    class Exchange(_UnifiedFakeExchange):
        def __init__(self):
            super().__init__()
            self.clients = {"wss://example.test": object()}
            self.markets = {}
            for base in ("BTC", "ETH"):
                spot = f"{base}/USDT"
                swap = f"{spot}:USDT"
                self.markets[spot] = {"symbol": spot, "base": base, "quote": "USDT", "spot": True}
                self.markets[swap] = {
                    "symbol": swap, "base": base, "quote": "USDT", "swap": True, "linear": True,
                    "id": f"{base}-USDT-SWAP",
                }

        def market(self, symbol):
            return self.markets[symbol]

        async def watch_mark_price(self, symbol):
            return await marks[symbol].get()

        async def watch_ticker(self, symbol, params):
            assert params == {"channel": "index-tickers"}
            await index_ready[symbol].wait()
            return {"indexPrice": index_prices[symbol], "timestamp": 1001}

        async def watch_funding_rate(self, symbol):
            await asyncio.Future()

    index_prices = {"BTC/USDT": 100, "ETH/USDT": 200}
    marks = {f"{symbol}:USDT": asyncio.Queue() for symbol in index_prices}
    index_ready = {symbol: asyncio.Event() for symbol in index_prices}
    monkeypatch.setattr(OkxCombinedSummaryProfile, "create_exchange", lambda *_args, **_kwargs: Exchange())

    async def run():
        pool = CcxtRuntimePool()
        profile = OkxCombinedSummaryProfile(get_ccxt_catalog_entry("okx"))
        config = IngestionConfig()
        btc_mark = StreamDescriptor("BTC-USDT-SWAP", StreamType.MARK_PRICE, exchange="okx", market_type="futures")
        btc_index = StreamDescriptor("btc-usdt-swap", StreamType.INDEX_PRICE, exchange="okx", market_type="futures")
        eth_mark = StreamDescriptor("ETH-USDT-SWAP", StreamType.MARK_PRICE, exchange="okx", market_type="futures")

        @asynccontextmanager
        async def leased(descriptor):
            runtime = await pool.acquire(profile, config, descriptor)
            try:
                yield runtime
            finally:
                await pool.release(runtime, descriptor)

        async with leased(eth_mark) as eth, leased(btc_mark) as btc:
            async with leased(btc_index) as btc_summary:
                assert btc_summary is btc
                btc_symbol = btc.resolve_symbol(btc_mark)
                marks[btc_symbol].put_nowait({"markPrice": 101, "timestamp": 1000})
                first = await asyncio.wait_for(btc.watch(btc_mark, btc_symbol), timeout=1)
                assert first["markPrice"] == 101
                assert not btc.profile._tasks["index"].done()

                eth_watch = asyncio.create_task(eth.watch(eth_mark, eth.resolve_symbol(eth_mark)))
                index_ready["ETH/USDT"].set()
                index_ready["BTC/USDT"].set()
                eth_result = await asyncio.wait_for(eth_watch, timeout=1)
                assert eth_result["indexPrice"] == 200
                assert "markPrice" not in eth_result
                btc_result = await asyncio.wait_for(btc_summary.watch(btc_index, btc_symbol), timeout=1)
                assert (btc_result["markPrice"], btc_result["indexPrice"]) == (101, 100)
                assert btc is not eth

                diagnostics = pool.snapshot()["runtimes"]
                assert sorted(row["references"] for row in diagnostics.values()) == [1, 2]
                assert sum(row["physical_websockets"] for row in diagnostics.values()) == 2
                assert await pool.recycle_all_websockets() == dict.fromkeys(diagnostics, 1)
                assert btc.exchange.clean_ws_calls == eth.exchange.clean_ws_calls == 1
                await asyncio.wait_for(btc.watch(btc_mark, btc_symbol), timeout=1)
                pending_funding = btc.profile._tasks["funding"]

            assert btc.exchange.close_calls == 0
            assert not pending_funding.done()

        assert btc.exchange.close_calls == eth.exchange.close_calls == 1
        assert pending_funding.cancelled()
        assert btc.profile._tasks == btc.profile._latest == {}
        assert pool.snapshot() == {"runtimes": {}}

    asyncio.run(run())


def test_generic_catalog_refresh_is_lazy_but_explicit_selection_is_allowed() -> None:
    eager_ids = {exchange_id for exchange_id, _market, _adapter in _catalog_refresh_requests()}
    assert eager_ids == {"binance", "okx"}

    explicit = _catalog_refresh_requests(exchange="bybit", market_type="spot")
    assert [(exchange_id, market) for exchange_id, market, _adapter in explicit] == [
        ("bybit", "spot"),
    ]


def test_generic_symbol_normalization_preserves_ccxt_unified_symbol() -> None:
    assert normalize_symbol("btc/usdt:usdt", "bybit", "swap.linear") == (
        "btc/usdt:usdt"
    )
    assert normalize_symbol("btc-usdt-swap", "binance", "futures") == "BTCUSDT"


def test_unified_kline_projection_emits_one_closure_transition() -> None:
    descriptor = StreamDescriptor("BTC/USDT", StreamType.KLINE, interval="1m", exchange="gate")
    projector = CcxtUnifiedProjector(
        exchange_id="gate",
        market_type="spot",
        descriptor=descriptor,
    )
    first_open = 1_700_000_040_000
    first = [first_open, 10, 12, 9, 11, 3]
    second = [first_open + 60_000, 11, 13, 10, 12, 4]

    initial = projector.project([first], received_at_ms=first_open + 1_000)
    transition = projector.project([first, second], received_at_ms=second[0] + 1_000)
    repeated = projector.project([first, second], received_at_ms=second[0] + 2_000)

    assert len(initial) == 1
    assert initial[0].payload["is_closed"] is False
    assert [item.payload["is_closed"] for item in transition] == [True, False]
    assert repeated == ()

    message = RawMessage(
        payload=transition[0].payload,
        source=DataSource.WEBSOCKET,
        stream_type=StreamType.KLINE,
        received_at_ms=second[0] + 1_000,
    )
    event = CcxtUnifiedNormalizer(descriptor).parse(message)
    assert event is not None
    assert event.source == DataSource.PLUGIN
    assert event.data["is_closed"] is True
    assert event.data["open_time"] == first_open


@pytest.mark.parametrize("preview_high", ["74854.2", "74854.4"])
def test_bybit_live_close_preserves_venue_confirmation_and_final_volume(tmp_path, monkeypatch, preview_high) -> None:
    async def run():
        descriptor = StreamDescriptor("BTCUSDT", StreamType.KLINE, interval="5m",
                                      exchange="bybit", market_type="swap.linear")
        profile = CcxtUnifiedProfile(get_ccxt_catalog_entry("bybit"), "swap.linear")
        exchange = profile.create_exchange(IngestionConfig(proxy_mode="none"),
                                           raw_event_sink=None, lifecycle_sink=None)
        projector = CcxtUnifiedProjector(exchange_id="bybit", market_type="swap.linear",
                                         descriptor=descriptor)
        normalizer = CcxtUnifiedNormalizer(descriptor)
        opened = 1_794_199_800_000
        confirmed = {"start": opened, "end": opened + 299_999, "confirm": True,
                     "open": "74826.6", "high": "74854.3", "low": "74758.7",
                     "close": "74766.1", "volume": "183.532"}
        preview = {**confirmed, "confirm": False, "high": preview_high, "volume": "183.414"}
        successor = {**preview, "start": opened + 300_000, "end": opened + 599_999}

        def project(candle):
            return projector.project([exchange.parse_ws_ohlcv(candle)])

        try:
            preview_events = project(preview)
            assert [event.payload["is_closed"] for event in preview_events] == [False]
            assert [event.payload["is_closed"] for event in project(successor)] == [False]
            wrong_end = project({**confirmed, "end": opened + 300_000})[0]
            assert normalizer.parse(RawMessage(payload=wrong_end.payload, source=DataSource.WEBSOCKET,
                stream_type=StreamType.KLINE, received_at_ms=opened + 300_000)) is None
            close_events = project(confirmed)
            assert [event.payload["is_closed"] for event in close_events] == [True]
            event = normalizer.parse(RawMessage(payload=close_events[0].payload, source=DataSource.WEBSOCKET,
                stream_type=StreamType.KLINE, received_at_ms=opened + 300_000))
            assert event is not None
            assert event.data["is_closed"] is True and event.data["volume"] == 183.532
            assert event.data["bybit_close_confirmed"] is True
            unproved = dict(close_events[0].payload)
            del unproved["source_close_time_ms"]
            assert not normalizer.parse(RawMessage(
                payload=unproved, source=DataSource.WEBSOCKET, stream_type=StreamType.KLINE,
                received_at_ms=opened + 300_000,
            )).data["is_closed"]

            from app.data_engine.bar_aggregator import aggregator as aggregator_module
            from app.data_engine.data_manager.manager import DataManager
            from app.data_engine.storage import klines_repo

            now_ms = opened + 299_000
            monkeypatch.setattr(aggregator_module, "time", SimpleNamespace(time=lambda: now_ms / 1000))
            monkeypatch.setattr(klines_repo, "KLINES_DB_PATH", tmp_path / "live.sqlite")
            klines_repo.init_klines_storage()
            manager = DataManager()
            manager.set_storage(klines_repo.KlinesRepoAdapter())
            manager._started = True  # Enable the production bridge without opening exchange sockets.
            agg = manager.bar_aggregator
            agg.add_target("BTCUSDT", "5m", exchange="bybit", market_type="swap.linear")
            agg.add_target("BTCUSDT", "10m", exchange="bybit", market_type="swap.linear")
            preview_event = normalizer.parse(RawMessage(
                payload=preview_events[0].payload, source=DataSource.WEBSOCKET,
                stream_type=StreamType.KLINE, received_at_ms=opened + 299_000,
            ))
            await agg.on_market_event(preview_event)
            now_ms = opened + 300_000
            await agg.on_market_event(event)
            [saved] = klines_repo.query_klines("BTCUSDT", "5m", exchange="bybit", market_type="swap.linear")
            assert saved["source"] == "bybit_ws_confirmed"
            assert saved["high"] == 74854.3 and saved["volume"] == 183.532
            assert project(preview) == ()
            assert project({**preview, "confirm": None}) == ()
            assert project(confirmed) == ()
            assert project({**successor, "confirm": "true"}) == ()
            [unconfirmed] = project({**successor, "confirm": None, "volume": "183.415"})
            assert unconfirmed.payload["is_closed"] is False
            assert "source_close_time_ms" not in unconfirmed.payload

            [final_leaf] = project({**successor, "confirm": True, "open": "74766.1",
                                    "high": "74780.0", "volume": "20.005"})
            final_event = normalizer.parse(RawMessage(
                payload=final_leaf.payload, source=DataSource.WEBSOCKET,
                stream_type=StreamType.KLINE, received_at_ms=opened + 600_000,
            ))
            now_ms = opened + 600_000
            await agg.on_market_event(final_event)
            await manager.aggregator_bridge.delivery.stop()
            await manager.event_bus.close()
            [derived] = klines_repo.query_klines("BTCUSDT", "10m", exchange="bybit", market_type="swap.linear")
            assert derived["source"] == "data_manager_composite_closed"
            assert derived["open_time"] == opened and derived["volume"] == pytest.approx(203.537)
            assert derived["high"] == 74854.3
        finally:
            await exchange.close()

    asyncio.run(run())


def test_unified_trades_are_deduplicated_without_false_continuity() -> None:
    descriptor = _descriptor(StreamType.TRADE)
    projector = CcxtUnifiedProjector(
        exchange_id="bybit",
        market_type="spot",
        descriptor=descriptor,
    )
    trade = {
        "id": "10000",
        "timestamp": 1_700_000_000_000,
        "price": 10,
        "amount": 2,
        "side": "buy",
    }
    projected = projector.project([trade], received_at_ms=1_700_000_000_001)
    assert len(projected) == 1
    assert projector.project([trade], received_at_ms=1_700_000_000_002) == ()

    event = CcxtUnifiedNormalizer(descriptor).parse(
        RawMessage(
            payload=projected[0].payload,
            source=DataSource.WEBSOCKET,
            stream_type=StreamType.TRADE,
            received_at_ms=1_700_000_000_001,
        )
    )
    assert event is not None
    assert event.dedup_key == 10000
    assert event.continuity_key is None


def test_unified_order_book_is_bounded_snapshot_with_local_revision() -> None:
    descriptor = _descriptor(StreamType.DEPTH)
    projector = CcxtUnifiedProjector(
        exchange_id="bybit",
        market_type="spot",
        descriptor=descriptor,
    )
    book = {
        "timestamp": 1_700_000_000_000,
        "nonce": 123,
        "bids": [[9, 1], [10, 2], [8, 3], [7, 4], [6, 5], [5, 6]],
        "asks": [[11, 2], [13, 1], [12, 3], [14, 4], [15, 5], [16, 6]],
    }
    first = projector.project(book, received_at_ms=1_700_000_000_001)[0]
    second = projector.project(book, received_at_ms=1_700_000_000_002)[0]
    assert first.payload["local_revision"] >= 1
    assert second.payload["local_revision"] == first.payload["local_revision"] + 1

    event = CcxtUnifiedNormalizer(descriptor).parse(
        RawMessage(
            payload=first.payload,
            source=DataSource.WEBSOCKET,
            stream_type=StreamType.DEPTH,
            received_at_ms=1_700_000_000_001,
        )
    )
    assert event is not None
    assert event.data["source_quality"] == "ccxt_managed_snapshot"
    assert event.data["last_update_id"] == first.payload["local_revision"]
    assert len(event.data["bids"]) == 5
    assert event.data["bids"][0] == [10.0, 2.0]
    assert event.data["asks"][0] == [11.0, 2.0]


def test_unified_order_book_projection_freezes_ccxt_mutable_cache() -> None:
    descriptor = _descriptor(StreamType.DEPTH)
    projector = CcxtUnifiedProjector(
        exchange_id="bybit",
        market_type="spot",
        descriptor=descriptor,
    )
    book = {
        "timestamp": 1_700_000_000_000,
        "bids": [[10, 2]],
        "asks": [[11, 3]],
    }

    projected = projector.project(book, received_at_ms=1_700_000_000_001)[0]
    book["bids"][0][0] = 12
    book["asks"][0][1] = 99

    frozen = projected.payload["value"]
    assert frozen["bids"] == [[10, 2]]
    assert frozen["asks"] == [[11, 3]]


def test_unified_order_book_projection_fails_before_publishing_crossed_cache() -> None:
    descriptor = _descriptor(StreamType.DEPTH)
    projector = CcxtUnifiedProjector(
        exchange_id="bybit",
        market_type="spot",
        descriptor=descriptor,
    )

    with pytest.raises(CcxtUnifiedOrderBookOutOfSync, match="empty or crossed"):
        projector.project(
            {"bids": [[12, 1]], "asks": [[11, 1]]},
            received_at_ms=1_700_000_000_001,
        )


def test_profile_lets_ccxt_choose_venue_depth_before_local_bounding() -> None:
    class Exchange:
        async def watch_order_book(self, symbol: str) -> dict[str, Any]:
            assert symbol == "BTC/USDT"
            return {"bids": [[10, 1]], "asks": [[11, 1]]}

    session_profile = CcxtUnifiedProfile(get_ccxt_catalog_entry("bybit"), "spot")
    result = asyncio.run(
        session_profile.watch(
            Exchange(),
            _descriptor(StreamType.DEPTH),
            "BTC/USDT",
        )
    )
    assert result["bids"] == [[10, 1]]


def test_ccxt_close_requests_rest_and_websocket_cleanup() -> None:
    class Exchange:
        def __init__(self) -> None:
            self.clean_instance_data: bool | None = None

        async def close(self, clean_instance_data: bool = False) -> None:
            self.clean_instance_data = clean_instance_data

    exchange = Exchange()
    asyncio.run(close_ccxt_exchange(exchange))
    assert exchange.clean_instance_data is True


class _UnifiedFakeExchange:
    def __init__(self) -> None:
        self.markets = {
            "BTC/USDT": {
                "id": "BTCUSDT",
                "symbol": "BTC/USDT",
                "spot": True,
            }
        }
        self.results: asyncio.Queue[Any] = asyncio.Queue()
        self.close_calls = 0
        self.clean_ws_calls = 0

    async def load_markets(self) -> None:
        return None

    async def close(self, clean_instance_data: bool = False) -> None:
        del clean_instance_data
        self.close_calls += 1

    async def close_ws_clients(self) -> None:
        return None

    def clean_ws_data(self) -> None:
        self.clean_ws_calls += 1


class _UnifiedFakeProfile:
    exchange_id = "bybit"
    market_type = "spot"

    def __init__(self) -> None:
        self.exchange = _UnifiedFakeExchange()

    @staticmethod
    def supports(descriptor: StreamDescriptor) -> bool:
        return descriptor.stream_type in {StreamType.TRADE, StreamType.DEPTH}

    def create_exchange(
        self,
        config: IngestionConfig,
        *,
        raw_event_sink: Any,
        lifecycle_sink: Any,
    ) -> _UnifiedFakeExchange:
        del config, raw_event_sink, lifecycle_sink
        return self.exchange

    @staticmethod
    def resolve_symbol(
        exchange: _UnifiedFakeExchange,
        descriptor: StreamDescriptor,
    ) -> str:
        del exchange, descriptor
        return "BTC/USDT"

    @staticmethod
    async def watch(
        exchange: _UnifiedFakeExchange,
        descriptor: StreamDescriptor,
        ccxt_symbol: str,
    ) -> Any:
        del descriptor, ccxt_symbol
        return await exchange.results.get()

    @staticmethod
    def matches(event: Any, descriptor: StreamDescriptor) -> bool:
        del event, descriptor
        return False

    @staticmethod
    def runtime_key(config: IngestionConfig) -> tuple[str, ...]:
        del config
        return ("unified-fake",)

    def make_projector(self, descriptor: StreamDescriptor) -> CcxtUnifiedProjector:
        return CcxtUnifiedProjector(
            exchange_id=self.exchange_id,
            market_type=self.market_type,
            descriptor=descriptor,
        )


def test_provider_session_forwards_unified_watch_results_and_releases_runtime() -> None:
    async def run() -> None:
        profile = _UnifiedFakeProfile()
        session = CcxtProviderSession(
            config=IngestionConfig(ws_stale_timeout=1.0),
            descriptor=_descriptor(StreamType.TRADE),
            profile=profile,
            pool=CcxtRuntimePool(),
        )
        messages: list[RawMessage] = []

        async def on_message(message: RawMessage) -> None:
            messages.append(message)

        session.on_message(on_message)
        await session.start()
        await profile.exchange.results.put(
            [
                {
                    "id": "abc",
                    "timestamp": 1_700_000_000_000,
                    "price": 10,
                    "amount": 1,
                    "side": "sell",
                }
            ]
        )
        for _attempt in range(100):
            if messages:
                break
            await asyncio.sleep(0.01)

        assert len(messages) == 1
        assert messages[0].payload["schema"] == "candlescope.ccxt.unified/1"
        await session.stop()
        assert profile.exchange.close_calls == 1

    asyncio.run(run())


def test_shared_reset_notifies_all_sessions_without_watch_cancellation():
    async def run():
        class Profile(_UnifiedFakeProfile):
            def __init__(self):
                super().__init__()
                self.exchange.clients = {"wss://example.test": object()}
                self.queues = {symbol: asyncio.Queue() for symbol in ("BTC/USDT", "ETH/USDT")}
            async def watch(self, exchange, descriptor, ccxt_symbol):
                return await self.queues[descriptor.symbol].get()
        profile, pool = Profile(), CcxtRuntimePool()
        sessions, received = [], []
        async def delivered(message):
            received.append(message)
        async def until(predicate):
            async with asyncio.timeout(2):
                while not predicate():
                    await asyncio.sleep(.001)
        try:
            for symbol in profile.queues:
                session = CcxtProviderSession(config=IngestionConfig(ws_stale_timeout=10),
                    descriptor=StreamDescriptor(symbol, StreamType.DEPTH, depth_levels=5, exchange="bybit"),
                    profile=profile, pool=pool)
                session.on_message(delivered)
                sessions.append(session)
                await session.start()
                profile.queues[symbol].put_nowait({"bids": [[10, 1]], "asks": [[11, 1]]})
            await until(lambda: len(received) == 2)
            await pool.recycle_all_websockets()  # Fake closer does NOT cancel watch futures.
            await until(lambda: all(s.health == SessionHealth.RECONNECTING for s in sessions))
            for queue in profile.queues.values():
                queue.put_nowait({"bids": [[12, 1]], "asks": [[13, 1]]})
            await until(lambda: all(s.snapshot()["metrics"]["counters"].get("obsolete_watch_results") == 1 for s in sessions))
            assert len(received) == 2  # Old-generation watch completions cannot restore state.
            for queue in profile.queues.values():
                queue.put_nowait({"bids": [[14, 1]], "asks": [[15, 1]]})
            await until(lambda: len(received) == 4)
            assert all(s.health == SessionHealth.CONNECTED for s in sessions)
        finally:
            await asyncio.gather(*(s.stop() for s in sessions))
    asyncio.run(run())


def test_interrupted_unified_kline_does_not_finalize_old_preview():
    descriptor = StreamDescriptor("BTC/USDT", StreamType.KLINE, interval="1m", exchange="gate")
    projector = CcxtUnifiedProjector(exchange_id="gate", market_type="spot", descriptor=descriptor)
    opened = 1_700_000_040_000
    first = projector.project([[opened, 10, 11, 9, 10, 1]])
    assert first[0].payload["is_closed"] is False
    projector.source_interrupted()
    resumed = projector.project([[opened + 120_000, 12, 13, 11, 12, 2]])
    assert [e.payload["value"][0] for e in resumed] == [opened + 120_000]
    assert resumed[0].payload["is_closed"] is False


def test_provider_session_rebuilds_runtime_after_crossed_unified_book() -> None:
    async def run() -> None:
        profile = _UnifiedFakeProfile()
        session = CcxtProviderSession(
            config=IngestionConfig(
                ws_stale_timeout=1.0,
                ws_reconnect_delay_initial=0.001,
                ws_reconnect_delay_max=0.001,
            ),
            descriptor=_descriptor(StreamType.DEPTH),
            profile=profile,
            pool=CcxtRuntimePool(),
        )
        messages: list[RawMessage] = []

        async def on_message(message: RawMessage) -> None:
            messages.append(message)

        session.on_message(on_message)
        await session.start()
        await profile.exchange.results.put(
            {"bids": [[12, 1]], "asks": [[11, 1]]},
        )
        for _attempt in range(100):
            if profile.exchange.clean_ws_calls:
                break
            await asyncio.sleep(0.01)
        await profile.exchange.results.put(
            {"bids": [[10, 1]], "asks": [[11, 1]]},
        )
        for _attempt in range(100):
            if messages:
                break
            await asyncio.sleep(0.01)

        assert len(messages) == 1
        snapshot = session.snapshot()
        assert snapshot["runtime"]["websocket_generation"] == 1
        assert snapshot["metrics"]["counters"]["runtime_rebuilds"] == 1
        assert profile.exchange.clean_ws_calls == 1
        await session.stop()
        assert profile.exchange.close_calls == 1

    asyncio.run(run())


class _CountingRestExchange(_UnifiedFakeExchange):
    def __init__(self) -> None:
        super().__init__()
        self.load_calls = 0
        self.ticker_calls = 0

    async def load_markets(self, reload: bool = False) -> None:
        del reload
        self.load_calls += 1

    async def fetch_ohlcv(
        self,
        symbol: str,
        timeframe: str,
        since: int | None,
        limit: int,
        *,
        params: dict[str, int],
    ) -> list[list[Any]]:
        assert (symbol, timeframe, since, limit, params) == (
            "BTC/USDT",
            "1m",
            1_700_000_040_000,
            2,
            {"end": 1_700_000_100_000},
        )
        return [[1_700_000_040_000, 10, 12, 9, 11, 3]]

    async def fetch_ticker(self, symbol: str) -> dict[str, Any]:
        assert symbol == "BTC/USDT"
        self.ticker_calls += 1
        return {"symbol": symbol, "last": 11.0, "timestamp": 1_700_000_000_000}

    async def fetch_order_book(self, symbol: str) -> dict[str, Any]:
        assert symbol == "BTC/USDT"
        return {
            "timestamp": 1_700_000_000_000,
            "bids": [[10, 2]],
            "asks": [[11, 3]],
        }


def _counting_exchange_factory(
    monkeypatch: Any,
) -> list[_CountingRestExchange]:
    created: list[_CountingRestExchange] = []

    def create(*_args: Any, **_kwargs: Any) -> _CountingRestExchange:
        exchange = _CountingRestExchange()
        created.append(exchange)
        return exchange

    monkeypatch.setattr("app.exchanges.ccxt_ext.generic._create_exchange", create)
    return created


def test_generic_rest_fetch_reuses_pooled_exchange_and_returns_unified_rows(
    monkeypatch: Any,
) -> None:
    created = _counting_exchange_factory(monkeypatch)
    plugin = CcxtUnifiedPlugin(get_ccxt_catalog_entry("bybit"))
    config = IngestionConfig(proxy_mode="none")
    request = TransportRequest(
        descriptor=_descriptor(StreamType.KLINE),
        limit=2,
        start_ms=1_700_000_040_000,
        end_ms=1_700_000_100_000,
    )

    async def run() -> list[RawMessage]:
        assert plugin.history_transport_snapshot(config) is None
        rows = await plugin.fetch_history_with_config(request, config)
        await plugin.fetch_history_with_config(request, config)
        snapshot = plugin.history_transport_snapshot(config)
        assert snapshot is not None
        assert snapshot["clients_created"] == 1
        assert snapshot["client_reuses"] == 1
        assert snapshot["requests"] == 2
        assert created[0].close_calls == 0
        await plugin.close_history_transport(config)
        return rows

    rows = asyncio.run(run())

    assert len(rows) == 1
    assert rows[0].source == DataSource.HTTP
    assert rows[0].payload["schema"] == "candlescope.ccxt.unified/1"
    assert len(created) == 1
    assert created[0].load_calls == 1
    assert created[0].close_calls == 1
    assert plugin.history_transport_snapshot(config) is None


def test_order_book_revisions_keep_rising_across_projector_rebuild_and_rest(
    monkeypatch: Any,
) -> None:
    # A live feed keeps its partial-book engine state while its CCXT session
    # rebuilds the projector (runtime reattach) or falls back to REST
    # snapshots.  A revision that restarts there is rejected as stale until it
    # passes the old count, so the panel stays stale for as long as the feed
    # had already run.
    _counting_exchange_factory(monkeypatch)
    descriptor = _descriptor(StreamType.DEPTH)
    book = {"timestamp": 1_700_000_000_000, "bids": [[10, 2]], "asks": [[11, 3]]}

    def project(projector: CcxtUnifiedProjector) -> int:
        return projector.project(book, received_at_ms=1_700_000_000_001)[0].payload[
            "local_revision"
        ]

    before = CcxtUnifiedProjector(exchange_id="bybit", market_type="spot", descriptor=descriptor)
    last_before_rebuild = max(project(before) for _ in range(5))
    rebuilt = CcxtUnifiedProjector(exchange_id="bybit", market_type="spot", descriptor=descriptor)
    after_rebuild = project(rebuilt)
    assert after_rebuild > last_before_rebuild

    plugin = CcxtUnifiedPlugin(get_ccxt_catalog_entry("bybit"))
    config = IngestionConfig(proxy_mode="none")

    async def fetch() -> list[RawMessage]:
        try:
            return await plugin.fetch_history_with_config(
                TransportRequest(descriptor=descriptor, limit=5),
                config,
            )
        finally:
            await plugin.close_history_transport(config)

    rows = asyncio.run(fetch())
    assert len(rows) == 1
    assert rows[0].payload["kind"] == "order_book"
    assert rows[0].payload["local_revision"] > after_rebuild
    assert project(rebuilt) > rows[0].payload["local_revision"]


def test_generic_one_shot_rest_fetch_closes_its_exchange(
    monkeypatch: Any,
) -> None:
    created = _counting_exchange_factory(monkeypatch)
    plugin = CcxtUnifiedPlugin(get_ccxt_catalog_entry("bybit"))

    rows = asyncio.run(
        plugin.fetch_history(TransportRequest(_descriptor(StreamType.TICKER), limit=1))
    )

    assert rows[0].payload["schema"] == "candlescope.ccxt.unified/1"
    assert len(created) == 1
    assert created[0].close_calls == 1


def test_primary_http_fallback_poll_reuses_one_market_bootstrap(
    monkeypatch: Any,
) -> None:
    """A WS-less ticker feed must not rebuild CCXT and reload markets per poll."""

    created = _counting_exchange_factory(monkeypatch)
    plugin = create_binance_ccxt_plugin()
    config = IngestionConfig(proxy_mode="none")
    descriptor = StreamDescriptor(
        "BTC/USDT",
        StreamType.MINI_TICKER,
        exchange="binance",
        market_type="spot",
    )

    async def run() -> None:
        for _poll in range(5):
            rows = await plugin.fetch_history_with_config(
                TransportRequest(descriptor, limit=1),
                config,
            )
            assert rows[0].payload["schema"] == "candlescope.ccxt.unified/1"
        snapshot = plugin.history_transport_snapshot(config)
        assert snapshot["rails"] == ["spot"]
        assert snapshot["clients_created"] == 1
        assert snapshot["requests"] == 5
        await plugin.close_history_transport(config)

    asyncio.run(run())

    assert len(created) == 1
    assert created[0].load_calls == 1
    assert created[0].ticker_calls == 5
    assert created[0].close_calls == 1


def test_rest_pool_memoizes_symbols_until_the_catalog_object_changes(
    monkeypatch: Any,
) -> None:
    from app.exchanges.ccxt_ext import generic

    created = _counting_exchange_factory(monkeypatch)
    scans: list[str] = []
    resolve = generic.resolve_ccxt_symbol

    def counting_resolve(exchange: Any, descriptor: Any, **kwargs: Any) -> str:
        scans.append(descriptor.symbol)
        return resolve(exchange, descriptor, **kwargs)

    monkeypatch.setattr(generic, "resolve_ccxt_symbol", counting_resolve)
    plugin = CcxtUnifiedPlugin(get_ccxt_catalog_entry("bybit"))
    config = IngestionConfig(proxy_mode="none")
    request = TransportRequest(_descriptor(StreamType.TICKER), limit=1)

    async def run() -> None:
        for _poll in range(3):
            await plugin.fetch_history_with_config(request, config)
        assert scans == ["BTC/USDT"]
        # A reload publishes a new markets mapping; cached answers must not
        # outlive the catalog they were resolved against.
        created[0].markets = dict(created[0].markets)
        await plugin.fetch_history_with_config(request, config)
        assert scans == ["BTC/USDT", "BTC/USDT"]
        await plugin.close_history_transport(config)

    asyncio.run(run())
    assert created[0].ticker_calls == 4


def test_binance_derivative_factory_does_not_bootstrap_spot_catalog() -> None:
    entry = get_ccxt_catalog_entry("binance")
    config = IngestionConfig(proxy_mode="none")

    linear = _create_exchange(
        entry,
        config,
        market_type="swap.linear",
        websocket=False,
    )
    inverse = _create_exchange(
        entry,
        config,
        market_type="swap.inverse",
        websocket=False,
    )

    assert linear.id == "binanceusdm"
    assert linear.options["fetchMarkets"]["types"] == ["linear"]
    assert inverse.id == "binancecoinm"
    assert inverse.options["fetchMarkets"]["types"] == ["inverse"]


def test_generic_exchange_uses_threaded_dns_and_owns_cleanup_on_windows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run() -> None:
        from types import SimpleNamespace
        from app.exchanges.ccxt_ext import generic
        monkeypatch.setattr(generic, "sys", SimpleNamespace(platform="win32"))
        exchange = _create_exchange(
            get_ccxt_catalog_entry("binance"),
            IngestionConfig(proxy_mode="none"),
            market_type="swap.linear",
            websocket=False,
        )

        exchange.open()
        assert isinstance(exchange.tcp_connector._resolver, aiohttp.ThreadedResolver)
        assert exchange.session is not None
        session = exchange.session
        await close_ccxt_exchange(exchange)
        assert session.closed is True
        assert exchange.session is None

    asyncio.run(run())


def test_binance_primary_kline_rest_uses_ccxt_implicit_method(
    monkeypatch: Any,
) -> None:
    class Exchange:
        def __init__(self) -> None:
            self.markets = {
                "BTC/USDT:USDT": {
                    "id": "BTCUSDT",
                    "symbol": "BTC/USDT:USDT",
                    "swap": True,
                    "linear": True,
                }
            }
            self.params: dict[str, Any] | None = None
            self.closed = False
            self.load_count = 0
            self.fetch_count = 0

        async def load_markets(self) -> None:
            self.load_count += 1

        def market(self, symbol: str) -> dict[str, Any]:
            return self.markets[symbol]

        async def fapipublic_get_klines(
            self,
            params: dict[str, Any],
        ) -> list[list[Any]]:
            self.params = params
            self.fetch_count += 1
            return [[1000, "1", "2", "0.5", "1.5", "3", 1999, "4", 5, "1", "2", "0"]]

        async def close(self, clean_instance_data: bool = False) -> None:
            assert clean_instance_data is True
            self.closed = True

    exchange = Exchange()
    monkeypatch.setattr(
        "app.exchanges.ccxt_ext.generic._create_exchange",
        lambda *_args, **_kwargs: exchange,
    )
    plugin = create_binance_ccxt_plugin()
    config = IngestionConfig(proxy_mode="none", ccxt_fork_kline_enabled=False)
    descriptor = StreamDescriptor(
        "BTCUSDT",
        StreamType.KLINE,
        interval="1m",
        exchange="binance",
        market_type="futures",
    )
    async def run() -> list[RawMessage]:
        messages = await plugin.fetch_history_with_config(
            TransportRequest(
                descriptor,
                limit=2000,
                start_ms=1000,
                end_ms=2000,
            ),
            config,
        )
        await plugin.fetch_history_with_config(
            TransportRequest(descriptor, limit=2000, start_ms=1000, end_ms=2000),
            config,
        )
        snapshot = plugin.history_transport_snapshot(config)
        assert snapshot["clients_created"] == 1
        assert snapshot["client_reuses"] == 1
        assert snapshot["requests"] == 2
        assert exchange.closed is False
        await plugin.close_history_transport(config)
        return messages

    messages = asyncio.run(run())

    assert exchange.params == {
        "symbol": "BTCUSDT",
        "limit": 1500,
        "startTime": 1000,
        "endTime": 2000,
        "interval": "1m",
    }
    assert messages[0].payload[7:11] == ["4", 5, "1", "2"]
    event = plugin.normalizer(IngestionConfig(), descriptor).parse(messages[0])
    assert event is not None
    assert event.data["quote_volume"] == 4.0
    assert event.data["trades"] == 5
    assert exchange.load_count == 1
    assert exchange.fetch_count == 2
    assert exchange.closed is True


def test_binance_primary_rest_pool_survives_creator_cancellation(
    monkeypatch: Any,
) -> None:
    class Exchange:
        def __init__(self) -> None:
            self.markets = {
                "BTC/USDT:USDT": {
                    "id": "BTCUSDT",
                    "symbol": "BTC/USDT:USDT",
                    "swap": True,
                    "linear": True,
                }
            }
            self.load_started = asyncio.Event()
            self.release_load = asyncio.Event()
            self.load_count = 0
            self.fetch_count = 0
            self.closed = False

        async def load_markets(self) -> None:
            self.load_count += 1
            self.load_started.set()
            await self.release_load.wait()

        def market(self, symbol: str) -> dict[str, Any]:
            return self.markets[symbol]

        async def fapipublic_get_klines(
            self,
            _params: dict[str, Any],
        ) -> list[list[Any]]:
            self.fetch_count += 1
            return [[1000, "1", "2", "0.5", "1.5", "3", 1999, "4", 5, "1", "2", "0"]]

        async def close(self, clean_instance_data: bool = False) -> None:
            assert clean_instance_data is True
            self.closed = True

    exchange = Exchange()
    monkeypatch.setattr(
        "app.exchanges.ccxt_ext.generic._create_exchange",
        lambda *_args, **_kwargs: exchange,
    )
    plugin = create_binance_ccxt_plugin()
    config = IngestionConfig(proxy_mode="none", ccxt_fork_kline_enabled=False)
    request = TransportRequest(
        StreamDescriptor(
            "BTCUSDT",
            StreamType.KLINE,
            interval="1m",
            exchange="binance",
            market_type="futures",
        ),
        limit=5,
        start_ms=1000,
        end_ms=2000,
    )

    async def run() -> None:
        creator = asyncio.create_task(
            plugin.fetch_history_with_config(request, config),
        )
        await exchange.load_started.wait()
        joiner = asyncio.create_task(
            plugin.fetch_history_with_config(request, config),
        )
        await asyncio.sleep(0)

        creator.cancel()
        with pytest.raises(asyncio.CancelledError):
            await creator
        assert exchange.closed is False

        exchange.release_load.set()
        messages = await joiner
        assert len(messages) == 1
        assert exchange.load_count == 1
        assert exchange.fetch_count == 1
        snapshot = plugin.history_transport_snapshot(config)
        assert snapshot["clients_created"] == 1
        assert snapshot["client_reuses"] == 1
        assert snapshot["requests"] == 1

        await plugin.close_history_transport(config)
        assert exchange.closed is True

    asyncio.run(run())


def test_binance_primary_rest_pool_drains_borrower_without_replacement_leak(
    monkeypatch: Any,
) -> None:
    class Exchange:
        def __init__(self) -> None:
            self.markets = {
                "BTC/USDT:USDT": {
                    "id": "BTCUSDT",
                    "symbol": "BTC/USDT:USDT",
                    "swap": True,
                    "linear": True,
                }
            }
            self.fetch_started = asyncio.Event()
            self.release_fetch = asyncio.Event()
            self.closed = False

        async def load_markets(self) -> None:
            return None

        def market(self, symbol: str) -> dict[str, Any]:
            return self.markets[symbol]

        async def fapipublic_get_klines(
            self,
            _params: dict[str, Any],
        ) -> list[list[Any]]:
            self.fetch_started.set()
            await self.release_fetch.wait()
            assert self.closed is False
            return [[1000, "1", "2", "0.5", "1.5", "3", 1999, "4", 5, "1", "2", "0"]]

        async def close(self, clean_instance_data: bool = False) -> None:
            assert clean_instance_data is True
            self.closed = True

    exchanges: list[Exchange] = []

    def create_exchange(*_args: Any, **_kwargs: Any) -> Exchange:
        exchange = Exchange()
        exchanges.append(exchange)
        return exchange

    monkeypatch.setattr(
        "app.exchanges.ccxt_ext.generic._create_exchange",
        create_exchange,
    )
    plugin = create_binance_ccxt_plugin()
    config = IngestionConfig(proxy_mode="none", ccxt_fork_kline_enabled=False)
    request = TransportRequest(
        StreamDescriptor(
            "BTCUSDT",
            StreamType.KLINE,
            interval="1m",
            exchange="binance",
            market_type="futures",
        ),
        limit=5,
        start_ms=1000,
        end_ms=2000,
    )

    async def run() -> None:
        fetch = asyncio.create_task(plugin.fetch_history_with_config(request, config))
        while not exchanges:
            await asyncio.sleep(0)
        exchange = exchanges[0]
        await exchange.fetch_started.wait()

        close = asyncio.create_task(plugin.close_history_transport(config))
        await asyncio.sleep(0)
        assert close.done() is False
        assert exchange.closed is False
        with pytest.raises(RuntimeError, match="closing"):
            await plugin.fetch_history_with_config(request, config)
        assert len(exchanges) == 1

        exchange.release_fetch.set()
        assert len(await fetch) == 1
        await close
        assert exchange.closed is True
        assert plugin.history_transport_snapshot(config) is None

    asyncio.run(run())


def test_binance_primary_rest_pool_reloads_stale_symbol_catalog_once(
    monkeypatch: Any,
) -> None:
    class Exchange:
        def __init__(self) -> None:
            self.markets: dict[str, dict[str, Any]] = {}
            self.initial_loads = 0
            self.reloads = 0
            self.reload_started = asyncio.Event()
            self.release_reload = asyncio.Event()
            self.fetch_count = 0
            self.closed = False

        async def load_markets(self, reload: bool = False) -> None:
            if not reload:
                self.initial_loads += 1
                return
            self.reloads += 1
            self.reload_started.set()
            await self.release_reload.wait()
            self.markets["BTC/USDT:USDT"] = {
                "id": "BTCUSDT",
                "symbol": "BTC/USDT:USDT",
                "swap": True,
                "linear": True,
            }

        def market(self, symbol: str) -> dict[str, Any]:
            return self.markets[symbol]

        async def fapipublic_get_klines(
            self,
            _params: dict[str, Any],
        ) -> list[list[Any]]:
            self.fetch_count += 1
            return [[1000, "1", "2", "0.5", "1.5", "3", 1999, "4", 5, "1", "2", "0"]]

        async def close(self, clean_instance_data: bool = False) -> None:
            assert clean_instance_data is True
            self.closed = True

    exchange = Exchange()
    monkeypatch.setattr(
        "app.exchanges.ccxt_ext.generic._create_exchange",
        lambda *_args, **_kwargs: exchange,
    )
    plugin = create_binance_ccxt_plugin()
    config = IngestionConfig(proxy_mode="none", ccxt_fork_kline_enabled=False)
    request = TransportRequest(
        StreamDescriptor(
            "BTCUSDT",
            StreamType.KLINE,
            interval="1m",
            exchange="binance",
            market_type="futures",
        ),
        limit=5,
        start_ms=1000,
        end_ms=2000,
    )

    async def run() -> None:
        first = asyncio.create_task(plugin.fetch_history_with_config(request, config))
        await exchange.reload_started.wait()
        second = asyncio.create_task(plugin.fetch_history_with_config(request, config))
        await asyncio.sleep(0)
        exchange.release_reload.set()

        first_result, second_result = await asyncio.gather(first, second)
        assert len(first_result) == len(second_result) == 1
        assert exchange.initial_loads == 1
        assert exchange.reloads == 1
        assert exchange.fetch_count == 2
        snapshot = plugin.history_transport_snapshot(config)
        assert snapshot["market_reloads"] == 1
        assert snapshot["market_reload_failures"] == 0
        await plugin.close_history_transport(config)
        assert exchange.closed is True

    asyncio.run(run())


def test_binance_primary_rest_pool_untracks_loaded_market_tables(
    monkeypatch: Any,
) -> None:
    class Exchange:
        def __init__(self) -> None:
            self.markets: dict[str, dict[str, Any]] = {}
            self.currencies: dict[str, Any] = {}
            self.loads: list[bool] = []
            self.initial_tables_untracked: bool | None = None
            self.closed = False

        async def load_markets(self, reload: bool = False) -> None:
            self.loads.append(reload)
            if reload:
                self.initial_tables_untracked = not gc.is_tracked(self.currencies)
            # Like ``Exchange.set_markets``, every load publishes new tables.
            self.currencies = {"USDT": {"limits": {"withdraw": {"min": None}}}}
            if reload:
                self.markets = {
                    "BTC/USDT:USDT": {
                        "id": "BTCUSDT",
                        "symbol": "BTC/USDT:USDT",
                        "swap": True,
                        "linear": True,
                        "info": {"filters": [{"filterType": "PRICE_FILTER"}]},
                    }
                }

        def market(self, symbol: str) -> dict[str, Any]:
            return self.markets[symbol]

        async def fapipublic_get_klines(
            self,
            _params: dict[str, Any],
        ) -> list[list[Any]]:
            return [[1000, "1", "2", "0.5", "1.5", "3", 1999, "4", 5, "1", "2", "0"]]

        async def close(self, clean_instance_data: bool = False) -> None:
            self.closed = True

    exchange = Exchange()
    monkeypatch.setattr(
        "app.exchanges.ccxt_ext.generic._create_exchange",
        lambda *_args, **_kwargs: exchange,
    )
    plugin = create_binance_ccxt_plugin()
    config = IngestionConfig(proxy_mode="none", ccxt_fork_kline_enabled=False)
    request = TransportRequest(
        StreamDescriptor(
            "BTCUSDT",
            StreamType.KLINE,
            interval="1m",
            exchange="binance",
            market_type="futures",
        ),
        limit=5,
        start_ms=1000,
        end_ms=2000,
    )

    async def run() -> None:
        assert len(await plugin.fetch_history_with_config(request, config)) == 1
        assert exchange.loads == [False, True]
        assert exchange.initial_tables_untracked is True
        market = exchange.markets["BTC/USDT:USDT"]
        for table in (exchange.markets, market, market["info"], exchange.currencies):
            assert gc.is_tracked(table) is False
        await plugin.close_history_transport(config)

    asyncio.run(run())


def test_binance_primary_rest_pool_releases_borrower_after_repeated_cancel(
    monkeypatch: Any,
) -> None:
    class Exchange:
        def __init__(self) -> None:
            self.markets = {
                "BTC/USDT:USDT": {
                    "id": "BTCUSDT",
                    "symbol": "BTC/USDT:USDT",
                    "swap": True,
                    "linear": True,
                }
            }
            self.fetch_started = asyncio.Event()
            self.closed = False

        async def load_markets(self) -> None:
            return None

        def market(self, symbol: str) -> dict[str, Any]:
            return self.markets[symbol]

        async def fapipublic_get_klines(
            self,
            _params: dict[str, Any],
        ) -> list[list[Any]]:
            self.fetch_started.set()
            await asyncio.Future()

        async def close(self, clean_instance_data: bool = False) -> None:
            assert clean_instance_data is True
            self.closed = True

    exchange = Exchange()
    monkeypatch.setattr(
        "app.exchanges.ccxt_ext.generic._create_exchange",
        lambda *_args, **_kwargs: exchange,
    )
    plugin = create_binance_ccxt_plugin()
    config = IngestionConfig(proxy_mode="none", ccxt_fork_kline_enabled=False)
    request = TransportRequest(
        StreamDescriptor(
            "BTCUSDT",
            StreamType.KLINE,
            interval="1m",
            exchange="binance",
            market_type="futures",
        ),
        limit=5,
    )

    async def run() -> None:
        fetch = asyncio.create_task(plugin.fetch_history_with_config(request, config))
        await exchange.fetch_started.wait()
        fetch.cancel()
        fetch.cancel()
        with pytest.raises(asyncio.CancelledError):
            await fetch
        await asyncio.wait_for(plugin.close_history_transport(config), timeout=0.5)
        assert exchange.closed is True

    asyncio.run(run())


def test_binance_primary_rest_pool_tracks_reload_after_creator_cancel(
    monkeypatch: Any,
) -> None:
    class Exchange:
        def __init__(self) -> None:
            self.markets: dict[str, dict[str, Any]] = {}
            self.reload_started = asyncio.Event()
            self.release_reload = asyncio.Event()
            self.closed = False

        async def load_markets(self, reload: bool = False) -> None:
            if not reload:
                return
            self.reload_started.set()
            while not self.release_reload.is_set():
                try:
                    await self.release_reload.wait()
                except asyncio.CancelledError:
                    continue
            assert self.closed is False

        async def close(self, clean_instance_data: bool = False) -> None:
            assert clean_instance_data is True
            self.closed = True

    exchange = Exchange()
    monkeypatch.setattr(
        "app.exchanges.ccxt_ext.generic._create_exchange",
        lambda *_args, **_kwargs: exchange,
    )
    plugin = create_binance_ccxt_plugin()
    config = IngestionConfig(proxy_mode="none", ccxt_fork_kline_enabled=False)
    request = TransportRequest(
        StreamDescriptor(
            "NEWUSDT",
            StreamType.KLINE,
            interval="1m",
            exchange="binance",
            market_type="futures",
        ),
        limit=5,
    )

    async def run() -> None:
        creator = asyncio.create_task(plugin.fetch_history_with_config(request, config))
        await exchange.reload_started.wait()
        creator.cancel()
        with pytest.raises(asyncio.CancelledError):
            await creator

        close = asyncio.create_task(plugin.close_history_transport(config))
        await asyncio.sleep(0)
        assert close.done() is False
        assert exchange.closed is False
        exchange.release_reload.set()
        await asyncio.wait_for(close, timeout=0.5)
        assert exchange.closed is True

    asyncio.run(run())


def test_binance_primary_full_depth_rest_preserves_snapshot_limit(
    monkeypatch: Any,
) -> None:
    class Exchange:
        def __init__(self) -> None:
            self.markets = {
                "BTC/USDT:USDT": {
                    "id": "BTCUSDT",
                    "symbol": "BTC/USDT:USDT",
                    "swap": True,
                    "linear": True,
                }
            }
            self.params: dict[str, Any] | None = None
            self.closed = False

        async def load_markets(self) -> None:
            return None

        def market(self, symbol: str) -> dict[str, Any]:
            return self.markets[symbol]

        async def fapipublic_get_depth(
            self,
            params: dict[str, Any],
        ) -> dict[str, Any]:
            self.params = params
            return {
                "lastUpdateId": 123,
                "E": 1000,
                "T": 1000,
                "bids": [["65000.0", "1.0"]],
                "asks": [["65000.1", "2.0"]],
            }

        async def close(self, clean_instance_data: bool = False) -> None:
            assert clean_instance_data is True
            self.closed = True

    exchange = Exchange()
    monkeypatch.setattr(
        "app.exchanges.ccxt_ext.generic._create_exchange",
        lambda *_args, **_kwargs: exchange,
    )
    plugin = create_binance_ccxt_plugin()
    config = IngestionConfig(proxy_mode="none", ccxt_fork_kline_enabled=False)
    descriptor = StreamDescriptor(
        "BTCUSDT",
        StreamType.FULL_DEPTH,
        exchange="binance",
        market_type="futures",
        update_interval_ms=250,
    )
    async def run() -> list[RawMessage]:
        messages = await plugin.fetch_history_with_config(
            TransportRequest(descriptor, limit=1000),
            config,
        )
        assert exchange.closed is False
        await plugin.close_history_transport(config)
        return messages

    messages = asyncio.run(run())

    assert exchange.params == {"symbol": "BTCUSDT", "limit": 1000}
    assert messages[0].request_limit == 1000
    event = plugin.normalizer(IngestionConfig(), descriptor).parse(messages[0])
    assert event is not None
    assert event.data["snapshot_limit"] == 1000
    assert exchange.closed is True


def test_global_registry_contains_every_pinned_id() -> None:
    registry = get_exchange_registry()
    bootstrap_default_adapters()
    ids = {plugin.id for plugin in registry.list_plugins()}
    assert {"bybit", "kraken", "bitget", "gate"}.issubset(ids)
    assert len(ids) == 106
    assert "twelvedata" in ids


@pytest.mark.parametrize("repair", ["complete", "incomplete", "target_deleted", "source_changed", "successor_first", "dispatcher_busy", "clock_skew"])
def test_bybit_mid_bucket_repair_joins_the_live_close(tmp_path, monkeypatch, repair):
    from app.data_engine.bar_aggregator import aggregator as aggregator_module
    from app.data_engine.data_manager.manager import DataManager
    from app.data_engine.data_manager.models import BarData
    from app.data_engine.ingestion.models import MarketEvent
    from app.data_engine.storage import klines_repo

    key = dict(exchange="bybit", market_type="swap.linear", symbol="BTCUSDT")
    start, step = 1_794_138_000_000, 300_000
    boundary = start + 4 * step
    now = boundary - 1000
    monkeypatch.setattr(aggregator_module, "time", SimpleNamespace(time=lambda: now / 1000))
    monkeypatch.setattr(klines_repo, "KLINES_DB_PATH", tmp_path / "cold-repair.sqlite")
    klines_repo.init_klines_storage()

    def row(opened, price):
        return dict(open_time=opened, close_time=opened + step - 1, open=price, high=price + 1,
                    low=price - 1, close=price, volume=price, quote_volume=None, trades=None,
                    taker_buy_base=None, taker_buy_quote=None)

    async def run():
        nonlocal now
        manager = DataManager()
        storage = klines_repo.KlinesRepoAdapter()
        manager.set_storage(storage)
        manager._started = True
        try:
            for interval in ("5m", "20m"):
                manager.bar_aggregator.add_target(interval=interval, **key)
            final = row(boundary - step, 4)
            if repair == "source_changed":
                publisher = manager.bar_aggregator.publisher
                original_emit = publisher.emit_closed

                async def amend_before_commit(bar):
                    if bar.interval == "20m":
                        klines_repo.upsert_klines(interval="5m", rows=[row(start, 7)], source="backfill", **key)
                    return await original_emit(bar)

                monkeypatch.setattr(publisher, "emit_closed", amend_before_commit)
            for closed in (False, True):
                if closed:
                    repaired = [row(start + i * step, i + 1) for i in range(2 if repair == "incomplete" else 3)]
                    klines_repo.upsert_klines(interval="5m", rows=repaired, source="backfill", **key)
                    await manager.on_bars_backfilled(interval="5m",
                        bars=[BarData.from_storage_row({**bar, "source": "backfill"}) for bar in repaired],
                        **key)
                    if repair == "target_deleted":
                        storage.delete_bars(interval="20m", start_ms=start, end_ms=start, **key)
                    now = boundary
                async def feed(bar, is_closed):
                    values = {**bar, "interval": "5m", "is_closed": is_closed,
                              "bybit_close_confirmed": is_closed, "quote_volume": 0}
                    await manager.bar_aggregator.on_market_event(MarketEvent(
                        StreamType.KLINE, key["symbol"], key["exchange"], bar["open_time"], now,
                        DataSource.PLUGIN, data=values, market_type=key["market_type"],
                    ))

                if closed and repair == "successor_first":
                    await feed(row(boundary, 5), False)
                if closed and repair == "dispatcher_busy":
                    delivery = manager.aggregator_bridge.delivery
                    await delivery._dispatcher.acquire()
                    asyncio.get_running_loop().call_later(.3, delivery._dispatcher.release)
                if closed and repair == "clock_skew":
                    from app.data_engine.bar_aggregator import history_prefix_runtime
                    from app.data_engine.data_manager import history_blocks

                    clock = [boundary - 60]
                    fake_time = SimpleNamespace(time=lambda: clock[0] / 1000)
                    monkeypatch.setattr(history_prefix_runtime, "time", fake_time)
                    monkeypatch.setattr(history_blocks, "time", fake_time)
                    asyncio.get_running_loop().call_later(.03, clock.__setitem__, 0, boundary)
                await feed(final, closed)
            await manager.aggregator_bridge.delivery.flush()
            rows = klines_repo.query_klines(interval="20m", **key)
            if repair in {"complete", "successor_first", "dispatcher_busy", "clock_skew"}:
                [saved] = rows
                assert (saved["open_time"], saved["open"], saved["close"], saved["volume"]) == (start, 1, 4, 10)
                assert saved["source"] == "data_manager_composite_closed"
            else:
                assert rows == []
        finally:
            await manager.shutdown()

    asyncio.run(run())


@pytest.mark.parametrize("venue,product,symbol", [
    ("bybit", "swap.linear", "BTC/USDT:USDT"),
    ("binance", "spot", "BTCUSDT"), ("binance", "futures", "BTCUSDT"),
    ("okx", "spot", "BTC-USDT"), ("okx", "futures", "BTC-USDT-SWAP"),
])
@pytest.mark.parametrize("requester", ["warm_start_custom_tail", "warm_start_custom_seed", "klines_history", "klines_history_before", "klines_range", "mixed_reads", "mixed_tail", "mixed_refresh", "explicit_refresh", "symbol_history"])
def test_native_warmup_reuses_committed_components(tmp_path, monkeypatch, requester, venue, product, symbol):
    from app.data_engine.backfill import BackfillConfig, BackfillEngine, BackfillStatus
    from app.data_engine.storage import klines_repo
    from app.exchanges.ccxt_ext.unified import make_unified_payload

    monkeypatch.setattr(klines_repo, "KLINES_DB_PATH", tmp_path / "native-warmup.db")
    klines_repo.init_klines_storage()
    market = {"exchange": venue, "market_type": product}
    step = 300_000
    start = 1_700_000_400_000
    storage = klines_repo.AsyncKlinesRepoAdapter()

    def bar(index, volume=2):
        opened = start + index * step
        return {"open_time": opened, "close_time": opened + step - 1,
                "open": 100, "high": 110, "low": 90, "close": 105, "volume": volume,
                "quote_volume": None, "trades": None, "taker_buy_base": None, "taker_buy_quote": None}

    class Transport:
        def __init__(self):
            self.requests = []

        async def http_fetch(self, request):
            self.requests.append(request)
            return [
                RawMessage(make_unified_payload("kline", [row["open_time"], 100, 110, 90, 105, 3], is_closed=True),
                           DataSource.HTTP, StreamType.KLINE, row["close_time"])
                for row in (bar(index) for index in range(4))
                if request.start_ms <= row["open_time"] <= request.end_ms
            ]

    transport = Transport()
    engine = BackfillEngine(
        BackfillConfig(history_archive_enabled=False, fetch_rate_limit_delay=0, reconcile_enable_cache_push=False),
        storage, transport, ingestion_config=IngestionConfig(proxy_mode="none"),
    )

    async def no_rate_limit():
        pass

    engine.fetcher.set_rate_limiter(no_rate_limit)

    async def exercise():
        try:
            await storage.upsert_bars(symbol, "5m", [bar(0), bar(2)],
                                      source="bybit_ws_confirmed" if venue == "bybit" else "backfill", **market)
            await storage.upsert_bars(symbol, "5m", [bar(3, 999)], source="manual", **market)
            derived = requester in {"warm_start_custom_tail", "klines_history", "klines_history_before", "klines_range", "mixed_reads", "mixed_tail", "mixed_refresh"}
            interval = "10m" if derived else "5m"
            end = start + (2 if derived else 3) * step
            metadata = {"requester": requester, "history_calendar_id": "crypto.24x7.utc",
                        "requires_trusted_finality": requester != "warm_start_custom_tail"}
            if requester.startswith("mixed_"):
                metadata.update(requester="mixed", requester_kinds=["klines_history",
                    {"mixed_reads": "klines_range", "mixed_tail": "warm_start_custom_tail",
                     "mixed_refresh": "explicit_refresh"}[requester]])
            report = await engine.run(symbol, [interval], start, end, **market, metadata=metadata)
            assert report.status is BackfillStatus.COMPLETED
            expected_requests = [(start + step, start + step), (start + 3 * step, start + 3 * step)]
            if requester in {"explicit_refresh", "mixed_refresh"}:
                expected_requests = [(start, start + 3 * step)]
            assert [(request.start_ms, request.end_ms) for request in transport.requests] == expected_requests
            targets = await storage.query_time_range(symbol, interval, start, end, **market)
            if derived:
                assert [(row["open_time"], row["volume"], row["source"]) for row in targets] == [
                    (start, 6 if requester == "mixed_refresh" else 5, "backfill_aggregated"),
                    (start + 2 * step, 6 if requester == "mixed_refresh" else 5, "backfill_aggregated"),
                ]
            else:
                expected_volume = [3, 3, 3, 3] if requester == "explicit_refresh" else [2, 3, 2, 3]
                assert [row["volume"] for row in targets] == expected_volume
            if requester in ("warm_start_custom_seed", "symbol_history"):
                # A queued repeat observes the just-committed inputs at dispatch.
                repeat = await engine.run(symbol, [interval], start, end, **market, metadata=metadata)
                assert repeat.status is BackfillStatus.COMPLETED
                assert len(transport.requests) == 2
        finally:
            await engine.close()

    asyncio.run(exercise())


def test_okx_metric_history_preserves_contract_identity_bounds_and_realized_rate(monkeypatch: Any) -> None:
    from ccxt.async_support import okx

    symbol = "BTC/USDT:USDT"
    instrument = "BTC-USDT-SWAP"
    exchange = okx()
    market = {"id": instrument, "symbol": symbol, "baseId": "BTC", "swap": True, "linear": True}
    exchange.markets = {symbol: market}
    exchange.markets_by_id = {instrument: [market]}
    first, last = 1_794_220_500_000, 1_794_220_800_000
    calls = []

    async def load_markets():
        return exchange.markets

    async def fetch_contract_oi(params):
        calls.append(("oi", params))
        return {"code": "0", "data": [
            [str(last), "27.5", "0.275", "18700"],
            [str(first), "24.5", "0.245", "17000"],
        ]}

    async def reject_currency_oi(*_args, **_kwargs):
        pytest.fail("Currency-wide open interest cannot populate a contract")

    async def fetch_funding(params):
        calls.append(("funding", params))
        return {"code": "0", "data": [
            {"instId": instrument, "fundingTime": str(last), "fundingRate": "0.0003", "realizedRate": ""},
            {"instId": instrument, "fundingTime": str(first), "fundingRate": "0.0004", "realizedRate": "-0.0001"},
        ]}

    monkeypatch.setattr(exchange, "load_markets", load_markets)
    monkeypatch.setattr(exchange, "public_get_rubik_stat_contracts_open_interest_history", fetch_contract_oi)
    monkeypatch.setattr(exchange, "fetch_open_interest_history", reject_currency_oi)
    monkeypatch.setattr(exchange, "publicGetPublicFundingRateHistory", fetch_funding)
    monkeypatch.setattr(
        "app.exchanges.ccxt_ext.generic._create_exchange", lambda *_args, **_kwargs: exchange,
    )
    bootstrap_default_adapters()
    plugin = get_exchange_registry().get_plugin("okx")
    config = IngestionConfig(proxy_mode="none")
    oi = StreamDescriptor(instrument, StreamType.OPEN_INTEREST, interval="5m", exchange="okx", market_type="futures")
    funding = StreamDescriptor(instrument, StreamType.FUNDING_RATE, exchange="okx", market_type="futures")

    async def run():
        try:
            output = []
            for descriptor, limit in ((oi, 100), (funding, 400)):
                rows = await plugin.fetch_history_with_config(
                    TransportRequest(descriptor, limit=1000, start_ms=first, end_ms=last, history=True), config,
                )
                assert rows and all(row.request_limit == limit for row in rows)
                normalizer = plugin.normalizer(config, descriptor)
                output.append([normalizer.parse(row) for row in rows])
            return output
        finally:
            await plugin.close_history_transport(config)

    oi_events, funding_events = asyncio.run(run())
    assert calls == [
        ("oi", {"instId": instrument, "period": "5m", "limit": 100, "begin": first - 1, "end": last + 1}),
        ("funding", {"instId": instrument, "limit": 400, "before": first - 1, "after": last + 1}),
    ]
    assert [(e.event_time_ms, e.data["open_interest"], e.data["open_interest_value"]) for e in oi_events] == [
        (first, 24.5, 17000), (last, 27.5, 18700),
    ]
    assert [(e.event_time_ms, e.data["funding_rate"]) for e in funding_events] == [(first, -0.0001)]
    assert plugin.capabilities().channel_capability(MarketChannel.OPEN_INTEREST, "futures").history_policy.max_page_size == 100


@pytest.mark.parametrize(("category", "instrument", "symbol"), [
    ("linear", "BTCUSDT", "BTC/USDT:USDT"),
    ("inverse", "BTCUSD", "BTC/USD:BTC"),
])
def test_bybit_metric_history_sends_exact_window_and_endpoint_limit(monkeypatch, category, instrument, symbol):
    from ccxt.async_support import bybit

    exchange = bybit()
    market = {
        "id": instrument, "symbol": symbol, "baseId": "BTC", "spot": False, "option": False,
        "type": "swap", "swap": True, "contract": True, "linear": category == "linear",
        "inverse": category == "inverse", "info": {},
    }
    exchange.markets = {symbol: market}
    exchange.markets_by_id = {instrument: [market]}
    start, end = 1_794_219_600_000, 1_794_222_000_000
    calls = []

    async def load_markets():
        return exchange.markets

    async def fetch_oi(params):
        calls.append(("oi", params))
        return {"retCode": 0, "result": {"symbol": instrument, "category": category, "list": [
            {"timestamp": str(end), "openInterest": "12.5"},
        ]}}

    async def fetch_funding(params):
        calls.append(("funding", params))
        return {"retCode": 0, "result": {"category": category, "list": [
            {"symbol": instrument, "fundingRateTimestamp": str(end), "fundingRate": "-0.0001"},
        ]}}

    monkeypatch.setattr(exchange, "load_markets", load_markets)
    monkeypatch.setattr(exchange, "publicGetV5MarketOpenInterest", fetch_oi)
    monkeypatch.setattr(exchange, "publicGetV5MarketFundingHistory", fetch_funding)
    monkeypatch.setattr(
        "app.exchanges.ccxt_ext.generic._create_exchange", lambda *_args, **_kwargs: exchange,
    )
    bootstrap_default_adapters()
    plugin = get_exchange_registry().get_plugin("bybit")
    config = IngestionConfig(proxy_mode="none")
    market_type = f"swap.{category}"
    oi = StreamDescriptor(instrument, StreamType.OPEN_INTEREST, interval="5m", exchange="bybit", market_type=market_type)
    funding = StreamDescriptor(instrument, StreamType.FUNDING_RATE, exchange="bybit", market_type=market_type)

    async def run():
        try:
            output = []
            for descriptor in (oi, funding):
                rows = await plugin.fetch_history_with_config(
                    TransportRequest(descriptor, limit=1000, start_ms=start, end_ms=end, history=True), config,
                )
                assert len(rows) == 1
                output.append((rows[0], plugin.normalizer(config, descriptor).parse(rows[0])))
            return output
        finally:
            await plugin.close_history_transport(config)

    (oi_raw, oi_event), (funding_raw, funding_event) = asyncio.run(run())
    bounds = dict(symbol=instrument, category=category, startTime=start, endTime=end, limit=200)
    assert calls == [("oi", {**bounds, "intervalTime": "5min"}), ("funding", bounds)]
    assert oi_raw.request_limit == funding_raw.request_limit == 200
    assert oi_event.event_time_ms == funding_event.event_time_ms == end
    assert oi_event.data["open_interest"] == 12.5
    assert oi_event.data.get("open_interest_value") == (12.5 if category == "inverse" else None)
    assert funding_event.data["funding_rate"] == -0.0001
    capabilities = plugin.capabilities()
    assert capabilities.channel_capability(MarketChannel.OPEN_INTEREST, market_type).history_policy.max_page_size == 200
    assert capabilities.channel_capability(MarketChannel.FUNDING_RATE, market_type).history_policy.max_page_size == 200


def _binance_usdm_info(symbol: str, base: str, contract_type: str, underlying_type: str) -> dict[str, Any]:
    return {
        "symbol": symbol, "pair": symbol, "contractType": contract_type, "deliveryDate": 4133404800000,
        "onboardDate": 1765440300000, "status": "TRADING", "maintMarginPercent": "2.5000",
        "requiredMarginPercent": "5.0000", "baseAsset": base, "quoteAsset": "USDT", "marginAsset": "USDT",
        "pricePrecision": 2, "quantityPrecision": 3, "baseAssetPrecision": 8, "quotePrecision": 8,
        "underlyingType": underlying_type, "underlyingSubType": ["TradFi"], "triggerProtect": "0.0200",
        "liquidationFee": "0.015000", "marketTakeBound": "0.02",
        "filters": [
            {"minPrice": "0.01", "tickSize": "0.01", "maxPrice": "200000", "filterType": "PRICE_FILTER"},
            {"stepSize": "0.001", "minQty": "0.001", "maxQty": "10000", "filterType": "LOT_SIZE"},
            {"minQty": "0.001", "filterType": "MARKET_LOT_SIZE", "stepSize": "0.001", "maxQty": "1000"},
            {"notional": "5", "filterType": "MIN_NOTIONAL"},
        ],
        "orderTypes": ["LIMIT", "MARKET"], "timeInForce": ["GTC"],
    }


@pytest.mark.parametrize(("exchange_id", "market_type"), [("binance", "futures"), ("binanceusdm", "swap.linear")])
def test_binance_ccxt_catalog_files_tradfi_perpetuals_under_their_underlying(
    monkeypatch: Any, caplog, exchange_id: str, market_type: str,
) -> None:
    """The live Binance USD-M catalog comes through CCXT; it must classify like the native one."""
    from ccxt.async_support import binance

    from app.exchanges.ccxt_ext.generic import load_ccxt_symbols

    exchange = binance({"options": {"defaultType": "future"}})
    infos = [
        _binance_usdm_info("BTCUSDT", "BTC", "PERPETUAL", "COIN"),
        _binance_usdm_info("XAUUSDT", "XAU", "TRADIFI_PERPETUAL", "COMMODITY"),
        _binance_usdm_info("AAPLUSDT", "AAPL", "TRADIFI_PERPETUAL", "EQUITY"),
        _binance_usdm_info("BONDUSDT", "BOND", "TRADIFI_PERPETUAL", "RATES"),
    ]
    markets = [exchange.parse_market(info) for info in infos]

    async def load_markets(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        exchange.markets = {market["symbol"]: market for market in markets}
        return exchange.markets

    monkeypatch.setattr(exchange, "load_markets", load_markets)
    monkeypatch.setattr("app.exchanges.ccxt_ext.generic._create_exchange", lambda *_args, **_kwargs: exchange)
    symbols = asyncio.run(load_ccxt_symbols(
        get_ccxt_catalog_entry(exchange_id), market_type, IngestionConfig(proxy_mode="none"), native_ids=True,
    ))
    rows = {item.symbol: item.to_dict() for item in symbols}

    assert set(rows) == {"BTCUSDT", "XAUUSDT", "AAPLUSDT"}
    assert "RATES" in caplog.text
    assert rows["XAUUSDT"]["assetClass"] == rows["BTCUSDT"]["assetClass"] == "crypto"
    assert rows["XAUUSDT"]["expiryAtMs"] is None
    assert (rows["XAUUSDT"]["underlyingClass"], rows["XAUUSDT"]["displayName"]) == ("commodity", "Gold")
    assert (rows["AAPLUSDT"]["underlyingClass"], rows["AAPLUSDT"]["underlyingRegion"]) == ("stock", "us")
    assert "underlyingClass" not in rows["BTCUSDT"]
