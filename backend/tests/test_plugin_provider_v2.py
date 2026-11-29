from __future__ import annotations

import asyncio
import copy
from functools import wraps
from pathlib import Path
from typing import Any

import pytest

from candlescope_plugin_sdk.platform_v2 import (
    ActivationRequest,
    InvokeRequest,
    PluginManifest,
    RequestContext,
)
from candlescope_plugin_sdk.platform_v2.examples.mock_exchange_provider import (
    MockExchangeProviderPlugin,
    mock_exchange_provider_manifest,
)
from candlescope_plugin_sdk.platform_v2.examples.mock_fx_provider import (
    MockFxProviderPlugin,
    mock_fx_provider_manifest,
)

from app.data_engine.backfill import BackfillConfig, BackfillEngine
from app.data_engine.bar_aggregator import BarAggregator, BarEventType
from app.data_engine.ingestion import IngestionConfig, MarketDataIngress
from app.data_engine.ingestion.continuity import ContinuityLayer
from app.data_engine.ingestion.models import (
    DataSource,
    FeedMode,
    MarketEvent,
    RawMessage,
    StreamDescriptor,
    StreamType,
    TransportRequest,
)
from app.data_engine.ingestion.normalize import NormalizeLayer
from app.data_engine.ingestion.transport import TransportLayer
from app.data_engine.series_identity import KlineSeriesIdentity
from app.data_engine.interval_resolution import (
    IntervalResolutionError,
    IntervalResolutionErrorCode,
    IntervalResolver,
)
from app.data_engine.storage import AsyncKlinesRepoAdapter, KlinesRepoAdapter
from app.data_engine.storage import klines_repo
from app.exchanges import (
    bootstrap_default_adapters,
    get_exchange_registry,
)
from app.plugin_core_v2 import CorePluginError
from app.plugin_core_v2.contracts import core_contributions
from app.plugin_core_v2.runtime import CorePluginPlatform
from app.plugin_installer_v2 import PlatformPluginInstaller
from app.plugin_provider_v2 import PluginProviderRuntime
from app.exchanges.rate_limits import RateLimitManager
from tests.plugin_platform_bundle_testkit import (
    MOCK_FX_PROVIDER_MANIFEST,
    build_mock_exchange_provider_bundle,
)


def _async_test(function):
    @wraps(function)
    def _wrapped(*args, **kwargs):
        return asyncio.run(function(*args, **kwargs))

    return _wrapped


class _MockSidecar:
    def __init__(self, plugin: Any | None = None) -> None:
        self.plugin = plugin or MockExchangeProviderPlugin()
        self.plugin.activate(ActivationRequest("provider-test", 1, ()))
        self.open_requests: list[dict[str, Any]] = []
        self.history_requests: list[dict[str, Any]] = []
        self.symbol_requests: list[dict[str, Any]] = []
        self.corrupt_next_book_delta = False
        self.oversize_next_book_snapshot = False
        self.fail_next_poll = False

    async def invoke(
        self, contribution: Any, payload: dict[str, Any]
    ) -> dict[str, Any]:
        if payload["operation"] == "stream.open":
            self.open_requests.append(copy.deepcopy(payload))
        elif payload["operation"] == "history.read":
            self.history_requests.append(copy.deepcopy(payload))
        elif payload["operation"] == "symbols.list":
            self.symbol_requests.append(copy.deepcopy(payload))
        elif payload["operation"] == "stream.poll" and self.fail_next_poll:
            self.fail_next_poll = False
            raise RuntimeError("synthetic provider crash")
        request = InvokeRequest(
            contribution_id=contribution.id,
            input=payload,
            request_context=RequestContext(
                contribution_id=contribution.id,
                user_action=False,
                generation=1,
                trace_id="provider-test",
            ),
        )
        result = self.plugin.invoke(request)
        assert isinstance(result, dict)
        if (
            self.corrupt_next_book_delta
            and payload["operation"] == "stream.poll"
            and result["events"][0]["eventType"] == "orderbook.delta"
        ):
            self.corrupt_next_book_delta = False
            result = copy.deepcopy(result)
            result["events"][0]["payload"]["previousFinalUpdateId"] -= 1
        if (
            self.oversize_next_book_snapshot
            and payload["operation"] == "stream.poll"
            and result["events"][0]["eventType"] == "orderbook.snapshot"
        ):
            self.oversize_next_book_snapshot = False
            result = copy.deepcopy(result)
            result["events"][0]["payload"]["bids"] = [
                [100.0 + index, 1.0] for index in range(101)
            ]
        return result


class _ProviderResponseAccounting(RateLimitManager):
    def __init__(self) -> None:
        super().__init__()
        self.responses: list[dict[str, object]] = []

    async def inspect(self, rule, request):
        # This fixture drives BackfillEngine directly. Emulate the coordinator's
        # deferred scheduling while retaining real physical permit accounting.
        while True:
            admission = await super().inspect(rule, request)
            if admission.allowed:
                return admission
            await asyncio.sleep(max(admission.retry_after_seconds, 0.001))

    def record_response(self, rule: object, **kwargs: object) -> bool:
        self.responses.append(dict(kwargs))
        return super().record_response(rule, **kwargs)


def _contributions():
    return core_contributions(mock_exchange_provider_manifest())


@pytest.mark.parametrize("declaration", [
    {"schemaVersion": True, "intervals": {"1m": "1m", "5m": "5m"}},
    {"schemaVersion": 2, "intervals": {"1m": "1m", "5m": "5m"}},
    {"schemaVersion": 1, "intervals": {"1m": "1m"}},
    {"schemaVersion": 1, "intervals": {"1m": "60s", "5m": "5m"}},
    {"schemaVersion": 1, "intervals": {"1m": "unknown", "5m": "5m"}},
])
def test_provider_rejects_invalid_bar_basis_declarations(declaration) -> None:
    manifest = mock_exchange_provider_manifest().to_wire()
    manifest["contributions"][1]["configuration"]["channels"][0]["barBasis"] = declaration
    with pytest.raises(CorePluginError, match="provider barBasis requires"):
        core_contributions(PluginManifest.from_wire(manifest))


@_async_test
async def test_provider_without_bar_basis_does_not_infer_utc_from_market_timezone() -> None:
    manifest = mock_exchange_provider_manifest().to_wire()
    channel = manifest["contributions"][1]["configuration"]["channels"][0]
    channel.pop("barBasis")
    runtime = PluginProviderRuntime(invoke=_MockSidecar().invoke)
    registry = get_exchange_registry()
    registry.unregister("mock")
    try:
        runtime.register_plugin(core_contributions(PluginManifest.from_wire(manifest)))
        capabilities = registry.get_capabilities("mock")
        assert capabilities.markets[0].timezone == "UTC"
        assert capabilities.bar_spec("spot", "1m", "history").qualification == "unknown"
        with pytest.raises(IntervalResolutionError) as captured:
            IntervalResolver().resolve(
                exchange="mock", market_type="spot", interval="1m", purpose="history",
            )
        assert captured.value.code is IntervalResolutionErrorCode.NATIVE_BASIS_UNKNOWN
    finally:
        await runtime.stop()
        registry.unregister("mock")


def test_provider_contributions_fail_closed_on_unpaired_or_colliding_exchanges() -> (
    None
):
    unpaired = mock_exchange_provider_manifest().to_wire()
    unpaired["contributions"] = [unpaired["contributions"][0]]
    with pytest.raises(CorePluginError, match="exactly one symbol and one market-data"):
        core_contributions(PluginManifest.from_wire(unpaired))

    malformed = mock_exchange_provider_manifest().to_wire()
    malformed["contributions"][1]["configuration"]["channels"][0]["marketTypes"] = [
        {"not": "a-string"}
    ]
    with pytest.raises(CorePluginError, match="canonical string"):
        core_contributions(PluginManifest.from_wire(malformed))

    colliding = mock_exchange_provider_manifest().to_wire()
    for contribution in colliding["contributions"]:
        contribution["configuration"]["exchange"] = "binance"
    runtime = PluginProviderRuntime(invoke=_MockSidecar().invoke)
    bootstrap_default_adapters()
    registry = get_exchange_registry()
    existing = registry.get_plugin("binance")
    with pytest.raises(ValueError, match="collide"):
        runtime.register_plugin(core_contributions(PluginManifest.from_wire(colliding)))
    assert registry.get_plugin("binance") is existing


@_async_test
async def test_provider_registry_symbols_and_history_use_existing_normalizer_path() -> (
    None
):
    sidecar = _MockSidecar()
    runtime = PluginProviderRuntime(invoke=sidecar.invoke)
    registry = get_exchange_registry()
    registry.unregister("mock")
    try:
        runtime.register_plugin(_contributions())
        provider = registry.get_plugin("mock")
        assert provider.capabilities().ws_connection_model == "plugin_sidecar"
        for purpose in ("history", "realtime"):
            spec = provider.capabilities().bar_spec("spot", "1m", purpose)
            assert spec.qualification == "declared"
            assert spec.basis_interval == "1m"
            assert spec.evidence.endswith(".market-data")
        assert [
            item.symbol for item in await provider.adapter().list_symbols("spot")
        ] == [
            "BTCUSDT",
            "ETHUSDT",
        ]
        assert [
            item.symbol for item in await provider.adapter().list_symbols("spot")
        ] == ["BTCUSDT", "ETHUSDT"]
        assert len(sidecar.symbol_requests) == 1
        kline_capability = next(
            item
            for item in provider.capabilities().channels
            if item.channel.value == "kline"
        )
        assert set(kline_capability.unavailable_fields) == {
            "quote_volume",
            "trades",
            "taker_buy_base",
            "taker_buy_quote",
        }

        descriptor = StreamDescriptor(
            "BTCUSDT",
            StreamType.KLINE,
            interval="1m",
            exchange="mock",
            market_type="spot",
        )
        transport = TransportLayer(IngestionConfig(proxy_mode="none"))
        messages = await transport.http_fetch(
            TransportRequest(
                descriptor=descriptor,
                limit=3,
                start_ms=1_700_000_000_000,
                end_ms=1_700_000_300_000,
            )
        )
        assert len(messages) == 3
        assert all(message.source == DataSource.PLUGIN for message in messages)
        normalizer = NormalizeLayer(IngestionConfig(proxy_mode="none"), descriptor)
        events = [normalizer.parse_raw(message) for message in messages]
        assert [event.data["finality"] for event in events if event is not None] == [
            "final",
            "final",
            "final",
        ]
        assert all(
            event is not None and event.data["source_quality"]["quality"] == "synthetic"
            for event in events
        )
        assert all(event.data["basis_id"] == "bar-basis/1:1m" for event in events)
    finally:
        await runtime.stop()
        registry.unregister("mock")


@_async_test
async def test_provider_kline_stream_is_observable_as_plugin_stream_and_emits_amendment() -> (
    None
):
    sidecar = _MockSidecar()
    runtime = PluginProviderRuntime(invoke=sidecar.invoke)
    registry = get_exchange_registry()
    registry.unregister("mock")
    ingress = MarketDataIngress(
        IngestionConfig(
            proxy_mode="none",
            ws_reconnect_delay_initial=0.01,
            ws_reconnect_delay_max=0.05,
        )
    )
    aggregator = BarAggregator()
    try:
        runtime.register_plugin(_contributions())
        descriptor = StreamDescriptor(
            "BTCUSDT",
            StreamType.KLINE,
            interval="1m",
            exchange="mock",
        )
        aggregator.add_target("BTCUSDT", "1m", exchange="mock", market_type="spot")
        aggregate_events = []
        amended_ready = asyncio.Event()

        async def capture_aggregate(event) -> None:
            aggregate_events.append(event)
            if event.event_type == BarEventType.AMENDED:
                amended_ready.set()

        aggregator.publisher.on_bar_event(capture_aggregate)
        await aggregator.start()
        pipeline = await ingress.add_stream(descriptor)
        events: list[MarketEvent] = []
        ready = asyncio.Event()

        async def capture(event: MarketEvent) -> None:
            events.append(event)
            await aggregator.on_market_event(event)
            if len(events) >= 3:
                ready.set()

        pipeline.delivery.on_market_event(capture)
        await asyncio.wait_for(ready.wait(), timeout=3.0)
        await asyncio.wait_for(amended_ready.wait(), timeout=3.0)
        assert pipeline.feed_control.mode == FeedMode.PLUGIN_STREAM
        assert [event.data["finality"] for event in events[:3]] == [
            "final",
            "forming",
            "corrected",
        ]
        assert events[2].data["is_correction"] is True
        assert pipeline.continuity.metrics.get_counter("events_deduplicated") == 0
        amended = [
            event
            for event in aggregate_events
            if event.event_type == BarEventType.AMENDED
        ]
        assert len(amended) == 1
        assert amended[0].bar.close == events[2].data["close"]
    finally:
        await ingress.stop()
        await aggregator.stop()
        await runtime.stop()
        registry.unregister("mock")


@_async_test
async def test_provider_stream_crash_reconnects_without_polluting_builtin_exchange() -> (
    None
):
    sidecar = _MockSidecar()
    sidecar.fail_next_poll = True
    runtime = PluginProviderRuntime(invoke=sidecar.invoke)
    registry = get_exchange_registry()
    registry.unregister("mock")
    binance = registry.get_plugin("binance")
    ingress = MarketDataIngress(
        IngestionConfig(
            proxy_mode="none",
            ws_reconnect_delay_initial=0.01,
            ws_reconnect_delay_max=0.05,
        )
    )
    try:
        runtime.register_plugin(_contributions())
        pipeline = await ingress.add_stream(
            StreamDescriptor(
                "BTCUSDT",
                StreamType.KLINE,
                interval="1m",
                exchange="mock",
            )
        )
        recovered = asyncio.Event()

        async def capture(_event: MarketEvent) -> None:
            if len(sidecar.open_requests) >= 2:
                recovered.set()

        pipeline.delivery.on_market_event(capture)
        await asyncio.wait_for(recovered.wait(), timeout=3.0)
        assert [item["resync"] for item in sidecar.open_requests[:2]] == [False, True]
        assert registry.get_plugin("binance") is binance
        assert registry.get_plugin("mock").id == "mock"
    finally:
        await ingress.stop()
        await runtime.stop()
        registry.unregister("mock")


@_async_test
async def test_provider_order_book_gap_forces_snapshot_resync_without_forwarding_delta() -> (
    None
):
    sidecar = _MockSidecar()
    sidecar.corrupt_next_book_delta = True
    runtime = PluginProviderRuntime(invoke=sidecar.invoke)
    registry = get_exchange_registry()
    registry.unregister("mock")
    ingress = MarketDataIngress(
        IngestionConfig(
            proxy_mode="none",
            ws_reconnect_delay_initial=0.01,
            ws_reconnect_delay_max=0.05,
        )
    )
    try:
        runtime.register_plugin(_contributions())
        descriptor = StreamDescriptor(
            "BTCUSDT",
            StreamType.FULL_DEPTH,
            exchange="mock",
        )
        pipeline = await ingress.add_stream(descriptor)
        events: list[MarketEvent] = []
        resynced = asyncio.Event()

        async def capture(event: MarketEvent) -> None:
            events.append(event)
            if len(sidecar.open_requests) >= 2 and len(events) >= 2:
                resynced.set()

        pipeline.delivery.on_market_event(capture)
        await asyncio.wait_for(resynced.wait(), timeout=3.0)
        assert sidecar.open_requests[0]["resync"] is False
        assert sidecar.open_requests[1]["resync"] is True
        assert [event.data["kind"] for event in events[:2]] == ["snapshot", "snapshot"]
    finally:
        await ingress.stop()
        await runtime.stop()
        registry.unregister("mock")


@_async_test
async def test_provider_order_book_rejects_depth_above_manifest_limit() -> None:
    sidecar = _MockSidecar()
    sidecar.oversize_next_book_snapshot = True
    runtime = PluginProviderRuntime(invoke=sidecar.invoke)
    registry = get_exchange_registry()
    registry.unregister("mock")
    ingress = MarketDataIngress(
        IngestionConfig(
            proxy_mode="none",
            ws_reconnect_delay_initial=0.01,
            ws_reconnect_delay_max=0.05,
        )
    )
    try:
        runtime.register_plugin(_contributions())
        pipeline = await ingress.add_stream(
            StreamDescriptor(
                "BTCUSDT",
                StreamType.FULL_DEPTH,
                exchange="mock",
            )
        )
        events: list[MarketEvent] = []
        recovered = asyncio.Event()

        async def capture(event: MarketEvent) -> None:
            events.append(event)
            if len(sidecar.open_requests) >= 2:
                recovered.set()

        pipeline.delivery.on_market_event(capture)
        await asyncio.wait_for(recovered.wait(), timeout=3.0)
        assert [item["resync"] for item in sidecar.open_requests[:2]] == [False, True]
        assert events[0].data["kind"] == "snapshot"
        assert all(len(event.data["bids"]) <= 100 for event in events)
    finally:
        await ingress.stop()
        await runtime.stop()
        registry.unregister("mock")


@_async_test
async def test_continuity_delivers_closed_bar_corrections_without_reopening_cursor() -> (
    None
):
    descriptor = StreamDescriptor("BTCUSDT", StreamType.KLINE, interval="1m")
    continuity = ContinuityLayer(
        IngestionConfig(proxy_mode="none"),
        TransportLayer(IngestionConfig(proxy_mode="none")),
        descriptor,
    )
    delivered: list[MarketEvent] = []
    base = MarketEvent(
        event_type=StreamType.KLINE,
        symbol="BTCUSDT",
        exchange="binance",
        event_time_ms=60_000,
        received_at_ms=60_000,
        source=DataSource.PLUGIN,
        data={"open_time": 0, "is_closed": True},
        stream_key=descriptor.key,
    )

    async def collect(event: MarketEvent) -> None:
        delivered.append(event)

    continuity.on_event(collect)
    await continuity.ingest(base)
    corrected = copy.deepcopy(base)
    corrected.data["is_correction"] = True
    await continuity.ingest(corrected)
    spoofed = copy.deepcopy(corrected)
    spoofed.source = DataSource.WEBSOCKET
    await continuity.ingest(spoofed)
    assert delivered == [base, corrected]
    assert continuity.snapshot()["last_continuity_key"] == 0


@_async_test
async def test_provider_continuity_dedup_gap_and_out_of_order_are_deterministic() -> (
    None
):
    descriptor = StreamDescriptor("BTCUSDT", StreamType.KLINE, interval="1m")
    continuity = ContinuityLayer(
        IngestionConfig(proxy_mode="none"),
        TransportLayer(IngestionConfig(proxy_mode="none")),
        descriptor,
    )
    delivered: list[MarketEvent] = []
    gaps = []

    async def collect(event: MarketEvent) -> None:
        delivered.append(event)

    async def collect_gap(gap) -> None:
        gaps.append(gap)

    continuity.on_event(collect)
    continuity.on_gap(collect_gap)

    def event(open_time: int) -> MarketEvent:
        return MarketEvent(
            event_type=StreamType.KLINE,
            symbol="BTCUSDT",
            exchange="mock",
            event_time_ms=open_time + 59_999,
            received_at_ms=open_time + 59_999,
            source=DataSource.PLUGIN,
            data={"open_time": open_time, "is_closed": True},
            stream_key=descriptor.key,
        )

    await continuity.ingest(event(0))
    await continuity.ingest(event(0))
    await continuity.ingest(event(120_000))
    await continuity.ingest(event(60_000))

    assert [item.data["open_time"] for item in delivered] == [0, 120_000, 60_000]
    assert len(gaps) == 1
    assert gaps[0].expected_count == 1
    assert continuity.metrics.get_counter("events_deduplicated") == 1
    assert continuity.metrics.get_counter("events_out_of_order") == 1
    assert continuity.snapshot()["last_continuity_key"] == 120_000


@_async_test
async def test_installed_mock_provider_runs_in_real_supervised_sidecar(
    tmp_path: Path,
) -> None:
    fixture = build_mock_exchange_provider_bundle(tmp_path / "bundle")
    root = tmp_path / "managed"
    installer = PlatformPluginInstaller(root=root, host_version="0.4.0")
    installed = installer.install(
        fixture.bundle.path,
        expected_sha256=fixture.bundle.sha256,
        enabled=True,
    )
    assert installed.state == "active"
    registry = get_exchange_registry()
    registry.unregister("mock")
    refreshes: list[str] = []
    evictions: list[str] = []

    async def refresh(exchange: str) -> dict[str, int]:
        refreshes.append(exchange)
        symbols = await registry.get(exchange).list_symbols("spot")
        return {f"{exchange}:spot": len(symbols)}

    platform = CorePluginPlatform(
        root=root,
        host_name="CandleScope",
        host_version="0.4.0",
    )
    platform.bind_symbol_refresher(refresh, evictor=evictions.append)
    await platform.start()
    try:
        assert refreshes == ["mock"]
        assert platform.providers.registered_exchanges() == ("mock",)
        assert (
            platform.manager.supervisor(installed.plugin_id, "main").state == "active"
        )
        catalog = platform.catalog()["plugins"][0]
        assert catalog["available"] is True
        assert {item["kind"] for item in catalog["contributions"]} == {
            "symbol-provider/1",
            "market-data-provider/1",
        }

        descriptor = StreamDescriptor(
            "BTCUSDT",
            StreamType.KLINE,
            interval="1m",
            exchange="mock",
        )
        messages = await TransportLayer(IngestionConfig(proxy_mode="none")).http_fetch(
            TransportRequest(
                descriptor=descriptor,
                limit=2,
                start_ms=1_700_000_000_000,
                end_ms=1_700_000_300_000,
            )
        )
        assert len(messages) == 2

        cold_db = tmp_path / "cold" / "candlescope.db"
        previous_db = klines_repo.KLINES_DB_PATH
        klines_repo.KLINES_DB_PATH = cold_db
        try:
            klines_repo.init_klines_storage()
            sync_storage = KlinesRepoAdapter(exchange="mock", market_type="spot")
            assert sync_storage.query_bars("BTCUSDT", "1m") == []
            transport = TransportLayer(IngestionConfig(proxy_mode="none"))
            backfill = BackfillEngine(
                config=BackfillConfig(
                    fetch_batch_size=2,
                    fetch_rate_limit_delay=0,
                    fetch_max_retries=0,
                ),
                storage=AsyncKlinesRepoAdapter(exchange="mock", market_type="spot"),
                transport=transport,
                ingestion_config=IngestionConfig(proxy_mode="none"),
            )
            response_accounting = _ProviderResponseAccounting()
            transport._rate_limits = response_accounting  # type: ignore[assignment]
            backfill.fetcher._rate_limit_manager = response_accounting  # type: ignore[assignment]
            start_ms = 1_700_000_040_000
            requests_before = platform.manager.supervisor(
                installed.plugin_id, "main"
            ).snapshot()["requests"]
            report = await backfill.run(
                "BTCUSDT",
                intervals=["1m"],
                range_start_ms=start_ms,
                range_end_ms=start_ms + 4 * 60_000,
                exchange="mock",
                market_type="spot",
            )
            assert report.status.value == "completed"
            stored = sync_storage.query_bars(
                "BTCUSDT",
                "1m",
                exchange="mock",
                market_type="spot",
            )
            assert [row["open_time"] for row in stored] == [
                start_ms + index * 60_000 for index in range(5)
            ]
            requests_after = platform.manager.supervisor(
                installed.plugin_id, "main"
            ).snapshot()["requests"]
            assert requests_after - requests_before == 3
            assert response_accounting.responses == [
                {"status_code": 200},
                {"status_code": 200},
                {"status_code": 200},
            ]
        finally:
            klines_repo.KLINES_DB_PATH = previous_db

        installer.disable(installed.plugin_id)
        await platform.reconcile_plugin(installed.plugin_id)
        assert not registry.has("mock")
        assert platform.providers.registered_exchanges() == ()
        assert evictions == ["mock"]

        assert installer.enable(installed.plugin_id).state == "active"
        await platform.reconcile_plugin(installed.plugin_id)
        assert registry.has("mock")
        assert platform.providers.registered_exchanges() == ("mock",)
        assert refreshes == ["mock", "mock"]
        reenabled_catalog = platform.catalog()["plugins"][0]
        assert reenabled_catalog["available"] is True
        assert reenabled_catalog.get("unavailableReason") is None
        assert [
            item.symbol for item in await registry.get("mock").list_symbols("spot")
        ] == ["BTCUSDT", "ETHUSDT"]
    finally:
        await platform.stop()
        registry.unregister("mock")


# Contract v2: a provider market declares its series identity (ADR-DATA-002 D6a).

MINUTE_MS = 60_000
DAY_MS = 86_400_000
MONDAY_MS = 1_795_392_000_000  # 2026-11-23 00:00 UTC
EURUSD_SERIES = KlineSeriesIdentity(
    provider_id="mock-fx",
    venue="mock-ecn",
    asset_class="forex",
    series_variant="ohlcv",
    price_adjustment="raw",
    session_variant="continuous_24x5",
    volume_semantics="base_asset",
)


def _series(**changes: str) -> KlineSeriesIdentity:
    return KlineSeriesIdentity(**{**EURUSD_SERIES.to_dict(), **changes})


def _fx_wire(**market_changes: Any) -> dict[str, Any]:
    manifest = mock_fx_provider_manifest().to_wire()
    market = manifest["contributions"][0]["configuration"]["marketTypes"][0]
    for key, value in market_changes.items():
        if value is None:
            market.pop(key, None)
        else:
            market[key] = value
    return manifest


def _fx_contributions(wire: dict[str, Any] | None = None):
    return core_contributions(PluginManifest.from_wire(wire or _fx_wire()))


class _FxSidecar(_MockSidecar):
    def __init__(self, patch_symbols=None) -> None:
        super().__init__(MockFxProviderPlugin())
        self.patch_symbols = patch_symbols

    async def invoke(self, contribution: Any, payload: dict[str, Any]) -> dict[str, Any]:
        result = await super().invoke(contribution, payload)
        if payload["operation"] == "symbols.list" and self.patch_symbols is not None:
            result = copy.deepcopy(result)
            self.patch_symbols(result)
        return result


def test_v2_markets_declare_identity_with_defaults_filled() -> None:
    contributions = _fx_contributions(
        _fx_wire(seriesVariant=None, priceAdjustment=None, currency=None)
    )
    [market] = next(
        item for item in contributions if item.kind == "symbol-provider/2"
    ).configuration["marketTypes"]
    assert market["assetClass"] == "forex"
    assert market["venues"] == ["mock-ecn", "mock-otc"]
    assert (market["seriesVariant"], market["priceAdjustment"]) == ("native", "raw")
    assert (market["sessionVariant"], market["volumeSemantics"]) == ("continuous_24x5", "base_asset")
    assert market["accountModel"] == "cash"
    assert "currency" not in market

    crypto = _fx_contributions(
        _fx_wire(assetClass="crypto", venues=None, sessionVariant=None, volumeSemantics=None)
    )
    [market] = crypto[0].configuration["marketTypes"]
    assert market["venues"] == ["mock-fx"]


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"assetClass": "bond"}, "assetClass is unsupported"),
        ({"assetClass": None}, r"missing=\['assetClass'\]"),
        ({"venues": ["MOCK-ECN"]}, "venues must be"),
        ({"venues": []}, "venues must contain"),
        ({"venues": ["mock-ecn", "mock-ecn"]}, "venues must contain"),
        ({"volumeSemantics": "lots"}, "volumeSemantics is unsupported"),
        ({"accountModel": ""}, "accountModel must be"),
        ({"accountModel": "margin"}, "accountModel is unsupported"),
        ({"currency": "usd"}, "currency must be"),
        ({"sessionVariant": "Regular"}, "sessionVariant must be"),
        ({"region": "us"}, r"unknown=\['region'\]"),
    ],
)
def test_v2_market_declarations_fail_closed(changes, message) -> None:
    with pytest.raises(CorePluginError, match=message):
        _fx_contributions(_fx_wire(**changes))


def test_v1_markets_cannot_declare_identity_and_versions_cannot_mix() -> None:
    v1 = mock_exchange_provider_manifest().to_wire()
    v1["contributions"][0]["configuration"]["marketTypes"][0]["assetClass"] = "stock"
    with pytest.raises(CorePluginError, match=r"unknown=\['assetClass'\]"):
        core_contributions(PluginManifest.from_wire(v1))

    mixed = _fx_wire()
    mixed["contributions"][1]["kind"] = "market-data-provider/1"
    with pytest.raises(CorePluginError, match="one contract version"):
        _fx_contributions(mixed)


@pytest.mark.parametrize("target", ["market", "barBasis"])
@_async_test
async def test_v2_provider_refuses_unregistered_calendars(target) -> None:
    wire = _fx_wire(calendarId="fx.unknown") if target == "market" else _fx_wire()
    if target == "barBasis":
        wire["contributions"][1]["configuration"]["channels"][0]["barBasis"]["calendarId"] = "fx.unknown"
    runtime = PluginProviderRuntime(invoke=_FxSidecar().invoke)
    registry = get_exchange_registry()
    with pytest.raises(ValueError, match="unregistered trading calendars: fx.unknown"):
        runtime.register_plugin(_fx_contributions(wire))
    assert not registry.has("mock-fx")
    assert runtime.registered_exchanges() == ()


@_async_test
async def test_v2_provider_symbols_carry_the_declared_series_identity() -> None:
    from app.exchanges.history_identity import supports_history_identity

    runtime = PluginProviderRuntime(invoke=_FxSidecar().invoke)
    registry = get_exchange_registry()
    try:
        runtime.register_plugin(_fx_contributions())
        euro, yen = await registry.get_plugin("mock-fx").adapter().list_symbols("forex")
        assert KlineSeriesIdentity(**{
            key: getattr(euro, key) for key in EURUSD_SERIES.to_dict()
        }) == EURUSD_SERIES
        assert (yen.symbol, yen.venue, yen.asset_class, yen.currency) == (
            "USDJPY", "mock-otc", "forex", "JPY",
        )
        assert (euro.currency, euro.account_model, euro.display_name) == (
            "USD", "cash", "Euro / US Dollar",
        )
        assert (euro.quantity_step, euro.min_quantity) == ("1", "1")
        assert euro.to_dict()["assetClass"] == "forex"

        def supported(identity: KlineSeriesIdentity, interval: str = "1m") -> bool:
            return supports_history_identity(
                exchange="mock-fx", market_type="forex", interval=interval, identity=identity,
            )

        assert supported(EURUSD_SERIES) and supported(EURUSD_SERIES, "1d")
        # No symbol here, so any declared venue passes; requests check the symbol's.
        assert supported(_series(venue="mock-otc"))
        for changes in (
            {"venue": "arcx"},
            {"asset_class": "stock"},
            {"price_adjustment": "split"},
            {"provider_id": "twelvedata"},
        ):
            assert not supported(_series(**changes))
        assert not supported(EURUSD_SERIES, "5m")
    finally:
        await runtime.stop()
        registry.unregister("mock-fx")


@_async_test
async def test_v2_requests_must_name_the_symbols_own_series() -> None:
    sidecar = _FxSidecar()
    runtime = PluginProviderRuntime(invoke=sidecar.invoke)
    registry = get_exchange_registry()
    try:
        runtime.register_plugin(_fx_contributions())
        provider = registry.get_plugin("mock-fx")

        async def fetch(identity: KlineSeriesIdentity | None) -> list[RawMessage]:
            descriptor = StreamDescriptor(
                "EURUSD", StreamType.KLINE, interval="1m", exchange="mock-fx",
                market_type="forex", series_identity=identity,
            )
            return await provider.fetch_history(TransportRequest(
                descriptor=descriptor, limit=3,
                start_ms=MONDAY_MS, end_ms=MONDAY_MS + 2 * MINUTE_MS,
            ))

        assert len(await fetch(EURUSD_SERIES)) == 3
        # Another declared venue, or the exchange's default (crypto) series,
        # would store a second copy of EURUSD.
        for identity in (_series(venue="mock-otc"), None):
            with pytest.raises(ValueError, match="is served as series"):
                await fetch(identity)
        assert len(sidecar.history_requests) == 1
        with pytest.raises(KeyError, match="does not list forex:GBPUSD"):
            await provider.fetch_history(TransportRequest(
                descriptor=StreamDescriptor(
                    "GBPUSD", StreamType.KLINE, interval="1m", exchange="mock-fx",
                    market_type="forex", series_identity=EURUSD_SERIES,
                ),
                limit=3, start_ms=MONDAY_MS, end_ms=MONDAY_MS + 2 * MINUTE_MS,
            ))
    finally:
        await runtime.stop()
        registry.unregister("mock-fx")


@_async_test
async def test_v2_streams_open_only_for_the_symbols_own_series() -> None:
    from app.data_engine.ingestion.models import SessionHealth
    from app.plugin_provider_v2.session import ProviderSeriesMismatch

    wire = _fx_wire()
    wire["contributions"][1]["configuration"]["channels"][0]["realtime"] = True
    sidecar = _FxSidecar()
    runtime = PluginProviderRuntime(invoke=sidecar.invoke)
    registry = get_exchange_registry()
    config = IngestionConfig(proxy_mode="none", ws_reconnect_delay_initial=0.01)
    try:
        runtime.register_plugin(_fx_contributions(wire))
        provider = registry.get_plugin("mock-fx")

        def session(identity: KlineSeriesIdentity | None):
            return provider.create_stream_session(
                config,
                StreamDescriptor(
                    "EURUSD", StreamType.KLINE, interval="1m", exchange="mock-fx",
                    market_type="forex", series_identity=identity,
                ),
            )

        # Before the catalog is known, the first stream.open refuses the
        # series and ends the session instead of reconnecting.
        cold = session(_series(venue="mock-otc"))
        await cold.start()
        for _ in range(200):
            if cold.health is SessionHealth.UNHEALTHY:
                break
            await asyncio.sleep(0.01)
        assert cold.health is SessionHealth.UNHEALTHY
        assert cold.snapshot()["metrics"]["counters"]["stream_failures"] == 1
        assert sidecar.open_requests == []
        await cold.stop()

        # With the catalog known, the subscription itself is refused.
        for identity in (_series(venue="mock-otc"), None):
            with pytest.raises(ProviderSeriesMismatch):
                session(identity)
        opened = session(EURUSD_SERIES)
        await opened._open_provider_stream(resync=False)
        assert len(sidecar.open_requests) == 1
        await opened.stop()
    finally:
        await runtime.stop()
        registry.unregister("mock-fx")


@_async_test
async def test_multi_venue_requests_reuse_the_symbol_catalog() -> None:
    sidecar = _FxSidecar()
    runtime = PluginProviderRuntime(invoke=sidecar.invoke)
    registry = get_exchange_registry()
    try:
        runtime.register_plugin(_fx_contributions())
        provider = registry.get_plugin("mock-fx")
        descriptor = StreamDescriptor(
            "USDJPY", StreamType.KLINE, interval="1m", exchange="mock-fx",
            market_type="forex", series_identity=_series(venue="mock-otc"),
        )
        for page in range(3):
            start_ms = MONDAY_MS + page * 10 * MINUTE_MS
            await provider.fetch_history(TransportRequest(
                descriptor=descriptor, limit=3, start_ms=start_ms, end_ms=start_ms + 2 * MINUTE_MS,
            ))
        assert len(sidecar.symbol_requests) == 1
        assert len(sidecar.history_requests) == 3
    finally:
        await runtime.stop()
        registry.unregister("mock-fx")


@_async_test
async def test_a_v2_market_with_its_own_identity_never_repairs_the_default_series() -> None:
    from app.data_engine.data_manager.manager import DataManager
    from app.data_engine.data_manager.models import MissingRange, QueryResult, QuerySource
    from app.exchanges.history_identity import (
        default_history_declined,
        supports_history_identity,
    )

    runtime = PluginProviderRuntime(invoke=_FxSidecar().invoke)
    registry = get_exchange_registry()
    try:
        runtime.register_plugin(_fx_contributions())
        default = KlineSeriesIdentity.for_exchange("mock-fx")
        assert default_history_declined(exchange="mock-fx", market_type="forex")
        assert not supports_history_identity(
            exchange="mock-fx", market_type="forex", interval="1m", identity=default,
        )
        assert not default_history_declined(exchange="binance", market_type="spot")

        calls: list[Any] = []
        manager = DataManager()
        manager.set_backfill_trigger(lambda *args, **kwargs: calls.append(kwargs) or "request")
        result = QueryResult(
            bars=[], symbol="EURUSD", interval="1m", exchange="mock-fx", market_type="forex",
            source=QuerySource.EMPTY,
            missing_ranges=[MissingRange(
                symbol="EURUSD", interval="1m", start_ms=MONDAY_MS,
                end_ms=MONDAY_MS + 4 * MINUTE_MS, exchange="mock-fx", market_type="forex",
            )],
            **default.to_dict(),
        )
        manager._submit_missing_ranges(result)
        assert calls == []
        assert result.metadata["backfill_suppressed"] == (
            "the provider serves this market under its own series identity"
        )
    finally:
        await runtime.stop()
        registry.unregister("mock-fx")


@_async_test
async def test_a_v2_crypto_market_on_the_default_identity_keeps_serving_it() -> None:
    from app.exchanges.history_identity import (
        default_history_declined,
        supports_history_identity,
    )

    wire = _fx_wire(assetClass="crypto", venues=None, seriesVariant=None,
                    sessionVariant=None, volumeSemantics=None)
    runtime = PluginProviderRuntime(invoke=_FxSidecar().invoke)
    registry = get_exchange_registry()
    try:
        runtime.register_plugin(_fx_contributions(wire))
        assert not default_history_declined(exchange="mock-fx", market_type="forex")
        assert supports_history_identity(
            exchange="mock-fx", market_type="forex", interval="1m",
            identity=KlineSeriesIdentity.for_exchange("mock-fx"),
        )
    finally:
        await runtime.stop()
        registry.unregister("mock-fx")


@_async_test
async def test_v1_provider_keeps_the_default_crypto_identity() -> None:
    from app.exchanges.history_identity import supports_history_identity

    runtime = PluginProviderRuntime(invoke=_MockSidecar().invoke)
    registry = get_exchange_registry()
    registry.unregister("mock")
    try:
        runtime.register_plugin(_contributions())
        [btc, _] = await registry.get_plugin("mock").adapter().list_symbols("spot")
        assert (btc.provider_id, btc.venue, btc.asset_class) == ("mock", "mock", "crypto")
        assert supports_history_identity(
            exchange="mock", market_type="spot", interval="1m",
            identity=KlineSeriesIdentity.for_exchange("mock"),
        )
        assert not supports_history_identity(
            exchange="mock", market_type="spot", interval="1m",
            identity=KlineSeriesIdentity.for_exchange("mock", asset_class="stock"),
        )
    finally:
        await runtime.stop()
        registry.unregister("mock")


def _drop_venue(page: dict[str, Any]) -> None:
    page["symbols"][0].pop("venue")


def _undeclared_venue(page: dict[str, Any]) -> None:
    page["symbols"][0]["venue"] = "arcx"


def _cash_margin(page: dict[str, Any]) -> None:
    page["symbols"][0]["marginPerContract"] = "100"


def _v1_page(page: dict[str, Any]) -> None:
    page["schemaVersion"] = "candlescope.provider-symbols-page/1"
    for row in page["symbols"]:
        for key in ("venue", "displayName", "currency"):
            row.pop(key, None)


@pytest.mark.parametrize(
    ("patch", "message"),
    [
        (_drop_venue, "must name their venue"),
        (_undeclared_venue, "not declared by its market"),
        (_cash_margin, "futures_margin markets only"),
        (_v1_page, "schema drifted"),
    ],
)
@_async_test
async def test_v2_provider_rejects_symbol_rows_its_market_does_not_declare(patch, message) -> None:
    runtime = PluginProviderRuntime(invoke=_FxSidecar(patch).invoke)
    registry = get_exchange_registry()
    try:
        runtime.register_plugin(_fx_contributions())
        with pytest.raises(Exception, match=message):
            await registry.get_plugin("mock-fx").adapter().list_symbols("forex")
    finally:
        await runtime.stop()
        registry.unregister("mock-fx")


@_async_test
async def test_a_v2_fx_series_reaches_strategy_inputs_and_the_replay_archive(
    tmp_path: Path,
) -> None:
    """A strategy's 1m request repairs through the provider into the FX series only."""
    pytest.importorskip("pyarrow")
    from types import SimpleNamespace

    from app.data_engine.series_identity import identity_from_metadata
    from app.data_preparation.bar_adapter import BarPreparationAdapter
    from app.data_preparation.models import PreparationRequest, Requirement
    from app.exchanges.history_identity import supports_history_identity
    from app.replay.catalog import ReplaySeriesIdentity
    from app.replay.history_archive import ReplayHistoryArchiveWriter, ReplayHistoryRepository

    runtime = PluginProviderRuntime(invoke=_FxSidecar().invoke)
    registry = get_exchange_registry()
    previous_db = klines_repo.KLINES_DB_PATH
    klines_repo.KLINES_DB_PATH = tmp_path / "candlescope.db"
    try:
        klines_repo.init_klines_storage()
        runtime.register_plugin(_fx_contributions())
        transport = TransportLayer(IngestionConfig(proxy_mode="none"))
        engine = BackfillEngine(
            config=BackfillConfig(fetch_batch_size=500, fetch_rate_limit_delay=0, fetch_max_retries=0),
            storage=AsyncKlinesRepoAdapter(exchange="mock-fx", market_type="forex"),
            transport=transport,
            ingestion_config=IngestionConfig(proxy_mode="none"),
        )
        accounting = _ProviderResponseAccounting()
        transport._rate_limits = accounting  # type: ignore[assignment]
        engine.fetcher._rate_limit_manager = accounting  # type: ignore[assignment]
        repairs = []

        class _EngineCoordinator:
            async def request_and_wait(self, repair):
                repairs.append(repair)
                identity = identity_from_metadata(repair.exchange, repair.metadata)
                assert supports_history_identity(
                    exchange=repair.exchange, market_type=repair.market_type,
                    interval=repair.interval, identity=identity,
                )
                report = await engine.run(
                    repair.symbol,
                    intervals=[repair.interval],
                    range_start_ms=repair.start_ms,
                    range_end_ms=repair.end_ms,
                    metadata=repair.metadata,
                    exchange=repair.exchange,
                    market_type=repair.market_type,
                )
                assert report.status.value == "completed"

        root = tmp_path / "archive"
        replay = SimpleNamespace(
            _repository=ReplayHistoryRepository(root),
            settings=SimpleNamespace(replay_history_archive_dir=root, replay_history_origin_uri=None),
        )
        adapter = BarPreparationAdapter(
            tmp_path / "chunks", coordinator=_EngineCoordinator(), replay_service=replay,
        )
        start_ms = MONDAY_MS + 14 * 60 * MINUTE_MS
        requirement = Requirement(
            exchange="mock-fx", market_type="forex", symbol="EURUSD",
            start_ms=start_ms, end_ms=start_ms + 5 * MINUTE_MS,
            identity=EURUSD_SERIES.to_dict(),
        )
        receipt, _ = await adapter.acquire(requirement, "eurusd")
        assert len(repairs) == 1
        assert receipt["origin"] != "replay_archive"

        storage = KlinesRepoAdapter(exchange="mock-fx", market_type="forex")
        stored = storage.query_bars(
            "EURUSD", "1m", exchange="mock-fx", market_type="forex", series_identity=EURUSD_SERIES,
        )
        assert [row["open_time"] for row in stored] == [
            start_ms + minute * MINUTE_MS for minute in range(5)
        ]
        # The exchange's default (crypto) series stays empty.
        assert storage.query_bars("EURUSD", "1m", exchange="mock-fx", market_type="forex") == []

        request = PreparationRequest(
            idempotency_key="replay-mock-fx-1", consumer="REPLAY", requirements=[requirement],
        )
        await adapter.publish(
            request,
            [{"key": "eurusd", "requirement": requirement.model_dump(), "receipt": receipt}],
            "job-1",
        )
        manifest = ReplayHistoryArchiveWriter(root).current_manifest(
            ReplaySeriesIdentity("mock-fx", "forex", "EURUSD"), "1m",
        )
        assert manifest.identity.series == EURUSD_SERIES
        again, _ = await adapter.acquire(requirement, "again")
        assert again["origin"] == "replay_archive" and len(repairs) == 1
    finally:
        klines_repo.KLINES_DB_PATH = previous_db
        await runtime.stop()
        registry.unregister("mock-fx")


@_async_test
async def test_installed_v2_fx_provider_serves_its_series_from_a_real_sidecar(
    tmp_path: Path,
) -> None:
    fixture = build_mock_exchange_provider_bundle(
        tmp_path / "bundle", manifest_path=MOCK_FX_PROVIDER_MANIFEST
    )
    root = tmp_path / "managed"
    installer = PlatformPluginInstaller(root=root, host_version="0.4.0")
    installed = installer.install(
        fixture.bundle.path, expected_sha256=fixture.bundle.sha256, enabled=True,
    )
    assert installed.state == "active"
    registry = get_exchange_registry()
    platform = CorePluginPlatform(root=root, host_name="CandleScope", host_version="0.4.0")
    await platform.start()
    previous_db = klines_repo.KLINES_DB_PATH
    klines_repo.KLINES_DB_PATH = tmp_path / "candlescope.db"
    try:
        assert platform.providers.registered_exchanges() == ("mock-fx",)
        catalog = platform.catalog()["plugins"][0]
        assert {item["kind"] for item in catalog["contributions"]} == {
            "symbol-provider/2",
            "market-data-provider/2",
        }
        [euro, _] = await registry.get("mock-fx").list_symbols("forex")
        assert (euro.symbol, euro.venue, euro.asset_class) == ("EURUSD", "mock-ecn", "forex")

        klines_repo.init_klines_storage()
        transport = TransportLayer(IngestionConfig(proxy_mode="none"))
        backfill = BackfillEngine(
            config=BackfillConfig(fetch_batch_size=500, fetch_rate_limit_delay=0, fetch_max_retries=0),
            storage=AsyncKlinesRepoAdapter(exchange="mock-fx", market_type="forex"),
            transport=transport,
            ingestion_config=IngestionConfig(proxy_mode="none"),
        )
        accounting = _ProviderResponseAccounting()
        transport._rate_limits = accounting  # type: ignore[assignment]
        backfill.fetcher._rate_limit_manager = accounting  # type: ignore[assignment]
        report = await backfill.run(
            "EURUSD",
            intervals=["1d"],
            range_start_ms=MONDAY_MS,
            range_end_ms=MONDAY_MS + 6 * DAY_MS,
            metadata={"series_identity": EURUSD_SERIES.to_dict()},
            exchange="mock-fx",
            market_type="forex",
        )
        assert report.status.value == "completed"
        stored = KlinesRepoAdapter(exchange="mock-fx", market_type="forex").query_bars(
            "EURUSD", "1d", exchange="mock-fx", market_type="forex", series_identity=EURUSD_SERIES,
        )
        # Monday to Friday; the weekend has no bars.
        assert [row["open_time"] for row in stored] == [MONDAY_MS + day * DAY_MS for day in range(5)]
    finally:
        klines_repo.KLINES_DB_PATH = previous_db
        await platform.stop()
        registry.unregister("mock-fx")
