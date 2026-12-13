from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import anyio
import httpx
import pytest
from fastapi import FastAPI

from app.api.v1.backtests import router
from app.backtest.errors import BacktestError
from app.backtest.runtime import BacktestRuntime
from app.backtest.service import BacktestService
from app.backtest.strategy.builtin import BuiltinRsiWilderLongShortProvider
from app.core.config import load_backtest_settings
from app.local_data.service import LocalImportOptions
from app.market_dataset.snapshot import MarketEvent
from app.replay.service import ReplayService
from app.replay.storage import ReplaySQLiteStore
from app.replay.training.commands import ReplayV2Command
from app.replay.training.errors import TrainingRunError
from app.replay.training.models import (
    ReplayV2CommandType, TrainingCursor, TrainingRunMarketSelectionRequest,
)
from tests.fixtures.replay.fakes import FixtureIdentity, make_bar
from tests.fixtures.replay.service_fakes import (
    INTERVAL_MS, START_MS, SessionIdFactory, replay_repository, replay_settings,
)


def _service(tmp_path: Path, *, bridge: bool = False) -> BacktestService:
    return BacktestService.start(
        load_backtest_settings(
            {
                "BACKTEST_ENABLED": "1",
                "BACKTEST_BAR_ENABLED": "1",
                "BACKTEST_REPLAY_REVIEW_BRIDGE_ENABLED": "1" if bridge else "0",
            },
            data_dir=tmp_path,
            klines_db_path=tmp_path / "candlescope.db",
            replay_db_path=tmp_path / "replay.db",
        ),
        now_ms=1,
        enforce_registered_revisions=True,
    )


def _revision(service: BacktestService) -> dict[str, object]:
    return service.create_strategy_revision(
        {
            "name": "RSI24 research",
            "language": "BUILTIN_TEMPLATE",
            "base_revision_id": "builtin-rsi-wilder-long-short-v1",
            "source_text": "",
            "parameter_schema": [
                {"name": "length", "type": "integer", "default": 24},
                {"name": "oversold", "type": "number", "default": 30},
                {"name": "overbought", "type": "number", "default": 70},
            ],
        },
        now_ms=2,
    )


def _payload(revision_id: str) -> dict[str, object]:
    return {
        "strategy_revision_id": revision_id,
        "dataset_id": "local-rsi",
        "data_epoch": "epoch-20260815",
        "snapshot_hash": "sha256:snapshot",
        "fidelity_mode": "BAR_APPROX",
        "start_time_ms": 0,
        "end_time_ms": 3_600_000,
        "warmup_bars": 0,
        "parameters": {
            "length": 2,
            "oversold": 30,
            "overbought": 70,
            "trigger_mode": "LEVEL_TARGET_V1",
            "debug_trace": True,
        },
        "output_mode": "SIGNAL",
        "signal_trace_mode": "PAGED_V1",
        "initial_balance": "10000",
        "fixed_qty": "1",
    }


def _events() -> tuple[MarketEvent, ...]:
    closes = ["100", "90", "80", "120", "130", "70", "60"]
    return tuple(
        MarketEvent(
            sequence=i,
            event_time_ms=i * 60_000,
            role="BARS",
            payload={"open": c, "high": c, "low": c, "close": c, "volume": "1"},
        )
        for i, c in enumerate(closes, 1)
    )


def test_revision_is_immutable_copyable_archivable_and_smoke_gated(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path)
    revision = _revision(service)
    payload = _payload(str(revision["revision_id"]))
    with pytest.raises(BacktestError, match="SMOKE_REQUIRED"):
        service.create_run(payload, idempotency_key="before-smoke", now_ms=3)
    receipt = service.smoke_strategy_revision(
        str(revision["revision_id"]), payload, now_ms=4
    )
    assert receipt["schema"] == "STRATEGY_SMOKE_V1"
    with pytest.raises(BacktestError, match="selected immutable dataset snapshot"):
        service.create_run(
            {**payload, "snapshot_hash": "sha256:other-snapshot"},
            idempotency_key="wrong-snapshot",
            now_ms=4,
        )
    run = service.create_run(payload, idempotency_key="after-smoke", now_ms=5)
    assert (
        json.loads(str(run["config_json"]))["strategy_execution_revision"]
        == "builtin-rsi-wilder-long-short-v1"
    )
    copied = service.copy_strategy_revision(
        str(revision["revision_id"]), name="copy", now_ms=6
    )
    assert copied["revision_id"] != revision["revision_id"]
    service.archive_strategy_revision(str(revision["revision_id"]), now_ms=7)
    with pytest.raises(BacktestError, match="archived"):
        service.create_run({**payload}, idempotency_key="archived", now_ms=8)
    service.shutdown()


def test_paged_trace_never_enters_main_report(tmp_path: Path) -> None:
    service = _service(tmp_path)
    revision = _revision(service)
    payload = _payload(str(revision["revision_id"]))
    service.smoke_strategy_revision(str(revision["revision_id"]), payload, now_ms=3)
    run = service.create_run(payload, idempotency_key="trace", now_ms=4)
    completed = service.execute_bar_run(
        str(run["run_id"]),
        events=_events(),
        provider=BuiltinRsiWilderLongShortProvider(),
        now_ms=5,
    )
    strategy = completed["report"]["strategy"]
    assert "decisionDebugTrace" not in strategy
    assert strategy["signalTrace"]["paged"] is True
    page = service.get_signal_trace(str(run["run_id"]), limit=2)
    assert len(page["items"]) == 2 and page["nextAfter"] == 2

    clone = service.clone_run_parameter(
        str(run["run_id"]),
        parameter="length",
        value=3,
        idempotency_key="compare-clone",
    )
    service.execute_bar_run(
        str(clone["run_id"]),
        events=_events(),
        provider=BuiltinRsiWilderLongShortProvider(),
        now_ms=6,
    )
    comparison = service.compare_run_pair(str(run["run_id"]), str(clone["run_id"]))
    assert comparison["schema"] == "RUN_COMPARE_V3"
    assert comparison["directComparisonAllowed"] is False
    assert comparison["incompatibleFields"] == ["market.interval"]
    assert comparison["parameterDiff"] == {"length": {"left": 2, "right": 3}}
    assert "drawdownDaily" in comparison["left"]
    assert set(comparison["tradeDiff"]) == {"tradeCount", "netPnl", "maxDrawdown"}
    assert set(comparison["costDiff"]) == {"fees", "funding", "slippage"}
    service.shutdown()


def test_pine_diagnostics_and_bridge_fail_closed(tmp_path: Path) -> None:
    service = _service(tmp_path)
    with pytest.raises(BacktestError) as caught:
        service.create_strategy_revision(
            {
                "name": "unsafe",
                "language": "PINE_SUBSET",
                "source_text": "strategy('x')\nrequest.security('x','1m',close)",
            },
            now_ms=2,
        )
    assert caught.value.details["next_step"]
    with pytest.raises(BacktestError, match="FLAG_DISABLED"):
        service.create_review_bridge("missing", {"start_time_ms": 1, "end_time_ms": 2})
    service.shutdown()


def test_external_model_revision_only_binds_frozen_offline_artifact(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path)
    artifact = {
        "model_artifact_id": "model-1",
        "artifact_hash": "sha256:" + "a" * 64,
        "format": "REMOTE_DESCRIPTOR",
        "runtime_lock": "onnxruntime==frozen",
        "feature_schema": ["open", "high", "low", "close", "volume"],
        "recorded_expression": "close - open",
        "allow_network": False,
    }
    revision = service.create_strategy_revision(
        {
            "name": "frozen model",
            "language": "EXTERNAL_ARTIFACT_REF",
            "source_text": json.dumps(artifact),
        },
        now_ms=2,
    )
    assert revision["base_revision_id"] == "builtin-expression-model-v1"
    with pytest.raises(BacktestError, match="training"):
        service.create_strategy_revision(
            {
                "name": "unsafe model",
                "language": "EXTERNAL_ARTIFACT_REF",
                "source_text": json.dumps({**artifact, "train": True}),
            },
            now_ms=3,
        )
    service.shutdown()


def test_review_bridge_stays_blind_until_bound_training_run_ends(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path, bridge=True)
    revision = _revision(service)
    payload = _payload(str(revision["revision_id"]))
    service.smoke_strategy_revision(str(revision["revision_id"]), payload, now_ms=3)
    run = service.create_run(payload, idempotency_key="bridge", now_ms=4)
    service.execute_bar_run(
        str(run["run_id"]),
        events=_events(),
        provider=BuiltinRsiWilderLongShortProvider(),
        now_ms=5,
    )
    bridge = service.create_review_bridge(
        str(run["run_id"]), {"start_time_ms": 1, "end_time_ms": 3_600_000}, now_ms=6
    )
    bridge_id = str(bridge["bridgeId"])
    assert bridge["strategyProjection"] is None
    service.bind_review_bridge_training_run(bridge_id, "training-independent-1")
    blinded = service.get_review_bridge(bridge_id)
    assert blinded["state"] == "BLINDED" and blinded["comparison"] is None
    with pytest.raises(BacktestError, match="reach ENDED"):
        service.reveal_review_bridge(
            bridge_id,
            training_run_id="training-independent-1",
            training_state="PAUSED",
            human_results={},
            now_ms=7,
        )
    with pytest.raises(BacktestError, match="does not match"):
        service.reveal_review_bridge(
            bridge_id,
            training_run_id="forged",
            training_state="ENDED",
            human_results={},
            now_ms=7,
        )
    revealed = service.reveal_review_bridge(
        bridge_id,
        training_run_id="training-independent-1",
        training_state="ENDED",
        human_results={
            "schema_version": "replay.training-results.v1",
            "summary": {"trade_count": 0},
            "items": [],
            "returned_count": 0,
            "truncated": False,
        },
        now_ms=8,
    )
    assert revealed["state"] == "REVEALED"
    assert revealed["strategyProjection"]["report_hash"].startswith("sha256:")
    assert revealed["comparison"]["humanProjectionHash"].startswith("sha256:")
    assert (
        service.reveal_review_bridge(
            bridge_id,
            training_run_id="training-independent-1",
            training_state="ENDED",
            human_results={},
        )
        == revealed
    )
    service.shutdown()


_REVIEW_START = START_MS + 30 * INTERVAL_MS
# The UI sends the backtest's inclusive end.
_REVIEW_END = _REVIEW_START + 10 * INTERVAL_MS - 1
_REVIEW_WINDOW = {"start_time_ms": _REVIEW_START, "end_time_ms": _REVIEW_END}
_REVIEW_CRYPTO = FixtureIdentity("binance", "spot", "BTCUSDT")
_REVIEW_STOCK = FixtureIdentity("twelvedata", "stock", "AAPL:NASDAQ")


async def _completed_review_backtest(
    runtime: BacktestRuntime, client: httpx.AsyncClient, *,
    imported: bool = False, host_market: FixtureIdentity = _REVIEW_CRYPTO, **market: str,
) -> str:
    service = runtime.service
    rows = [
        {**make_bar(START_MS + i * INTERVAL_MS), "open_time_ms": START_MS + i * INTERVAL_MS}
        for i in range(64)
    ]
    if imported:
        csv = runtime.local_data.root.parent / "review.csv"
        keys = ("open_time_ms", "open", "high", "low", "close", "volume")
        csv.write_text("time,open,high,low,close,volume\n" + "\n".join(
            ",".join(str(row[key]) for key in keys) for row in rows
        ))
        manifest = runtime.local_data.import_csv(
            csv, LocalImportOptions(name="review input", symbol="BTCUSDT", interval="1m", timestamp_unit="ms"),
        )
    else:
        manifest = runtime.local_data.freeze_host_bars(
            rows, dataset_id="local-11111111111111111111111111111111", name="review input",
            exchange=host_market.exchange, market_type=host_market.market_type, symbol=host_market.symbol, interval="1m",
            chart_context_hash="sha256:fixture",
        )
    revision = _revision(service)
    exchange = "local" if imported else host_market.exchange
    payload = {
        **_payload(str(revision["revision_id"])), **_REVIEW_WINDOW,
        "exchange": exchange, "market_type": host_market.market_type, **market,
        "dataset_id": manifest["dataset_id"], "data_epoch": manifest["data_epoch"],
    }
    preview = runtime.preview_snapshot(**{key: payload[key] for key in (
        "dataset_id", "data_epoch", "start_time_ms", "end_time_ms", "exchange", "market_type",
    )}, interval=payload.get("interval"))
    payload["snapshot_hash"] = preview["snapshot_hash"]
    service.smoke_strategy_revision(str(revision["revision_id"]), payload, now_ms=3)
    response = await client.post(
        "/api/v1/backtests/runs", json=payload, headers={"Idempotency-Key": "bridge-route"},
    )
    assert response.status_code == 200, response.text
    run_id = response.json()["run_id"]
    with anyio.fail_after(8):
        while (run := service.get_run(run_id))["state"] in {"QUEUED", "PREPARING", "RUNNING", "COMPLETING"}:
            await anyio.sleep(0.02)
    assert run["state"] == "COMPLETED", run
    return run_id


@pytest.fixture
async def review_bridge_api(tmp_path: Path, anyio_backend):
    service = _service(tmp_path, bridge=True)
    runtime = BacktestRuntime(settings=service.settings, service=service, local_data_dir=tmp_path / "local-data")
    runtime.worker.start()
    repo = replay_repository()
    eth = FixtureIdentity("binance", "spot", "ETHUSDT")
    instruments = {
        _REVIEW_CRYPTO: ("BTC", "USDT"), eth: ("ETH", "USDT"), _REVIEW_STOCK: ("AAPL", "USD"),
    }
    for identity in instruments:
        repo.add_rows(identity, "1m", [make_bar(START_MS + i * INTERVAL_MS) for i in range(64)])

    def metadata(exchange, market_type, symbol):
        assets = instruments.get(FixtureIdentity(exchange, market_type, symbol))
        if assets is None:
            return None
        return {"exchange": exchange, "marketType": market_type, "symbol": symbol,
                "baseAsset": assets[0], "quoteAsset": assets[1]}

    stamp = START_MS + 65 * INTERVAL_MS
    path = tmp_path / "replay.db"
    replay = ReplayService(
        settings=replay_settings(path),
        store=ReplaySQLiteStore(path, now_ms=lambda: stamp),
        repository=repo,
        now_ms=lambda: stamp,
        training_run_id_factory=SessionIdFactory("review"),
        native_intervals=lambda _identity: ("1m",),
        instrument_metadata_resolver=metadata,
    )
    await replay.start()
    try:
        app = FastAPI()
        app.include_router(router, prefix="/api/v1")
        app.state.backtest_service = service
        app.state.backtest_runtime = runtime
        app.state.replay_service = replay
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            yield runtime, replay, client
    finally:
        await replay.shutdown(step_timeout=1.0)
        runtime.shutdown()


@pytest.mark.anyio
async def test_review_bridge_route_binds_backtest_market(review_bridge_api) -> None:
    runtime, replay, client = review_bridge_api
    run_id = await _completed_review_backtest(runtime, client, symbol="BTCUSDT", interval="5m")
    response = await client.post(f"/api/v1/backtests/runs/{run_id}/review-bridge", json=_REVIEW_WINDOW)
    body = response.json()
    assert response.status_code == 200, body
    training_run = body["trainingRun"]
    training_run_id = training_run["run_id"]
    assert training_run["state"] == "PAUSED"
    assert training_run == await replay.training.get_run(training_run_id)
    tracks = await replay.training.get_market_tracks(training_run_id)
    [track] = tracks["tracks"]
    assert (track["exchange"], track["market_type"], track["symbol"]) == ("binance", "spot", "BTCUSDT")
    assert tracks["viewer_state"]["display_interval"] == "5m"
    assert body["trainingRunId"] == training_run_id
    stored = runtime.service.get_review_bridge(body["bridgeId"])
    assert stored["trainingRunId"] == training_run_id
    assert stored["state"] == "BLINDED" and stored["strategyProjection"] is None


@pytest.mark.anyio
@pytest.mark.parametrize(
    "market", [{}, {"symbol": "ETHUSDT", "market_type": "usdm", "interval": "1m"}],
    ids=["omitted", "mismatched"],
)
async def test_review_bridge_uses_verified_dataset_market(review_bridge_api, market) -> None:
    runtime, replay, client = review_bridge_api
    run_id = await _completed_review_backtest(runtime, client, **market)
    created = await client.post(f"/api/v1/backtests/runs/{run_id}/review-bridge", json=_REVIEW_WINDOW)
    assert created.status_code == 200, created.text
    bridge_id = created.json()["bridgeId"]
    training_run = created.json()["trainingRun"]
    training_run_id = training_run["run_id"]
    tracks = await replay.training.get_market_tracks(training_run_id)
    [track] = tracks["tracks"]
    assert (track["exchange"], track["market_type"], track["symbol"]) == ("binance", "spot", "BTCUSDT")
    assert tracks["viewer_state"]["display_interval"] == "1m"
    await _review_command(replay, training_run_id, training_run["adapter_session_id"],
                          ReplayV2CommandType.ACQUIRE_CONTROLLER, {"takeover": False})
    await _end_review_training_run(replay, training_run_id, training_run["adapter_session_id"])
    revealed = await client.post(f"/api/v1/backtests/review-bridges/{bridge_id}/reveal")
    assert revealed.status_code == 200, revealed.text
    assert revealed.json()["state"] == "REVEALED"


async def _review_command(replay, training_run_id, session_id, command, payload):
    snapshot = (await replay.get_session(session_id))["snapshot"]
    return await replay.training.command(training_run_id, ReplayV2Command(
        protocol="replay.v3", run_id=training_run_id, command_id=command.value,
        client_instance_id="review-test", expected_revision=snapshot["revision"],
        expected_cursor=TrainingCursor(
            virtual_time_ms=snapshot["cursor"]["virtual_time_ms"],
            source_sequence=snapshot["cursor"]["source_sequence"], revision=snapshot["revision"],
        ),
        type=command, payload=payload,
    ))


async def _end_review_training_run(replay: ReplayService, training_run_id: str, session_id: str) -> None:
    await _review_command(replay, training_run_id, session_id, ReplayV2CommandType.END,
                          {"open_order_disposition": "expire", "position_disposition": "keep"})
    assert (await replay.training.get_run(training_run_id))["state"] == "ENDED"


@pytest.mark.anyio
@pytest.mark.parametrize("symbol, interval", [("ETHUSDT", "5m"), ("BTCUSDT", "1m")], ids=["symbol", "interval"])
async def test_review_bridge_reveal_refuses_mismatched_market(review_bridge_api, symbol, interval) -> None:
    runtime, replay, client = review_bridge_api
    service = runtime.service
    run_id = await _completed_review_backtest(runtime, client, symbol="BTCUSDT", interval="5m")
    created = await client.post(f"/api/v1/backtests/runs/{run_id}/review-bridge", json=_REVIEW_WINDOW)
    assert created.status_code == 200, created.text
    setup = await replay.training.store.get_run_setup(created.json()["trainingRunId"], require_awaiting_market=False)
    legacy = await replay.training.create_empty_run(setup)
    training_run_id = legacy["run"]["run_id"]
    catalog = await replay.training.market_catalog(training_run_id)
    selected = await replay.training.select_initial_market(training_run_id, TrainingRunMarketSelectionRequest(
        catalog_epoch=catalog["catalog_epoch"], exchange="binance", market_type="spot", symbol=symbol,
        base_interval="1m", display_interval=interval,
    ))
    await _review_command(replay, training_run_id, selected["run"]["adapter_session_id"],
                          ReplayV2CommandType.ACQUIRE_CONTROLLER, {"takeover": False})
    await _end_review_training_run(replay, training_run_id, selected["run"]["adapter_session_id"])
    bridge_id = service.create_review_bridge(run_id, _REVIEW_WINDOW)["bridgeId"]
    service.bind_review_bridge_training_run(bridge_id, training_run_id)
    response = await client.post(f"/api/v1/backtests/review-bridges/{bridge_id}/reveal")
    assert response.status_code == 400 and response.json()["error"]["code"] == "IDENTITY_MUTATION"
    stored = service.get_review_bridge(bridge_id)
    assert stored["state"] == "BLINDED" and stored["comparison"] is None


@pytest.mark.anyio
@pytest.mark.parametrize("activity", ["dormant", "opened", "primary_fill", "unfilled", "filled"])
async def test_review_bridge_reveal_checks_secondary_market_activity(review_bridge_api, activity) -> None:
    runtime, replay, client = review_bridge_api
    run_id = await _completed_review_backtest(runtime, client, symbol="BTCUSDT", interval="1m")
    created = await client.post(f"/api/v1/backtests/runs/{run_id}/review-bridge", json=_REVIEW_WINDOW)
    assert created.status_code == 200, created.text
    bridge = created.json()
    training_run_id = bridge["trainingRunId"]
    session_id = bridge["trainingRun"]["adapter_session_id"]
    await _review_command(replay, training_run_id, session_id, ReplayV2CommandType.ACQUIRE_CONTROLLER,
                          {"takeover": False})
    plan = await replay.training.market_track_plan(
        training_run_id, exchange="binance", market_type="spot", symbol="ETHUSDT", subscription_tier="NONE",
    )
    added = await _review_command(replay, training_run_id, session_id, ReplayV2CommandType.ADD_TRACK,
                                  {"plan_id": plan["plan_id"]})
    track = added["data"]["track"]
    assert track["adapter_session_id"] is None
    if activity in {"opened", "unfilled", "filled"}:
        selected = await _review_command(replay, training_run_id, session_id, ReplayV2CommandType.SELECT_TRACK, {
            "track_id": track["track_id"], "expected_viewer_revision": added["viewer_state"]["semantic_view_revision"],
        })
        session_id = selected["session_id"]
        assert session_id != bridge["trainingRun"]["adapter_session_id"]
    if activity in {"primary_fill", "unfilled", "filled"}:
        await _review_command(replay, training_run_id, session_id, ReplayV2CommandType.PLACE_ORDER, {
            "client_order_id": "review-order", "side": "BUY",
            "order_type": "LIMIT" if activity == "unfilled" else "MARKET", "quantity": "1",
            "reduce_only": False, "limit_price": "80" if activity == "unfilled" else None,
            "stop_price": None,
        })
    await _end_review_training_run(replay, training_run_id, session_id)
    for record_type, expected in (("ORDERS", activity in {"unfilled", "filled"}), ("FILLS", activity == "filled")):
        records = await replay.training.account_record_page(
            training_run_id, record_type=record_type, order_scope="ALL", track_id=track["track_id"], cursor=None, limit=1,
        )
        assert records["total_count"] == int(expected)
    if activity == "primary_fill":
        records = await replay.training.account_record_page(
            training_run_id, record_type="FILLS", order_scope="ALL", track_id=None, cursor=None, limit=1,
        )
        assert records["total_count"] == 1

    revealed = await client.post(f"/api/v1/backtests/review-bridges/{bridge['bridgeId']}/reveal")
    if activity in {"unfilled", "filled"}:
        assert revealed.status_code == 400 and revealed.json()["error"]["code"] == "IDENTITY_MUTATION"
        assert runtime.service.get_review_bridge(bridge["bridgeId"])["state"] == "BLINDED"
    else:
        assert revealed.status_code == 200, revealed.text
        assert revealed.json()["state"] == "REVEALED"


@pytest.mark.anyio
async def test_review_bridge_creates_usd_stock_training_run(review_bridge_api) -> None:
    runtime, replay, client = review_bridge_api
    run_id = await _completed_review_backtest(
        runtime, client, host_market=_REVIEW_STOCK, symbol=_REVIEW_STOCK.symbol, interval="1m",
    )
    response = await client.post(f"/api/v1/backtests/runs/{run_id}/review-bridge", json=_REVIEW_WINDOW)
    assert response.status_code == 200, response.text
    training_run = response.json()["trainingRun"]
    assert training_run["state"] == "PAUSED"
    assert training_run["settlement_asset"] == "USD"
    tracks = await replay.training.get_market_tracks(training_run["run_id"])
    [track] = tracks["tracks"]
    assert (track["exchange"], track["market_type"], track["symbol"]) == (
        _REVIEW_STOCK.exchange, _REVIEW_STOCK.market_type, _REVIEW_STOCK.symbol,
    )


@pytest.mark.anyio
async def test_review_bridge_route_refuses_imported_dataset_without_artifacts(review_bridge_api) -> None:
    runtime, replay, client = review_bridge_api
    service = runtime.service
    run_id = await _completed_review_backtest(runtime, client, imported=True, symbol="BTCUSDT", interval="1m")
    response = await client.post(f"/api/v1/backtests/runs/{run_id}/review-bridge", json=_REVIEW_WINDOW)
    assert response.status_code == 400 and response.json()["error"]["code"] == "REPLAY_TRAINING_UNAVAILABLE"
    assert (await replay.training.list_runs(
        limit=10, cursor=None, state=None, source_kind=None, compatibility=None,
    ))["items"] == []
    assert service.repository.connection.execute("SELECT COUNT(*) FROM backtest_review_bridges").fetchone()[0] == 0


@pytest.mark.anyio
@pytest.mark.parametrize("failed_cleanup", ["none", "bridge", "training", "both"])
async def test_review_bridge_route_cleans_up_binding_failure(
    review_bridge_api, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, failed_cleanup: str,
) -> None:
    runtime, replay, client = review_bridge_api
    service = runtime.service
    run_id = await _completed_review_backtest(runtime, client, symbol="BTCUSDT", interval="5m")
    attempted = []
    cleanup_attempts = []
    delete_bridge = service.repository.delete_review_bridge
    delete_training = replay.training.delete_run
    bridge_error = sqlite3.OperationalError("bridge database is locked")
    training_error = TrainingRunError("TRAINING_RUN_BUSY", "training archive is busy")

    def reject_binding(bridge_id, training_run_id):
        attempted.append((bridge_id, training_run_id))
        raise RuntimeError("review bridge TrainingRun binding is immutable")

    def cleanup_bridge(bridge_id):
        cleanup_attempts.append(("bridge", bridge_id))
        if failed_cleanup in {"bridge", "both"}:
            raise bridge_error
        delete_bridge(bridge_id)

    async def cleanup_training(training_run_id):
        cleanup_attempts.append(("training", training_run_id))
        if failed_cleanup in {"training", "both"}:
            raise training_error
        await delete_training(training_run_id)

    monkeypatch.setattr(service.repository, "bind_review_bridge_training_run", reject_binding)
    monkeypatch.setattr(service.repository, "delete_review_bridge", cleanup_bridge)
    monkeypatch.setattr(replay.training, "delete_run", cleanup_training)
    response = await client.post(f"/api/v1/backtests/runs/{run_id}/review-bridge", json=_REVIEW_WINDOW)
    assert response.status_code == 400
    assert response.json()["error"] == {
        "code": "REPLAY_TRAINING_UNAVAILABLE", "message": "TrainingRun creation failed: RuntimeError", "details": {},
    }
    [(bridge_id, training_run_id)] = attempted
    assert cleanup_attempts == [("bridge", bridge_id), ("training", training_run_id)]
    logged_errors = [record.exc_info[1] for record in caplog.records if record.exc_info]
    if failed_cleanup in {"bridge", "both"}:
        assert bridge_error in logged_errors
    else:
        assert service.repository.get_review_bridge(bridge_id) is None
    if failed_cleanup in {"training", "both"}:
        assert training_error in logged_errors
    else:
        with pytest.raises(TrainingRunError, match="does not exist"):
            await replay.training.get_run(training_run_id)
