from __future__ import annotations

import ast
import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from app import main as main_module
from app.plugin_lifecycle.script_runtime import ScriptRuntimeHost


def test_lifecycle_print_literals_are_windows_console_safe() -> None:
    backend_root = Path(__file__).resolve().parents[1]
    lifecycle_modules = (
        backend_root / "app" / "main.py",
        backend_root / "app" / "data_engine" / "runtime.py",
        backend_root / "app" / "data_engine" / "storage" / "klines_repo.py",
    )

    for module_path in lifecycle_modules:
        syntax_tree = ast.parse(module_path.read_text(encoding="utf-8"))
        for node in ast.walk(syntax_tree):
            if not (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "print"
            ):
                continue
            literal_parts = (
                part.value
                for argument in node.args
                for part in (
                    argument.values
                    if isinstance(argument, ast.JoinedStr)
                    else (argument,)
                )
                if isinstance(part, ast.Constant) and isinstance(part.value, str)
            )
            for literal_part in literal_parts:
                literal_part.encode("cp936")


class _LagMonitor:
    def __init__(self, *, interval_seconds: float) -> None:
        self.interval_seconds = interval_seconds
        self.started = False
        self.stopped = False

    def start(self) -> None:
        self.started = True

    async def stop(self) -> None:
        self.stopped = True

    def snapshot(self) -> dict[str, str]:
        return {"status": "ok"}


class _RoutingService:
    def __init__(self) -> None:
        self.start_calls = 0
        self.stop_calls = 0
        self.fail_start = False
        self.host: ScriptRuntimeHost | None = None

    async def start(self) -> None:
        self.start_calls += 1
        if self.fail_start:
            raise RuntimeError("indicator routing failed")

    async def stop(self) -> None:
        self.stop_calls += 1

    def snapshot(self) -> dict[str, Any]:
        return {
            "started": self.start_calls > 0 and not self.fail_start,
            "routes": [
                {
                    "language": "pine",
                    "mode": "sidecar",
                    "runtimeId": "candlescope.pine-compat",
                }
            ],
            "unavailable": [],
            "counts": {"sidecar": 0},
        }


def _patch_startup_dependencies(
    monkeypatch: pytest.MonkeyPatch,
    platform_root: Path,
    routing: _RoutingService | None = None,
) -> _RoutingService:
    import app.indicator.runtime_service as runtime_service_module
    from app.core import config
    from app.plugin_lifecycle import pine
    from starlette.datastructures import State

    if not hasattr(main_module, "initialize_market_storage"):
        pytest.fail("app.main was imported in LOCAL_OFFLINE mode; run startup tests with CANDLESCOPE_RUNTIME_MODE=LIVE")
    routing = routing or _RoutingService()
    # Startup binds Pine strategies to its unified runtime for the whole process and
    # shutdown leaves the binding: restore it, or later tests resolve a stopped owner.
    monkeypatch.setattr(pine, "_strategy_runtime", pine._strategy_runtime)
    monkeypatch.setattr(pine, "_strategy_required", pine._strategy_required)

    # Each startup owns a preparation journal and its lock. Never attach these
    # test owners to the application's persistent data or a preceding test.
    data_root = platform_root.parent / "runtime-data"
    monkeypatch.setattr(main_module.app, "state", State())
    monkeypatch.setattr(config, "DATA_DIR", data_root)
    monkeypatch.setattr(main_module, "KLINES_DB_PATH", data_root / "candlescope.db")
    monkeypatch.setattr(main_module, "LOCAL_DATA_DIR", data_root / "local-data")
    monkeypatch.setattr(main_module, "RUNTIME_MODE", "LIVE")
    monkeypatch.setattr(
        main_module, "BACKTEST_SETTINGS", SimpleNamespace(enabled=False)
    )
    monkeypatch.setattr(main_module, "RESEARCH_DATA_LIBRARY_ENABLED", False)

    for name in (
        "CANDLESCOPE_PLUGIN_PLATFORM_V2_ENABLED",
        "CANDLESCOPE_PLUGIN_PLATFORM_V2_TRUST",
        "CANDLESCOPE_PLUGIN_PLATFORM_V2_MANAGEMENT_ORIGINS",
        "CANDLESCOPE_PLUGIN_PLATFORM_V2_STARTUP_ALLOWLIST",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CANDLESCOPE_PLUGIN_PLATFORM_V2_ROOT", str(platform_root))
    # No inherited bundled script package or previous Pine journal: a test that
    # wants a bundled runtime sets its own descriptor after this.
    from app.plugin_lifecycle.script_bundle import SCRIPT_BUNDLES

    for spec in SCRIPT_BUNDLES.values():
        monkeypatch.delenv(spec.environment, raising=False)
    monkeypatch.setenv("CANDLESCOPE_PINE_JOURNAL", str(platform_root.parent / "no-previous-pine-journal.sqlite3"))

    monkeypatch.setattr(main_module, "EventLoopLagMonitor", _LagMonitor)
    monkeypatch.setattr(
        main_module,
        "initialize_market_storage",
        lambda **_kwargs: SimpleNamespace(to_dict=dict),
    )

    async def _init_replay_runtime() -> None:
        main_module.app.state.replay_runtime = None
        main_module.app.state.replay_service = None

    async def _init_alert_delivery() -> None:
        return None

    async def _init_data_manager() -> None:
        from app.data_engine.data_manager.core import DataManagerCore

        main_module.app.state.data_manager = None
        main_module.app.state.data_manager_core = DataManagerCore()

    monkeypatch.setattr(main_module, "_init_replay_runtime", _init_replay_runtime)

    # The managed proxy core belongs to the developer's profile: never restore or
    # launch it from a startup test.
    from app.proxy_subscriptions.refresh import refresher
    from app.proxy_subscriptions.runtime import managed

    async def _idle(*_args, **_kwargs) -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(managed, "restore", lambda: None)
    monkeypatch.setattr(managed, "supervise", _idle)
    monkeypatch.setattr(managed, "close", lambda: None)
    monkeypatch.setattr(refresher, "run", _idle)
    monkeypatch.setattr(main_module, "_init_alert_delivery", _init_alert_delivery)
    monkeypatch.setattr(main_module, "_init_data_manager", _init_data_manager)

    def bind_routing(*, host):
        routing.host = host
        return routing

    monkeypatch.setattr(
        runtime_service_module,
        "build_indicator_runtime_service_from_environment",
        bind_routing,
    )

    async def _refresh() -> dict[str, int]:
        return {"binance": 1}

    import app.exchanges.symbol_catalog as symbols_module

    monkeypatch.setattr(symbols_module, "initialize_exchange_metadata_cache", dict)
    monkeypatch.setattr(symbols_module, "refresh_exchange_metadata", _refresh)
    return routing


@pytest.mark.anyio
@pytest.mark.parametrize("rolling", [False, True])
async def test_startup_prepared_history_uses_provider_origin_and_retention_policy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, rolling: bool
) -> None:
    from app.data_engine.ingestion.models import StreamType
    from app.data_preparation.models import PreparationError
    from app.replay.catalog import ReplaySeriesIdentity

    _patch_startup_dependencies(monkeypatch, tmp_path / "plugins")
    calls = []
    identity = ReplaySeriesIdentity("binance", "spot", "QAORIGINUSDT")

    class Provider:
        async def fetch_market(self, descriptor, **kwargs):
            calls.append((descriptor, kwargs))
            return [
                SimpleNamespace(
                    exchange=identity.exchange,
                    market_type=identity.market_type,
                    symbol=identity.symbol,
                    event_type=StreamType.KLINE,
                    data={"open_time": 180_000},
                )
            ]

    policy = SimpleNamespace(
        series_key=lambda **kwargs: kwargs,
        resolve=lambda _: SimpleNamespace(
            availability=SimpleNamespace(
                rolling_retention_ms=60_000 if rolling else None,
                data_start=None,
                upstream_start=None,
            )
        ),
    )
    replay = SimpleNamespace()

    async def no_op(**_kwargs):
        pass

    async def init_replay():
        main_module.app.state.replay_service = replay
        main_module.app.state.replay_runtime = None

    async def init_data():
        from app.data_engine.data_manager.core import DataManagerCore

        main_module.app.state.data_manager_core = DataManagerCore()
        main_module.app.state.data_manager = SimpleNamespace(history_policy=policy)
        main_module.app.state.data_engine_runtime = SimpleNamespace(
            ingestion_factory=Provider(),
            backfill_coordinator=None,
            shutdown=no_op,
        )

    monkeypatch.setattr(main_module, "_init_replay_runtime", init_replay)
    monkeypatch.setattr(main_module, "_init_data_manager", init_data)
    await main_module.startup_event()
    try:
        assert main_module.app.state.data_manager_core.replay.service is replay
        resolver = replay.history_context.origin_resolver
        if rolling:
            with pytest.raises(PreparationError, match="rolling retention"):
                await resolver(identity, 3_000_000)
            assert not calls
        else:
            assert await resolver(identity, 3_000_000) == 180_000
            assert len(calls) == 1
            assert calls[0][0].symbol == identity.symbol
            assert calls[0][1] == {
                "limit": 1,
                "start_ms": 0,
                "end_ms": 3_059_999,
                "history": True,
                "defer_on_rate_limit": True,
            }
            # Wiring a provider must not turn unknown pagination into a proof.
            with pytest.raises(PreparationError, match="verified history origin"):
                await resolver(
                    ReplaySeriesIdentity("other", "spot", identity.symbol), 3_000_000
                )
            assert len(calls) == 1
    finally:
        await main_module.shutdown_event()


@pytest.mark.anyio
async def test_application_lifecycle_owns_plugin_host_and_health_summary(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    routing = _patch_startup_dependencies(monkeypatch, tmp_path / "plugins")

    await main_module.startup_event()
    try:
        assert main_module.app.state.data_preparation_service.repository.path == (
            tmp_path / "runtime-data" / "data-preparation.sqlite3"
        )
        assert routing.start_calls == 1
        assert isinstance(routing.host, ScriptRuntimeHost)
        owner = main_module.app.state.unified_plugin_runtime
        assert routing.host.runtime is owner
        assert main_module.app.state.plugin_platform_v2.marketplace.unified is owner
        assert main_module.app.state.indicator_runtime_service is routing
        health = await main_module.health_check()
        assert health["unified_plugins"] == {
            "executors_attached": True,
            "safe_mode": False,
            "errors": 0,
        }
        assert health["plugin_platform_v2"] == {
            "status": "ok",
            "enabled": True,
            "started": True,
            "installed": 0,
            "activeRecords": 0,
            "runningEntrypoints": 0,
            "subscriptions": 0,
            "jobs": 0,
            "failedPlugins": 0,
        }
        assert health["plugin_plane"]["status"] == "ok"
        assert health["indicator_runtime_routing"]["routes"] == [
            {
                "language": "pine",
                "mode": "sidecar",
                "runtimeId": "candlescope.pine-compat",
            }
        ]
        assert health["indicator_runtime_routing"]["unavailable"] == []
    finally:
        await main_module.shutdown_event()
    assert not main_module.app.state.unified_plugin_runtime.ready
    assert routing.stop_calls == 1


@pytest.mark.anyio
async def test_startup_failure_reclaims_started_plugin_host(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    routing = _patch_startup_dependencies(monkeypatch, tmp_path / "plugins")

    async def _fail_data_manager() -> None:
        raise RuntimeError("fatal data-engine configuration")

    monkeypatch.setattr(main_module, "_init_data_manager", _fail_data_manager)
    with pytest.raises(RuntimeError, match="fatal data-engine configuration"):
        await main_module.startup_event()

    assert main_module.app.state.unified_plugin_runtime.owner_lock is None
    assert routing.start_calls == 1
    assert routing.stop_calls == 1
    lag_monitor = main_module.app.state.event_loop_lag_monitor
    assert lag_monitor.stopped is True


@pytest.mark.anyio
async def test_indicator_routing_startup_failure_does_not_abort_core_runtime(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    routing = _RoutingService()
    routing.fail_start = True
    _patch_startup_dependencies(
        monkeypatch,
        tmp_path / "plugins",
        routing,
    )

    await main_module.startup_event()
    try:
        assert routing.start_calls == 1
        assert routing.stop_calls == 1
        assert main_module.app.state.indicator_runtime_service is not routing
        health = await main_module.health_check()
        assert health["status"] == "degraded"
        assert health["plugin_plane"]["status"] == "degraded"
        assert main_module.app.state.event_loop_lag_monitor.stopped is False
    finally:
        await main_module.shutdown_event()


@pytest.mark.anyio
async def test_retired_route_mode_keeps_built_in_routes_and_names_the_fix(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A routes file from the in-process runtime era is refused at startup, never rewritten."""
    import json

    import app.indicator.runtime_service as runtime_service_module
    from app.core import config
    from app.indicator.runtime_routes import BUNDLED_INDICATOR_RUNTIME_ROUTES_ENV

    real_routing = runtime_service_module.build_indicator_runtime_service_from_environment
    _patch_startup_dependencies(monkeypatch, tmp_path / "platform")
    monkeypatch.setattr(runtime_service_module, "build_indicator_runtime_service_from_environment", real_routing)
    profile = tmp_path / "profile"
    routes = profile / "plugins" / "indicator-runtime-routes.json"
    routes.parent.mkdir(parents=True)
    routes.write_text(json.dumps({"schemaVersion": 1, "routes": [
        {"language": "pine", "mode": "shadow", "runtimeId": "candlescope.pine-compat"}]}), encoding="utf-8")
    before = routes.read_bytes()
    monkeypatch.setenv("CANDLE_DATA_DIR", str(profile))
    monkeypatch.setattr(config, "_DOTENV_ADDED_VALUES", {})
    for name in ("CANDLESCOPE_INDICATOR_RUNTIME_ROUTES", BUNDLED_INDICATOR_RUNTIME_ROUTES_ENV):
        monkeypatch.delenv(name, raising=False)

    await main_module.startup_event()
    try:
        health = await main_module.health_check()
        plane = health["plugin_plane"]
        assert plane["status"] == "degraded"
        assert plane["reasonCode"] == "INDICATOR_RUNTIME_ROUTES_RETIRED_MODE"
        reason = plane["reason"]
        assert reason.startswith("the profile's indicator-runtime-routes.json")
        assert '"runtimeId"' in reason and "candlescope.pine-compat" in reason
        assert "delete the file" in reason
        assert str(tmp_path) not in json.dumps(plane)
        assert [route["language"] for route in health["indicator_runtime_routing"]["routes"]] == ["pine", "python"]
        assert {route["mode"] for route in health["indicator_runtime_routing"]["routes"]} == {"sidecar"}
    finally:
        await main_module.shutdown_event()
    assert routes.read_bytes() == before


def test_retired_route_hint_fixes_the_file_that_selected_it() -> None:
    from app.indicator.runtime_routes import IndicatorRuntimeRoutesRetiredModeError

    def reason(source: str | None) -> str:
        exc = IndicatorRuntimeRoutesRetiredModeError("retired")
        exc.source = source
        code, message = main_module._plugin_plane_issue_from_exception(exc)
        assert code == "INDICATOR_RUNTIME_ROUTES_RETIRED_MODE"
        return message

    override = reason("override")
    # Deleting the profile file would not help while the override selects another one.
    assert "named by CANDLESCOPE_INDICATOR_RUNTIME_ROUTES" in override
    # The value may come from .env, where unsetting the shell variable does nothing.
    assert "remove CANDLESCOPE_INDICATOR_RUNTIME_ROUTES from the environment and from .env" in override
    assert "indicator-runtime-routes.json" not in override and "delete" not in override
    assert '"runtimeId"' in override
    assert "reinstall CandleScope" in reason("packaged")
    assert reason(None) == reason("profile")
    assert "delete the file" in reason("profile")


@pytest.mark.anyio
async def test_invalid_bundled_script_does_not_abort_core_runtime(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    routing = _patch_startup_dependencies(monkeypatch, tmp_path / "plugins")
    descriptor = tmp_path / "invalid.json"
    descriptor.write_text("invalid manifest")
    monkeypatch.setenv("CANDLESCOPE_BUNDLED_UNIFIED_PYTHON", str(descriptor))

    await main_module.startup_event()
    try:
        assert routing.start_calls == 1
        health = await main_module.health_check()
        assert health["status"] == "degraded"
        assert health["unified_plugins"]["errors"] == 1
        assert health["unified_plugins"]["safe_mode"] is False
        assert health["plugin_plane"]["reasonCode"] == "UNIFIED_PLUGIN_STARTUP_FAILED"
    finally:
        await main_module.shutdown_event()


@pytest.mark.anyio
async def test_startup_builds_the_plugin_center_and_a_guard_of_its_own(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from app.plugin_core_v2 import CorePluginPlatform, DisabledCorePluginPlatform, PluginCenter
    from app.plugin_security_v2.management import LocalManagementGuard

    _patch_startup_dependencies(monkeypatch, tmp_path / "plugins")
    await main_module.startup_event()
    try:
        owner = main_module.app.state.plugin_platform_v2
        # ADR-PLUGIN-001 P4: no v2 installer, registry writer or supervisor.
        assert isinstance(owner, PluginCenter) and not isinstance(owner, CorePluginPlatform)
        assert isinstance(
            main_module.app.state.plugin_platform_v2_management_guard, LocalManagementGuard
        )
    finally:
        await main_module.shutdown_event()

    # Switching the retired platform off keeps unified, data-source and account
    # management behind their guard.
    monkeypatch.setenv("CANDLESCOPE_PLUGIN_PLATFORM_V2_ENABLED", "0")
    await main_module.startup_event()
    try:
        owner = main_module.app.state.plugin_platform_v2
        assert isinstance(owner, DisabledCorePluginPlatform) and not isinstance(owner, PluginCenter)
        assert isinstance(
            main_module.app.state.plugin_platform_v2_management_guard, LocalManagementGuard
        )
    finally:
        await main_module.shutdown_event()


@pytest.mark.anyio
async def test_a_plugin_center_that_cannot_be_built_keeps_the_notice_and_the_guard(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from app.plugin_lifecycle.retired_trading import RETIRED_TRADING_CODE
    from app.plugin_security_v2.management import LocalManagementGuard

    platform_root = tmp_path / "plugins"
    _patch_startup_dependencies(monkeypatch, platform_root)
    broker = platform_root / "live-broker-v1"
    broker.mkdir(parents=True)
    (broker / "broker-state-v1.json").write_text("{}", encoding="utf-8")
    # An empty marketplace-roots switch makes the center refuse to build.
    monkeypatch.setenv("CANDLESCOPE_PLUGIN_PLATFORM_V2_MARKETPLACE_ROOTS", " ")
    await main_module.startup_event()
    try:
        state = main_module.app.state
        assert state.plugin_plane["status"] == "degraded"
        notices = state.plugin_platform_v2.catalog()["platform"]["notices"]
        assert [item["code"] for item in notices] == [RETIRED_TRADING_CODE]
        assert isinstance(state.plugin_platform_v2_management_guard, LocalManagementGuard)
    finally:
        await main_module.shutdown_event()


@pytest.mark.anyio
async def test_the_retired_trading_look_never_stops_startup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.plugin_core_v2 import bootstrap

    monkeypatch.setenv("CANDLESCOPE_PLUGIN_PLATFORM_V2_PAPER_TRADING_ENABLED", "1")
    assert [item["switches"] for item in await main_module._retired_trading_notices()] == [
        ["CANDLESCOPE_PLUGIN_PLATFORM_V2_PAPER_TRADING_ENABLED"]
    ]

    def broken(*_args, **_kwargs):
        raise OSError("share went away")

    monkeypatch.setattr(bootstrap, "retired_trading_notices_from_environment", broken)
    assert await main_module._retired_trading_notices() == ()


@pytest.mark.anyio
async def test_an_unreadable_predecessor_degrades_the_plugin_plane_not_the_center(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from app.plugin_core_v2 import PluginCenter

    platform_root = tmp_path / "plugins"
    _patch_startup_dependencies(monkeypatch, platform_root)
    platform_root.mkdir(parents=True)
    (platform_root / "platform-registry-v2.json").write_text("{damaged", encoding="utf-8")
    await main_module.startup_event()
    try:
        center = main_module.app.state.plugin_platform_v2
        assert isinstance(center, PluginCenter)
        assert center.catalog()["platform"]["status"] == "degraded"
        health = await main_module.health_check()
        assert health["status"] == "degraded"
        assert health["plugin_plane"]["status"] == "degraded"
        assert [issue["code"] for issue in health["plugin_plane"]["issues"]] == [
            "PLUGIN_PREDECESSOR_UNREADABLE"
        ]
        # Repaired while the app runs: the next read clears it in /health too.
        (platform_root / "platform-registry-v2.json").unlink()
        await center.reconcile_plugin("candlescope.any")
        health = await main_module.health_check()
        assert health["plugin_plane"]["status"] == "ok"
        assert health["plugin_platform_v2"]["status"] == "ok"
    finally:
        await main_module.shutdown_event()


def test_offline_mode_logs_the_notice_without_waiting_for_the_old_folder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading

    from app.plugin_core_v2 import bootstrap

    release = threading.Event()
    seen: list[str] = []

    def hung_share(*_args, **_kwargs):
        seen.append("scanning")
        release.wait(5)  # an unreachable network folder
        raise OSError("share went away")

    monkeypatch.setattr(bootstrap, "retired_trading_notices_from_environment", hung_share)
    thread = main_module._log_retired_trading_notice_in_background()
    try:
        # The caller (offline startup) is not held up, and exit would not be either.
        assert thread.daemon and thread.is_alive()
    finally:
        release.set()
        thread.join(5)
    assert seen == ["scanning"] and not thread.is_alive()
