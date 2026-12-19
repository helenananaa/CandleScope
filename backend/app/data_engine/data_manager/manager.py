"""
DataManager — the single public facade for all data operations.

**This is the class that the rest of the application uses.**
Charts, indicators, strategies, API endpoints, and WebSocket hubs
all interact with ``DataManager`` instead of touching cache, storage,
or ingestion modules directly.

Responsibilities:
  * Unified query interface (``query``, ``query_latest``, ``query_before``)
  * Event subscription (``subscribe``, ``subscribe_iter``)
  * Stream lifecycle (``ensure_stream``, ``stop_stream``)
  * Cache prewarm and maintenance
  * Diagnostic snapshots
  * **BarAggregator integration** — wires ingestion → aggregation → cache

Architecture::

    ┌─────────────────────────────────────────────────────────┐
    │                DataManager  (facade)                    │
    │                                                         │
    │  ┌───────┐  ┌──────────┐  ┌─────────────┐              │
    │  │ Cache │  │QueryEngine│  │  EventBus   │              │
    │  └───┬───┘  └─────┬────┘  └──────┬──────┘              │
    │      │            │              │                      │
    │  ┌───┴────────────┴──────────────┴──────┐               │
    │  │       StreamCoordinator              │               │
    │  │  (ingestion lifecycle management)    │               │
    │  └──────────────┬───────────────────────┘               │
    │                 │                                       │
    │  ┌──────────────┴───────────────────────┐               │
    │  │       BarAggregator (L1–L5)          │               │
    │  │  (time-bucket, OHLCV merge, close)   │               │
    │  └──────────────────────────────────────┘               │
    └─────────────────────────────────────────────────────────┘

    Data flow:
      Ingestion → BarAggregator.on_market_event()
                → L1 Router → L2 TimeBucket → L3 BarState → L4 Finalizer
                → L5 Publisher → AggregatorBridge.on_bar_event()
                → Cache + EventBus → Subscribers (WS, API, etc.)

Usage::

    from data_manager import DataManager, DataManagerConfig

    dm = DataManager()                  # default config
    dm = DataManager(DataManagerConfig(...))  # custom config

    # Set optional backends
    dm.set_storage(my_storage_backend)
    dm.set_ingestion_factory(my_factory)

    # Start
    await dm.start()

    # Query — charts, indicators, strategies all use this
    result = dm.query("BTCUSDT", "1m", limit=500)
    result = dm.query("BTCUSDT", "1h", start_ms=..., end_ms=...)

    # Subscribe to events — WebSocket hub, indicator engine, etc.
    handle = dm.subscribe(
        callback=on_bar,
        symbol="BTCUSDT",
        interval="1m",
        event_types={DataEventType.BAR_CLOSED},
    )

    # Async iterator style
    async for event in dm.subscribe_iter("BTCUSDT", "1m"):
        push_to_websocket(event)

    # Shutdown
    await dm.shutdown()
"""
from __future__ import annotations

import asyncio
import inspect
import logging
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from contextlib import aclosing
from dataclasses import dataclass, field, replace
from typing import Any, AsyncIterator, Protocol

from app.core.async_cleanup import apply_thread_guard, finish_cleanup
from app.core.executors import run_storage
from app.data_engine.custom_materialization import custom_materialization_registry
from app.data_engine.interval_policy import parse_interval_ms, parse_interval_spec
from app.data_engine.interval_resolution import IntervalResolver, IntervalPurpose, IntervalResolutionError
from app.data_engine.market_data.catalog import (
    MarketDataCatalog,
    MarketDataProviderDescriptor,
)
from app.data_engine.market_data.models import MarketChannel, MarketStreamKey
from app.data_engine.market_data.trade_flow import TradeHistoryRead
from app.data_engine.market_data.ports import (
    AdvancedMarketDataPort,
    FullOrderBookPort,
    LiquidationPort,
    OrderBookPort,
    PublicTradePort,
)
from app.data_engine.series_identity import (
    KlineSeriesIdentity,
    identity_from_mapping,
    identity_from_metadata,
    resolve_kline_series_identity,
)
from app.exchanges import supports_history_identity

from .aggregator_bridge import AggregatorBridge
from .auto_gc import (
    AutoGcPolicy,
    auto_gc_loop,
    filter_auto_storage_plan,
    run_auto_gc_once,
)
from .cache import BarCache
from .config import DataManagerConfig
from .coordinator import IngestionFactory, StreamCoordinator
from .continuity import CONTROLS, ContinuityConsumer, ContinuityPolicy, SourceGap, SourceGapRegistry
from app.data_engine.consumer_recovery import RecoveryCallback
from .event_bus import DataEventBus, MiddlewareHook
from .facades import (
    BarDataFacade,
    FullOrderBookFacade,
    LiquidationDataFacade,
    MarketStateFacade,
    OrderBookFacades,
    PartialOrderBookFacade,
    TradeDataFacade,
)
from .cache_behavior import CacheAccessEvent, CacheBehaviorStore
from .gc import execute_memory_gc_plan, plan_memory_gc
from .daily_open import DailyOpenService
from .models import (
    BarData,
    DataEvent,
    DataEventType,
    EventCallback,
    MissingRange,
    QueryResult,
    SeriesKey,
    StorageBackend,
    StreamInfo,
    StreamNotReady,
    StreamStatus,
    SubscriptionHandle,
    audience_for_backfill_reason,
)
from .maintenance import MaintenanceService, RepairRequester
from .price_cache import PriceSnapshot, PriceSnapshotCache, normalize_price_key, price_key
from .query import BackfillTrigger, QueryEngine
from .backfill_contracts import (
    RepairSeries,
    priority_for_reason,
    repair_series_key,
    repair_series_order,
    series_identity_repair_metadata,
)
from .retention import RetentionService
from .runtime_pressure import (
    disk_pressure_snapshot,
    process_memory_snapshot,
    storage_file_snapshot,
)
from .storage_intents import PRIORITY_RANK, StorageIntentRegistry, WILDCARD_INTERVAL
from .upstream_availability import UpstreamAvailability
from .stream_policy import StreamEnsurePlanner
from .warm_start import AggregatorWarmStartService

from ..bar_aggregator import (
    BarAggregator,
    BarAggregatorConfig,
)

logger = logging.getLogger("data_manager")


def _stream_identity_kwargs(key: SeriesKey) -> dict[str, KlineSeriesIdentity]:
    """Keep legacy coordinator ports compatible while preserving real identities."""
    return (
        {}
        if key.identity.is_legacy_default_for(key.exchange)
        else {"series_identity": key.identity}
    )

_CACHE_ACCESS_FLUSH_SECONDS = 0.25
_CACHE_ACCESS_BATCH_SIZE = 256
_CACHE_ACCESS_MAX_PENDING_IDENTITIES = 2_048

_BAR_PROVIDER = MarketDataProviderDescriptor(
    provider_id="bars",
    channels=(MarketChannel.KLINE,),
    access_modes=("live", "latest", "history"),
    storage_roles=("memory_cache", "injected_bar_repository"),
    delivery="forming_closed_amended_lifecycle",
    authority="aggregator_then_persisted_history",
)
_ADVANCED_PROVIDER = MarketDataProviderDescriptor(
    provider_id="advanced_market",
    channels=(
        MarketChannel.TICKER,
        MarketChannel.MINI_TICKER,
        MarketChannel.MARK_PRICE,
        MarketChannel.INDEX_PRICE,
        MarketChannel.FUNDING_RATE,
        MarketChannel.OPEN_INTEREST,
        MarketChannel.BASIS,
    ),
    access_modes=("live", "latest", "history"),
    storage_roles=("memory_latest", "service_owned_history"),
    delivery="channel_specific_latest_or_history",
    authority="exchange_channel_policy",
)
_PUBLIC_TRADE_PROVIDER = MarketDataProviderDescriptor(
    provider_id="public_trades",
    channels=(MarketChannel.AGG_TRADE, MarketChannel.TRADE),
    access_modes=("live", "latest", "history", "archive"),
    storage_roles=("memory_ring", "rollup_store", "optional_raw_archive"),
    delivery="append_only",
    authority="strict_agg_trade_or_observational_trade",
)
_LIQUIDATION_PROVIDER = MarketDataProviderDescriptor(
    provider_id="liquidations",
    channels=(MarketChannel.LIQUIDATION,),
    access_modes=("live", "latest", "history"),
    storage_roles=("memory_ring", "rollup_store"),
    delivery="sampled_append_only",
    authority="best_effort_public_observation",
)
_ORDER_BOOK_PROVIDER = MarketDataProviderDescriptor(
    provider_id="partial_order_book",
    channels=(MarketChannel.DEPTH,),
    access_modes=("live", "latest"),
    storage_roles=("process_local_snapshot",),
    delivery="latest_wins_snapshot",
    authority="replaceable_top_n_snapshot",
)
_FULL_ORDER_BOOK_PROVIDER = MarketDataProviderDescriptor(
    provider_id="full_order_book",
    channels=(MarketChannel.FULL_DEPTH,),
    access_modes=("live", "latest"),
    storage_roles=("process_local_reconstructed_book",),
    delivery="sequence_gated_ordered_delta",
    authority="snapshot_plus_contiguous_deltas",
)


class PriceStreamControllerLike(Protocol):
    """Optional controller contract for DataManager-owned price streams."""

    async def ensure_symbol(self, key: str) -> Any:
        ...

    async def remove_symbol(self, key: str) -> Any:
        ...

    def set_watched_symbols(self, symbols: set[str]) -> Any:
        ...


@dataclass(slots=True)
class _StreamLease:
    """Consumer ownership for one backend stream entry."""

    claims: set[tuple[str, SeriesKey]] = field(default_factory=set)

    @property
    def consumers(self) -> set[str]:
        return {consumer_id for consumer_id, _ in self.claims}


class StreamCapacityError(RuntimeError):
    """A new unique K-line series would exceed the process hard ceiling."""

    def __init__(self, *, active: int, requested: int, maximum: int) -> None:
        self.active = int(active)
        self.requested = int(requested)
        self.maximum = int(maximum)
        super().__init__(
            "K-line active-series capacity exceeded "
            f"(active={self.active}, requested={self.requested}, max={self.maximum})"
        )


from .core import DataManagerCore


class DataManager(DataManagerCore):
    """Unified facade for market-data operations.

    This is the **only** class that external code needs to import.
    It composes:
      * ``BarCache`` — in-memory bar storage
      * ``QueryEngine`` — three-level query resolution
      * ``DataEventBus`` — pub/sub event delivery
      * ``StreamCoordinator`` — stream lifecycle management
      * ``BarAggregator`` — L1–L5 aggregation pipeline
      * ``MarketDataCatalog`` — typed channel ownership and diagnostics
      * channel-specific service ports for trades, metrics, and order books

    The facade keeps unlike consistency models separate: bars, append-only
    trades, sampled liquidations, and sequence-gated books retain typed methods
    instead of being flattened into one generic query.
    """

    def __init__(self, config: DataManagerConfig | None = None) -> None:
        super().__init__()
        self._cfg = config or DataManagerConfig()
        self._numeric_indicator_service = None
        self._storage_gc_guard = threading.RLock()
        self._storage_gc_protection_epoch = 0
        self._storage_gc_binding = object()
        self.interval_resolver = IntervalResolver()

        # ── Core components ──────────────────────────────────
        self.cache = BarCache(
            self._cfg.cache,
            protection_lock=self._storage_gc_guard,
            is_protected=self._cache_series_is_protected,
        )
        self.event_bus = DataEventBus(
            self._cfg.event_bus,
            protection_lock=self._storage_gc_guard,
            on_subscription_change=self._mark_storage_gc_protection_changed,
        )
        self.source_gaps = SourceGapRegistry()
        self.event_bus.add_middleware(self._annotate_source_continuity)
        self.coordinator = StreamCoordinator(
            config=self._cfg.coordinator,
            cache=self.cache,
            event_bus=self.event_bus,
            interval_resolver=self.interval_resolver,
            has_stream_lease=lambda key: key in self._stream_leases,
        )
        # Exchange reachability per market from ingestion session health; the
        # browser stream endpoints turn it into explicit offline states.
        self.upstream_availability = UpstreamAvailability()
        self.coordinator.set_upstream_availability(self.upstream_availability)
        self.query_engine = QueryEngine(
            cache=self.cache,
            config=self._cfg.query,
            interval_resolver=self.interval_resolver,
        )
        # Live bars of session markets carry their calendar predecessor.
        self.event_bus.stream_versions.set_calendar_resolver(self.query_engine.calendar_for)

        # ── State ────────────────────────────────────────────
        self._started = False
        self._ttl_task: asyncio.Task | None = None
        self._cleanup_task: asyncio.Task | None = None
        self._revision_task: asyncio.Task | None = None
        self._revision_loop_error: str | None = None
        self._auto_gc_task: asyncio.Task | None = None
        self._cache_access_loop: asyncio.AbstractEventLoop | None = None
        self._cache_access_writer_task: asyncio.Task | None = None
        self._cache_access_wakeup = asyncio.Event()
        self._cache_access_stopping = False
        self._cache_access_pending: OrderedDict[
            tuple[SeriesKey, str, str, float | None, int],
            CacheAccessEvent,
        ] = OrderedDict()
        self._cache_access_writer_stats: dict[str, int] = {
            "signals": 0,
            "coalesced": 0,
            "dropped": 0,
            "batches": 0,
            "failed_batches": 0,
            "persisted_signals": 0,
        }
        self._backfill_trigger: BackfillTrigger | None = None
        self._backfill_suppression_lookup: Any | None = None
        # HistoryDemandRouter when HISTORY_SYMBOL_PLANNER_ENABLED (ADR-DATA-001 S5).
        self._history_router: Any | None = None

        # ── BarAggregator (L1–L5) ───────────────────────────
        self.bar_aggregator = BarAggregator(
            BarAggregatorConfig(),
            interval_resolver=self.interval_resolver,
            # Session markets bucket live bars on their history calendar's grid.
            calendar_resolver=lambda symbol, interval, exchange, market_type, identity: (
                self.query_engine.calendar_for(SeriesKey.create(
                    symbol, interval, exchange=exchange, market_type=market_type, identity=identity))),
        )
        self.aggregator_bridge = AggregatorBridge(
            cache=self.cache,
            event_bus=self.event_bus,
            storage_provider=lambda: self.query_engine.storage,
            mark_bar_received=self.coordinator.mark_bar_received,
            is_started=lambda: self._started,
            recovery_lookback_bars=self.bar_aggregator.config.max_closed_bars_in_memory,
        )
        self.coordinator.set_before_stream_start(self.aggregator_bridge.delivery.prepare_series)
        self.warm_start = AggregatorWarmStartService(
            cache=self.cache,
            bar_aggregator=self.bar_aggregator,
            base_interval=self._cfg.coordinator.base_interval,
            storage_provider=lambda: self.query_engine.storage,
            backfill_trigger_provider=lambda: self._backfill_trigger,
            interval_resolver=self.interval_resolver,
            history_router_provider=lambda: self._history_router,
        )
        self.retention = RetentionService(
            cache=self.cache,
            event_bus=self.event_bus,
            storage_provider=lambda: self.query_engine.storage,
        )
        self.stream_policy = StreamEnsurePlanner(
            self._cfg.coordinator.base_interval,
            interval_resolver=self.interval_resolver,
        )
        self.daily_open = DailyOpenService(
            storage_provider=lambda: self.query_engine.storage,
            backfill_trigger_provider=lambda: self._backfill_trigger,
        )
        self.price_cache = PriceSnapshotCache()
        self.storage_intents = StorageIntentRegistry(
            lock=self._storage_gc_guard,
            on_change=self._mark_storage_gc_protection_changed,
        )
        from app.data_engine.manual_history.protection import DurableProtectionRegistry

        self.durable_protections = DurableProtectionRegistry(
            lock=self._storage_gc_guard,
            on_change=self._mark_storage_gc_protection_changed,
        )
        self.cache_behavior = CacheBehaviorStore()
        self._subscriptions: Any = None
        self._price_stream_controller: PriceStreamControllerLike | None = None
        self._market_data_service: AdvancedMarketDataPort | None = None
        self._trade_flow_service: PublicTradePort | None = None
        self._liquidation_service: LiquidationPort | None = None
        self._order_book_service: OrderBookPort | None = None
        self._full_order_book_service: FullOrderBookPort | None = None
        self.market_catalog = MarketDataCatalog()
        self.market_catalog.register(
            _BAR_PROVIDER,
            diagnostics=self._bar_provider_diagnostics,
        )
        self.bars = BarDataFacade(
            query=self.query,
            query_latest=self.query_latest,
            query_before=self.query_before,
            get_bounds=self.get_bounds,
            ensure_stream=self.ensure_stream,
            prefix_store=lambda: getattr(getattr(self.query_engine.storage,"revision_store",None),"prefix_watches",None),
            source_clock=lambda:self.event_bus.stream_versions,
        )
        self.market_state = MarketStateFacade(self._require_market_data_service)
        from app.data_engine.synthetic_series.service import SyntheticSeriesService, SyntheticSourcePort
        self.synthetic = SyntheticSeriesService(SyntheticSourcePort(
            self.bars.query, self.subscribe, self.unsubscribe, self.bars.ensure_stream,
            self.release_stream, self.event_bus.stream_versions, self.query_row_limit,
            self.query_engine._calendar_for),
            max_bytes=self._cfg.memory_owner_budgets.get("synthetic-series", 64 * 1024 * 1024))
        self.trades = TradeDataFacade(self._require_trade_flow_service)
        self.liquidations = LiquidationDataFacade(self._require_liquidation_service)
        self.books = OrderBookFacades(
            partial=PartialOrderBookFacade(self._require_order_book_service),
            full=FullOrderBookFacade(self._require_full_order_book_service),
        )
        self._stream_leases: dict[SeriesKey, _StreamLease] = {}
        self._memory_gc_last_report: dict[str, Any] | None = None
        self._storage_gc_last_report: dict[str, Any] | None = None
        self._auto_gc_last_report: dict[str, Any] | None = None
        self._auto_gc_health: dict[str, Any] = {
            "status": "not-started",
            "task_alive": False,
        }
        self._auto_gc_policy = AutoGcPolicy.from_env()

        from app.data_engine.memory_budget import MemoryBudget
        self.memory_budget = MemoryBudget(self._cfg.memory_budget_bytes)
        self.aggregator_bridge.preview_memory_budget = self.memory_budget
        self.bar_aggregator.memory_budget = self.memory_budget
        for owner, service, limit in (("bar-cache", self.cache, 128 * 1024 * 1024),
                                      ("realtime-state", self.bar_aggregator, 128 * 1024 * 1024),
                                      ("event-delivery", self.event_bus, 32 * 1024 * 1024),
                                      ("durable-delivery", self.aggregator_bridge.delivery, 16 * 1024 * 1024),
                                      ("synthetic-series", self.synthetic, 64 * 1024 * 1024)):
            self.memory_budget.register(owner, limit_bytes=self._cfg.memory_owner_budgets.get(owner, limit), usage=service.memory_usage,
                                        roots=service._memory_roots)
        self.memory_budget.register("history-query", limit_bytes=self._cfg.memory_owner_budgets.get("history-query", 64 * 1024 * 1024),
                                    usage=lambda: {"estimated_bytes": 0})
        self.memory_budget.register("history-backfill", limit_bytes=self._cfg.memory_owner_budgets.get("history-backfill", 64 * 1024 * 1024),
                                    usage=lambda: {"estimated_bytes": 0})
        self.query_engine.memory_budget = self.memory_budget
        from app.data_engine.aggregation.blocks import SharedBlockManager
        self.shared_blocks = SharedBlockManager(budget=self.memory_budget,
            max_bytes=self._cfg.memory_owner_budgets.get("aggregation-blocks", 16 * 1024 * 1024))
        self.query_engine.shared_blocks = self.shared_blocks
        from app.core.config import HISTORY_PREFIX_ENABLED
        from app.data_engine.bar_aggregator.history_prefix_runtime import HistoryPrefixRuntime
        from .history_prefix import HistoryPrefixReader
        self.history_prefix_runtime = (
            HistoryPrefixRuntime(
                HistoryPrefixReader(self.query_engine), self.bar_aggregator,
                self.aggregator_bridge._require_recovery, flush_delivery=self.aggregator_bridge.delivery.flush_pending,
            ) if HISTORY_PREFIX_ENABLED else None
        )
        self.bar_aggregator.history_prefix_runtime = self.history_prefix_runtime
        self.warm_start.history_prefix_runtime = self.history_prefix_runtime

        # Wire BarAggregator output → DataManager → Cache + EventBus
        self.bar_aggregator.set_source_component_reader(self.aggregator_bridge.read_source_components)
        from .source_recovery import SourceRecoveryReader
        self.bar_aggregator.source_recovery_reader = SourceRecoveryReader(self.aggregator_bridge, self.bar_aggregator)
        self.bar_aggregator.set_preview_source_validator(
            self.aggregator_bridge.validate_component_preview,
            self.aggregator_bridge.preview_source_binding)
        self.bar_aggregator.publisher.on_bar_event(self.aggregator_bridge.on_bar_event)
        self.bar_aggregator.publisher.set_update_requirement(
            lambda state: self.event_bus.requires_every_update(SeriesKey(
                state.symbol, state.interval, exchange=state.exchange,
                market_type=state.market_type, **state.identity.to_dict())))
        self.query_engine.set_bar_aggregator(self.bar_aggregator)

        # Tell Coordinator to route ingestion data through BarAggregator
        self.coordinator.set_bar_aggregator(self.bar_aggregator)
        self.coordinator.set_gap_handler(self._handle_ingestion_gap)
        self.maintenance = MaintenanceService(
            storage_provider=lambda: self.query_engine.storage,
            cache_invalidator=self.cache_invalidate,
            bars_backfilled=self.on_bars_backfilled,
            active_targets=self.bar_aggregator.get_targets,
            seed_active_bar=self.warm_start.seed_if_needed,
            storage_gc_protection=self._storage_gc_protection_reason,
            storage_gc_delete_batch=self._storage_gc_delete_batch,
            storage_gc_replanner=self._storage_gc_replan_for_execution,
        )

        # Compatibility reference for older settings code.
        self._db_limits = self.retention.db_limits

    # ═══════════════════════════════════════════════════════════
    #  Setup — call before start()
    # ═══════════════════════════════════════════════════════════

    def set_storage(self, storage: StorageBackend) -> None:
        """Inject a storage backend (SQLite, PostgreSQL, etc.).

        The storage is shared across the query engine, coordinator,
        and backfill system.

        Must be called before ``start()`` for prewarm to work.

        Example::

            from app.data_engine.storage.klines_repo import KlinesRepoAdapter
            dm.set_storage(KlinesRepoAdapter())
        """
        self._storage_gc_binding = object()
        self.query_engine.set_storage(storage)
        source_reader = getattr(self.bar_aggregator, 'source_recovery_reader', None)
        if source_reader is not None:
            source_reader.reset_binding()
        self.coordinator.set_storage(storage)
        self.warm_start.reset_tail_repairs()
        store = getattr(storage, "revision_store", None)
        if store is not None:
            # Startup establishes the cheap lower-bound used by aggregation
            # and queued repair admission; ticks do not read SQLite.
            self.cache.revision_consumer.on_rewind = self.event_bus.stream_versions.clear
            self.cache.revision_consumer.sync(force=True)
            self.bar_aggregator.acquisition_revision_provider = lambda: store.observed_revision
        else:
            self.bar_aggregator.acquisition_revision_provider = None

    def set_history_policy(self, history_policy: Any | None) -> None:
        """Inject the shared history availability/calendar resolver."""
        self.query_engine.set_history_policy(history_policy)

    @property
    def history_policy(self) -> Any | None:
        """Return the configured shared history resolver, if any."""
        return self.query_engine.history_policy

    def set_ingestion_factory(self, factory: IngestionFactory) -> None:
        """Inject an ingestion factory for auto-starting streams.

        The factory creates WS connections to exchanges.  If not set,
        ``ensure_stream()`` works in passive mode (manual push only).

        Example::

            dm.set_ingestion_factory(ExchangeIngestionFactory())
        """
        self.coordinator.set_ingestion_factory(factory)

    def set_market_data_service(self, service: AdvancedMarketDataPort) -> None:
        """Attach the independent advanced market-data service."""

        if not isinstance(service, AdvancedMarketDataPort):
            raise TypeError("market data service does not implement the required facade")
        self._market_data_service = service
        self.market_catalog.register(
            _ADVANCED_PROVIDER,
            diagnostics=service.diagnostics,
            replace=True,
        )

    def set_trade_flow_service(self, service: PublicTradePort) -> None:
        """Attach the append-only aggregate-trade/TradeFlow service."""

        if not isinstance(service, PublicTradePort):
            raise TypeError("trade flow service does not implement the required facade")
        self._trade_flow_service = service
        self.market_catalog.register(
            _PUBLIC_TRADE_PROVIDER,
            diagnostics=service.diagnostics,
            replace=True,
        )

    def set_liquidation_service(self, service: LiquidationPort) -> None:
        """Attach the append-only public-liquidation observation service."""

        if not isinstance(service, LiquidationPort):
            raise TypeError("liquidation service does not implement the required facade")
        self._liquidation_service = service
        self.market_catalog.register(
            _LIQUIDATION_PROVIDER,
            diagnostics=service.diagnostics,
            replace=True,
        )

    def set_order_book_service(self, service: OrderBookPort) -> None:
        """Attach the latest-wins Partial Top-N order-book service."""

        if not isinstance(service, OrderBookPort):
            raise TypeError("order-book service does not implement the required facade")
        self._order_book_service = service
        self.market_catalog.register(
            _ORDER_BOOK_PROVIDER,
            diagnostics=service.diagnostics,
            replace=True,
        )

    def set_full_order_book_service(self, service: FullOrderBookPort) -> None:
        """Attach the sequence-consistent reconstructed order-book service."""

        if not isinstance(service, FullOrderBookPort):
            raise TypeError("full order-book service does not implement the required facade")
        self._full_order_book_service = service
        self.market_catalog.register(
            _FULL_ORDER_BOOK_PROVIDER,
            diagnostics=service.diagnostics,
            replace=True,
        )

    def _bar_provider_diagnostics(self) -> dict[str, Any]:
        storage = self.query_engine.storage
        return {
            "ready": storage is not None,
            "cache": self.cache.health_snapshot(),
            "storage_backend": type(storage).__name__ if storage is not None else None,
            "bar_delivery": self.aggregator_bridge.delivery.snapshot(),
        }

    @property
    def market_data_ready(self) -> bool:
        return self._market_data_service is not None

    @property
    def trade_flow_ready(self) -> bool:
        return self._trade_flow_service is not None

    @property
    def liquidation_ready(self) -> bool:
        return self._liquidation_service is not None

    @property
    def order_book_ready(self) -> bool:
        return self._order_book_service is not None

    @property
    def full_order_book_ready(self) -> bool:
        return self._full_order_book_service is not None

    async def emit_event(self, event: DataEvent) -> None:
        """Emit a DataEvent through the manager-owned event bus."""
        await self.event_bus.emit(event)

    def prewarm_targets(self) -> list[tuple[str, str, str]]:
        """Return configured prewarm targets for runtime startup scans."""
        return self.coordinator.prewarm_targets()

    def prewarm_intervals(self) -> tuple[str, ...]:
        """Return configured prewarm intervals for runtime startup scans."""
        return self.coordinator.prewarm_intervals()

    def gap_audit_series(self) -> list[RepairSeries]:
        """Return exact series that should be included in background gap audits."""
        series = self._gap_audit_tracked_series()
        try:
            series |= self._gap_audit_stored_series()
        except Exception:
            logger.exception("Failed to list storage series for gap audit")
        return sorted((item for item in series if item[2] and item[3]), key=repair_series_order)

    async def gap_audit_series_async(self) -> list[RepairSeries]:
        """Return gap-audit series without listing storage on the event loop.

        Prewarm and aggregator targets are read on the event-loop thread that
        mutates them; only the SQLite series inventory runs on the storage
        executor.
        """
        series = self._gap_audit_tracked_series()
        try:
            series |= await run_storage(self._gap_audit_stored_series)
        except Exception:
            logger.exception("Failed to list storage series for gap audit")
        return sorted((item for item in series if item[2] and item[3]), key=repair_series_order)

    def gap_audit_tail_series(self) -> list[RepairSeries]:
        """Return live/prewarm series whose closed tail should stay current."""
        return sorted((item for item in self._gap_audit_tracked_series() if item[2] and item[3]), key=repair_series_order)

    def _gap_audit_tracked_series(self) -> set[RepairSeries]:
        series: set[RepairSeries] = set()
        for exchange, market_type, symbol in self.prewarm_targets():
            for interval in self.prewarm_intervals():
                series.add((
                    exchange.strip().lower(),
                    self._normalize_market_type(market_type),
                    symbol.upper().strip(),
                    interval,
                ))
        for exchange, market_type, symbol, interval, identity in self.bar_aggregator.get_series_targets():
            series.add(repair_series_key(
                exchange.strip().lower(),
                self._normalize_market_type(market_type),
                symbol, interval, identity,
            ))
        return series

    def _gap_audit_stored_series(self) -> set[RepairSeries]:
        """List stored series for gap audits; a blocking SQLite read."""
        series: set[RepairSeries] = set()
        storage = self.query_engine.storage
        list_series = getattr(storage, "list_all_series", None)
        if not callable(list_series):
            list_series = getattr(storage, "list_series", None)
        if not callable(list_series):
            return series
        for row in list_series(custom_only=False):
            exchange = str(row.get("exchange") or "binance").strip().lower()
            series.add(repair_series_key(
                exchange,
                self._normalize_market_type(row.get("market_type") or "spot"),
                str(row.get("symbol") or "").upper().strip(),
                str(row.get("interval") or "").strip(),
                identity_from_mapping(exchange, row),
            ))
        return series

    def set_subscription_service(self, service: Any | None) -> None:
        """Attach the runtime-owned subscription service."""
        self._subscriptions = service

    def get_subscription_service(self) -> Any | None:
        """Return the attached subscription service, if initialized."""
        return self._subscriptions

    def set_backfill_trigger(self, trigger: BackfillTrigger | None) -> None:
        """Inject a backfill trigger callback.

        Signature:
        ``(symbol, interval, start_ms, end_ms, exchange, market_type, *, reason=None,
        priority=None, requester=None, metadata=None) -> None``. Legacy callbacks
        with only the first six positional arguments remain supported.

        Called by DataManager when QueryEngine reports missing ranges.
        Also used by ingestion gap markers emitted from ContinuityLayer.

        Example::

            dm.set_backfill_trigger(backfill_service.trigger)
        """
        self._backfill_trigger = trigger
        # DataManager owns coordinator submission. QueryEngine still supports
        # direct callbacks for standalone use, but facade queries submit the
        # structured MissingRange results below.
        self.query_engine.set_backfill_trigger(None)

    def set_history_router(self, router: Any | None) -> None:
        """Route single-base chart reads' missing base ranges to the per-symbol planner.

        ``router`` is a ``symbol_history.router.HistoryDemandRouter``; None
        keeps every missing range on the per-request path.
        """
        self._history_router = router

    def enable_history_planner(self, coordinator: Any, *, loop: Any) -> Any:
        """Attach a per-symbol history planner running pieces on ``coordinator`` (ADR-DATA-001 S5)."""
        from .symbol_history.router import HistoryDemandRouter

        router = HistoryDemandRouter(
            coordinator,
            loop=loop,
            project_target=self.query_engine.custom_intervals.project_base_repair_to_target,
            trigger_target=coordinator.trigger,
        )
        self.set_history_router(router)
        return router

    def get_history_router(self) -> Any | None:
        """Return the attached history planner router, if the planner is enabled."""
        return self._history_router

    async def _handle_ingestion_gap(self, key: SeriesKey, marker: Any) -> None:
        if (getattr(getattr(marker, "stream_type", None), "value", None) != "kline"
                or getattr(marker, "filled", False)):
            return
        spec = parse_interval_spec(key.interval)
        if spec is None:
            return
        start = spec.next_ms(int(marker.gap_start))
        end = spec.previous_ms(int(marker.gap_end))
        expected_opens = getattr(marker, "expected_open_times", None)
        if expected_opens is not None and len(expected_opens) > self.source_gaps.max_bars:
            expected_opens = None  # truncated calendar evidence cannot narrow the repair range
        if expected_opens:
            start, end = expected_opens[0], expected_opens[-1]
        if start > end:
            return
        targets = {key}
        for exchange, market, symbol, interval in self.bar_aggregator.get_targets():
            if (exchange, market, symbol) != (key.exchange, key.market_type, key.symbol):
                continue
            route = self.interval_resolver.resolve(
                exchange=exchange, market_type=market, interval=interval,
                purpose=IntervalPurpose.REALTIME,
            )
            if route.base_interval == key.interval:
                targets.add(SeriesKey.create(symbol, interval, exchange=exchange,
                                            market_type=market, identity=key.identity))
        source_gap = await self._open_source_gap(key, start, end, expected_opens)
        for target in sorted(targets - {key}, key=str):
            await self._project_source_gap(target, source_gap)
        await self._retire_forming_source_dependents(key)

    async def _project_source_gap(self, target: SeriesKey, source_gap: SourceGap) -> None:
        spec = parse_interval_spec(target.interval)
        lower, upper = spec.floor_ms(source_gap.start_ms), spec.floor_ms(source_gap.end_ms)
        expected = tuple(sorted({spec.floor_ms(opened) for opened in source_gap.expected}))
        forming = spec.floor_ms(int(time.time() * 1000))
        if lower <= forming <= upper:
            if lower < forming:
                closed = tuple(opened for opened in expected if opened < forming)
                await self._open_source_gap(target, lower, spec.previous_ms(forming), closed or None)
            await self._open_source_gap(target, forming, forming, (forming,), source_gap=source_gap)
            if upper > forming:
                future = tuple(opened for opened in expected if opened > forming)
                await self._open_source_gap(target, spec.next_ms(forming), upper, future or None)
        else:
            await self._open_source_gap(target, lower, upper, expected or None)

    async def _retire_forming_source_dependents(self, source_key: SeriesKey) -> None:
        for gap in tuple(self.source_gaps.pending()):
            if not gap.forming_source_gap_ids:
                continue
            sources = [self.source_gaps.gaps.get(gap_id) for gap_id in gap.forming_source_gap_ids]
            if not any(source is not None and source.key == source_key for source in sources):
                continue
            if any(source is None or source.error for source in sources):
                continue
            pending_ids = {source.id for source in sources if source.completed_at is None}
            if pending_ids:
                gap.forming_source_gap_ids.intersection_update(pending_ids)
                continue
            spec = parse_interval_spec(gap.key.interval)
            if gap.start_ms != gap.end_ms or spec.floor_ms(int(time.time() * 1000)) != gap.start_ms:
                # A now-closed target needs its own final repair, once.
                await self._open_source_gap(gap.key, gap.start_ms, gap.end_ms, tuple(sorted(gap.expected)))
                continue
            if self.source_gaps.require_snapshot(gap):
                event = gap.event()
                event.detail.update(requires_snapshot=True, reason="forming_source_repaired")
                await self.event_bus.emit(event)

    async def _open_source_gap(self, target: SeriesKey, lower: int, upper: int,
                               expected: tuple[int, ...] | None = None, *,
                               source_gap: SourceGap | None = None) -> SourceGap:
        gap, created = self.source_gaps.open(target, lower, upper, expected)
        if (source_gap is not None and (created or gap.forming_source_gap_ids)
                and source_gap.id not in gap.forming_source_gap_ids):
            gap.forming_source_gap_ids.add(source_gap.id)
            def source_finished(_future):
                if (source_gap.error and source_gap.id in gap.forming_source_gap_ids
                        and self.source_gaps.gaps.get(gap.id) is gap and gap.completed_at is None):
                    gap.fail(source_gap.error)
            source_gap.future.add_done_callback(source_finished)
        became_closed = (not created and source_gap is None and bool(gap.forming_source_gap_ids)
                         and upper < parse_interval_spec(target.interval).floor_ms(int(time.time() * 1000)))
        if became_closed:
            gap.forming_source_gap_ids.clear()
        if not created and not became_closed:
            return gap
        # Signal before the post-gap bar, even without a repair backend.
        await self.event_bus.emit(gap.event())
        if source_gap is not None:
            return gap  # The physical source owns repair; this bucket is still forming.
        if self._backfill_trigger is None:
            gap.fail("source_repair_unavailable")
            await self.event_bus.emit(gap.event())
            return gap
        metadata = {"requires_trusted_finality": True, "source_gap_id": gap.id}
        if not target.identity.is_legacy_default_for(target.exchange):
            metadata["series_identity"] = target.identity.to_dict()
        try:
            self._call_backfill_trigger(
                target.symbol, target.interval, lower, upper,
                target.exchange, target.market_type, reason="tail_gap",
                requester="ingestion_gap", metadata=metadata,
            )
        except Exception:
            gap.fail("source_repair_submission_failed")
            await self.event_bus.emit(gap.event())
            logger.exception("Failed to submit source repair for %s", target)
        return gap

    async def _annotate_source_continuity(self, event: DataEvent) -> DataEvent:
        # Quote subscriptions share lifecycle delivery, not candle continuity.
        if event.key.interval == "price":
            return event
        if event.event_type == DataEventType.SOURCE_GAP_RESOLVED:
            await self._retire_forming_source_dependents(event.key)
        if event.event_type == DataEventType.BACKFILL_COMPLETED:
            await self._refresh_source_gap_proof(event.key)
        elif (event.event_type in {DataEventType.BAR_CLOSED, DataEventType.BAR_AMENDED}
              and event.bar is not None and event.bar.is_closed and event.bar.trusted_final):
            await self._refresh_source_gap_proof(event.key, opened=event.bar.time_ms)
        if event.event_type == DataEventType.BACKFILL_FAILED:
            gap_id = event.detail.get("source_gap_id")
            gap = self.source_gaps.gaps.get(gap_id)
            if gap is not None and gap.completed_at is None and gap.key == event.key:
                gap.fail("source_repair_failed")
                failure = gap.event()
                failure.detail["state"] = "failed"
                await self.event_bus.emit(failure)
        if event.event_type == DataEventType.STREAM_STOPPED:
            for gap in self.source_gaps.pending(event.key):
                gap.fail("source_stream_closed")
        if event.event_type == DataEventType.STREAM_STARTED:
            self.source_gaps.retire(event.key)
            route = self.interval_resolver.resolve(
                exchange=event.key.exchange, market_type=event.key.market_type,
                interval=event.key.interval, purpose=IntervalPurpose.REALTIME,
            )
            if route.base_interval:
                for base_gap in self.source_gaps.pending():
                    if (base_gap.key.exchange, base_gap.key.market_type, base_gap.key.symbol,
                        base_gap.key.interval, base_gap.key.identity) != (
                            event.key.exchange, event.key.market_type, event.key.symbol,
                            route.base_interval, event.key.identity):
                        continue
                    await self._project_source_gap(event.key, base_gap)
        if event.bar is not None:
            pending = self.source_gaps.pending(event.key)
            if pending or self.source_gaps.overflowed:
                return replace(event, detail={**event.detail, "source_continuity": {
                    "state": "unverified" if self.source_gaps.overflowed else "gapped",
                    "gap_ids": [gap.id for gap in pending],
                }})
        return event

    async def source_storage_available(self, key: SeriesKey) -> None:
        """Recheck exact canonical gaps after storage work, not job completion."""
        await self._refresh_source_gap_proof(key)

    async def _refresh_source_gap_proof(self, key: SeriesKey, *, opened: int | None = None) -> None:
        """Re-read canonical proof after repair or a delayed live final candle.

        Completion metadata is only a notification. The exact default identity,
        canonical final rows, sparse calendar and D126 adoption fence supply the
        proof. A later proof deletion or real candle invalidates the read token.
        """
        from itertools import islice
        from .revisions import RevisionUnavailable
        from app.data_engine.history.exchange_policy import native_kline_calendar
        from app.data_engine.history.native_seconds import NativeSparseSecondsCalendar

        gaps = [gap for gap in self.source_gaps.pending(key)
                if not gap.error and (opened is None or opened in gap.expected)]
        consumer = self.cache.revision_consumer
        if consumer is None or not gaps:
            return
        calendar = (native_kline_calendar(key.exchange, key.market_type, key.interval, key.symbol)
                    if key.identity.is_legacy_default_for(key.exchange) else None)
        storage = self.query_engine.storage
        for gap in gaps:
            required: set[int] = set()

            def load():
                nonlocal required
                required = (set(islice(calendar.expected_opens(gap.start_ms, gap.end_ms, key.interval),
                                      self.source_gaps.max_bars + 1))
                            if isinstance(calendar, NativeSparseSecondsCalendar) else set(gap.expected))
                return storage.query_bars(key.symbol, key.interval, start_ms=gap.start_ms,
                    end_ms=gap.end_ms, limit=self.source_gaps.max_bars + 1,
                    exchange=key.exchange, market_type=key.market_type, series_identity=key.identity)

            try:
                bars = await run_storage(consumer.adopt, key, load)
            except RevisionUnavailable:
                continue  # a later authoritative completion can retry the proof
            if len(required) > self.source_gaps.max_bars:
                continue
            previous = dict(gap.repaired)
            if self.source_gaps.resolve_verified(gap, bars, gap.expected - required):
                for opened, bar in sorted(gap.repaired.items()):
                    if previous.get(opened) != bar:
                        await self.event_bus.emit(DataEvent(DataEventType.BAR_AMENDED, key, bar,
                            detail={"source_gap_ids": [gap.id], "historical_repair": True}))
                await self.event_bus.emit(gap.event(resolved=True))

    def set_backfill_suppression_lookup(self, lookup: Any | None) -> None:
        """Inject a read-only, non-blocking ledger suppression lookup."""
        if lookup is not None and not callable(lookup):
            raise TypeError("backfill suppression lookup must be callable")
        self._backfill_suppression_lookup = lookup

    def get_backfill_suppression(
        self,
        symbol: str,
        interval: str,
        start_ms: int,
        end_ms: int,
        exchange: str = "binance",
        market_type: str = "spot",
        *,
        series_identity: KlineSeriesIdentity | None = None,
    ) -> dict[str, Any] | None:
        """Return a cached exact/covering repair cooldown, if one exists."""
        lookup = self._backfill_suppression_lookup
        if not callable(lookup):
            return None
        try:
            result = lookup(
                str(symbol or "").strip().upper(),
                str(interval or "").strip(),
                int(start_ms),
                int(end_ms),
                str(exchange or "binance").strip().lower(),
                self._normalize_market_type(market_type),
                **({"series_identity": series_identity}
                   if series_identity is not None and not series_identity.is_legacy_default_for(exchange) else {}),
            )
        except Exception:
            logger.exception("Backfill suppression lookup failed")
            return None
        return dict(result) if isinstance(result, dict) else None

    # ═══════════════════════════════════════════════════════════
    #  Lifecycle
    # ═══════════════════════════════════════════════════════════

    async def start(self) -> None:
        """Start the Data Manager.

        This:
          1. Starts the BarAggregator (timeout checker, etc.).
          2. Prewarms the cache from storage (if configured).
          3. Starts the idle-stream reaper.
          4. Starts TTL-based cache eviction (if configured).
        """
        if self._started:
            return
        self.shared_blocks.reopen()
        if self.history_prefix_runtime is not None:
            self.history_prefix_runtime.closing = False
        self._started = True
        self._cache_access_loop = asyncio.get_running_loop()
        self._cache_access_stopping = False
        self._cache_access_writer_task = asyncio.create_task(
            self._cache_access_writer_loop(),
            name="data-manager-cache-access-writer",
        )
        logger.info("DataManager starting...")

        # Start BarAggregator
        await self.aggregator_bridge.delivery.start()
        await self.bar_aggregator.start()

        # Prewarm
        await self.coordinator.prewarm()

        # Start background tasks
        await self.coordinator.start_reaper()

        if self.cache.revision_consumer is not None:
            self.cache.revision_consumer.readbacks_enabled = True
            self._revision_task = asyncio.create_task(self._revision_loop(), name="kline-revision-adoption")

        # TTL eviction task
        if self._cfg.cache.ttl_seconds > 0:
            self._ttl_task = asyncio.create_task(self._ttl_loop())

        # Load durable/transient floors before any startup or auto GC.
        await run_storage(self.reload_durable_protections)
        if self.retention.storage_row_limits_enabled:
            await self.run_storage_gc()

        # 1s memory-cache trim loop (every 30 min)
        self._cleanup_task = asyncio.create_task(self.retention.ephemeral_trim_loop())
        if self._auto_gc_policy.enabled:
            self._auto_gc_task = asyncio.create_task(
                auto_gc_loop(self, self._auto_gc_policy),
                name="data-manager-auto-gc",
            )

        logger.info("DataManager started")

    async def shutdown(self) -> None:
        """Gracefully shut down everything."""
        await self.synthetic.close()
        await self.shutdown_strategy()
        self.close_readonly_account()
        self.close_trading()
        if self._numeric_indicator_service is not None:
            await self._numeric_indicator_service.close()
        if self.history_prefix_runtime is not None:
            await self.history_prefix_runtime.close()
        self.shared_blocks.close()
        if not self._started:
            return
        logger.info("DataManager shutting down...")

        related_warmup_scheduler = getattr(
            self,
            "_related_interval_warmup_scheduler",
            None,
        )
        cancel_related_warmup = getattr(related_warmup_scheduler, "cancel", None)
        if callable(cancel_related_warmup):
            cancel_related_warmup()

        if self._revision_task is not None:
            self._revision_task.cancel()
            await asyncio.gather(self._revision_task, return_exceptions=True)
            self._revision_task = None
            self.cache.revision_consumer.readbacks_enabled = False

        # Stop TTL task
        if self._ttl_task is not None:
            self._ttl_task.cancel()
            try:
                await self._ttl_task
            except asyncio.CancelledError:
                pass

        # Stop cleanup task
        if self._cleanup_task is not None:
            self._cleanup_task.cancel()
            try:
                await self._cleanup_task
            except asyncio.CancelledError:
                pass
            self._cleanup_task = None

        if self._auto_gc_task is not None:
            self._auto_gc_task.cancel()
            try:
                await self._auto_gc_task
            except asyncio.CancelledError:
                pass
            except Exception:
                logger.exception("Auto GC task failed during shutdown")
            self._auto_gc_task = None

        # Stop coordinator (stops ingestion streams)
        await self.coordinator.shutdown()

        # Stop BarAggregator (flushes active bars)
        await self.bar_aggregator.stop()

        self._started = False
        await self.aggregator_bridge.delivery.stop()

        # Close event bus
        self.source_gaps.close()
        await self.event_bus.close()

        # Stream teardown can emit final cache-access signals.  Drain them only
        # after every producer has stopped, then detach the owning loop.
        self._cache_access_stopping = True
        self._cache_access_wakeup.set()
        if self._cache_access_writer_task is not None:
            try:
                await self._cache_access_writer_task
            except asyncio.CancelledError:
                pass
            except Exception:
                logger.exception("Cache access writer failed during shutdown")
            self._cache_access_writer_task = None
        self._cache_access_loop = None

        logger.info("DataManager shutdown complete")

    # ═══════════════════════════════════════════════════════════
    #  Query Interface — the main API for data consumers
    # ═══════════════════════════════════════════════════════════

    def read_history_blocks(self, source: SeriesKey, start_ms: int, end_ms: int, **options):
        """Read an H127 page without network/backfill or target materialization.

        Use on a storage worker as a context manager. Only a successful exit
        exposes the page receipt and continuation; B130 leases end on exit.
        """
        return self.query_engine.read_history_blocks(source, start_ms, end_ms, **options)

    def read_mixed_history_blocks(self, target: SeriesKey, start_ms: int, end_ms: int, sources, **options):
        """Read a composition-qualified target through the shared H127 owner."""
        return self.query_engine.read_mixed_history_blocks(target, start_ms, end_ms, sources, **options)

    @property
    def query_row_limit(self) -> int:
        """Maximum rows returned by one bounded history query."""
        return self._cfg.query.max_limit

    def query(
        self,
        symbol: str,
        interval: str,
        start_ms: int | None = None,
        end_ms: int | None = None,
        limit: int | None = None,
        exchange: str = "binance",
        market_type: str = "spot",
        auto_backfill: bool | None = None,
        backfill_reason: str | None = None,
        backfill_requester: str = "query",
        backfill_metadata: dict[str, Any] | None = None,
        series_identity: KlineSeriesIdentity | None = None,
        min_revision: int | None = None,
        composition_contract: str | None = None,
    ) -> QueryResult:
        """Query K-line bars.

        This is the **primary data access method**.  Charts, indicators,
        strategies, and API endpoints should all use this.

        Args:
            symbol:      Trading pair, e.g. "BTCUSDT".
            interval:    K-line interval, e.g. "1m", "5m", "1h", "1d".
            start_ms:    Start time (ms, inclusive).  None = no lower bound.
            end_ms:      End time (ms, inclusive).  None = no upper bound.
            limit:       Max bars to return.  Default from config.
            market_type: "spot" or "futures".

        Returns:
            ``QueryResult`` with bars sorted ascending and metadata.
        """
        market_type = self._normalize_market_type(market_type)
        self._record_cache_access_deferred(
            symbol,
            interval,
            exchange=exchange,
            market_type=market_type,
            action="range-query" if start_ms is not None or end_ms is not None else "history-query",
            source=backfill_requester,
        )
        version_key = SeriesKey.create(symbol, interval, exchange=exchange,
                                       market_type=market_type, identity=series_identity)
        version_before = self.event_bus.stream_versions.snapshot(version_key)
        # While a chart is filling, read its committed target page instead of
        # refolding an expanding minute window on every range notification.
        # All gaps still go through suppression, planner admission and normal
        # fallback. Explicit compositions and other consumers keep their reader.
        target_poll = (
            self._history_router is not None and composition_contract is None
            and backfill_requester in ("klines_history", "klines_range")
            and version_key.identity.is_legacy_default_for(exchange)
            and self._history_router.pending_read(symbol, interval, exchange, market_type,
                                                  start_ms, end_ms, backfill_metadata)
        )
        recovery_preview = False
        if (composition_contract is not None and backfill_requester in ("klines_history", "klines_range")
                and start_ms is not None and end_ms is not None):
            registry = custom_materialization_registry
            series = registry.series_key(exchange=exchange, market_type=market_type,
                                         symbol=symbol, interval=interval)
            recovery_preview = (
                (auto_backfill is False and backfill_requester == "klines_history"
                 and backfill_reason == "initial_history")
                or registry.repair_pending(series, start_ms, end_ms)
            )
        result = self.query_engine.query(
            symbol=symbol,
            interval=interval,
            start_ms=start_ms,
            end_ms=end_ms,
            limit=limit,
            exchange=exchange,
            market_type=market_type,
            series_identity=series_identity,
            auto_backfill=False if target_poll else auto_backfill,
            **({"_materialized_only": True} if target_poll else {}),
            **({"_recovery_preview": True} if recovery_preview else {}),
            **({"min_revision": min_revision} if min_revision is not None else {}),
            **({'composition_contract': composition_contract} if composition_contract is not None else {}),
        )
        if target_poll:
            result.metadata["planner_target_probe"] = True
        self._finish_query_snapshot(version_key, version_before, result, start_ms=start_ms, end_ms=end_ms)
        return self._submit_missing_ranges(
            result,
            reason=backfill_reason,
            requester=backfill_requester,
            backfill_metadata=({**(backfill_metadata or {}), 'required_history_composition': composition_contract}
                               if composition_contract is not None else backfill_metadata),
            submit=(
                self.query_engine.auto_backfill_default
                if auto_backfill is None
                else bool(auto_backfill)
            ),
        )

    def query_materialized(
        self,
        symbol: str,
        interval: str,
        *,
        start_ms: int | None = None,
        end_ms: int | None = None,
        limit: int,
        exchange: str = "binance",
        market_type: str = "spot",
        series_identity: KlineSeriesIdentity | None = None,
        min_revision: int | None = None,
    ) -> QueryResult:
        """Probe target cache/storage without deriving or admitting repairs.

        Source-history budgets do not apply to an already materialized target.
        A miss is only a failed probe, never permission to expand base history.
        Keep this separate from query() so callers cannot accidentally drop a
        safety-critical flag through a compatibility adapter.
        """
        market_type = self._normalize_market_type(market_type)
        self._record_cache_access_deferred(
            symbol, interval, exchange=exchange, market_type=market_type,
            action="range-query", source="materialized-history-probe",
        )
        version_key = SeriesKey.create(symbol, interval, exchange=exchange,
                                       market_type=market_type, identity=series_identity)
        version_before = self.event_bus.stream_versions.snapshot(version_key)
        result = self.query_engine.query(
            symbol, interval, start_ms=start_ms, end_ms=end_ms, limit=limit,
            exchange=exchange, market_type=market_type,
            series_identity=series_identity, auto_backfill=False,
            _materialized_only=True,
            **({'min_revision': min_revision} if min_revision is not None else {}),
        )
        self._finish_query_snapshot(version_key, version_before, result, start_ms=start_ms, end_ms=end_ms)
        result.metadata["target_materialized_only"] = True
        return result

    def query_composed(self, symbol: str, interval: str, *, composition_contract: str,
                       **options) -> QueryResult:
        """Explicit composed-history entry point; never silently drops its mode."""
        if not isinstance(composition_contract, str) or not composition_contract:
            raise ValueError('a history composition contract is required')
        return self.query(symbol, interval, composition_contract=composition_contract, **options)

    def query_before_composed(self, symbol: str, interval: str, before_ms: int,
                              limit: int = 500, *, composition_contract: str, **options) -> QueryResult:
        if not isinstance(composition_contract, str) or not composition_contract:
            raise ValueError('a history composition contract is required')
        return self.query_before(symbol, interval, before_ms, limit,
                                 composition_contract=composition_contract, **options)

    def query_latest(
        self,
        symbol: str,
        interval: str,
        limit: int = 500,
        exchange: str = "binance",
        market_type: str = "spot",
        auto_backfill: bool | None = None,
        backfill_reason: str | None = "latest_refresh",
        backfill_requester: str = "query_latest",
        backfill_metadata: dict[str, Any] | None = None,
        series_identity: KlineSeriesIdentity | None = None,
        min_revision: int | None = None,
    ) -> QueryResult:
        """Get the latest N bars.  Shorthand for ``query(limit=N)``."""
        market_type = self._normalize_market_type(market_type)
        self._record_cache_access_deferred(
            symbol,
            interval,
            exchange=exchange,
            market_type=market_type,
            action="history-query",
            source=backfill_requester,
        )
        version_key = SeriesKey.create(symbol, interval, exchange=exchange,
                                       market_type=market_type, identity=series_identity)
        version_before = self.event_bus.stream_versions.snapshot(version_key)
        result = self.query_engine.query_latest(
            symbol,
            interval,
            limit,
            exchange=exchange,
            market_type=market_type,
            series_identity=series_identity,
            auto_backfill=auto_backfill,
            **({"min_revision": min_revision} if min_revision is not None else {}),
        )
        self._finish_query_snapshot(version_key, version_before, result)
        return self._submit_missing_ranges(
            result,
            reason=backfill_reason,
            requester=backfill_requester,
            backfill_metadata=backfill_metadata,
            submit=(
                self.query_engine.auto_backfill_default
                if auto_backfill is None
                else bool(auto_backfill)
            ),
        )

    def query_before(
        self, symbol: str, interval: str, before_ms: int, limit: int = 500,
        exchange: str = "binance",
        market_type: str = "spot",
        backfill_reason: str | None = "visible_load_more",
        backfill_requester: str = "query_before",
        auto_backfill: bool | None = None,
        backfill_metadata: dict[str, Any] | None = None,
        series_identity: KlineSeriesIdentity | None = None,
        min_revision: int | None = None,
        composition_contract: str | None = None,
    ) -> QueryResult:
        """Get bars before a timestamp (for pagination / load-more)."""
        market_type = self._normalize_market_type(market_type)
        self._record_cache_access_deferred(
            symbol,
            interval,
            exchange=exchange,
            market_type=market_type,
            action="query-before",
            source=backfill_requester,
        )
        version_key = SeriesKey.create(symbol, interval, exchange=exchange,
                                       market_type=market_type, identity=series_identity)
        version_before = self.event_bus.stream_versions.snapshot(version_key)
        # A left-page waiter polls with repairs disabled. During a shared
        # source repair it only needs the newly committed target rows.
        target_poll = False
        if (self._history_router is not None and auto_backfill is False
                and backfill_requester == "klines_history_before" and composition_contract is None
                and version_key.identity.is_legacy_default_for(exchange)):
            width = parse_interval_ms(interval)
            if width and before_ms % width == 0:
                target_poll = self._history_router.pending_read(
                    symbol, interval, exchange, market_type, before_ms - limit * width,
                    before_ms - width, backfill_metadata)
        result = self.query_engine.query_before(
            symbol,
            interval,
            before_ms,
            limit,
            exchange=exchange,
            market_type=market_type,
            series_identity=series_identity,
            auto_backfill=auto_backfill,
            **({"_materialized_only": True} if target_poll else {}),
            **({"min_revision": min_revision} if min_revision is not None else {}),
            **({'composition_contract': composition_contract} if composition_contract is not None else {}),
        )
        self._finish_query_snapshot(version_key, version_before, result, end_ms=before_ms - 1)
        return self._submit_missing_ranges(
            result,
            reason=backfill_reason,
            requester=backfill_requester,
            backfill_metadata=({**(backfill_metadata or {}), 'required_history_composition': composition_contract}
                               if composition_contract is not None else backfill_metadata),
            submit=(
                self.query_engine.auto_backfill_default
                if auto_backfill is None
                else bool(auto_backfill)
            ),
        )

    def _finish_query_snapshot(self, key: SeriesKey, before: dict, result: QueryResult, *,
                               start_ms: int | None = None, end_ms: int | None = None) -> None:
        consumer = self.cache.revision_consumer
        pending = consumer is not None and consumer.readback_pending(key)
        if start_ms is None and result.bars:
            start_ms = result.bars[0].time_ms
        source_pending = self.source_gaps.overlaps_pending(key, start_ms, end_ms)
        version = self.event_bus.stream_versions.finish_snapshot(
            key, before, final_only=result.metadata.get("all_rows_final") is True)
        if pending or source_pending:
            version["stable"] = False
        result.metadata["stream_version"] = version

    def plan_chart_gap(
        self, *, symbol: str, interval: str, exchange: str, market_type: str,
        start_ms: int, end_ms: int, reason: str, requester: str,
        metadata: dict[str, Any], base_interval: str | None = None,
    ) -> list[str] | None:
        """Plan an unsuppressed chart gap, including gaps found by API verification."""
        router = self._history_router
        if router is None or self._backfill_trigger is None:
            return None
        if base_interval is None:
            planned = router.base_range_of(exchange=exchange, market_type=market_type,
                target_interval=interval, start_ms=start_ms, end_ms=end_ms)
            if planned is None:
                return None
            base_interval, start_ms, end_ms = planned
        if not router.takes(exchange=exchange, market_type=market_type, target_interval=interval,
                            base_interval=base_interval, requester=requester, metadata=metadata):
            return None
        return router.register(symbol=symbol, exchange=exchange, market_type=market_type,
            target_interval=interval, base_interval=base_interval, start_ms=start_ms, end_ms=end_ms,
            reason=reason, requester=requester, metadata=metadata)

    def _submit_missing_ranges(
        self,
        result: QueryResult,
        *,
        reason: str | None = None,
        requester: str = "query",
        submit: bool = True,
        backfill_metadata: dict[str, Any] | None = None,
    ) -> QueryResult:
        """Submit QueryEngine-detected missing ranges via DataManager."""
        if not result.missing_ranges:
            return result

        result_identity = KlineSeriesIdentity(
            provider_id=str(result.provider_id),
            venue=str(result.venue),
            asset_class=result.asset_class,
            series_variant=result.series_variant,
            price_adjustment=result.price_adjustment,
            session_variant=result.session_variant,
            volume_semantics=result.volume_semantics,
        )
        identity_history_supported = supports_history_identity(
            exchange=result.exchange,
            market_type=result.market_type,
            interval=result.interval,
            identity=result_identity,
        )
        if (
            not result_identity.is_legacy_default_for(result.exchange)
            and not identity_history_supported
        ):
            submit = False
            result.metadata.setdefault(
                "backfill_suppressed",
                "non-default series identity has no registered backfill route",
            )

        original_history_state = result.history_state
        submitted = 0
        request_ids: list[str] = []
        suppressions: list[dict[str, Any]] = []
        actionable_missing: list[MissingRange] = []
        for missing in list(result.missing_ranges):
            repair_interval = missing.interval
            repair_start_ms = missing.start_ms
            repair_end_ms = missing.end_ms
            derived_target: dict[str, Any] | None = None
            if (
                result.interval != missing.interval
                and result.metadata.get("derived_from") == missing.interval
            ):
                derived_target = self.query_engine.custom_intervals.project_base_repair_to_target(
                    symbol=missing.symbol,
                    target_interval=result.interval,
                    base_interval=missing.interval,
                    start_ms=missing.start_ms,
                    end_ms=missing.end_ms,
                    exchange=missing.exchange,
                    market_type=missing.market_type,
                )
                if derived_target is not None:
                    repair_interval = str(derived_target["interval"])
                    repair_start_ms = int(derived_target["start_ms"])
                    repair_end_ms = int(derived_target["end_ms"])

            suppression = self.get_backfill_suppression(
                missing.symbol,
                repair_interval,
                repair_start_ms,
                repair_end_ms,
                missing.exchange,
                missing.market_type,
                series_identity=result_identity,
            )
            if suppression is not None:
                suppressions.append({
                    **suppression,
                    "symbol": missing.symbol,
                    "interval": missing.interval,
                    "exchange": missing.exchange,
                    "market_type": missing.market_type,
                    "requested_start_ms": missing.start_ms,
                    "requested_end_ms": missing.end_ms,
                    "repair_interval": repair_interval,
                    "repair_start_ms": repair_start_ms,
                    "repair_end_ms": repair_end_ms,
                })
                continue
            actionable_missing.append(missing)
            if not submit or self._backfill_trigger is None:
                continue
            demand_reason = reason or self._semantic_reason_for_missing(missing.reason)
            if (self._history_router is not None and result_identity.is_legacy_default_for(result.exchange)
                    and (derived_target is not None or (missing.interval == result.interval
                         and (result.interval == "1m" or result.metadata.get("mixed_target_repair") is True
                              or result.metadata.get("planner_target_probe") is True)))):
                piece_ids = self.plan_chart_gap(
                    symbol=missing.symbol,
                    exchange=missing.exchange,
                    market_type=missing.market_type,
                    interval=result.interval,
                    base_interval=missing.interval if derived_target is not None else None,
                    start_ms=missing.start_ms,
                    end_ms=missing.end_ms,
                    reason=demand_reason,
                    requester=requester,
                    metadata={
                        **dict(backfill_metadata or {}),
                        "query_reason": missing.reason,
                        **({"split_gap": True} if len(result.missing_ranges) > 1 else {}),
                    },
                )
                if piece_ids:
                    request_ids.extend(piece_ids)
                    submitted += 1
                    continue
            metadata = {
                "query_reason": missing.reason,
                "requires_trusted_finality": (
                    derived_target is not None
                    or missing.reason == "query_untrusted_finality"
                ),
                "requested_range": {
                    "start_ms": repair_start_ms,
                    "end_ms": repair_end_ms,
                },
            }
            if backfill_metadata:
                metadata.update(dict(backfill_metadata))
            # Applied last: callers may annotate, never redirect the series.
            metadata.update(series_identity_repair_metadata(result.exchange, result_identity))
            if derived_target is not None:
                metadata.update({
                    "derived_from": missing.interval,
                    "base_missing_range": {
                        "start_ms": missing.start_ms,
                        "end_ms": missing.end_ms,
                    },
                })
            try:
                request_id = self._call_backfill_trigger(
                    missing.symbol,
                    repair_interval,
                    repair_start_ms,
                    repair_end_ms,
                    missing.exchange,
                    missing.market_type,
                    reason=demand_reason,
                    priority=priority_for_reason(demand_reason),
                    requester=requester,
                    metadata=metadata,
                )
                if isinstance(request_id, str) and request_id:
                    request_ids.append(request_id)
                submitted += 1
            except Exception as exc:
                logger.error(
                    "Backfill trigger failed for %s:%s:%s@%s %d-%d: %s",
                    missing.exchange,
                    missing.market_type,
                    missing.symbol,
                    missing.interval,
                    missing.start_ms,
                    missing.end_ms,
                    exc,
                    exc_info=True,
                )

        if suppressions:
            # A durable cooldown is an explicit terminal exclusion for the
            # current request, not an actionable repair gap.  Leaving it in
            # ``missing_ranges`` makes the API contract (and therefore the
            # chart) pending forever even though every retry is suppressed.
            result.missing_ranges = actionable_missing
            result.has_tail_gap = any(
                missing.reason == "query_tail_gap"
                for missing in actionable_missing
            )
            result.metadata["backfill_suppressions"] = suppressions
            retry_deadlines = [
                int(item["retry_at_ms"])
                for item in suppressions
                if item.get("retry_at_ms") is not None
            ]
            if retry_deadlines:
                result.metadata["backfill_retry_at_ms"] = min(retry_deadlines)
            existing_exclusions = list(result.excluded_ranges)
            for item in suppressions:
                existing_exclusions.append({
                    "start_ms": int(item["requested_start_ms"]),
                    "end_ms": int(item["requested_end_ms"]),
                    "disposition": "terminal",
                    "reason": f"gap_ledger_{item.get('ledger_status') or 'suppressed'}",
                    "ledger_status": item.get("ledger_status"),
                    "retry_at_ms": item.get("retry_at_ms"),
                })
            result.excluded_ranges = existing_exclusions
            if not actionable_missing and submitted == 0:
                # A terminal interior exclusion completes this requested
                # window, but it is not proof of the series' left boundary.
                # Preserve a genuinely exhausted result; otherwise keep
                # pagination state (has_more/next_before_ms) intact.
                result.history_state = (
                    "exhausted"
                    if original_history_state == "exhausted"
                    else "ready"
                )
                result.complete = True
                result.retryable = False
                result.terminal_reason = (
                    f"gap_ledger_{suppressions[0].get('ledger_status') or 'suppressed'}"
                )

        if submitted:
            result.backfill_triggered = True
            if request_ids:
                result.metadata["backfill_request_ids"] = request_ids
            self.query_engine.note_backfill_triggered(submitted)
        return result

    def _call_backfill_trigger(
        self,
        symbol: str,
        interval: str,
        start_ms: int,
        end_ms: int,
        exchange: str,
        market_type: str,
        *,
        reason: str | None = None,
        priority: int | None = None,
        requester: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> Any:
        trigger = self._backfill_trigger
        if trigger is None:
            return None

        raw_kwargs = {
            "reason": reason,
            "priority": priority,
            "requester": requester,
            "metadata": metadata,
        }
        kwargs = {key: value for key, value in raw_kwargs.items() if value is not None}
        try:
            signature = inspect.signature(trigger)
            supports_kwargs = any(
                param.kind is inspect.Parameter.VAR_KEYWORD
                for param in signature.parameters.values()
            )
            if not supports_kwargs:
                kwargs = {
                    key: value
                    for key, value in kwargs.items()
                    if key in signature.parameters
                }
        except (TypeError, ValueError):
            pass

        return trigger(symbol, interval, start_ms, end_ms, exchange, market_type, **kwargs)

    def request_backfill(
        self,
        symbol: str,
        interval: str,
        start_ms: int,
        end_ms: int,
        exchange: str = "binance",
        market_type: str = "spot",
        *,
        reason: str = "query_gap",
        priority: int | None = None,
        requester: str = "data_manager",
        metadata: dict[str, Any] | None = None,
    ) -> bool:
        """Submit an explicit semantic backfill demand through the facade."""
        if self._backfill_trigger is None:
            return False
        market_type = self._normalize_market_type(market_type)
        if self.get_backfill_suppression(
            symbol,
            interval,
            start_ms,
            end_ms,
            exchange,
            market_type,
            series_identity=identity_from_metadata(exchange, metadata),
        ) is not None:
            return False
        self._call_backfill_trigger(
            symbol,
            interval,
            int(start_ms),
            int(end_ms),
            exchange,
            market_type,
            reason=reason,
            priority=priority if priority is not None else priority_for_reason(reason),
            requester=requester,
            metadata=metadata,
        )
        return True

    @staticmethod
    def _semantic_reason_for_missing(reason: str) -> str:
        if reason == "load_more_shortfall":
            return "visible_load_more"
        if reason in {"query_tail_gap"}:
            return "tail_gap"
        if reason in {"query_left_gap", "query_interior_gap", "range_verification"}:
            return "visible_range_gap"
        return reason or "query_gap"

    def series_calendar(
        self,
        symbol: str,
        interval: str,
        *,
        exchange: str = "binance",
        market_type: str = "spot",
        series_identity: KlineSeriesIdentity | None = None,
    ) -> Any | None:
        """The trading calendar that decides which bars this series should have.

        Code outside the data engine checks completeness with it (ADR-DATA-002
        D2), so a closed market is not a gap. None when no calendar is known.
        """
        key = SeriesKey.create(symbol, interval, exchange=exchange,
                               market_type=self._normalize_market_type(market_type), identity=series_identity)
        return self.query_engine.calendar_for(key)

    def get_bounds(
        self,
        symbol: str,
        interval: str,
        exchange: str = "binance",
        market_type: str = "spot",
        series_identity: KlineSeriesIdentity | None = None,
    ) -> dict:
        """Get cache + storage bounds for a series."""
        market_type = self._normalize_market_type(market_type)
        return self.query_engine.get_bounds(
            symbol,
            interval,
            exchange=exchange,
            market_type=market_type,
            series_identity=series_identity,
        )

    def scan_storage_gaps(
        self,
        symbol: str,
        interval: str,
        start_ms: int | None = None,
        end_ms: int | None = None,
        exchange: str = "binance",
        market_type: str = "spot",
        limit: int = 50_000,
        series_identity: KlineSeriesIdentity | None = None,
    ) -> dict:
        """Detect storage continuity gaps without triggering repair."""
        market_type = self._normalize_market_type(market_type)
        storage = self.query_engine.storage
        scanner = getattr(storage, "scan_gaps", None)
        if not callable(scanner):
            return {
                "exchange": exchange,
                "market_type": market_type,
                "symbol": symbol.upper(),
                "interval": interval,
                "gaps": [],
                "gap_count": 0,
                "missing_bars": 0,
                "scanned_bars": 0,
                "truncated": False,
                "error": "storage does not support gap scanning",
            }
        scan_kwargs: dict[str, Any] = {
            "symbol": symbol,
            "interval": interval,
            "start_ms": start_ms,
            "end_ms": end_ms,
            "exchange": exchange,
            "market_type": market_type,
            "limit": limit,
        }
        if series_identity is not None:
            scan_kwargs["series_identity"] = series_identity
        return scanner(**scan_kwargs)

    # ═══════════════════════════════════════════════════════════
    #  Advanced Market Data — independent from the bar event bus
    # ═══════════════════════════════════════════════════════════

    async def ensure_market_stream(
        self,
        key: MarketStreamKey,
        *,
        consumer_id: str,
    ) -> bool:
        return await self.market_state.ensure_stream(key, consumer_id=consumer_id)

    async def release_market_stream(
        self,
        key: MarketStreamKey,
        *,
        consumer_id: str,
    ) -> bool:
        return await self.market_state.release_stream(key, consumer_id=consumer_id)

    async def market_snapshot(
        self,
        keys: list[MarketStreamKey],
        *,
        refresh_missing: bool = True,
    ) -> list[Any]:
        return await self.market_state.snapshot(
            keys,
            refresh_missing=refresh_missing,
        )

    async def market_history(
        self,
        key: MarketStreamKey,
        **kwargs: Any,
    ) -> list[Any]:
        return await self.market_state.history(key, **kwargs)

    async def market_history_page(
        self,
        key: MarketStreamKey,
        **kwargs: Any,
    ) -> Any:
        return await self.market_state.history_page(key, **kwargs)

    def subscribe_market(
        self,
        keys: list[MarketStreamKey],
        *,
        max_pending: int = 64,
        replay: bool = True,
        continuity: ContinuityPolicy | str | None = None,
    ) -> Any:
        return self.market_state.subscribe(
            keys,
            max_pending=max_pending,
            replay=replay,
            continuity=continuity,
        )

    def _require_market_data_service(self) -> AdvancedMarketDataPort:
        if self._market_data_service is None:
            raise RuntimeError("advanced market data service is not initialized")
        return self._market_data_service

    # ═══════════════════════════════════════════════════════════
    #  TradeFlow — append-only and intentionally separate from P1 latest state
    # ═══════════════════════════════════════════════════════════

    async def ensure_trade_flow_stream(
        self,
        key: MarketStreamKey,
        *,
        consumer_id: str,
    ) -> bool:
        return await self.trades.ensure_stream(key, consumer_id=consumer_id)

    async def release_trade_flow_stream(
        self,
        key: MarketStreamKey,
        *,
        consumer_id: str,
    ) -> bool:
        return await self.trades.release_stream(key, consumer_id=consumer_id)

    def trade_flow_recent(self, key: MarketStreamKey, **kwargs: Any) -> list[Any]:
        return self.trades.recent(key, **kwargs)

    async def trade_flow_history(
        self,
        key: MarketStreamKey,
        **kwargs: Any,
    ) -> list[Any]:
        return await self.trades.history(key, **kwargs)

    async def read_trade_flow_history(self, key: MarketStreamKey, **kwargs: Any) -> TradeHistoryRead:
        return await self.trades.read_history(key, **kwargs)

    def attach_trade_flow(self, keys: list[MarketStreamKey], **kwargs: Any) -> Any:
        return self.trades.attach(keys, **kwargs)

    async def trade_flow_archive_coverage(
        self,
        key: MarketStreamKey,
        **kwargs: Any,
    ) -> Any:
        return await self.trades.archive_coverage(key, **kwargs)

    def _require_trade_flow_service(self) -> PublicTradePort:
        if self._trade_flow_service is None:
            raise RuntimeError("trade flow service is not initialized")
        return self._trade_flow_service

    # ═══════════════════════════════════════════════════════════
    #  Liquidations — sampled append-only observations, never K-line events
    # ═══════════════════════════════════════════════════════════

    async def ensure_liquidation_stream(
        self,
        key: MarketStreamKey,
        *,
        consumer_id: str,
    ) -> bool:
        return await self.liquidations.ensure_stream(key, consumer_id=consumer_id)

    async def release_liquidation_stream(
        self,
        key: MarketStreamKey,
        *,
        consumer_id: str,
    ) -> bool:
        return await self.liquidations.release_stream(key, consumer_id=consumer_id)

    def liquidation_recent(self, key: MarketStreamKey, **kwargs: Any) -> list[Any]:
        return self.liquidations.recent(key, **kwargs)

    async def liquidation_history(
        self,
        key: MarketStreamKey,
        **kwargs: Any,
    ) -> list[Any]:
        return await self.liquidations.history(key, **kwargs)

    def attach_liquidations(self, keys: list[MarketStreamKey], **kwargs: Any) -> Any:
        return self.liquidations.attach(keys, **kwargs)

    def _require_liquidation_service(self) -> LiquidationPort:
        if self._liquidation_service is None:
            raise RuntimeError("liquidation service is not initialized")
        return self._liquidation_service

    # ═══════════════════════════════════════════════════════════
    #  Partial Top-N order book — latest replaceable snapshots
    # ═══════════════════════════════════════════════════════════

    async def ensure_order_book_stream(
        self,
        key: MarketStreamKey,
        *,
        consumer_id: str,
    ) -> bool:
        return await self.books.partial.ensure_stream(key, consumer_id=consumer_id)

    async def release_order_book_stream(
        self,
        key: MarketStreamKey,
        *,
        consumer_id: str,
    ) -> bool:
        return await self.books.partial.release_stream(key, consumer_id=consumer_id)

    def order_book_snapshot(self, key: MarketStreamKey) -> Any:
        return self.books.partial.snapshot(key)

    async def wait_for_order_book_snapshot(
        self,
        key: MarketStreamKey,
        *,
        timeout_seconds: float,
    ) -> Any:
        return await self.books.partial.wait_for_snapshot(
            key,
            timeout_seconds=timeout_seconds,
        )

    def attach_order_books(self, keys: list[MarketStreamKey], **kwargs: Any) -> Any:
        return self.books.partial.attach(keys, **kwargs)

    def _require_order_book_service(self) -> OrderBookPort:
        if self._order_book_service is None:
            raise RuntimeError("order-book service is not initialized")
        return self._order_book_service

    # ═══════════════════════════════════════════════════════════
    #  Full order book — strict snapshot + ordered delta rebuild
    # ═══════════════════════════════════════════════════════════

    async def ensure_full_order_book_stream(
        self,
        key: MarketStreamKey,
        *,
        consumer_id: str,
    ) -> bool:
        return await self.books.full.ensure_stream(key, consumer_id=consumer_id)

    async def release_full_order_book_stream(
        self,
        key: MarketStreamKey,
        *,
        consumer_id: str,
    ) -> bool:
        return await self.books.full.release_stream(key, consumer_id=consumer_id)

    def full_order_book_snapshot(self, key: MarketStreamKey) -> Any:
        return self.books.full.snapshot(key)

    async def wait_for_full_order_book_snapshot(
        self,
        key: MarketStreamKey,
        *,
        timeout_seconds: float,
    ) -> Any:
        return await self.books.full.wait_for_snapshot(
            key,
            timeout_seconds=timeout_seconds,
        )

    def attach_full_order_books(
        self,
        keys: list[MarketStreamKey],
        **kwargs: Any,
    ) -> Any:
        return self.books.full.attach(keys, **kwargs)

    def _require_full_order_book_service(self) -> FullOrderBookPort:
        if self._full_order_book_service is None:
            raise RuntimeError("full order-book service is not initialized")
        return self._full_order_book_service

    # ═══════════════════════════════════════════════════════════
    #  Event Subscription — for real-time consumers
    # ═══════════════════════════════════════════════════════════

    async def _apply_gc_protected(
        self, operation: Callable[..., Any], *args: Any, **kwargs: Any,
    ) -> Any:
        """Wait without blocking the loop, then apply one synchronous mutation.

        Acquire and release on the owning event-loop thread. No await occurs
        while the re-entrant deletion guard is held, and cancellation while
        waiting has no partially applied mutation or detached worker to drain.
        """
        return await apply_thread_guard(self._storage_gc_guard, operation, *args, **kwargs)

    async def subscribe_async(
        self, callback: EventCallback, **kwargs: Any,
    ) -> SubscriptionHandle:
        """Register an event-loop consumer after any contending GC transaction."""
        return await self._apply_gc_protected(self.subscribe, callback, **kwargs)

    def bind_indicator_queries(self, service) -> None:
        """Bind numeric calculations owned by the indicator domain."""
        if self._numeric_indicator_service is not None and self._numeric_indicator_service is not service:
            raise RuntimeError('Numeric indicator service is already bound')
        self._numeric_indicator_service = service

    async def query_indicator(self, request):
        if self._numeric_indicator_service is None:
            raise RuntimeError('Numeric indicator service is unavailable')
        return await self._numeric_indicator_service.query(request)

    async def subscribe_indicator(self, request, callback, **kwargs):
        if self._numeric_indicator_service is None:
            raise RuntimeError('Numeric indicator service is unavailable')
        return await self._numeric_indicator_service.subscribe(request, callback, **kwargs)

    async def unsubscribe_async(self, handle: SubscriptionHandle, *, originating_task: asyncio.Task | None = None) -> None:
        """Remove a consumer without synchronously waiting on a storage writer."""
        if originating_task is None:
            await self._apply_gc_protected(self.unsubscribe, handle)
        else:
            await self._apply_gc_protected(self.unsubscribe, handle, originating_task=originating_task)

    def subscribe(
        self,
        callback: EventCallback,
        symbol: str | None = None,
        interval: str | None = None,
        exchange: str = "binance",
        market_type: str = "spot",
        event_types: set[DataEventType] | None = None,
        *,
        series_identity: KlineSeriesIdentity | None = None,
        on_recovery: RecoveryCallback | None = None,
        continuity: ContinuityPolicy | str = "strict",
        preserve_updates: bool = False,
    ) -> SubscriptionHandle:
        """Subscribe to bar/stream events via callback.

        ``continuity`` defaults to strict (10 seconds from gap detection).
        Pass a ContinuityPolicy to set the wait budget, or "gap_aware" to
        receive live events, mandatory gap controls, and historical corrections.
        ``preserve_updates`` retains each enabled intrabar observation through
        the aggregator throttle and this consumer's queue;
        exhaustion requires recovery instead of coalescing or dropping them.

        Args:
            callback:    Async function ``(DataEvent) -> None``.
            symbol:      Filter to this symbol.  None = all symbols.
            interval:    Filter to this interval.  None = all intervals.
            event_types: Filter to these event types.  None = all.

        Returns:
            ``SubscriptionHandle`` — pass to ``unsubscribe()`` to stop.

        Example::

            async def on_bar(event: DataEvent):
                if event.bar:
                    chart.update(event.bar.to_dict())

            handle = dm.subscribe(
                callback=on_bar,
                symbol="BTCUSDT",
                interval="1m",
                event_types={DataEventType.BAR_UPDATED, DataEventType.BAR_CLOSED},
            )
        """
        key = None
        if symbol and interval:
            market_type = self._normalize_market_type(market_type)
            key = SeriesKey.create(symbol, interval, exchange=exchange, market_type=market_type, identity=series_identity)
        elif symbol or interval:
            raise ValueError(
                "Both 'symbol' and 'interval' must be provided together, "
                f"or both omitted. Got symbol={symbol!r}, interval={interval!r}"
            )
        consumer = ContinuityConsumer(self.source_gaps, ContinuityPolicy.resolve(continuity), event_types)

        async def deliver(event: DataEvent) -> None:
            async for output in consumer.events(event):
                await callback(output)

        async def recover(error) -> None:
            consumer.fail(error)
            if on_recovery is not None:
                await on_recovery(error)

        return self.event_bus.subscribe(
            callback=deliver, key=key,
            event_types=set(event_types) | CONTROLS if event_types is not None else None,
            on_recovery=recover,
            initial_events=self.source_gaps.initial_events(key),
            preserve_updates=preserve_updates,
        )

    def unsubscribe(self, handle: SubscriptionHandle, *, originating_task: asyncio.Task | None = None) -> None:
        """Remove a subscription."""
        if originating_task is None:
            self.event_bus.unsubscribe(handle)
        else:
            self.event_bus.unsubscribe(handle, originating_task=originating_task)

    async def wait_for_source_continuity(self, key: SeriesKey | frozenset[SeriesKey] | None = None, *, fail_on_error: bool = False) -> None:
        """Wait before replacing a failed wildcard strict consumer.

        Returns only when retained source gaps have been repaired or retired;
        the caller must then acquire fresh state and subscribe on this loop.
        """
        await self.source_gaps.wait_cleared(key, fail_on_error=fail_on_error)

    async def subscribe_iter(
        self,
        symbol: str | None = None,
        interval: str | None = None,
        exchange: str = "binance",
        market_type: str = "spot",
        event_types: set[DataEventType] | None = None,
        *,
        continuity: ContinuityPolicy | str = "strict",
    ) -> AsyncIterator[DataEvent]:
        """Subscribe as an async iterator.

        Usage::

            async for event in dm.subscribe_iter("BTCUSDT", "1m"):
                ws.send(event.to_dict())
        """
        key = None
        if symbol and interval:
            market_type = self._normalize_market_type(market_type)
            key = SeriesKey(symbol, interval, exchange=exchange, market_type=market_type)
        elif symbol or interval:
            raise ValueError(
                "Both 'symbol' and 'interval' must be provided together, "
                f"or both omitted. Got symbol={symbol!r}, interval={interval!r}"
            )
        policy = ContinuityPolicy.resolve(continuity)
        # A strict price feed does not wait for another symbol's candle gap.
        if policy.mode == "strict" and event_types == {DataEventType.PRICE_UPDATED}:
            async with aclosing(self.event_bus.subscribe_iter(key=key, event_types=event_types)) as events:
                async for event in events:
                    yield event
            return

        consumer = ContinuityConsumer(self.source_gaps, policy, event_types)
        async def recover(error) -> None:
            consumer.fail(error)
        events = self.event_bus.subscribe_iter(
            key=key, event_types=set(event_types) | CONTROLS if event_types is not None else None,
            initial_events=lambda: self.source_gaps.initial_events(key),
            on_recovery=recover,
        )
        try:
            async for event in events:
                async for output in consumer.events(event):
                    yield output
        finally:
            await events.aclose()

    # ═══════════════════════════════════════════════════════════
    #  Stream Management
    # ═══════════════════════════════════════════════════════════

    async def ensure_stream(
        self,
        symbol: str,
        interval: str,
        exchange: str = "binance",
        market_type: str = "spot",
        *,
        series_identity: Any = None,
        focus_scope: str = "foreground",
        subscription_tier: str | None = None,
        consumer_id: str | None = None,
    ) -> StreamInfo:
        """Ensure a live data stream is running.

        Also registers the (symbol, interval) target with the
        BarAggregator so that incoming data is aggregated.
        """
        market_type = self._normalize_market_type(market_type)
        plan = self.stream_policy.plan(
            symbol,
            interval,
            exchange=exchange,
            market_type=market_type,
            series_identity=series_identity,
        )
        had_stream = self.coordinator.has_stream(
            plan.requested.symbol,
            plan.requested.interval,
            exchange=plan.requested.exchange,
            market_type=plan.requested.market_type,
            **_stream_identity_kwargs(plan.requested),
        )

        lease_keys = self._stream_plan_lease_keys(plan)
        stream_consumer = self._stream_consumer_id(
            consumer_id,
            focus_scope=focus_scope,
            subscription_tier=subscription_tier,
        )
        await self._apply_gc_protected(
            self._claim_stream_protection,
            lease_keys,
            consumer_id=stream_consumer,
            focus_scope=focus_scope,
            subscription_tier=subscription_tier,
        )

        try:
            # Publish hard protection before any stream/aggregator transition.
            # A bounded storage-delete batch and stream activation therefore
            # have one shared linearization boundary.
            for target in plan.aggregation_targets:
                await self.aggregator_bridge.delivery.prepare_series(target)
                self.bar_aggregator.add_target(
                    target.symbol,
                    target.interval,
                    exchange=target.exchange,
                    market_type=target.market_type,
                    series_identity=target.identity,
                )

            for stream in plan.prerequisite_streams:
                prerequisite_info = await self.coordinator.ensure_stream(
                    stream.symbol,
                    stream.interval,
                    exchange=stream.exchange,
                    market_type=stream.market_type,
                    **_stream_identity_kwargs(stream),
                )
                self._require_active_stream(
                    prerequisite_info,
                    role="prerequisite",
                )

            info = await self.coordinator.ensure_stream(
                plan.requested.symbol,
                plan.requested.interval,
                exchange=plan.requested.exchange,
                market_type=plan.requested.market_type,
                **_stream_identity_kwargs(plan.requested),
            )
            self._require_active_stream(info, role="requested")

            await self.warm_start.seed_if_needed(
                plan.requested.symbol,
                plan.requested.interval,
                exchange=plan.requested.exchange,
                market_type=plan.requested.market_type,
                had_stream=had_stream,
                focus_scope=focus_scope,
                subscription_tier=subscription_tier,
                series_identity=plan.requested.identity,
            )
        except BaseException:
            async def rollback() -> None:
                empty_keys = await self._apply_gc_protected(
                    self._detach_stream_protection, lease_keys,
                    consumer_id=stream_consumer,
                )
                for key in empty_keys:
                    try:
                        await self._stop_unleased_stream(key)
                    except Exception:
                        logger.exception("Failed to stop rolled-back stream %s", key)
            await finish_cleanup(rollback())
            raise

        return info

    @staticmethod
    def _require_active_stream(info: StreamInfo, *, role: str) -> None:
        """Fail closed when a coordinator start attempt did not become active."""
        if info.status is StreamStatus.ACTIVE:
            return
        raise StreamNotReady(info.key, info.status, role=role, error=info.error)

    async def release_stream(
        self,
        symbol: str,
        interval: str,
        exchange: str = "binance",
        market_type: str = "spot",
        *,
        series_identity: Any = None,
        consumer_id: str | None = None,
        focus_scope: str = "foreground",
        subscription_tier: str | None = None,
    ) -> None:
        """Finish detaching this consumer even when its caller is cancelled."""
        await finish_cleanup(self._release_stream_owned(
            symbol, interval, exchange, market_type,
            series_identity=series_identity, consumer_id=consumer_id,
            focus_scope=focus_scope, subscription_tier=subscription_tier,
        ))

    async def _release_stream_owned(
        self,
        symbol: str,
        interval: str,
        exchange: str = "binance",
        market_type: str = "spot",
        *,
        series_identity: Any = None,
        consumer_id: str | None = None,
        focus_scope: str = "foreground",
        subscription_tier: str | None = None,
    ) -> None:
        """Release one consumer's claim on a stream.

        The underlying backend stream is stopped only after the last
        registered consumer for that stream has released it.
        """
        market_type = self._normalize_market_type(market_type)
        self._record_cache_access_deferred(
            symbol,
            interval,
            exchange=exchange,
            market_type=market_type,
            action=(
                "alert-stream" if str(subscription_tier or "").lower() == "alerts"
                else "indicator-range" if str(subscription_tier or "").lower() == "indicator"
                else "stream"
            ),
            source=subscription_tier or focus_scope,
            detail={"focus_scope": focus_scope, "subscription_tier": subscription_tier},
        )
        identity = (
            identity_from_mapping(exchange, series_identity)
            if isinstance(series_identity, dict)
            else resolve_kline_series_identity(exchange, series_identity)
        )
        requested = SeriesKey.create(
            symbol,
            interval,
            exchange=exchange,
            market_type=market_type,
            identity=identity,
        )
        consumer = self._stream_consumer_id(
            consumer_id,
            focus_scope=focus_scope,
            subscription_tier=subscription_tier,
        )
        empty_keys = await self._apply_gc_protected(
            self._detach_held_streams, requested, consumer_id=consumer,
        )
        for key in empty_keys:
            await self._stop_unleased_stream(key)

    async def _stop_unleased_stream(self, key: SeriesKey) -> None:
        if key in self._stream_leases:
            return
        # The coordinator removes the entry before its first suspension.
        await self.coordinator.stop_stream(
            key.symbol,
            key.interval,
            exchange=key.exchange,
            market_type=key.market_type,
            **_stream_identity_kwargs(key),
        )

    async def stop_stream(
        self,
        symbol: str,
        interval: str,
        exchange: str = "binance",
        market_type: str = "spot",
        *,
        series_identity: Any = None,
    ) -> None:
        await finish_cleanup(self._stop_stream_owned(
            symbol, interval, exchange, market_type, series_identity=series_identity,
        ))

    async def _stop_stream_owned(
        self, symbol: str, interval: str, exchange: str, market_type: str,
        *, series_identity: Any = None,
    ) -> None:
        """Stop a running data stream."""
        market_type = self._normalize_market_type(market_type)
        def detach() -> SeriesKey:
            identity = (
                identity_from_mapping(exchange, series_identity)
                if isinstance(series_identity, dict)
                else resolve_kline_series_identity(exchange, series_identity)
            )
            key = SeriesKey.create(
                symbol,
                interval,
                exchange=exchange,
                market_type=market_type,
                identity=identity,
            )
            removed = self._stream_leases.pop(key, None)
            if removed is not None:
                self._mark_storage_gc_protection_changed()
            self.bar_aggregator.remove_target(
                symbol, interval, exchange=exchange, market_type=market_type,
                series_identity=key.identity,
            )
            return key
        key = await self._apply_gc_protected(detach)
        await self.coordinator.stop_stream(
            symbol,
            interval,
            exchange=exchange,
            market_type=market_type,
            **_stream_identity_kwargs(key),
        )

    def _stream_consumer_id(
        self,
        consumer_id: str | None,
        *,
        focus_scope: str,
        subscription_tier: str | None,
    ) -> str:
        if consumer_id and consumer_id.strip():
            return consumer_id.strip()
        tier = (
            subscription_tier.strip()
            if isinstance(subscription_tier, str) and subscription_tier.strip()
            else "adhoc"
        )
        scope = focus_scope.strip() if focus_scope.strip() else "foreground"
        return f"{scope}:{tier}:default"

    @staticmethod
    def _stream_plan_lease_keys(plan: Any) -> tuple[SeriesKey, ...]:
        # The first key identifies the request that owns each claim.
        keys: list[SeriesKey] = [plan.requested]
        keys.extend(plan.aggregation_targets)
        keys.extend(plan.prerequisite_streams)
        return tuple(dict.fromkeys(keys))

    def _claim_stream_protection(
        self, keys: tuple[SeriesKey, ...], *, consumer_id: str,
        focus_scope: str, subscription_tier: str | None,
    ) -> None:
        self._register_stream_leases(keys, consumer_id=consumer_id)
        self._register_stream_storage_intents(
            keys, consumer_id=consumer_id, focus_scope=focus_scope,
            subscription_tier=subscription_tier,
        )

    def _detach_stream_protection(
        self, keys: tuple[SeriesKey, ...], *, consumer_id: str,
    ) -> list[SeriesKey]:
        empty_keys = self._release_stream_leases(keys, consumer_id=consumer_id)
        self._release_stream_storage_intents(keys, consumer_id=consumer_id)
        # Detach forming targets at the lease boundary before any awaited stop.
        for key in empty_keys:
            self.bar_aggregator.remove_target(
                key.symbol, key.interval, exchange=key.exchange,
                market_type=key.market_type, series_identity=key.identity,
            )
        return empty_keys

    def _detach_held_streams(
        self, requested: SeriesKey, *, consumer_id: str,
    ) -> list[SeriesKey]:
        """Detach what this request really holds, from its recorded claims.

        Planning again could refuse: the request may have failed because its
        market has no plan, or the market's rules may have changed since.
        """
        claim = (consumer_id, requested)
        # The requested series stops before the streams it was built from.
        keys = [requested]
        keys.extend(key for key, lease in self._stream_leases.items() if claim in lease.claims)
        # A forced stop drops the lease of a series but not its storage intent.
        keys.extend(self.storage_intents.keys_for(
            self._stream_storage_intent_source(consumer_id, requested),
        ))
        return self._detach_stream_protection(
            tuple(dict.fromkeys(keys)), consumer_id=consumer_id,
        )

    def _register_stream_leases(
        self,
        keys: tuple[SeriesKey, ...],
        *,
        consumer_id: str,
    ) -> None:
        claim = (consumer_id, keys[0])
        with self._storage_gc_guard:
            new_keys = tuple(key for key in keys if key not in self._stream_leases)
            maximum = self._stream_lease_limit()
            projected = len(self._stream_leases) + len(new_keys)
            if projected > maximum:
                raise StreamCapacityError(
                    active=len(self._stream_leases),
                    requested=len(new_keys),
                    maximum=maximum,
                )
            changed = False
            for key in keys:
                lease = self._stream_leases.setdefault(key, _StreamLease())
                before = len(lease.claims)
                lease.claims.add(claim)
                changed = changed or len(lease.claims) != before
            if changed:
                self._mark_storage_gc_protection_changed()

    def _stream_lease_limit(self) -> int:
        return min(
            max(1, int(self._cfg.coordinator.max_active_series)),
            max(0, int(self._cfg.cache.max_series)),
        )

    def _release_stream_leases(
        self,
        keys: tuple[SeriesKey, ...],
        *,
        consumer_id: str,
    ) -> list[SeriesKey]:
        claim = (consumer_id, keys[0])
        with self._storage_gc_guard:
            empty_keys: list[SeriesKey] = []
            changed = False
            for key in keys:
                lease = self._stream_leases.get(key)
                if lease is None:
                    continue
                before = len(lease.claims)
                lease.claims.discard(claim)
                changed = changed or len(lease.claims) != before
                if not lease.claims:
                    self._stream_leases.pop(key, None)
                    empty_keys.append(key)
            if changed:
                self._mark_storage_gc_protection_changed()
            return empty_keys

    @staticmethod
    def _stream_storage_intent_source(consumer_id: str, requested: SeriesKey) -> str:
        # The full identity: two different series can share one display name.
        return f"stream:{consumer_id!r}:{requested!r}"

    def _register_stream_storage_intents(
        self,
        keys: tuple[SeriesKey, ...],
        *,
        consumer_id: str,
        focus_scope: str,
        subscription_tier: str | None,
    ) -> None:
        priority, frontend_cache_allowed = self._storage_intent_policy(
            focus_scope=focus_scope,
            subscription_tier=subscription_tier,
        )
        source = self._stream_storage_intent_source(consumer_id, keys[0])
        for key in keys:
            self.storage_intents.register(
                key,
                source=source,
                priority=priority,
                storage_allowed=True,
                frontend_cache_allowed=frontend_cache_allowed,
                stream_required=True,
                detail={
                    "focus_scope": focus_scope,
                    "subscription_tier": subscription_tier,
                },
            )

    def _release_stream_storage_intents(
        self,
        keys: tuple[SeriesKey, ...],
        *,
        consumer_id: str,
    ) -> None:
        source = self._stream_storage_intent_source(consumer_id, keys[0])
        for key in keys:
            self.storage_intents.unregister(key, source=source)

    @staticmethod
    def _storage_intent_policy(
        *,
        focus_scope: str,
        subscription_tier: str | None,
    ) -> tuple[str, bool]:
        tier = str(subscription_tier or "").strip().lower()
        scope = str(focus_scope or "").strip().lower()
        if tier in {"full", "alerts"}:
            return "strong", tier == "full"
        if tier == "indicator":
            return "normal", False
        if scope in {"foreground", "websocket"}:
            return "normal", True
        return "weak", False

    # ═══════════════════════════════════════════════════════════
    #  Price Streams
    # ═══════════════════════════════════════════════════════════

    def set_price_stream_controller(self, controller: PriceStreamControllerLike | None) -> None:
        """Attach the price stream source to DataManager."""
        self._price_stream_controller = controller
        self._sync_price_stream_controller()

    async def ensure_price_stream(
        self,
        symbol: str,
        exchange: str = "binance",
        market_type: str = "spot",
    ) -> StreamInfo:
        """Ensure price snapshots are tracked for one symbol."""
        market_type = self._normalize_market_type(market_type)
        normalized_exchange, normalized_market, normalized_symbol = normalize_price_key(
            symbol,
            exchange=exchange,
            market_type=market_type,
        )
        _, was_new = self.price_cache.watch(
            normalized_symbol,
            exchange=normalized_exchange,
            market_type=normalized_market,
        )
        self._record_cache_access_deferred(
            normalized_symbol,
            WILDCARD_INTERVAL,
            exchange=normalized_exchange,
            market_type=normalized_market,
            action="price-stream",
            source="price",
        )
        self.storage_intents.register(
            SeriesKey(
                normalized_symbol,
                WILDCARD_INTERVAL,
                exchange=normalized_exchange,
                market_type=normalized_market,
            ),
            source=f"price:{normalized_exchange}:{normalized_market}:{normalized_symbol}",
            priority="weak",
            storage_allowed=True,
            frontend_cache_allowed=False,
            stream_required=False,
            detail={"stream_type": "price"},
        )
        await self._ensure_price_stream_controller(
            normalized_symbol,
            exchange=normalized_exchange,
            market_type=normalized_market,
        )
        key = SeriesKey(
            normalized_symbol,
            "price",
            exchange=normalized_exchange,
            market_type=normalized_market,
        )
        if was_new:
            await self.event_bus.emit(DataEvent(
                event_type=DataEventType.STREAM_STARTED,
                key=key,
                detail={"stream_type": "price"},
            ))
        return StreamInfo(
            key=key,
            status=StreamStatus.ACTIVE,
            started_at_ms=0,
        )

    async def stop_price_stream(
        self,
        symbol: str,
        exchange: str = "binance",
        market_type: str = "spot",
    ) -> None:
        """Stop tracking price snapshots for one symbol."""
        normalized_exchange, normalized_market, normalized_symbol = normalize_price_key(
            symbol,
            exchange=exchange,
            market_type=market_type,
        )
        _, existed = self.price_cache.unwatch(
            normalized_symbol,
            exchange=normalized_exchange,
            market_type=normalized_market,
        )
        self.storage_intents.unregister(
            SeriesKey(
                normalized_symbol,
                WILDCARD_INTERVAL,
                exchange=normalized_exchange,
                market_type=normalized_market,
            ),
            source=f"price:{normalized_exchange}:{normalized_market}:{normalized_symbol}",
        )
        await self._stop_price_stream_controller(
            normalized_symbol,
            exchange=normalized_exchange,
            market_type=normalized_market,
        )
        if existed:
            await self.event_bus.emit(DataEvent(
                event_type=DataEventType.STREAM_STOPPED,
                key=SeriesKey(
                    normalized_symbol,
                    "price",
                    exchange=normalized_exchange,
                    market_type=normalized_market,
                ),
                detail={"stream_type": "price"},
            ))

    def get_price(
        self,
        symbol: str,
        exchange: str = "binance",
        market_type: str = "spot",
    ) -> PriceSnapshot | None:
        """Return a single cached price snapshot."""
        return self.price_cache.get(
            symbol,
            exchange=exchange,
            market_type=self._normalize_market_type(market_type),
        )

    def get_prices_snapshot(self) -> list[dict]:
        """Return watched price snapshots for REST consumers."""
        return self.price_cache.snapshot(watched_only=True)

    async def on_price_ticks(self, ticks: list[Any]) -> None:
        """Receive price updates from the active price source."""
        snapshots: list[PriceSnapshot] = []
        for tick in ticks:
            snapshot = PriceSnapshot.from_any(tick)
            snapshot.daily_open = await self.daily_open.resolve(snapshot)
            snapshots.append(snapshot)

        for snapshot in self.price_cache.upsert_many(snapshots):
            if not self.price_cache.is_watched_key(snapshot.key):
                continue
            await self.event_bus.emit(DataEvent(
                event_type=DataEventType.PRICE_UPDATED,
                key=snapshot.series_key,
                detail={"price": snapshot.to_dict()},
            ))

    def _sync_price_stream_controller(self) -> None:
        controller = self._price_stream_controller
        if controller is None:
            return
        set_watched = getattr(controller, "set_watched_symbols", None)
        if callable(set_watched):
            set_watched(self.price_cache.watched_keys())

    async def _ensure_price_stream_controller(
        self,
        symbol: str,
        exchange: str,
        market_type: str,
    ) -> None:
        controller = self._price_stream_controller
        if controller is None:
            return
        key = self.price_cache.watch(symbol, exchange=exchange, market_type=market_type)[0]
        ensure_symbol = getattr(controller, "ensure_symbol", None)
        if callable(ensure_symbol):
            await ensure_symbol(key)
            return
        self._sync_price_stream_controller()

    async def _stop_price_stream_controller(
        self,
        symbol: str,
        exchange: str,
        market_type: str,
    ) -> None:
        controller = self._price_stream_controller
        if controller is None:
            return
        key = price_key(symbol, exchange=exchange, market_type=market_type)
        remove_symbol = getattr(controller, "remove_symbol", None)
        if callable(remove_symbol):
            await remove_symbol(key)
            return
        self._sync_price_stream_controller()

    def get_stream_info(
        self,
        symbol: str,
        interval: str,
        exchange: str = "binance",
        market_type: str = "spot",
        *,
        series_identity: Any = None,
    ) -> StreamInfo | None:
        """Get info about a specific stream."""
        market_type = self._normalize_market_type(market_type)
        identity = (
            identity_from_mapping(exchange, series_identity)
            if isinstance(series_identity, dict)
            else resolve_kline_series_identity(exchange, series_identity)
        )
        key = SeriesKey.create(
            symbol,
            interval,
            exchange=exchange,
            market_type=market_type,
            identity=identity,
        )
        return self.coordinator.get_stream_info(
            symbol,
            interval,
            exchange=exchange,
            market_type=market_type,
            **_stream_identity_kwargs(key),
        )

    def get_all_streams(self) -> list[StreamInfo]:
        """Get info about all active streams."""
        return self.coordinator.get_all_streams()

    # ═══════════════════════════════════════════════════════════
    #  Cache Operations
    # ═══════════════════════════════════════════════════════════

    def cache_invalidate(
        self,
        symbol: str,
        interval: str,
        exchange: str = "binance",
        market_type: str = "spot",
        series_identity: KlineSeriesIdentity | None = None,
    ) -> None:
        """Invalidate (clear) cached bars for a series."""
        market_type = self._normalize_market_type(market_type)
        identity = series_identity or KlineSeriesIdentity.for_exchange(exchange)
        key = SeriesKey(
            symbol,
            interval,
            exchange=exchange,
            market_type=market_type,
            **identity.to_dict(),
        )
        self.cache.invalidate(key)
        self.event_bus.stream_versions.invalidate(key)

        if self.cache.revision_consumer is not None:
            self.cache.revision_consumer.sync(force=True)

    def cache_clear(self) -> None:
        """Clear all cached data."""
        self.cache.clear()
        self.event_bus.stream_versions.clear()

    def plan_memory_gc(
        self,
        policy: dict[str, Any] | None = None,
        *,
        scoring: str = "smart",
    ) -> dict[str, Any]:
        """Return a dry-run plan for DataManager memory cache cleanup."""
        report = plan_memory_gc(
            self,
            policy,
            behavior_heat=self.cache_behavior.heat_map(),
            runtime_pressure=self.runtime_pressure_snapshot(),
            scoring=scoring,
        )
        self._memory_gc_last_report = report
        return report

    async def plan_memory_gc_async(
        self,
        policy: dict[str, Any] | None = None,
        *,
        scoring: str = "smart",
    ) -> dict[str, Any]:
        """Plan memory GC without running SQLite/disk probes on the event loop.

        Learned behavior and runtime probes are independent inputs and may be
        captured on the storage executor.  The actual cache/protection snapshot
        remains on the event-loop thread so it is adjacent to conditional
        execution and cannot be queued behind unrelated storage work.
        """
        behavior_heat, runtime_pressure = await asyncio.gather(
            run_storage(self.cache_behavior.heat_map),
            run_storage(self.runtime_pressure_snapshot),
        )
        report = plan_memory_gc(
            self,
            policy,
            behavior_heat=behavior_heat,
            runtime_pressure=runtime_pressure,
            scoring=scoring,
        )
        self._memory_gc_last_report = report
        return report

    def run_memory_gc(self, policy: dict[str, Any] | None = None) -> dict[str, Any]:
        """Execute DataManager memory cache cleanup and return a report."""
        report = execute_memory_gc_plan(self, self.plan_memory_gc(policy))
        self._memory_gc_last_report = report
        return report

    async def run_memory_gc_async(
        self,
        policy: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Plan asynchronously, then conditionally execute on the event loop."""
        plan = await self.plan_memory_gc_async(policy)
        report = await self.execute_memory_gc_plan_async(plan)
        self._memory_gc_last_report = report
        return report

    async def execute_memory_gc_plan_async(self, plan: dict[str, Any]) -> dict[str, Any]:
        return await self._apply_gc_protected(execute_memory_gc_plan, self, plan)

    async def run_auto_gc(self, policy: dict[str, Any] | None = None) -> dict[str, Any]:
        """Execute one conservative automatic GC pass."""
        report = await run_auto_gc_once(self, policy or self._auto_gc_policy)
        self._auto_gc_last_report = report
        self._memory_gc_last_report = report.get("memory") or self._memory_gc_last_report
        self._storage_gc_last_report = report.get("storage") or self._storage_gc_last_report
        return report

    def auto_gc_snapshot(self) -> dict[str, Any]:
        """Return automatic GC configuration and last execution report."""
        return {
            "owner": "auto-gc",
            "policy": self._auto_gc_policy.to_dict(),
            "health": dict(self._auto_gc_health),
            "last_report": self._auto_gc_last_report or {
                "mode": "not-run",
                "status": "idle",
            },
        }

    @property
    def storage_gc_binding(self) -> object:
        """Opaque token invalidating cleanup previews on every storage rebind."""
        return self._storage_gc_binding

    def plan_storage_gc(
        self,
        *,
        db_limits: dict[str, int] | None = None,
        sqlite_budget_bytes: int | None = None,
        storage_row_limits_enabled: bool | None = None,
        file_snapshot: dict[str, Any] | None = None,
        scoring: str = "smart",
    ) -> dict[str, Any]:
        """Return a dry-run plan for SQLite retention cleanup."""
        protected_keys, storage_intents, protection_floors, protection_epoch = (
            self._storage_gc_planning_snapshot()
        )
        report = self.retention.plan_storage_gc(
            db_limits=db_limits,
            sqlite_budget_bytes=sqlite_budget_bytes,
            storage_row_limits_enabled=storage_row_limits_enabled,
            protected_keys=protected_keys,
            storage_intents=storage_intents,
            protection_floors=protection_floors,
            behavior_heat=self.cache_behavior.heat_map(),
            runtime_pressure=self.runtime_pressure_snapshot(file_snapshot=file_snapshot),
            scoring=scoring,
            file_snapshot=file_snapshot,
        )
        report["protection_epoch_at_plan"] = protection_epoch
        self._storage_gc_last_report = report
        return report

    async def plan_storage_gc_async(
        self,
        *,
        db_limits: dict[str, int] | None = None,
        sqlite_budget_bytes: int | None = None,
        storage_row_limits_enabled: bool | None = None,
        file_snapshot: dict[str, Any] | None = None,
        scoring: str = "smart",
    ) -> dict[str, Any]:
        """Capture loop-owned protection state before offloading storage planning."""
        protected_keys, storage_intents, protection_floors, protection_epoch = (
            self._storage_gc_planning_snapshot()
        )
        behavior_heat = await run_storage(self.cache_behavior.heat_map)
        runtime_pressure = self.runtime_pressure_snapshot(file_snapshot=file_snapshot)
        report = await run_storage(
            self.retention.plan_storage_gc,
            db_limits=db_limits,
            sqlite_budget_bytes=sqlite_budget_bytes,
            storage_row_limits_enabled=storage_row_limits_enabled,
            protected_keys=protected_keys,
            storage_intents=storage_intents,
            protection_floors=protection_floors,
            behavior_heat=behavior_heat,
            runtime_pressure=runtime_pressure,
            scoring=scoring,
            file_snapshot=file_snapshot,
        )
        report["protection_epoch_at_plan"] = protection_epoch
        self._storage_gc_last_report = report
        return report

    def _storage_gc_replan_for_execution(
        self,
        confirmed_plan: dict[str, Any],
    ) -> dict[str, Any]:
        """Refresh physical pressure and intersect it later with the confirmed plan.

        This method runs on the storage executor after any pre-delete
        checkpoint.  It only produces a fresh plan; ``MaintenanceService``
        enforces that execution cannot exceed either plan.
        """
        policy = dict(confirmed_plan.get("policy") or {})
        storage = getattr(self.query_engine, "storage", None)
        storage_path = (
            getattr(storage, "db_path", None)
            or getattr(storage, "_db_path", None)
        )
        if storage_path is None:
            from app.core.config import KLINES_DB_PATH

            storage_path = KLINES_DB_PATH
        fresh_files = storage_file_snapshot(storage_path)
        protected_keys, storage_intents, protection_floors, protection_epoch = (
            self._storage_gc_planning_snapshot()
        )
        report = self.retention.plan_storage_gc(
            db_limits=policy.get("db_limits"),
            sqlite_budget_bytes=policy.get("sqlite_budget_bytes"),
            storage_row_limits_enabled=policy.get("storage_row_limits_enabled"),
            protected_keys=protected_keys,
            storage_intents=storage_intents,
            protection_floors=protection_floors,
            behavior_heat=self.cache_behavior.heat_map(),
            runtime_pressure=self.runtime_pressure_snapshot(
                file_snapshot=fresh_files,
            ),
            scoring=(
                "smart"
                if int(confirmed_plan.get("scoringVersion", 1) or 0) > 0
                else "legacy"
            ),
            file_snapshot=fresh_files,
        )
        if (
            str(confirmed_plan.get("mode") or "") == "auto-plan"
            or confirmed_plan.get("autoPolicy") is not None
        ):
            report = filter_auto_storage_plan(
                report,
                AutoGcPolicy.from_mapping(
                    dict(confirmed_plan.get("autoPolicy") or {})
                ),
            )
        report["protection_epoch_at_plan"] = protection_epoch
        report["execution_file_snapshot"] = fresh_files
        report["revalidation_of_generated_at_ms"] = confirmed_plan.get(
            "generated_at_ms"
        )
        return report

    def register_storage_intent(
        self,
        symbol: str,
        interval: str = WILDCARD_INTERVAL,
        *,
        source: str,
        exchange: str = "binance",
        market_type: str = "spot",
        priority: str = "weak",
        storage_allowed: bool = True,
        frontend_cache_allowed: bool = False,
        stream_required: bool = False,
        keep_rows: int | None = None,
        detail: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Register a retention intent for a stored K-line series or symbol."""
        intent = self.storage_intents.register(
            SeriesKey(
                symbol,
                interval,
                exchange=exchange,
                market_type=self._normalize_market_type(market_type),
            ),
            source=source,
            priority=priority,
            storage_allowed=storage_allowed,
            frontend_cache_allowed=frontend_cache_allowed,
            stream_required=stream_required,
            keep_rows=keep_rows,
            detail=detail,
        )
        return intent.to_dict()

    def unregister_storage_intent(
        self,
        symbol: str,
        interval: str = WILDCARD_INTERVAL,
        *,
        source: str,
        exchange: str = "binance",
        market_type: str = "spot",
    ) -> None:
        """Remove one retention intent."""
        self.storage_intents.unregister(
            SeriesKey(
                symbol,
                interval,
                exchange=exchange,
                market_type=self._normalize_market_type(market_type),
            ),
            source=source,
        )

    def unregister_storage_intents_for_source(self, source_prefix: str) -> int:
        """Remove all retention intents whose source starts with a prefix."""
        return self.storage_intents.unregister_source_prefix(source_prefix)

    def storage_intent_snapshot(self) -> dict[str, Any]:
        """Return diagnostic storage retention intents."""
        return self.storage_intents.snapshot()

    def _record_cache_access_deferred(
        self,
        symbol: str,
        interval: str,
        **kwargs: Any,
    ) -> None:
        """Coalesce cache behavior off the caller's hot path.

        One writer owns at most one storage-executor submission.  This keeps
        high-rate query telemetry from building an unbounded set of asyncio
        tasks or an unbounded ThreadPoolExecutor queue.
        """
        loop = self._cache_access_loop
        if loop is None or loop.is_closed():
            self.record_cache_access(symbol, interval, **kwargs)
            return

        event = self._cache_access_event(symbol, interval, **kwargs)

        try:
            loop.call_soon_threadsafe(self._enqueue_cache_access, event)
        except RuntimeError:
            self.record_cache_access(symbol, interval, **kwargs)

    def _cache_access_event(
        self,
        symbol: str,
        interval: str,
        *,
        exchange: str = "binance",
        market_type: str = "spot",
        action: str = "access",
        source: str = "backend",
        weight: float | None = None,
        detail: dict[str, Any] | None = None,
        occurred_at_ms: int | None = None,
    ) -> CacheAccessEvent:
        return CacheAccessEvent(
            key=SeriesKey(
                symbol,
                interval,
                exchange=exchange,
                market_type=self._normalize_market_type(market_type),
            ),
            action=action,
            source=source,
            weight=weight,
            detail=detail,
            occurred_at_ms=occurred_at_ms,
        )

    def _enqueue_cache_access(self, event: CacheAccessEvent) -> None:
        server_now_ms = int(time.time() * 1000)
        occurred_at_ms = (
            server_now_ms
            if event.occurred_at_ms is None
            else min(server_now_ms, max(0, int(event.occurred_at_ms)))
        )
        bucket_ms = occurred_at_ms - (occurred_at_ms % 60_000)
        identity = (
            event.key,
            str(event.action or "access"),
            str(event.source or "backend"),
            event.weight,
            bucket_ms,
        )
        self._cache_access_writer_stats["signals"] += max(1, int(event.count or 1))
        current = self._cache_access_pending.get(identity)
        if current is not None:
            self._cache_access_pending[identity] = CacheAccessEvent(
                key=current.key,
                action=current.action,
                source=current.source,
                weight=current.weight,
                detail=event.detail or current.detail,
                occurred_at_ms=max(
                    int(current.occurred_at_ms or 0),
                    occurred_at_ms,
                ),
                count=max(1, int(current.count or 1)) + max(1, int(event.count or 1)),
            )
            self._cache_access_pending.move_to_end(identity)
            self._cache_access_writer_stats["coalesced"] += max(1, int(event.count or 1))
        elif len(self._cache_access_pending) >= _CACHE_ACCESS_MAX_PENDING_IDENTITIES:
            self._cache_access_writer_stats["dropped"] += max(1, int(event.count or 1))
            return
        else:
            self._cache_access_pending[identity] = CacheAccessEvent(
                key=event.key,
                action=event.action,
                source=event.source,
                weight=event.weight,
                detail=event.detail,
                occurred_at_ms=occurred_at_ms,
                count=max(1, int(event.count or 1)),
            )

        task = self._cache_access_writer_task
        if task is None or task.done():
            self._cache_access_writer_task = asyncio.create_task(
                self._cache_access_writer_loop(),
                name="data-manager-cache-access-writer",
            )
        self._cache_access_wakeup.set()

    async def _cache_access_writer_loop(self) -> None:
        flush_deadline: float | None = None
        while True:
            if not self._cache_access_pending:
                flush_deadline = None
                if self._cache_access_stopping or not self._started:
                    return
                self._cache_access_wakeup.clear()
                await self._cache_access_wakeup.wait()
                continue

            if not self._cache_access_stopping:
                loop = asyncio.get_running_loop()
                if flush_deadline is None:
                    # Anchor cadence to the first pending signal.  Later
                    # wakeups may coalesce data but must not postpone this
                    # deadline indefinitely under continuous traffic.
                    flush_deadline = loop.time() + _CACHE_ACCESS_FLUSH_SECONDS
                remaining = flush_deadline - loop.time()
                if remaining > 0:
                    self._cache_access_wakeup.clear()
                    try:
                        await asyncio.wait_for(
                            self._cache_access_wakeup.wait(),
                            timeout=remaining,
                        )
                        continue
                    except TimeoutError:
                        pass

            batch: list[CacheAccessEvent] = []
            while self._cache_access_pending and len(batch) < _CACHE_ACCESS_BATCH_SIZE:
                _identity, event = self._cache_access_pending.popitem(last=False)
                batch.append(event)
            try:
                await run_storage(
                    self.cache_behavior.record_batch,
                    batch,
                    refresh_heat=False,
                )
                self._cache_access_writer_stats["batches"] += 1
                self._cache_access_writer_stats["persisted_signals"] += sum(
                    max(1, int(event.count or 1))
                    for event in batch
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._cache_access_writer_stats["failed_batches"] += 1
                self._cache_access_writer_stats["dropped"] += sum(
                    max(1, int(event.count or 1))
                    for event in batch
                )
                logger.debug("deferred cache access batch failed: %s", exc)

            flush_deadline = None

            if self._cache_access_stopping and not self._cache_access_pending:
                return

    def _cache_access_writer_snapshot(self) -> dict[str, Any]:
        pending_signals = sum(
            max(1, int(event.count or 1))
            for event in self._cache_access_pending.values()
        )
        task = self._cache_access_writer_task
        return {
            **self._cache_access_writer_stats,
            "pending_identities": len(self._cache_access_pending),
            "pending_signals": pending_signals,
            "max_pending_identities": _CACHE_ACCESS_MAX_PENDING_IDENTITIES,
            "task_alive": task is not None and not task.done(),
        }

    def record_cache_access_deferred(
        self,
        symbol: str,
        interval: str,
        **kwargs: Any,
    ) -> None:
        """Record one cache access signal without blocking the caller."""
        self._record_cache_access_deferred(symbol, interval, **kwargs)

    def record_cache_access(
        self,
        symbol: str,
        interval: str,
        *,
        exchange: str = "binance",
        market_type: str = "spot",
        action: str = "access",
        source: str = "backend",
        weight: float | None = None,
        detail: dict[str, Any] | None = None,
        occurred_at_ms: int | None = None,
    ) -> dict[str, Any]:
        """Persist one cache access signal for future GC scoring."""
        event = self._cache_access_event(
            symbol,
            interval,
            exchange=exchange,
            market_type=market_type,
            action=action,
            source=source,
            weight=weight,
            detail=detail,
            occurred_at_ms=occurred_at_ms,
        )
        try:
            return self.cache_behavior.record(event)
        except Exception as exc:
            logger.debug("cache access recording failed for %s: %s", event.key, exc)
            return {}

    def cache_behavior_snapshot(self, *, limit: int = 50) -> dict[str, Any]:
        """Return learned cache behavior heat for diagnostics."""
        try:
            snapshot = self.cache_behavior.snapshot(limit=limit)
            snapshot["writer"] = self._cache_access_writer_snapshot()
            return snapshot
        except Exception as exc:
            return {
                "owner": "cache-behavior",
                "available": False,
                "error": str(exc),
                "series": [],
            }

    def runtime_pressure_snapshot(
        self,
        *,
        file_snapshot: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Return process and storage pressure for GC scoring."""
        storage_path = None
        if file_snapshot:
            storage_path = file_snapshot.get("path")
        storage_path = storage_path or getattr(getattr(self.query_engine, "storage", None), "db_path", None)
        if storage_path is None:
            from app.core.config import KLINES_DB_PATH
            storage_path = KLINES_DB_PATH
        return {
            "processMemory": process_memory_snapshot(),
            "disk": disk_pressure_snapshot(storage_path),
        }

    async def run_storage_gc(
        self,
        *,
        db_limits: dict[str, int] | None = None,
        sqlite_budget_bytes: int | None = None,
        storage_row_limits_enabled: bool | None = None,
        file_snapshot: dict[str, Any] | None = None,
        batch_size: int = 10_000,
        confirmed_plan: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Use the confirmed preview for manual GC. Startup has no user preview."""
        plan = confirmed_plan if confirmed_plan is not None else await self.plan_storage_gc_async(
            db_limits=db_limits,
            sqlite_budget_bytes=sqlite_budget_bytes,
            storage_row_limits_enabled=storage_row_limits_enabled,
            file_snapshot=file_snapshot,
        )
        report = await self.maintenance.run_storage_gc(
            plan=plan,
            batch_size=batch_size,
        )
        self._storage_gc_last_report = report
        return report

    async def vacuum_storage(self) -> dict[str, Any]:
        """Run SQLite VACUUM through the maintenance lock."""
        report = await self.maintenance.vacuum_storage()
        self._storage_gc_last_report = report
        return report

    # ═══════════════════════════════════════════════════════════
    #  Maintenance Facade
    # ═══════════════════════════════════════════════════════════

    async def repair_custom_storage(
        self,
        *,
        symbols_filter: list[str] | None,
        backfill_coordinator: RepairRequester | None,
        exchange: str = "binance",
        market_type: str = "spot",
    ) -> dict:
        """Check and rebuild stored custom-interval rows."""
        return await self.maintenance.repair_custom_storage(
            symbols_filter=symbols_filter,
            backfill_coordinator=backfill_coordinator,
            exchange=exchange,
            market_type=self._normalize_market_type(market_type),
        )

    async def scan_and_fill_storage_gaps(
        self,
        *,
        symbols_filter: list[str] | None,
        backfill_coordinator: RepairRequester | None,
        exchange: str = "binance",
        market_type: str = "spot",
    ) -> dict:
        """Scan stored standard intervals for gaps and repair them."""
        return await self.maintenance.scan_and_fill_gaps(
            symbols_filter=symbols_filter,
            backfill_coordinator=backfill_coordinator,
            exchange=exchange,
            market_type=self._normalize_market_type(market_type),
        )

    async def delete_storage_data(
        self,
        *,
        symbol: str,
        interval: str,
        start_ms: int | None = None,
        end_ms: int | None = None,
        exchange: str = "binance",
        market_type: str = "spot",
        series_identity: KlineSeriesIdentity | None = None,
    ) -> int:
        """Delete stored bars for a series and invalidate its cache."""
        kwargs: dict[str, Any] = {
            "symbol": symbol,
            "interval": interval,
            "start_ms": start_ms,
            "end_ms": end_ms,
            "exchange": exchange,
            "market_type": self._normalize_market_type(market_type),
        }
        if series_identity is not None:
            kwargs["series_identity"] = series_identity
        return await self.maintenance.delete_storage_data(
            **kwargs,
        )

    # ═══════════════════════════════════════════════════════════
    #  Bar Ingestion — integration point for bar_aggregator
    # ═══════════════════════════════════════════════════════════

    async def on_bar_event(
        self,
        symbol: str,
        interval: str,
        bar: BarData,
        event_type: DataEventType = DataEventType.BAR_UPDATED,
        exchange: str = "binance",
        market_type: str = "spot",
    ) -> None:
        """Push a bar event into the system.

        This is the integration point for ``bar_aggregator.publisher``.
        The bar is written to cache and forwarded to all subscribers.

        Args:
            symbol:     Trading pair.
            interval:   K-line interval.
            bar:        The bar data.
            event_type: BAR_CREATED, BAR_UPDATED, or BAR_CLOSED.
        """
        await self.coordinator.on_bar_event(
            symbol,
            interval,
            bar,
            event_type,
            exchange=exchange,
            market_type=self._normalize_market_type(market_type),
        )

    async def on_bars_backfilled(
        self,
        symbol: str,
        interval: str,
        bars: list[BarData],
        exchange: str = "binance",
        market_type: str = "spot",
        event_detail: dict[str, Any] | None = None,
        series_identity: KlineSeriesIdentity | None = None,
    ) -> None:
        """Receive backfilled bars and merge into cache.

        Called by the backfill module after historical data is fetched
        and reconciled.  Bars are loaded into cache and a completion
        event is emitted. Follow-up repair scheduling belongs to
        BackfillCoordinator, not this cache merge hook.
        """
        if not bars:
            return

        market_type = self._normalize_market_type(market_type)
        identity_kwargs = (
            series_identity.to_dict() if series_identity is not None else {}
        )
        key = SeriesKey(
            symbol,
            interval,
            exchange=exchange,
            market_type=market_type,
            **identity_kwargs,
        )
        consumer = self.cache.revision_consumer
        if consumer is not None:
            storage = self.query_engine.storage
            bars = await run_storage(consumer.adopt, key, lambda: storage.query_bars(
                symbol, interval, start_ms=bars[0].time_ms, end_ms=bars[-1].time_ms,
                exchange=exchange, market_type=market_type, series_identity=key.identity))
            if not bars:
                return
        else:
            await self.cache.apply_protected(self.cache.bulk_load, key, bars)

        # Resolve only actual, trusted final rows from storage. A successful
        # job/status alone is not evidence that all missing bars were repaired.
        canonical = [self.cache.get_bar_at(key, bar.time) or bar for bar in bars]
        for gap in self.source_gaps.completing(key, canonical):
            # Earlier pages can be corrected or deleted while the final page
            # is in flight. Revalidate the bounded replay range before waking
            # strict consumers; retained first-arrival copies are not proof.
            storage = self.query_engine.storage
            def load():
                return storage.query_bars(
                    symbol, interval, start_ms=gap.start_ms, end_ms=gap.end_ms,
                    limit=self.source_gaps.max_bars + 1, exchange=exchange,
                    market_type=market_type, series_identity=key.identity,
                )
            consumer = getattr(self.cache, "revision_consumer", None)
            if consumer is not None:
                verified = await run_storage(consumer.adopt, key, load)
            elif storage is not None:
                rows = await run_storage(load)
                verified = [BarData.from_storage_row(row, exchange=exchange,
                            market_type=market_type) for row in rows]
            else:
                verified = []
            verified = [bar for bar in verified if bar.is_closed and bar.trusted_final
                        and bar.time_ms in gap.expected]
            if not gap.expected <= {bar.time_ms for bar in verified}:
                gap.fail("source_gap_revision_changed")
                await self.event_bus.emit(gap.event())
            else:
                canonical.extend(verified)
        resolved, corrections = self.source_gaps.accept(key, canonical)
        for bar, gap_ids in corrections:
            await self.event_bus.emit(DataEvent(
                DataEventType.BAR_AMENDED, key, bar,
                detail={"source_gap_ids": gap_ids, "historical_repair": True},
            ))
        for gap in resolved:
            await self.event_bus.emit(gap.event(resolved=True))

        detail = {
            "bars_count": len(bars),
            "earliest": bars[0].time,
            "latest": bars[-1].time,
        }
        if event_detail:
            detail.update(event_detail)

        # Emit completion event
        await self.event_bus.emit(DataEvent(
            event_type=DataEventType.BACKFILL_COMPLETED,
            key=key,
            audience=audience_for_backfill_reason(detail.get("reason")),
            detail=detail,
        ))

    # ═══════════════════════════════════════════════════════════
    #  Middleware
    # ═══════════════════════════════════════════════════════════

    def add_middleware(self, hook: MiddlewareHook) -> None:
        """Add a middleware hook to the event bus."""
        self.event_bus.add_middleware(hook)

    def remove_middleware(self, hook: MiddlewareHook) -> None:
        """Remove a middleware hook."""
        self.event_bus.remove_middleware(hook)

    # ═══════════════════════════════════════════════════════════
    #  Diagnostics
    # ═══════════════════════════════════════════════════════════

    def continuity_contract(self, key: MarketStreamKey) -> dict[str, Any]:
        """Describe continuity for one admitted provider channel, independently of its symbol."""
        from app.data_engine.market_data.continuity_contract import continuity_contract
        return continuity_contract(key)

    def market_data_control_snapshot(self) -> dict[str, Any]:
        """Describe the unified control plane without flattening data semantics."""
        return {
            "schema": "candlescope.market-data-control/1",
            "source_continuity": self.source_gaps.snapshot(),
            "synthetic_series": self.synthetic.diagnostics(),
            "physical_unification": False,
            "cross_backend_atomicity": False,
            "access_namespaces": {
                "bars": "bars",
                "market_state": "market_state",
                "public_trades": "trades",
                "liquidations": "liquidations",
                "partial_order_book": "books.partial",
                "full_order_book": "books.full",
            },
            "readiness": {
                "bars": self.query_engine.storage is not None,
                "market_state": self.market_data_ready,
                "public_trades": self.trade_flow_ready,
                "liquidations": self.liquidation_ready,
                "partial_order_book": self.order_book_ready,
                "full_order_book": self.full_order_book_ready,
            },
            "coverage_contracts": {
                "bars": {
                    "history": "storage_bounds_plus_gap_ledger",
                    "completeness": "interval_aligned_when_gap_ledger_is_clear",
                },
                "market_state": {
                    "history": "channel_specific",
                    "completeness": "provider_policy",
                },
                "public_trades": {
                    "history": "memory_ring_plus_rollup_store",
                    "raw_archive_coverage": "agg_trade_only_when_archive_enabled",
                },
                "liquidations": {
                    "history": "memory_ring_plus_rollup_store",
                    "completeness": "sampled_public_observations_not_guaranteed",
                },
                "partial_order_book": {
                    "history": "unsupported",
                    "completeness": "replaceable_top_n_live_snapshot",
                },
                "full_order_book": {
                    "history": "unsupported",
                    "completeness": "live_only_after_snapshot_and_contiguous_deltas",
                },
            },
            "catalog": self.market_catalog.snapshot(),
        }

    def snapshot(self) -> dict:
        """Full diagnostic snapshot of the Data Manager."""
        return {
            "started": self._started,
            "config": self._cfg.snapshot(),
            "cache": self.cache.snapshot(),
            "query_engine": self.query_engine.snapshot(),
            "event_bus": self.event_bus.snapshot(),
            "coordinator": self.coordinator.snapshot(),
            "stream_leases": self.stream_lease_snapshot(),
            "bar_aggregator": self.bar_aggregator.snapshot(),
            "bar_delivery": self.aggregator_bridge.delivery.snapshot(),
            "history_prefix": self.history_prefix_runtime.snapshot() if self.history_prefix_runtime else {"enabled": False},
            "retention": self.retention.snapshot(),
            "storage_intents": self.storage_intents.snapshot(),
            "behavior_heat": self.cache_behavior_snapshot(),
            "runtimePressure": self.runtime_pressure_snapshot(),
            "price_cache": self.price_cache.diagnostics(),
            "market_data": (
                self._market_data_service.diagnostics()
                if self._market_data_service is not None
                else {"status": "not_initialized"}
            ),
            "trade_flow": (
                self._trade_flow_service.diagnostics()
                if self._trade_flow_service is not None
                else {"status": "not_initialized"}
            ),
            "liquidations": (
                self._liquidation_service.diagnostics()
                if self._liquidation_service is not None
                else {"status": "not_initialized"}
            ),
            "order_book": (
                self._order_book_service.diagnostics()
                if self._order_book_service is not None
                else {"status": "not_initialized"}
            ),
            "full_order_book": (
                self._full_order_book_service.diagnostics()
                if self._full_order_book_service is not None
                else {"status": "not_initialized"}
            ),
            "market_catalog": self.market_catalog.snapshot(),
            "market_data_control": self.market_data_control_snapshot(),
            "auto_gc": self.auto_gc_snapshot(),
            "memory_budget": self.memory_budget.snapshot(),
            "storage_revisions": self.cache.revision_consumer.snapshot() if self.cache.revision_consumer else None,
            "revision_adoption": {"task_alive": self._revision_task is not None and not self._revision_task.done(),
                                  "last_error": self._revision_loop_error},
            "memory_gc": self._memory_gc_last_report or {
                "mode": "not-run",
                "owner": "data-manager-memory",
            },
            "storage_gc": self._storage_gc_last_report or {
                "mode": "not-run",
                "owner": "sqlite-storage",
            },
        }

    def capacity_snapshot(
        self,
        *,
        offset: int = 0,
        limit: int = 20,
    ) -> dict[str, Any]:
        """Return only the bounded state required by ``/debug/capacity``.

        The full diagnostic snapshot walks every cache entry and several
        unrelated services.  Rebuilding that object once per soak sample can
        itself move the Python allocator's private-byte high-water mark.  The
        capacity endpoint owns no lifecycle state, so keep its observation
        surface explicit and bounded.
        """
        cache = self.cache.health_snapshot()
        return {
            "coordinator": self.coordinator.snapshot(),
            "event_bus": self.event_bus.snapshot(),
            "cache": {
                "total_series": int(cache.get("series_count", 0)),
                "total_bars": int(cache.get("total_bars", 0)),
            },
            "stream_leases": self.stream_lease_snapshot(
                offset=offset,
                limit=limit,
            ),
            "runtimePressure": self.runtime_pressure_snapshot(),
        }

    def stream_lease_snapshot(
        self,
        *,
        offset: int = 0,
        limit: int = 50,
    ) -> dict[str, Any]:
        """Return bounded lease diagnostics without exposing mutable owners."""
        safe_offset = max(0, int(offset))
        safe_limit = min(100, max(0, int(limit)))
        with self._storage_gc_guard:
            ordered = sorted(self._stream_leases.items(), key=lambda item: str(item[0]))
            page = ordered[safe_offset:safe_offset + safe_limit]
            unique_consumers = {
                consumer
                for lease in self._stream_leases.values()
                for consumer in lease.consumers
            }
            return {
                "series_count": len(self._stream_leases),
                "consumer_claims": sum(
                    len(lease.claims) for lease in self._stream_leases.values()
                ),
                "unique_consumers": len(unique_consumers),
                "max_active_series": self._stream_lease_limit(),
                "detail_offset": safe_offset,
                "detail_limit": safe_limit,
                "detail_total": len(ordered),
                "series": [
                    {
                        "key": str(key),
                        "consumer_count": len(lease.consumers),
                    }
                    for key, lease in page
                ],
            }

    def health_snapshot(self) -> dict[str, Any]:
        """Return the small, in-memory subset used by the liveness endpoint."""
        cache = self.cache.health_snapshot()
        coordinator = self.coordinator.health_snapshot()
        return {
            "started": self._started,
            "active_streams": coordinator["active_streams"],
            "cache_series": cache["series_count"],
            "cache_bars": cache["total_bars"],
            "bar_delivery": self.aggregator_bridge.delivery.snapshot(),
        }

    @property
    def config(self) -> DataManagerConfig:
        """Access the configuration (read-only reference)."""
        return self._cfg

    @staticmethod
    def _normalize_market_type(market_type: str) -> str:
        return (market_type or "spot").strip().lower()

    def _protected_storage_keys(self) -> set[SeriesKey]:
        with self._storage_gc_guard:
            keys: set[SeriesKey] = set()
            keys.update(self.event_bus.get_all_subscribed_keys())
            keys.update(self._stream_leases.keys())
            for info in self.coordinator.get_all_streams():
                if info.status in (StreamStatus.ACTIVE, StreamStatus.STARTING):
                    keys.add(info.key)
            for exchange, market_type, symbol, interval, identity in self.bar_aggregator.get_series_targets():
                keys.add(SeriesKey.create(symbol, interval, exchange=exchange,
                                          market_type=market_type, identity=identity))
            return keys

    def _cache_series_is_protected(self, key: SeriesKey) -> bool:
        """Called under the shared protection guard at cache eviction claim."""
        if key in self._stream_leases or self.event_bus.get_direct_subscriber_count(key):
            return True
        info = self.coordinator.get_stream_info(
            key.symbol, key.interval, exchange=key.exchange,
            market_type=key.market_type, series_identity=key.identity,
        )
        return bool(
            (info is not None and info.status in (StreamStatus.ACTIVE, StreamStatus.STARTING))
            or self.bar_aggregator.has_series_target(
                key.symbol, key.interval, key.exchange, key.market_type, key.identity,
            )
        )

    def _storage_gc_planning_snapshot(self) -> tuple[set[SeriesKey], Any, dict, int]:
        """Capture protection inputs and their diagnostic epoch atomically."""
        with self._storage_gc_guard:
            return (
                self._protected_storage_keys(),
                self.storage_intents.clone(),
                self.durable_protections.clone(),
                self._storage_gc_protection_epoch,
            )

    def reload_durable_protections(
        self,
        *,
        repository: Any | None = None,
        strict: bool = False,
    ) -> bool:
        """Restore GC floors from SQLite under the physical-delete guard."""
        from app.core import config as core_config
        from app.data_engine.manual_history.repository import ManualHistoryRepository

        source = repository or ManualHistoryRepository(core_config.KLINES_DB_PATH)
        with self._storage_gc_guard:
            try:
                return self.durable_protections.load_from_repository(source)
            except Exception as exc:
                if strict:
                    raise
                logger.warning("Durable protection reload skipped: %s", exc)
                return False

    def create_manual_history_collection(self, repository: Any, spec: Any) -> Any:
        """Commit create metadata and publish its GC floor atomically."""

        with self._storage_gc_guard:
            created = repository.create_collection_and_job(spec)
            try:
                self.durable_protections.load_from_repository(repository)
            except Exception:
                # The create transaction is already durable.  Strengthen the
                # mirror from its returned records before releasing the guard,
                # then surface the read failure through logs without opening a
                # deletion window.
                self.durable_protections.ensure_records(created.protections)
                logger.exception(
                    "Durable protection snapshot reload failed after manual-history create; "
                    "installed fail-closed floors from committed records"
                )
            return created

    def seal_manual_history_target(
        self,
        repository: Any,
        job_id: str,
        symbol: str,
        canonical_interval: str,
        *,
        sealed_end_open_ms: int,
        verified_rows: int,
    ) -> Any:
        """Upgrade transient protection to durable under the GC guard."""

        with self._storage_gc_guard:
            sealed = repository.seal_target(
                job_id,
                symbol,
                canonical_interval,
                sealed_end_open_ms=sealed_end_open_ms,
                verified_rows=verified_rows,
            )
            try:
                self.durable_protections.load_from_repository(repository)
            except Exception:
                # The previous transient floor remains in the mirror and is at
                # least as strong as the new durable floor.  Keep it rather
                # than weakening protection after a successful seal.
                logger.exception(
                    "Durable protection snapshot reload failed after manual-history seal; "
                    "retaining the stronger pre-seal mirror"
                )
            return sealed

    def settle_manual_history_job(
        self, repository: Any, transition: Any, job_id: str, **kwargs: Any
    ) -> Any:
        """Release transient job floors and refresh the mirror under the GC guard."""
        with self._storage_gc_guard:
            job = transition(job_id, **kwargs)
            self.reload_durable_protections(repository=repository)
            return job

    def release_manual_history_collection(
        self,
        repository: Any,
        collection_id: str,
    ) -> Any:
        """Release ownership under the GC guard without deleting K-lines."""

        with self._storage_gc_guard:
            released = repository.release_collection(collection_id)
            try:
                self.durable_protections.load_from_repository(repository)
            except Exception:
                # A stale mirror only over-protects after release, which is the
                # safe failure mode.  A later reload can remove the floor.
                logger.exception(
                    "Durable protection snapshot reload failed after collection release; "
                    "retaining stale protection fail closed"
                )
            return released

    def _mark_storage_gc_protection_changed(self) -> None:
        self._storage_gc_protection_epoch += 1

    def _storage_gc_protection_reason(
        self,
        key: SeriesKey,
        planned_intents: list[dict[str, Any]],
        planned_keep_rows: int | None = None,
        planned_protected_start_ms: int | None = None,
        planned_owner_ids: list[str] | tuple[str, ...] | None = None,
    ) -> str | None:
        """Return the current hard protection reason for a storage GC key."""
        with self._storage_gc_guard:
            if key in self._protected_storage_keys():
                return "series became active, subscribed, or leased after planning"
            current_floor = self.durable_protections.floor_for(key)
            current_ms = (
                None if current_floor is None else int(current_floor.protected_start_ms)
            )
            planned_ms = (
                None
                if planned_protected_start_ms is None
                else int(planned_protected_start_ms)
            )
            planned_owners = frozenset(str(item) for item in (planned_owner_ids or ()))
            current_owners = frozenset(
                str(item) for item in (current_floor.owner_ids if current_floor else ())
            )
            if current_ms is not None and (planned_ms is None or current_ms < planned_ms):
                return "manual-history protection floor became stronger after planning"
            if planned_ms is not None and (current_ms is None or current_ms > planned_ms):
                return "manual-history protection floor weakened after planning; replan required"
            if current_owners - planned_owners:
                return "series gained a manual-history protection owner after planning"
            if planned_owners - current_owners:
                return "manual-history protection owner released after planning; replan required"
            current_intents = [intent.to_dict() for intent in self.storage_intents.match(key)]
            planned_ids = {str(intent.get("id") or "") for intent in planned_intents}
            current_ids = {str(intent.get("id") or "") for intent in current_intents}
            if current_ids - planned_ids:
                return "series gained a storage intent after planning"

            def intent_semantics(intents: list[dict[str, Any]]) -> tuple[int, int, bool]:
                keep_rows = max(
                    (int(intent.get("effective_keep_rows", 0) or 0) for intent in intents),
                    default=0,
                )
                priority = max(
                    (
                        PRIORITY_RANK.get(
                            str(intent.get("priority") or "").strip().lower(),
                            0,
                        )
                        for intent in intents
                    ),
                    default=0,
                )
                stream_required = any(bool(intent.get("stream_required")) for intent in intents)
                return keep_rows, priority, stream_required

            planned_keep, planned_priority, planned_stream = intent_semantics(planned_intents)
            current_keep, current_priority, current_stream = intent_semantics(current_intents)
            if (
                current_keep > planned_keep
                or current_priority > planned_priority
                or (current_stream and not planned_stream)
            ):
                return "series storage intent protection became stronger after planning"
            if planned_keep_rows is not None and current_keep > int(planned_keep_rows):
                return "current storage intent keep floor exceeds the planned keep rows"
            return None

    def _storage_gc_delete_batch(
        self,
        *,
        key: SeriesKey,
        planned_intents: list[dict[str, Any]],
        planned_keep_rows: int,
        planned_protection_epoch: int = 0,
        expires_at_ms: int = 0,
        delete_func: Any,
        delete_kwargs: dict[str, Any],
    ) -> dict[str, Any]:
        """Linearize the final protection check with one bounded delete batch."""
        guard_requested_at = time.perf_counter()
        with self._storage_gc_guard:
            guard_acquired_at = time.perf_counter()
            authorized_at_ms = int(time.time() * 1000)
            protection_epoch_at_check = self._storage_gc_protection_epoch
            if expires_at_ms and authorized_at_ms > int(expires_at_ms):
                return {
                    "deleted_rows": 0,
                    "cache_invalidated": False,
                    "stale_reason": "storage GC plan expired at final batch authorization",
                    "protection_reason": None,
                    "planned_protection_epoch": int(planned_protection_epoch or 0),
                    "protection_epoch": protection_epoch_at_check,
                    "protection_epoch_at_check": protection_epoch_at_check,
                    "protection_epoch_at_completion": protection_epoch_at_check,
                    "backend_delete_elapsed_ms": 0.0,
                    "guard_wait_ms": int(
                        (guard_acquired_at - guard_requested_at) * 1000
                    ),
                    "guard_hold_ms": int(
                        (time.perf_counter() - guard_acquired_at) * 1000
                    ),
                }
            planned_protected_start_ms = delete_kwargs.get("delete_before_ms")
            planned_owner_ids = delete_kwargs.get("planned_owner_ids") or ()
            protection_reason = self._storage_gc_protection_reason(
                key,
                planned_intents,
                planned_keep_rows,
                planned_protected_start_ms=planned_protected_start_ms,
                planned_owner_ids=planned_owner_ids,
            )
            if protection_reason:
                return {
                    "deleted_rows": 0,
                    "cache_invalidated": False,
                    "stale_reason": None,
                    "protection_reason": protection_reason,
                    "planned_protection_epoch": int(planned_protection_epoch or 0),
                    "protection_epoch": protection_epoch_at_check,
                    "protection_epoch_at_check": protection_epoch_at_check,
                    "protection_epoch_at_completion": protection_epoch_at_check,
                    "backend_delete_elapsed_ms": 0.0,
                    "guard_wait_ms": int(
                        (guard_acquired_at - guard_requested_at) * 1000
                    ),
                    "guard_hold_ms": int(
                        (time.perf_counter() - guard_acquired_at) * 1000
                    ),
                }
            current_floor = self.durable_protections.floor_for(key)
            execute_kwargs = dict(delete_kwargs)
            execute_kwargs.pop("planned_owner_ids", None)
            if current_floor is None:
                execute_kwargs.pop("delete_before_ms", None)
            else:
                execute_kwargs["delete_before_ms"] = int(current_floor.protected_start_ms)
            try:
                accepted = inspect.signature(delete_func).parameters
            except (TypeError, ValueError):
                accepted = {}
            if accepted and not any(
                param.kind == inspect.Parameter.VAR_KEYWORD
                for param in accepted.values()
            ):
                if "series_identity" in execute_kwargs and "series_identity" not in accepted:
                    raise ValueError("storage cannot delete an identity-qualified series")
                execute_kwargs = {
                    key_name: value
                    for key_name, value in execute_kwargs.items()
                    if key_name in accepted
                }
            delete_started_at = time.perf_counter()
            deleted = int(delete_func(**execute_kwargs) or 0)
            backend_delete_elapsed_ms = (
                time.perf_counter() - delete_started_at
            ) * 1000.0
            if deleted > 0:
                # Keep deletion and invalidation in the same ordering domain as
                # stream/lease/intent activation.  A later activation therefore
                # cannot have freshly loaded bars cleared by this GC batch.
                self.cache.invalidate(key)
            protection_epoch_at_completion = self._storage_gc_protection_epoch
            batch_limit = int(delete_kwargs.get("batch_size", 0) or 0)
            contract_error = (
                "bounded delete returned more rows than the authorized batch"
                if deleted < 0 or (batch_limit > 0 and deleted > batch_limit)
                else None
            )
            return {
                "deleted_rows": deleted,
                "cache_invalidated": deleted > 0,
                "stale_reason": None,
                "protection_reason": None,
                "planned_protection_epoch": int(planned_protection_epoch or 0),
                "protection_epoch": protection_epoch_at_completion,
                "protection_epoch_at_check": protection_epoch_at_check,
                "protection_epoch_at_completion": protection_epoch_at_completion,
                "backend_delete_elapsed_ms": backend_delete_elapsed_ms,
                "guard_wait_ms": int(
                    (guard_acquired_at - guard_requested_at) * 1000
                ),
                "guard_hold_ms": int(
                    (time.perf_counter() - guard_acquired_at) * 1000
                ),
                "contract_error": contract_error,
            }

    # ═══════════════════════════════════════════════════════════
    #  Async Context Manager
    # ═══════════════════════════════════════════════════════════

    async def __aenter__(self) -> DataManager:
        """Support ``async with DataManager() as dm:`` usage."""
        await self.start()
        return self

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        await self.shutdown()

    # ═══════════════════════════════════════════════════════════
    #  Internal
    # ═══════════════════════════════════════════════════════════

    async def _publish_history_readbacks(self, consumer):
        reset, notices = consumer.pending_readbacks()
        if reset is not None:
            self.event_bus.stream_versions.clear()
            self.event_bus.require_recovery(None, "storage_history_overrun",
                                            event_types={DataEventType.BACKFILL_COMPLETED})
            consumer.acknowledge_readback(reset)
            return
        if not notices:
            return
        targets = self.bar_aggregator.get_series_targets()
        for notice in notices:
            source = notice.key
            affected = {source: notice.bounds}
            for exchange, market, symbol, interval, identity in targets:
                if (exchange, market, symbol, identity) != (
                        source.exchange, source.market_type, source.symbol, source.identity):
                    continue
                try:
                    route = self.interval_resolver.resolve(
                        exchange=exchange, market_type=market, interval=interval,
                        purpose=IntervalPurpose.REALTIME)
                except IntervalResolutionError:
                    continue
                if interval == source.interval or route.base_interval != source.interval:
                    continue
                target = SeriesKey.create(symbol, interval, exchange=exchange, market_type=market, identity=identity)
                spec = parse_interval_spec(interval)
                affected[target] = (tuple(spec.floor_ms(bound) for bound in notice.bounds)
                                    if notice.bounds and spec and source.asset_class == "crypto"
                                    and source.session_variant == "continuous" else None)
            for key, bounds in affected.items():
                detail = {"reason": "storage_history_changed", "storage_revision": notice.revision}
                if bounds is not None:
                    detail.update(range_start_ms=bounds[0], range_end_ms=bounds[1])
                await self.event_bus.emit(DataEvent(DataEventType.BACKFILL_COMPLETED, key, detail=detail))
            consumer.acknowledge_readback(notice)

    async def _revision_loop(self):
        while True:
            consumer = self.cache.revision_consumer
            if consumer is not None:
                try:
                    await run_storage(consumer.sync)
                    await self._publish_history_readbacks(consumer)
                    await run_storage(self.shared_blocks.poll)
                    self._revision_loop_error = None
                except Exception as exc:
                    # Retain the cursor; reads refuse stale revision promises
                    # and this loop retries durable adoption without data loss.
                    self._revision_loop_error = f"{type(exc).__name__}: {exc}"
            await asyncio.sleep(0.05)

    async def _ttl_loop(self) -> None:
        """Background loop for TTL-based cache eviction."""
        interval = max(30, self._cfg.cache.ttl_seconds // 2)
        try:
            while True:
                await asyncio.sleep(interval)
                evicted = await self.cache.apply_protected(self.cache.evict_idle)
                if evicted:
                    logger.debug("TTL eviction: removed %d series", evicted)
        except asyncio.CancelledError:
            pass

    # ═══════════════════════════════════════════════════════════
    #  Data Retention Cleanup
    # ═══════════════════════════════════════════════════════════

    def update_retention_limits(
        self,
        db_limits: dict[str, int] | None = None,
        ephemeral_bars: int | None = None,
        sqlite_budget_bytes: int | None = None,
        storage_row_limits_enabled: bool | None = None,
    ) -> None:
        """Update data retention limits from frontend settings.

        Args:
            db_limits:      {"minutes": N, "hours": N, "daily": N} where 0 = unlimited.
            ephemeral_bars: In-memory 1s capacity; independent of SQLite retention.
        """
        self.retention.update_limits(
            db_limits=db_limits,
            ephemeral_bars=ephemeral_bars,
            sqlite_budget_bytes=sqlite_budget_bytes,
            storage_row_limits_enabled=storage_row_limits_enabled,
        )

    def retention_snapshot(self) -> dict:
        """Return the current data retention settings."""
        return self.retention.snapshot()
