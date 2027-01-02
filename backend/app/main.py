"""
CandleScope backend entrypoint.

Startup sequence:
  1. Initialize SQLite storage (klines_repo).
  2. Restore the local symbol catalog snapshot.
  3. Start the script-runtime plugin plane as a capability. First-party
     Pine or plugin-host failures degrade that plane and never abort
     the process.
  4. Start the DataEngine runtime and attach its public handles to
     ``app.state`` for API/WS endpoints.
  5. Refresh exchange metadata asynchronously on a best-effort basis.
  6. Bridge the IndicatorEngine to DataManager events.
  7. Freeze the startup heap out of later full GC passes.
  8. On shutdown, stop IndicatorEngine, plugin sidecars, and DataEngine.

When DataManager fails to initialize, the application can still expose
health endpoints, but data APIs report explicit service-unavailable errors.
Script-language execution stays fail-closed: unavailable sidecars return
an explicit capability error and never silently fall back.
"""
import asyncio
import logging
import os
import sys
import threading

# ── Monkey-patch: websockets recv_messages bug ──────────────────
# websockets ≥15 initializes ``recv_messages`` in ``connection_made``,
# but if the TCP connection is reset (e.g. GFW) *before* that callback
# fires, ``connection_lost`` crashes with:
#   AttributeError: 'ClientConnection' object has no attribute 'recv_messages'
# This patch makes ``connection_lost`` safe when the connection was
# never fully established.
try:
    from websockets.asyncio.connection import Connection as _WsConnection

    _orig_connection_lost = _WsConnection.connection_lost

    def _safe_connection_lost(self, exc):
        if not hasattr(self, "recv_messages"):
            # Connection was reset before handshake; nothing to clean up.
            return
        _orig_connection_lost(self, exc)

    _WsConnection.connection_lost = _safe_connection_lost
except Exception:
    pass
# ── End monkey-patch ────────────────────────────────────────────


from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from starlette.middleware.gzip import GZipMiddleware

from app.core.config import (
    PINE_CHART_TRANSPORT,
    REPLAY_SETTINGS,
    CORS_ORIGINS,
    EVENT_LOOP_LAG_INTERVAL_SECONDS,
    GC_FREEZE_STARTUP_HEAP,
    KLINES_DB_PATH,
    LIQUIDATION_DB_PATH,
    LIQUIDATION_ROLLUP_BACKEND,
    BACKTEST_SETTINGS,
    EXTERNAL_MODEL_SETTING,
    LOCAL_DATA_DIR,
    REPLAY_AGG_TRADE_ARCHIVE_DIR,
    RESEARCH_DATA_LIBRARY_ENABLED,
    RUNTIME_MODE,
    SYMBOL_CATALOG_FOREGROUND_DWELL_SECONDS,
    SYMBOL_CATALOG_FOREGROUND_RECHECK_SECONDS,
    TRADE_FLOW_DB_PATH,
    TRADE_FLOW_ROLLUP_BACKEND,
)
from app.core.executors import executors_snapshot
from app.core.bounded_executor import ExecutorBusyError
from app.core.gc_policy import freeze_startup_heap, gc_policy_snapshot, unfreeze_startup_heap
from app.core.version import APP_VERSION
from app.core.support_diagnostics import install_support_logging, router as support_router
from app.core.runtime_metrics import EventLoopLagMonitor, ws_runtime_metrics
from app.local_data.runtime import LocalOfflineProfileMiddleware
from app.history_studies.api import router as history_studies_router
from app.api.v1.synthetic import router as synthetic_router
from app.api.v1.replay import router as replay_router
from app.api.v1.stream import replay_router as replay_stream_router

if RUNTIME_MODE == "LIVE":
    from app.api.v1.alerts import router as alerts_router
    from app.api.v1.exchanges import router as exchanges_router
    from app.api.v1.full_order_book import router as full_order_book_router
    from app.api.v1.indicators import router as indicators_router
    from app.api.v1.klines import router as klines_router
    from app.api.v1.liquidations import router as liquidations_router
    from app.api.v1.market import router as market_router
    from app.api.v1.order_book import router as order_book_router
    from app.api.v1.manual_history import router as manual_history_router
    from app.api.v1.data_preparation import router as data_preparation_router
    from app.api.v1.settings import router as settings_router
    from app.api.v1.stream import router as stream_router
    from app.api.v1.subscriptions import price_ws_router
    from app.api.v1.subscriptions import router as subscriptions_router
    from app.api.v1.symbols import router as symbols_router
    from app.api.v1.symbol_discovery import router as symbol_discovery_router
    from app.api.v1.trade_flow import router as trade_flow_router
    from app.api.v1.trading_accounts import router as trading_accounts_router
    from app.api.v1.local_data import router as local_data_router
    from app.data_engine.data_manager.capacity import build_capacity_snapshot
    from app.plugins.center import create_core_plugin_router
    from app.data_engine.storage import initialize_market_storage
    from app.readonly_accounts.api import router as readonly_accounts_router
    from app.data_sources.api import router as data_sources_router
    from app.api.v1.external_model_setting import router as external_model_setting_router
else:
    from app.api.v1.local_data import router as local_data_router

logger = logging.getLogger("candlescope")

APP_NAME = "CandleScope"
install_support_logging()
PLUGIN_PLATFORM_V2_HOST_VERSION = "0.4.0"

app = FastAPI(
    title="CandleScope API",
    description="Backend API for CandleScope",
    version=APP_VERSION,
)
app.include_router(support_router)
from app.plugins.lifecycle.api import create_unified_router
from app.plugins.lifecycle.bootstrap import prepare_unified, prepare_unified_startup, activate_unified, stop_unified
from app.plugins.lifecycle.composition import startup_factory

app.include_router(create_unified_router())


@app.exception_handler(ExecutorBusyError)
async def executor_busy_handler(request, exc):
    from fastapi.responses import JSONResponse
    return JSONResponse(status_code=503, headers={"Retry-After": "1"}, content={
        "detail": {"code": exc.code, "message": str(exc), "retryable": True},
    })

app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.add_middleware(
    GZipMiddleware,
    minimum_size=1024,
    compresslevel=5,
)
app.include_router(history_studies_router, prefix="/api/v1")
app.include_router(replay_router, prefix="/api/v1")
if RUNTIME_MODE == "LOCAL_OFFLINE":
    app.add_middleware(LocalOfflineProfileMiddleware, enabled=True)
    app.include_router(local_data_router, prefix="/api/v1")
    app.include_router(replay_stream_router, prefix="/api/v1")
else:
    app.include_router(synthetic_router, prefix="/api/v1")
    app.include_router(klines_router, prefix="/api/v1")
    app.include_router(market_router, prefix="/api/v1")
    app.include_router(trade_flow_router, prefix="/api/v1")
    app.include_router(liquidations_router, prefix="/api/v1")
    app.include_router(order_book_router, prefix="/api/v1")
    app.include_router(full_order_book_router, prefix="/api/v1")
    app.include_router(stream_router, prefix="/api/v1")
    app.include_router(indicators_router, prefix="/api/v1")
    app.include_router(alerts_router, prefix="/api/v1")
    app.include_router(settings_router, prefix="/api/v1")
    app.include_router(manual_history_router, prefix="/api/v1")
    app.include_router(data_preparation_router, prefix="/api/v1")
    app.include_router(exchanges_router, prefix="/api/v1")
    app.include_router(symbols_router, prefix="/api/v1")
    app.include_router(symbol_discovery_router, prefix="/api/v1")
    app.include_router(subscriptions_router, prefix="/api/v1")
    app.include_router(price_ws_router, prefix="/api/v1")
    app.include_router(readonly_accounts_router, prefix="/api/v1")
    app.include_router(data_sources_router, prefix="/api/v1")
    app.include_router(external_model_setting_router, prefix="/api/v1")
    app.include_router(trading_accounts_router, prefix="/api/v1")
    app.include_router(create_core_plugin_router())
    if RESEARCH_DATA_LIBRARY_ENABLED:
        app.include_router(local_data_router, prefix="/api/v1")

if BACKTEST_SETTINGS.enabled:
    from app.api.v1.backtests import router as backtests_router
    from app.api.v1.strategy_drafts import router as strategy_drafts_router
    from app.api.v1.strategy_runs import router as strategy_runs_router
    from app.api.v1.strategy_versions import router as strategy_versions_router
    from app.api.v1.strategy_references import router as strategy_references_router
    from app.api.v1.strategy_follows import router as strategy_follows_router
    from app.api.v1.strategy_experiments import router as strategy_experiments_router

    app.include_router(backtests_router, prefix="/api/v1")
    app.include_router(strategy_runs_router, prefix="/api/v1")
    app.include_router(strategy_drafts_router, prefix="/api/v1")
    app.include_router(strategy_versions_router, prefix="/api/v1")
    app.include_router(strategy_references_router, prefix="/api/v1")
    app.include_router(strategy_follows_router, prefix="/api/v1")
    app.include_router(strategy_experiments_router, prefix="/api/v1")


# ═══════════════════════════════════════════════════════════════
#  DataManager bootstrap
# ═══════════════════════════════════════════════════════════════


async def _init_alert_delivery() -> None:
    """Start durable alert delivery independently from live market data."""
    from app.alerts.facade import AlertFacade

    alert_facade = startup_factory(app, "alert-delivery", AlertFacade)()
    await alert_facade.start()
    app.state.alert_facade = alert_facade


async def _init_data_manager() -> None:
    """Create and start the DataEngine runtime."""
    from app.data_engine.runtime import (
        FullOrderBookConfigurationError,
        LiquidationConfigurationError,
        OrderBookConfigurationError,
        TradeFlowConfigurationError,
        start_data_engine,
    )
    try:
        from app.alerts.facade import AlertFacade
        from app.alerts.runtime import AlertRuntimeEngine
        from app.indicator.data_manager_bridge import bridge_indicator_engine, shutdown_indicator_engine
        from app.indicator.range_result_service import IndicatorRangeResultService
        from app.indicator.serial_owner import SerialIndicatorOwner
        from app.indicator.series_revision import SeriesRevisionRegistry
        from app.core import config

        runtime = await startup_factory(app, "data-engine", start_data_engine)()
        runtime.attach_to_app_state(app.state)

        indicator_engine = None
        try:
            revision_registry = SeriesRevisionRegistry()
            indicator_range_service = startup_factory(app, "indicator-range", IndicatorRangeResultService.from_config)(
                revision_registry=revision_registry,
            )
            # One authoritative revision registry is shared by WS events,
            # range cache entries and HTTP response metadata.
            app.state.indicator_series_revisions = revision_registry
            app.state.indicator_range_service = indicator_range_service
            indicator_engine = bridge_indicator_engine(
                runtime.data_manager,
                backfill_coordinator=runtime.backfill_coordinator,
                result_service=indicator_range_service,
                isolate_realtime=config.INDICATOR_REALTIME_ISOLATED,
                execution_mode=config.INDICATOR_REALTIME_EXECUTION,
            )
            if isinstance(indicator_engine, SerialIndicatorOwner):
                await indicator_engine.call("list_instances")
            app.state.indicator_engine = indicator_engine
            from app.data_engine.data_manager.indicator_inputs import IndicatorInputPort
            from app.indicator.numeric_queries import NumericIndicatorService
            numeric_indicators = NumericIndicatorService(IndicatorInputPort(runtime.data_manager), indicator_range_service)
            runtime.data_manager.bind_indicator_queries(numeric_indicators)
            app.state.numeric_indicator_service = numeric_indicators
            print("[startup] IndicatorEngine bridged to DataManager [ok]")
        except Exception as exc:
            if indicator_engine is not None:
                try:
                    await shutdown_indicator_engine(indicator_engine)
                except Exception:
                    logger.exception("Failed indicator startup cleanup")
            logger.warning("IndicatorEngine bridge failed: %s", exc)
            print(f"[startup] IndicatorEngine bridge failed: {exc}")

        try:
            alert_facade = getattr(app.state, "alert_facade", None)
            if not isinstance(alert_facade, AlertFacade):
                raise RuntimeError("Alert delivery facade is unavailable")
            plugin_owner = getattr(app.state, "unified_plugin_runtime", None)
            alert_runtime = AlertRuntimeEngine(
                facade=alert_facade,
                signal_reader=plugin_owner.providers.extensions.alert_read if plugin_owner else None,
                signal_lookback=plugin_owner.providers.extensions.candle_lookback if plugin_owner else None,
                data_manager=runtime.data_manager,
                backfill_coordinator=runtime.backfill_coordinator,
            )
            app.state.alert_facade = alert_facade
            app.state.alert_runtime = alert_runtime
            await alert_runtime.start()
            print("[startup] AlertRuntime bridged to DataManager [ok]")
        except Exception as exc:
            logger.warning("AlertRuntime bridge failed: %s", exc, exc_info=True)
            print(f"[startup] AlertRuntime bridge failed: {exc}")

    except (
        TradeFlowConfigurationError,
        LiquidationConfigurationError,
        OrderBookConfigurationError,
        FullOrderBookConfigurationError,
    ) as exc:
        logger.critical(
            "Advanced market-data configuration prevents safe startup: %s",
            exc,
            exc_info=True,
        )
        raise
    except Exception as exc:
        logger.error("DataManager initialization failed: %s", exc, exc_info=True)
        print(f"[startup] DataManager init failed: {exc}")
        app.state.data_manager = None


async def _init_trading_accounts() -> None:
    """Open the local trading journal and start the practice matcher.

    Best effort: a failure here never aborts startup; the HTTP adapter then
    reports the feature as unavailable.
    """
    try:
        from app.core.config import DATA_DIR
        from app.core.executors import run_storage
        from app.trading_accounts.practice_runtime import DataManagerMarket, PracticeRuntime
        from app.trading_accounts.service import TradingAccountService
        from app.trading_accounts.store import TradingStore

        store = await run_storage(TradingStore, DATA_DIR / "trading-accounts.sqlite3")
        data_manager = getattr(app.state, "data_manager", None)
        service = TradingAccountService(
            store,
            snapshot_dir=DATA_DIR / "trading-snapshots",
            market=DataManagerMarket(data_manager) if data_manager is not None else None,
        )
        app.state.trading_accounts = service
        from app.data_engine.data_manager.core import DataManagerCore
        core = getattr(app.state, "data_manager_core", None)
        if core is None:
            core = app.state.data_manager_core = DataManagerCore()
        core.bind_trading(service)
        if data_manager is not None:
            practice_runtime = PracticeRuntime(service, data_manager)
            await practice_runtime.start()
            app.state.trading_practice_runtime = practice_runtime
        print("[startup] Trading accounts ready [ok]")
    except Exception as exc:
        logger.warning("Trading accounts unavailable: %s", exc, exc_info=True)
        print(f"[startup] Trading accounts unavailable: {exc}")


async def _init_continuous_strategies() -> None:
    """Adopt one profile owner after StrategyDataManager is bound."""
    core=getattr(app.state,"data_manager_core",None)
    gate=None if core is None else getattr(core,"strategy",None)
    if gate is None:return
    try:
        if (RUNTIME_MODE=="LIVE" and gate.market_manager is not None
                and getattr(app.state,"data_manager",None) is not gate.market_manager):
            app.state.continuous_strategy_status={"available":False,"execution_enabled":False,"reason":"MARKET_UNAVAILABLE"}
            return
        app.state.continuous_strategy_status=await gate.start_continuous()
    except Exception as failure:
        app.state.continuous_strategy_status={"available":False,"execution_enabled":False,
            "error":{"code":str(getattr(failure,"code","CONTINUOUS_STARTUP_FAILED"))[:64],"message":str(failure)[:256]}}
        owner=getattr(gate,"continuous",None)
        if owner is not None and not owner.store.closed:
            # Physical ownership must remain intact; the outer startup cleanup
            # retries strategy shutdown before touching market dependencies.
            raise
        logger.warning("Continuous strategies unavailable: %s",failure,exc_info=True)


async def _start_library_replay(library):
    from dataclasses import replace
    from app.replay.local_bar_repository import LocalReplayBarRepository
    from app.replay.local_trade_repository import LocalReplayTradeRepository
    from app.replay.runtime import start_replay_runtime

    settings = replace(REPLAY_SETTINGS, replay_history_origin_uri=None,
                       replay_agg_trade_enabled=False, replay_agg_trade_origin_uri=None)
    bars = LocalReplayBarRepository(library, max_rows=settings.max_bar_dataset_rows)
    return await startup_factory(app, "replay", start_replay_runtime)(
        settings=settings, repository=bars, native_intervals=bars.native_intervals,
        raw_trade_archive=LocalReplayTradeRepository(library),
    )


async def _init_replay_runtime() -> None:
    """Start replay as an application sibling, independent of live DataEngine."""

    from app.exchanges.symbol_catalog import (
        ensure_provider_symbol_metadata,
        get_cached_symbol_metadata,
        refresh_exchange_metadata,
    )
    from app.replay.runtime import start_replay_runtime

    async def refresh_instrument_metadata(exchange: str, market_type: str, symbol: str | None = None):
        refreshed = await refresh_exchange_metadata(exchange, market_type=market_type)
        if symbol is not None:
            # Query-only providers (Twelve Data stocks) have no full catalog to refresh.
            await ensure_provider_symbol_metadata(exchange, market_type, symbol)
        return refreshed

    if sys.platform == "emscripten":
        runtime = await _start_library_replay(app.state.local_data_service)
    else:
        runtime = await startup_factory(app, "replay", start_replay_runtime)(
            instrument_metadata_resolver=get_cached_symbol_metadata,
            instrument_metadata_refresher=refresh_instrument_metadata,
        )
    app.state.replay_runtime = runtime
    app.state.replay_service = runtime.service


# ═══════════════════════════════════════════════════════════════
#  Plugin plane (capability, not a process prerequisite)
# ═══════════════════════════════════════════════════════════════


def _plugin_plane_issue_from_exception(exc: BaseException) -> tuple[str, str]:
    from app.indicator.runtime_routes import (
        IndicatorRuntimeRoutesError,
        IndicatorRuntimeRoutesRetiredModeError,
    )

    if isinstance(exc, IndicatorRuntimeRoutesRetiredModeError):
        return "INDICATOR_RUNTIME_ROUTES_RETIRED_MODE", _retired_route_hint(exc.source)
    if isinstance(exc, IndicatorRuntimeRoutesError):
        return (
            "INDICATOR_RUNTIME_ROUTES_INVALID",
            "indicator runtime routes are invalid",
        )
    return type(exc).__name__, "plugin plane failed during startup"


def _retired_route_hint(source: str | None) -> str:
    """Say which routes file to fix. Health is public to the local client: no paths."""
    from app.indicator.runtime_routes import (
        BUNDLED_INDICATOR_RUNTIME_ROUTES_ENV,
        INDICATOR_RUNTIME_ROUTES_ENV,
        ROUTE_SOURCE_OVERRIDE,
        ROUTE_SOURCE_PACKAGED,
    )

    fix = (
        'give each one "mode": "sidecar" and a "runtimeId" (candlescope.pine-compat '
        "for pine, candlescope.python-indicator for python)"
    )
    if source == ROUTE_SOURCE_OVERRIDE:
        return (
            f"the routes file named by {INDICATOR_RUNTIME_ROUTES_ENV} uses a retired "
            f"legacy or shadow route: {fix}, or remove {INDICATOR_RUNTIME_ROUTES_ENV} "
            "from the environment and from .env to use the profile's routes"
        )
    if source == ROUTE_SOURCE_PACKAGED:
        return (
            f"the packaged routes file named by {BUNDLED_INDICATOR_RUNTIME_ROUTES_ENV} "
            "uses a retired legacy or shadow route: reinstall CandleScope"
        )
    return (
        "the profile's indicator-runtime-routes.json uses a retired legacy or shadow "
        f"route: {fix}, or delete the file to use the built-in routes"
    )


def _mark_plugin_plane_degraded(*, code: str, message: str) -> None:
    current = getattr(app.state, "plugin_plane", None)
    if not isinstance(current, dict):
        current = {"status": "ok", "issues": []}
    issues = [
        item
        for item in list(current.get("issues") or [])
        if isinstance(item, dict) and item.get("code")
    ]
    if not any(item.get("code") == code for item in issues):
        issues.append({"code": code})
    app.state.plugin_plane = {
        "status": "degraded",
        "reasonCode": current.get("reasonCode") or code,
        "reason": current.get("reason") or message,
        "issues": issues[:8],
    }
    logger.warning("Plugin plane degraded (%s): %s", code, message)


def _plugin_plane_health() -> dict | None:
    """The plugin plane as /health reports it, with the plugin center's own state.

    The center stays open when the previous plugin platform cannot be read and
    clears that once a later read succeeds, so its failure is read live rather
    than recorded once at startup.
    """

    center = getattr(app.state, "plugin_platform_v2", None)
    failure = getattr(center, "failure", None)
    current = getattr(app.state, "plugin_plane", None)
    if not isinstance(current, dict):
        return None
    view = {
        key: current[key]
        for key in ("status", "reasonCode", "reason", "issues")
        if key in current
    }
    if failure is None:
        return view
    issues = [
        item for item in list(view.get("issues") or []) if item.get("code") != failure["code"]
    ]
    degraded = view.get("status") == "degraded"
    return {
        "status": "degraded",
        "reasonCode": view.get("reasonCode") if degraded else failure["code"],
        "reason": view.get("reason") if degraded else failure["message"],
        "issues": [*issues, {"code": failure["code"]}][:8],
    }


async def _retired_trading_notices() -> tuple[dict, ...]:
    """The retired-trading notice, read off the event loop (the data folder can
    be on a slow share); a failure to look leaves the notice out, never startup."""

    from app.plugins.center.bootstrap import retired_trading_notices_from_environment

    try:
        return await asyncio.to_thread(retired_trading_notices_from_environment)
    except Exception as exc:  # noqa: BLE001 -- only a look for old files
        logger.warning("[startup] retired trading notice unavailable: %s", exc)
        return ()


def _log_retired_trading_notice_in_background() -> threading.Thread:
    from app.plugins.center.bootstrap import retired_trading_notices_from_environment

    def scan() -> None:
        try:
            retired_trading_notices_from_environment()  # logs the notice itself
        except Exception as exc:  # noqa: BLE001 -- only a look for old files
            logger.warning("[startup] retired trading notice unavailable: %s", exc)

    thread = threading.Thread(target=scan, name="retired-trading-notice", daemon=True)
    thread.start()
    return thread


async def _stop_plugin_owner(owner: object | None) -> None:
    if owner is None:
        return
    stop = getattr(owner, "stop", None)
    if not callable(stop):
        return
    try:
        await stop()
    except Exception as exc:
        logger.warning("Plugin plane rollback failed: %s", exc, exc_info=True)


async def _start_plugin_plane() -> None:
    """Start script/plugin runtimes without owning core market availability."""
    from app.indicator.runtime_routes import IndicatorRuntimeRoutes
    from app.indicator.runtime_service import (
        IndicatorRuntimeService,
        build_indicator_runtime_service_from_environment,
    )
    from app.plugins.center import (
        DisabledCorePluginPlatform,
        build_management_guard_from_environment,
        build_plugin_center_from_environment,
    )
    from app.plugins.lifecycle.script_runtime import ScriptRuntimeHost

    app.state.plugin_plane = {"status": "ok", "issues": []}
    chart_runtime_host = ScriptRuntimeHost(app.state.unified_plugin_runtime)
    indicator_runtime_service: IndicatorRuntimeService | None = None
    plugin_platform_v2 = None
    plugin_platform_v2_guard = None

    try:
        indicator_runtime_service = build_indicator_runtime_service_from_environment(
            host=chart_runtime_host,
        )
        await indicator_runtime_service.start()
    except Exception as exc:
        code, message = _plugin_plane_issue_from_exception(exc)
        _mark_plugin_plane_degraded(code=code, message=message)
        await _stop_plugin_owner(indicator_runtime_service)
        indicator_runtime_service = IndicatorRuntimeService(
            IndicatorRuntimeRoutes.first_party_sidecar_default(),
            host=chart_runtime_host,
        )
        await indicator_runtime_service.start()

    # Platform v2 no longer runs (ADR-PLUGIN-001 P4): the plugin center lists what
    # it left and owns the marketplace; the management guard stands on its own.
    notices = await _retired_trading_notices()
    try:
        plugin_platform_v2 = build_plugin_center_from_environment(
            host_version=PLUGIN_PLATFORM_V2_HOST_VERSION,
            notices=notices,
        )
    except Exception as exc:
        code, message = _plugin_plane_issue_from_exception(exc)
        _mark_plugin_plane_degraded(code=code, message=message)
        plugin_platform_v2 = DisabledCorePluginPlatform(notices=notices, startup_error=exc)
    try:
        plugin_platform_v2_guard = build_management_guard_from_environment()
    except Exception as exc:
        code, message = _plugin_plane_issue_from_exception(exc)
        _mark_plugin_plane_degraded(code=code, message=message)
        plugin_platform_v2_guard = None

    if app.state.unified_plugin_runtime.errors:
        _mark_plugin_plane_degraded(
            code="UNIFIED_PLUGIN_STARTUP_FAILED",
            message="one or more unified plugins are unavailable",
        )
    app.state.indicator_runtime_service = indicator_runtime_service
    indicator_runtime_service.pine_data_manager = lambda: getattr(app.state, "data_manager", None)
    from app.indicator.pine_host import PineHostInputs
    from app.indicator.pine_alerts import PineAlerts
    indicator_runtime_service.observe_result = PineAlerts(lambda: getattr(app.state, "alert_facade", None)).observe
    pine_inputs = PineHostInputs(lambda: getattr(app.state, "data_manager", None))
    indicator_runtime_service.prepare_inputs = pine_inputs.prepare
    indicator_runtime_service.release_inputs = pine_inputs.release
    indicator_runtime_service.stop_inputs = pine_inputs.stop
    app.state.plugin_platform_v2 = plugin_platform_v2
    app.state.plugin_platform_v2_management_guard = plugin_platform_v2_guard
    plugin_plane = app.state.plugin_plane
    if plugin_plane.get("status") == "degraded":
        print("[startup] Plugin plane degraded; core market runtime will continue")


# ═══════════════════════════════════════════════════════════════
#  Application Lifecycle
# ═══════════════════════════════════════════════════════════════


@app.on_event("startup")
async def startup_event() -> None:
    try:
        # The managed proxy core is a native process: never in the browser version.
        if RUNTIME_MODE != "LOCAL_OFFLINE" and sys.platform != "emscripten":
            from app.proxy_subscriptions.runtime import managed
            from app.proxy_subscriptions.source import SubscriptionError
            try:
                await asyncio.to_thread(managed.restore)
            except SubscriptionError as exc:
                logger.warning("Subscription routes unavailable: %s", exc)
            app.state.proxy_supervisor = asyncio.create_task(managed.supervise(), name="managed-proxy-recovery")
            from app.api.v1.settings import apply_refreshed_routes
            from app.proxy_subscriptions.refresh import refresher

            async def apply_refresh(replacements):
                return await apply_refreshed_routes(app, replacements)

            app.state.proxy_refresher = asyncio.create_task(refresher.run(apply_refresh), name="proxy-subscription-refresh")
        await _startup_event_impl()
    except BaseException as failure:
        if isinstance(failure, Exception):
            from app.core.startup_failure import record as record_startup_failure
            record_startup_failure(failure)
        if RUNTIME_MODE != "LOCAL_OFFLINE":
            await _stop_managed_proxy()
        core = getattr(app.state, "data_manager_core", None)
        if core is not None:
            await core.shutdown_strategy()
        await stop_unified(app)
        raise


async def _startup_event_impl() -> None:
    """Application startup handler."""
    lag_monitor = EventLoopLagMonitor(interval_seconds=EVENT_LOOP_LAG_INTERVAL_SECONDS)
    lag_monitor.start()
    app.state.event_loop_lag_monitor = lag_monitor
    app.state.runtime_mode = RUNTIME_MODE
    if RUNTIME_MODE != "LOCAL_OFFLINE":
        prepare_unified(app)
        await prepare_unified_startup(app)

    if RUNTIME_MODE == "LOCAL_OFFLINE":
        local_runtime = None
        backtest_runtime = None
        replay_runtime = None
        from app.local_data.runtime import LocalOfflineRuntime

        try:
            local_runtime = LocalOfflineRuntime(LOCAL_DATA_DIR)
            local_runtime.start()
            app.state.local_offline_runtime = local_runtime
            app.state.local_data_service = local_runtime.service
            app.state.local_import_jobs = local_runtime.jobs
            app.state.data_manager = None
            from app.data_engine.data_manager.core import DataManagerCore
            app.state.data_manager_core = DataManagerCore()
            app.state.local_data_runtime = local_runtime.data
            prepare_unified(app)
            await prepare_unified_startup(app)
            if BACKTEST_SETTINGS.enabled:
                from app.backtest.external_provider.startup import start_runtime

                backtest_runtime = start_runtime(
                    BACKTEST_SETTINGS,
                    EXTERNAL_MODEL_SETTING,
                    extension_prepare=app.state.unified_plugin_runtime.providers.extensions.prepare,
                    local_data_service=local_runtime.service,
                    trade_archive_dir=REPLAY_AGG_TRADE_ARCHIVE_DIR,
                )
                app.state.backtest_runtime = backtest_runtime
                app.state.backtest_service = backtest_runtime.service
                app.state.data_manager_core.bind_strategy(backtest_runtime.service, backtest_runtime)
                await _init_continuous_strategies()
                logger.info(
                    "Started LOCAL_OFFLINE backtest runtime at %s",
                    BACKTEST_SETTINGS.db_path,
                )
            replay_runtime = await _start_library_replay(local_runtime.service)
            app.state.replay_runtime = replay_runtime
            app.state.replay_service = replay_runtime.service
            if replay_runtime.service is not None:
                app.state.data_manager_core.bind_replay(replay_runtime.service, replay_runtime)
        except BaseException:
            core=getattr(app.state,"data_manager_core",None)
            if core is not None:await core.shutdown_strategy()
            if replay_runtime is not None:
                await replay_runtime.shutdown()
            if backtest_runtime is not None:
                backtest_runtime.shutdown()
            if local_runtime is not None:
                local_runtime.shutdown()
            await stop_unified(app)
            await lag_monitor.stop()
            raise
        logger.info("Started LOCAL_OFFLINE runtime at %s", LOCAL_DATA_DIR)
        print("[startup] LOCAL_OFFLINE runtime [ok]")
        # Offline mode has no plugin center: the retired-trading notice only goes to
        # the log (and to the center on the next normal start). A daemon thread, so
        # an unreachable old plugin folder holds up neither offline work nor exit.
        _log_retired_trading_notice_in_background()
        await activate_unified(app)
        freeze_startup_heap(enabled=GC_FREEZE_STARTUP_HEAP)
        return

    # Parse the CCXT CA bundle off the loop before feeds open their clients.
    from app.exchanges.ccxt_ext.tls import start_shared_ssl_context_warmup

    if sys.platform != "emscripten":  # Fetch and WebSocket use the browser TLS stack.
        start_shared_ssl_context_warmup()

    # 1. Initialize registered market-storage schemas through one composition root.
    storage_bootstrap = startup_factory(app, "market-storage", initialize_market_storage)(
        klines_db_path=KLINES_DB_PATH,
        trade_flow_backend=TRADE_FLOW_ROLLUP_BACKEND,
        trade_flow_db_path=TRADE_FLOW_DB_PATH,
        liquidation_backend=LIQUIDATION_ROLLUP_BACKEND,
        liquidation_db_path=LIQUIDATION_DB_PATH,
    )
    app.state.market_storage_bootstrap = storage_bootstrap.to_dict()

    # 2. Restore the validated local symbol snapshot before the API is opened.
    # This is local disk I/O only; optional upstream catalog I/O remains
    # asynchronous so it cannot hold core readiness hostage.
    from app.exchanges.symbol_catalog import initialize_exchange_metadata_cache

    restored_catalog = initialize_exchange_metadata_cache()
    if restored_catalog:
        logger.info("Restored last-known-good symbol catalog snapshot")

    # Keys saved in Settings → Data sources, read before any provider request.
    from app.core.config import DATA_DIR
    from app.data_sources.runtime import start_data_source_credentials

    await start_data_source_credentials(app, DATA_DIR / "data-sources")

    # 3. Start script/plugin runtimes as a capability plane. A missing or
    # unsupported first-party sidecar degrades Pine; it does not abort
    # DataEngine, alerts, or builtin indicators.
    try:
        if BACKTEST_SETTINGS.enabled or RESEARCH_DATA_LIBRARY_ENABLED:
            from app.local_data.runtime import LocalDataRuntime

            data_runtime = startup_factory(app, "local-data", LocalDataRuntime)(LOCAL_DATA_DIR)
            data_runtime.start()
            app.state.local_data_runtime = data_runtime
            app.state.local_data_service = data_runtime.service
            app.state.local_import_jobs = data_runtime.jobs
        if BACKTEST_SETTINGS.enabled:
            from app.backtest.external_provider.startup import start_runtime

            data_runtime = getattr(app.state, "local_data_runtime")
            backtest_runtime = start_runtime(
                BACKTEST_SETTINGS,
                EXTERNAL_MODEL_SETTING,
                extension_prepare=app.state.unified_plugin_runtime.providers.extensions.prepare,
                start_worker=sys.platform != "emscripten",
                local_data_service=data_runtime.service,
                trade_archive_dir=REPLAY_AGG_TRADE_ARCHIVE_DIR,
            )
            app.state.backtest_runtime = backtest_runtime
            app.state.backtest_service = backtest_runtime.service
            app.state.external_model_setting = EXTERNAL_MODEL_SETTING
            logger.info(
                "Started backtest runtime at %s",
                BACKTEST_SETTINGS.db_path,
            )
        await _start_plugin_plane()
    except BaseException:
        backtest_runtime = getattr(app.state, "backtest_runtime", None)
        if backtest_runtime is not None:
            backtest_runtime.shutdown()
        data_runtime = getattr(app.state, "local_data_runtime", None)
        if data_runtime is not None:
            data_runtime.shutdown()
        await _stop_plugin_owner(getattr(app.state, "plugin_platform_v2", None))
        await _stop_plugin_owner(getattr(app.state, "indicator_runtime_service", None))
        await lag_monitor.stop()
        raise

    indicator_runtime_service = app.state.indicator_runtime_service
    plugin_platform_v2 = app.state.plugin_platform_v2

    # 4. Initialize DataManager. FastAPI does not guarantee that the shutdown
    # event runs after a startup exception, so reclaim already-started sidecars
    # before propagating a fatal DataEngine configuration failure.
    try:
        await _init_alert_delivery()
        await _init_replay_runtime()
        await _init_data_manager()
        if getattr(app.state, "replay_service", None) is not None:
            app.state.data_manager_core.bind_replay(app.state.replay_service, app.state.replay_runtime)
        if getattr(app.state, "backtest_service", None) is not None:
            app.state.data_manager_core.bind_strategy(app.state.backtest_service, app.state.backtest_runtime)
            await _init_continuous_strategies()
        from app.core.config import DATA_DIR, getenv
        from app.data_preparation.bar_adapter import BarPreparationAdapter
        from app.data_preparation.repository import PreparationRepository
        from app.data_preparation.service import PreparationService
        from app.data_preparation.storage import storage_call

        preparation = PreparationService(
            await storage_call(PreparationRepository, DATA_DIR / "data-preparation.sqlite3"),
            await storage_call(BarPreparationAdapter,
                DATA_DIR / "prepared-inputs",
                coordinator=getattr(getattr(app.state, "data_engine_runtime", None), "backfill_coordinator", None),
                replay_service=getattr(app.state, "replay_service", None),
                local_data=getattr(app.state, "local_data_service", None),
                backtest_runtime=getattr(app.state, "backtest_runtime", None),
                host_history_path=KLINES_DB_PATH,
                replay_library=getattr(app.state, "replay_library", None),
                calendar_for=getattr(getattr(app.state, "data_manager", None), "series_calendar", None),
            ),
            enabled=str(getenv("AUTO_HISTORY_PREPARATION_ENABLED", "1")).strip().lower() in {"1", "true", "yes", "on"},
        )
        app.state.data_preparation_service = preparation
        await preparation.start()
        from app.readonly_accounts.service import start_account_service
        await start_account_service(app, DATA_DIR / "readonly-accounts")
        from app.data_preparation.replay_context import ReplayHistoryContext
        from app.data_preparation.replay_origin import ReplayOriginResolver
        data_manager = getattr(app.state, "data_manager", None)
        market_runtime = getattr(app.state, "data_engine_runtime", None)
        if getattr(app.state, "replay_service", None) is not None:
            app.state.replay_service.history_context = ReplayHistoryContext(
                preparation,
                origin_resolver=ReplayOriginResolver(
                    factory=getattr(market_runtime, "ingestion_factory", None),
                    policy=getattr(data_manager, "history_policy", None),
                ),
            )
        try:
            from app.exchanges.symbol_catalog import (
                evict_exchange_metadata,
                refresh_exchange_metadata,
            )

            # Unified provider packages (ADR-PLUGIN-001 P3) refresh the symbol catalog.
            unified_runtime = getattr(app.state, "unified_plugin_runtime", None)
            if unified_runtime is not None:
                unified_runtime.providers.bind_symbol_refresher(
                    refresh_exchange_metadata,
                    evictor=evict_exchange_metadata,
                )
            marketplace = getattr(plugin_platform_v2, "marketplace", None)
            if marketplace is not None:
                marketplace.bind_unified(app.state.unified_plugin_runtime)
            await plugin_platform_v2.start()
        except Exception as exc:
            code, message = _plugin_plane_issue_from_exception(exc)
            _mark_plugin_plane_degraded(code=code, message=message)
            await _stop_plugin_owner(plugin_platform_v2)
            app.state.unified_plugin_runtime.marketplace_policy = None
            app.state.unified_plugin_runtime.retire_update_receipts = None
            from app.plugins.center import DisabledCorePluginPlatform

            plugin_platform_v2 = DisabledCorePluginPlatform(
                notices=getattr(plugin_platform_v2, "notices", ()), startup_error=exc
            )
            app.state.plugin_platform_v2 = plugin_platform_v2
            print("[startup] Plugin Platform v2 degraded; core market runtime continues")
    except BaseException:
        replay_core = getattr(app.state, "data_manager_core", None)
        if replay_core is not None:
            await replay_core.shutdown_strategy()
            replay_core.close_replay()
        alert_facade = getattr(app.state, "alert_facade", None)
        readonly_accounts = getattr(app.state, "readonly_account_service", None)
        if readonly_accounts is not None:
            core = getattr(app.state, "data_manager_core", None)
            if core is not None:
                core.close_readonly_account()
            await readonly_accounts.close()
        preparation = getattr(app.state, "data_preparation_service", None)
        if preparation is not None:
            await preparation.shutdown()
        if alert_facade is not None:
            await alert_facade.stop()
        await _stop_plugin_owner(plugin_platform_v2)
        data_runtime = getattr(app.state, "data_engine_runtime", None)
        if data_runtime is not None:
            await data_runtime.shutdown()
        replay_runtime = getattr(app.state, "replay_runtime", None)
        if replay_runtime is not None:
            await replay_runtime.shutdown()
        backtest_runtime = getattr(app.state, "backtest_runtime", None)
        if backtest_runtime is not None:
            backtest_runtime.shutdown()
        await _stop_plugin_owner(indicator_runtime_service)
        await lag_monitor.stop()
        raise

    await _init_trading_accounts()

    from app.exchanges.symbol_catalog import configure_exchange_metadata_foreground_probe

    runtime = getattr(app.state, "data_engine_runtime", None)
    configure_exchange_metadata_foreground_probe(
        (getattr(runtime, "backfill_coordinator", None),
         getattr(getattr(app.state, "replay_service", None), "training", None))
    )

    # 5. Refresh exchange symbols in the background. Product search can serve
    # its last-known-good process cache while this best-effort task is pending.
    _schedule_symbol_catalog_refresh()
    await activate_unified(app)

    # Keep the startup heap out of later full GC passes (see gc_policy).
    freeze_startup_heap(enabled=GC_FREEZE_STARTUP_HEAP)


def _schedule_symbol_catalog_refresh() -> asyncio.Task[None]:
    async def _refresh() -> None:
        try:
            from app.exchanges.symbol_catalog import refresh_exchange_metadata

            await _wait_for_catalog_foreground_quiet()
            if sys.platform == "emscripten":
                # Warm only the initial market on visitors' network connections.
                # The usual catalog API can discover more sources on demand.
                counts = await refresh_exchange_metadata("binance", market_type="spot")
            else:
                counts = await refresh_exchange_metadata()
            print(f"[startup] Exchange info loaded [ok] {counts}")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "Exchange info load failed (non-critical): %s",
                exc,
                exc_info=True,
            )
            print(f"[startup] Exchange info load failed (non-critical): {exc}")

    task = asyncio.create_task(_refresh(), name="startup:symbol-catalog-refresh")
    app.state.symbol_catalog_refresh_task = task
    return task


async def _wait_for_catalog_foreground_quiet() -> None:
    dwell = SYMBOL_CATALOG_FOREGROUND_DWELL_SECONDS
    if dwell > 0:
        await asyncio.sleep(dwell)
    runtime = getattr(app.state, "data_engine_runtime", None)
    coordinator = getattr(runtime, "backfill_coordinator", None)
    replay = getattr(getattr(app.state, "replay_service", None), "training", None)
    owners = (coordinator, replay)
    busy_probes = [getattr(owner, "has_foreground_work", None) for owner in owners]
    idle_probes = [getattr(owner, "foreground_idle_seconds", None) for owner in owners]
    busy_probes = [probe for probe in busy_probes if callable(probe)]
    idle_probes = [probe for probe in idle_probes if callable(probe)]
    if not busy_probes:
        return
    while True:
        try:
            busy = any(probe() for probe in busy_probes)
            idle_for = min((float(probe()) for probe in idle_probes), default=float("inf"))
        except Exception:
            busy = True
            idle_for = 0.0
        if not busy and idle_for >= dwell:
            return
        await asyncio.sleep(SYMBOL_CATALOG_FOREGROUND_RECHECK_SECONDS)


@app.on_event("shutdown")
async def shutdown_event() -> None:
    """Application shutdown handler."""
    # Cancelling the lifespan waiter cannot abandon databases/actors after a
    # manager has drained its own physical work. Keep the entire application
    # cleanup owned until its remaining component shutdowns finish.
    async def stop_components():
        try:
            await _shutdown_components()
        finally:
            if RUNTIME_MODE != "LOCAL_OFFLINE":
                from app.data_sources.runtime import stop_data_source_credentials

                stop_data_source_credentials(app)
                await _stop_managed_proxy()

    cleanup = asyncio.create_task(stop_components(), name="application-shutdown-components")
    try:
        await asyncio.shield(cleanup)
    except asyncio.CancelledError:
        while not cleanup.done():
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        try:
            cleanup.result()
        except BaseException:
            logger.exception("Application cleanup failed after shutdown waiter cancellation")
        raise


async def _stop_managed_proxy() -> None:
    if sys.platform == "emscripten":
        return
    from app.proxy_subscriptions.runtime import managed
    tasks = [getattr(app.state, name, None) for name in ("proxy_refresher", "proxy_supervisor")]
    for task in filter(None, tasks):
        task.cancel()
    await asyncio.gather(*filter(None, tasks), return_exceptions=True)
    await asyncio.to_thread(managed.close)


async def _shutdown_components() -> None:
    replay_core = getattr(app.state, "data_manager_core", None)
    if replay_core is not None:
        await replay_core.synthetic.close()
        await replay_core.shutdown_strategy()
        await replay_core.shutdown_replay(step_timeout=5)
    readonly_accounts = getattr(app.state, "readonly_account_service", None)
    if readonly_accounts is not None:
        core = getattr(app.state, "data_manager_core", None)
        if core is not None:
            core.close_readonly_account()
        await readonly_accounts.close()
    preparation = getattr(app.state, "data_preparation_service", None)
    if preparation is not None:
        try:
            await preparation.shutdown()
        except Exception as exc:
            logger.warning(
                "Data preparation shutdown failed; continuing remaining cleanup: %s",
                exc,
                exc_info=True,
            )
    local_runtime = getattr(app.state, "local_offline_runtime", None)
    if local_runtime is not None:
        replay_runtime = getattr(app.state, "replay_runtime", None)
        if replay_runtime is not None:
            await replay_runtime.shutdown(step_timeout=5)
        backtest_runtime = getattr(app.state, "backtest_runtime", None)
        if backtest_runtime is not None:
            backtest_runtime.shutdown()
        else:
            backtest_service = getattr(app.state, "backtest_service", None)
            if backtest_service is not None:
                backtest_service.shutdown()
        local_runtime.shutdown()
        await stop_unified(app)
        lag_monitor = getattr(app.state, "event_loop_lag_monitor", None)
        if lag_monitor is not None:
            await lag_monitor.stop()
        print("[shutdown] LOCAL_OFFLINE runtime shut down [ok]")
        unfreeze_startup_heap()
        return

    backtest_runtime = getattr(app.state, "backtest_runtime", None)
    if backtest_runtime is not None:
        backtest_runtime.shutdown()
    else:
        backtest_service = getattr(app.state, "backtest_service", None)
        if backtest_service is not None:
            backtest_service.shutdown()
    data_runtime = getattr(app.state, "local_data_runtime", None)
    if data_runtime is not None:
        data_runtime.shutdown()

    symbol_catalog_task = getattr(app.state, "symbol_catalog_refresh_task", None)
    if symbol_catalog_task is not None and not symbol_catalog_task.done():
        symbol_catalog_task.cancel()
        try:
            await symbol_catalog_task
        except asyncio.CancelledError:
            pass
    try:
        from app.exchanges.symbol_catalog import (
            cancel_exchange_metadata_refreshes,
            configure_exchange_metadata_foreground_probe,
        )

        await cancel_exchange_metadata_refreshes()
        configure_exchange_metadata_foreground_probe(None)
    except Exception as exc:
        logger.warning("Symbol catalog shutdown failed: %s", exc, exc_info=True)

    lag_monitor = getattr(app.state, "event_loop_lag_monitor", None)
    if lag_monitor is not None:
        await lag_monitor.stop()

    plugin_platform_v2 = getattr(app.state, "plugin_platform_v2", None)
    if plugin_platform_v2 is not None:
        try:
            await plugin_platform_v2.stop()
        except Exception as exc:
            logger.warning("Plugin Platform v2 shutdown error: %s", exc, exc_info=True)

    for label, owner, method in (
        ("AlertRuntime", getattr(app.state, "alert_runtime", None), "stop"),
        ("Numeric indicators", getattr(app.state, "numeric_indicator_service", None), "close"),
    ):
        if owner is not None:
            try:
                await getattr(owner, method)()
            except Exception as exc:
                logger.warning("%s shutdown error: %s", label, exc, exc_info=True)

    indicator_engine = getattr(app.state, "indicator_engine", None)
    if indicator_engine is not None:
        try:
            from app.indicator.data_manager_bridge import shutdown_indicator_engine
            await shutdown_indicator_engine(indicator_engine)
            print("[shutdown] IndicatorEngine shut down [ok]")
        except Exception as exc:
            print(f"[shutdown] IndicatorEngine shutdown error: {exc}")

    from app.indicator.history_worker import shutdown_builtin_history
    await shutdown_builtin_history()
    indicator_range_service = getattr(app.state, "indicator_range_service", None)
    if indicator_range_service is not None:
        indicator_range_service.unbind_all()
        indicator_range_service.clear()

    practice_runtime = getattr(app.state, "trading_practice_runtime", None)
    if practice_runtime is not None:
        try:
            await practice_runtime.stop()
            print("[shutdown] Practice runtime shut down [ok]")
        except Exception as exc:
            print(f"[shutdown] Practice runtime shutdown error: {exc}")
    trading_accounts = getattr(app.state, "trading_accounts", None)
    if trading_accounts is not None:
        core = getattr(app.state, "data_manager_core", None)
        if core is not None:
            await core.shutdown_trading()
        trading_accounts.store.close()

    alert_facade = getattr(app.state, "alert_facade", None)
    if alert_facade is not None:
        try:
            await alert_facade.stop()
            print("[shutdown] Alert delivery outbox shut down [ok]")
        except Exception as exc:
            print(f"[shutdown] Alert delivery outbox shutdown error: {exc}")

    indicator_runtime_service = getattr(
        app.state,
        "indicator_runtime_service",
        None,
    )
    if indicator_runtime_service is not None:
        try:
            await indicator_runtime_service.stop()
        except Exception as exc:
            logger.warning(
                "Indicator runtime routing shutdown error: %s",
                exc,
                exc_info=True,
            )

    runtime = getattr(app.state, "data_engine_runtime", None)
    if runtime is not None:
        await runtime.shutdown(step_timeout=5)
    replay_runtime = getattr(app.state, "replay_runtime", None)
    if replay_runtime is not None:
        await replay_runtime.shutdown(step_timeout=5)

    await stop_unified(app)
    unfreeze_startup_heap()
    print("[shutdown] All components shut down")


# ═══════════════════════════════════════════════════════════════
#  System Endpoints
# ═══════════════════════════════════════════════════════════════


@app.get("/", tags=["system"])
async def root() -> dict:
    dm = getattr(app.state, "data_manager", None)
    return {
        "name": "CandleScope API",
        "version": APP_VERSION,
        "status": "running",
        "runtime_mode": RUNTIME_MODE,
        "data_manager": "active" if dm is not None else "not_initialized",
    }


@app.get("/health", tags=["system"])
async def health_check() -> dict:
    dm = getattr(app.state, "data_manager", None)
    result: dict = {"status": "ok", "runtime_mode": RUNTIME_MODE, "pine_chart_transport": PINE_CHART_TRANSPORT}
    import os

    if instance_id := os.environ.get("CANDLESCOPE_DESKTOP_INSTANCE_ID"):
        result["desktop_instance_id"] = instance_id
    local_runtime = getattr(app.state, "local_offline_runtime", None)
    if local_runtime is not None:
        result["local_offline"] = local_runtime.diagnostics()
    alert_runtime = getattr(app.state, "alert_runtime", None)
    alert_facade = getattr(app.state, "alert_facade", None)
    if alert_runtime is not None:
        runtime_snapshot = alert_runtime.snapshot()
        result["alerts"] = {
            **(alert_facade.status() if alert_facade is not None else {}),
            "runtime": runtime_snapshot,
        }
        if runtime_snapshot.get("status") == "error":
            result["status"] = "degraded"
    elif alert_facade is not None:
        result["alerts"] = {
            **alert_facade.status(),
            "runtime": {"status": "unavailable", "started": False},
        }
        result["status"] = "degraded"
    plugin_plane = _plugin_plane_health()
    if plugin_plane is not None:
        result["plugin_plane"] = plugin_plane
        if plugin_plane.get("status") == "degraded":
            result["status"] = "degraded"
    plugin_platform_v2 = getattr(app.state, "plugin_platform_v2", None)
    if plugin_platform_v2 is not None:
        result["plugin_platform_v2"] = plugin_platform_v2.health_summary()
    unified = getattr(app.state, "unified_plugin_runtime", None)
    if unified is not None:
        result["unified_plugins"] = {
            "executors_attached": unified.ready,
            "safe_mode": unified.safe_mode,
            "errors": len(unified.errors),
        }
    indicator_runtime_service = getattr(
        app.state,
        "indicator_runtime_service",
        None,
    )
    if indicator_runtime_service is not None:
        routing = indicator_runtime_service.snapshot()
        result["indicator_runtime_routing"] = {
            "started": routing["started"],
            "routes": routing["routes"],
            "counts": routing["counts"],
            "unavailable": routing.get("unavailable") or [],
        }
        if result["indicator_runtime_routing"]["unavailable"]:
            result["status"] = "degraded"
    if dm is not None:
        try:
            result["data_manager"] = dm.health_snapshot()
            lag_monitor = getattr(app.state, "event_loop_lag_monitor", None)
            if lag_monitor is not None:
                result["event_loop_lag"] = lag_monitor.snapshot()
        except Exception:
            result["data_manager"] = {"status": "error"}
    else:
        result["data_manager"] = {"status": "not_initialized"}
    return result


@app.get("/debug/snapshot", tags=["system"])
async def debug_snapshot() -> dict:
    """Full diagnostic snapshot of the DataManager (dev/debug only)."""
    from app.exchanges.ccxt_ext.markets import get_shared_ccxt_market_tables

    dm = getattr(app.state, "data_manager", None)
    try:
        snapshot = (
            {"error": "DataManager not initialized"} if dm is None else dm.snapshot()
        )
        snapshot["executors"] = executors_snapshot()
        lag_monitor = getattr(app.state, "event_loop_lag_monitor", None)
        snapshot["runtime"] = {
            "event_loop_lag": lag_monitor.snapshot()
            if lag_monitor is not None
            else None,
            "websocket": ws_runtime_metrics.snapshot(),
            "gc": gc_policy_snapshot(),
            "ccxt_market_tables": get_shared_ccxt_market_tables().snapshot(),
        }
        replay_runtime = getattr(app.state, "replay_runtime", None)
        replay_service = getattr(app.state, "replay_service", None)
        if replay_runtime is not None:
            snapshot["replay"] = replay_runtime.diagnostics(redact_paths=True)
        elif replay_service is not None:
            snapshot["replay"] = replay_service.diagnostics(redact_paths=True)
        else:
            snapshot["replay"] = {
                "enabled": False,
                "available": False,
                "reason": "REPLAY_DISABLED",
                "sessions": {},
            }
        core = getattr(app.state, "data_manager_core", None)
        if core is not None and core.replay is not None:
            snapshot["replay"]["data_manager"] = core.replay.diagnostics()
        return snapshot
    except Exception as exc:
        return {"error": str(exc)}


@app.get("/debug/capacity", tags=["system"])
async def capacity_snapshot(
    include_database_hash: bool = False,
    detail_offset: int = 0,
    detail_limit: int = 20,
    event_loop_after_sequence: int | None = None,
) -> dict:
    """Return a read-only, multi-chart-oriented capacity snapshot."""

    return await build_capacity_snapshot(
        app.state,
        include_database_hash=include_database_hash,
        detail_offset=detail_offset,
        detail_limit=detail_limit,
        event_loop_after_sequence=event_loop_after_sequence,
    )
