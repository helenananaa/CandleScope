"""ADR-BACKTEST-015 P5c: run again with changed settings, from a stored run's configuration."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.v1.backtests import router
from app.backtest.errors import BacktestError
from app.backtest.runtime import BacktestRuntime
from app.backtest.strategy.builtin import BuiltinRsiWilderLongShortProvider
from app.core.config import load_backtest_settings
from app.data_engine.storage.raw_trade_archive import (
    ParquetRawAggTradeArchive,
    VerifiedRawAggTradeDay,
)
from app.local_data.service import LocalDatasetService, LocalImportOptions
from tests.test_backtest_strategy_workspace_m9 import _events, _payload, _revision, _service


def _completed(tmp_path: Path):
    service = _service(tmp_path)
    revision = _revision(service)
    payload = _payload(str(revision["revision_id"]))
    service.smoke_strategy_revision(str(revision["revision_id"]), payload, now_ms=3)
    run = service.create_run(payload, idempotency_key="origin", now_ms=4)
    service.execute_bar_run(str(run["run_id"]), events=_events(), provider=BuiltinRsiWilderLongShortProvider(), now_ms=5)
    return service, run


def test_a_derived_run_keeps_the_input_and_strategy_and_changes_only_the_given_settings(tmp_path: Path) -> None:
    service, run = _completed(tmp_path)
    derived = service.derive_run(str(run["run_id"]), overrides={
        "parameters": {"length": 3}, "taker_fee_bps": "5", "initial_balance": "20000",
    }, idempotency_key="derive-1")
    before, after = json.loads(str(run["config_json"])), json.loads(str(derived["config_json"]))
    assert derived["run_id"] != run["run_id"]
    for key in ("strategy_revision_id", "dataset_id", "data_epoch", "snapshot_hash", "start_time_ms", "end_time_ms"):
        assert after[key] == before[key], key
    assert after["parameters"] == {**before["parameters"], "length": 3}
    assert (after["taker_fee_bps"], after["initial_balance"], after["fee_source"]) == ("5", "20000", "user-defined")
    again = service.derive_run(str(run["run_id"]), overrides={"parameters": {"length": 3}, "taker_fee_bps": "5",
                                                              "initial_balance": "20000"}, idempotency_key="derive-1")
    assert again["run_id"] == derived["run_id"], "the same key is the same derived run"
    service.shutdown()


@pytest.mark.parametrize("overrides, code", [
    ({}, "IDENTITY_MUTATION"),
    ({"parameters": {"length": 2}}, "IDENTITY_MUTATION"),
    ({"dataset_id": "other"}, "SCHEMA_UNKNOWN_FIELD"),
    ({"data_epoch": "sha256:other"}, "SCHEMA_UNKNOWN_FIELD"),
    ({"snapshot_hash": "sha256:other"}, "SCHEMA_UNKNOWN_FIELD"),
    ({"parameters": {"unknown": 1}}, "SCHEMA_UNKNOWN_FIELD"),
    ({"parameters": [1]}, "SCHEMA_UNKNOWN_FIELD"),
])
def test_a_derived_run_never_changes_its_input_or_strategy(tmp_path: Path, overrides, code) -> None:
    service, run = _completed(tmp_path)
    with pytest.raises(BacktestError) as refused:
        service.derive_run(str(run["run_id"]), overrides=overrides, idempotency_key="refused")
    assert refused.value.code == code
    service.shutdown()


@pytest.mark.parametrize("verified_trades", [True, False])
def test_derive_binds_trade_snapshot_before_admission(
    tmp_path: Path, verified_trades: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    start = 1_704_067_200_000
    end = start + 4 * 60_000 - 1
    local = LocalDatasetService(tmp_path / "local")
    csv = tmp_path / "bars.csv"
    csv.write_text(
        "time,open,high,low,close,volume\n"
        + "".join(f"{start + index * 60_000},100,100,100,100,1\n" for index in range(4)),
        encoding="utf-8",
    )
    manifest = local.import_csv(
        csv, LocalImportOptions(name="derive", symbol="BTCUSDT", interval="1m", timestamp_unit="ms"),
    )
    archive_dir = tmp_path / "agg-trades"
    archive = ParquetRawAggTradeArchive(archive_dir)
    if verified_trades:
        times = [*(start + index * 30_000 for index in range(8)), end]
        market = {"exchange": "binance", "market_type": "usdm", "symbol": "BTCUSDT"}
        archive.import_verified_day(
            [
                {
                    **market,
                    "agg_trade_id": index, "first_trade_id": index, "last_trade_id": index,
                    "price": 100, "quantity": 1, "trade_time_ms": stamp,
                    "event_time_ms": stamp, "received_at_ms": stamp + 1,
                    "is_buyer_maker": False, "source": "binance_public_archive",
                }
                for index, stamp in enumerate(times, start=1)
            ],
            VerifiedRawAggTradeDay(
                **market, date=datetime.fromtimestamp(start / 1000, tz=timezone.utc).date().isoformat(),
                source_url="https://data.binance.vision/fixture.zip", source_file="fixture.zip",
                source_checksum_sha256="a" * 64, row_count=len(times), first_agg_trade_id=1,
                last_agg_trade_id=len(times), first_trade_time_ms=start, last_trade_time_ms=end,
            ),
        )
    settings = load_backtest_settings(
        {"BACKTEST_ENABLED": "1", "BACKTEST_BAR_ENABLED": "1", "BACKTEST_TRADE_TAPE_ENABLED": "1"},
        data_dir=tmp_path, klines_db_path=tmp_path / "klines.db", replay_db_path=tmp_path / "replay.db",
    )
    runtime = BacktestRuntime.start(
        settings, local_data_service=local, trade_archive_dir=archive_dir, start_worker=False,
    )
    app = FastAPI()
    app.include_router(router)
    app.state.backtest_runtime = runtime
    app.state.backtest_service = service = runtime.service
    try:
        window = {
            "dataset_id": manifest["dataset_id"], "data_epoch": manifest["data_epoch"],
            "start_time_ms": start, "end_time_ms": end, "interval": "1m",
        }
        bar = runtime.preview_snapshot(**window)
        client = TestClient(app)
        response = client.post(
            "/backtests/runs", headers={"Idempotency-Key": "bar"},
            json={
                **window, "snapshot_hash": bar["snapshot_hash"], "fidelity_mode": "BAR_APPROX",
                "strategy_revision_id": "builtin-order-command-v1", "output_mode": "ORDER_INTENT",
                "strategy_source": json.dumps(
                    {"commands": [{"sequence": 1, "action": "OPEN_LONG", "qty": "1"}]}
                ),
            },
        )
        assert response.status_code == 200, response.text
        parent = response.json()
        queued = service.repository.claim_next_queued(owner="test", now_ms=1, lease_ms=10_000)
        runtime.worker._execute(service, queued, owner="test")
        assert service.get_run(parent["run_id"])["state"] == "COMPLETED"

        url = f"/backtests/runs/{parent['run_id']}/derive"
        headers = {"Idempotency-Key": "trade"}
        body = {"overrides": {"fidelity_mode": "AGG_TRADE_EXECUTION", "source_event_kind": "AGG_TRADE"}}
        response = client.post(url, headers=headers, json=body)
        if not verified_trades:
            assert response.status_code == 400, response.text
            error = response.json()["error"]
            assert error["code"] == "DATA_QUALITY_FAILED"
            assert "verified" in error["message"]
            assert service.repository.get_run_by_idempotency("trade") is None
            return

        assert response.status_code == 200, response.text
        child = response.json()
        trade = runtime.preview_snapshot(**window, fidelity_mode="AGG_TRADE_EXECUTION")
        assert child["data_epoch"] == trade["data_epoch"] != parent["data_epoch"]
        assert child["snapshot_hash"] == trade["snapshot_hash"] != parent["snapshot_hash"]
        queued = service.repository.claim_next_queued(owner="test", now_ms=2, lease_ms=10_000)
        runtime.worker._execute(service, queued, owner="test")
        assert service.get_run(child["run_id"])["state"] == "COMPLETED"

        def unavailable_preview(**_):
            pytest.fail("an admitted derive should not need the source for an idempotent retry")

        with monkeypatch.context() as patch:
            patch.setattr(runtime, "preview_snapshot", unavailable_preview)
            retry = client.post(url, headers=headers, json=body)
        assert retry.status_code == 200, retry.text
        assert retry.json()["run_id"] == child["run_id"]

        csv.write_text(
            f"time,open,high,low,close,volume\n{end + 1},100,100,100,100,1\n", encoding="utf-8",
        )
        other_anchor = local.import_csv(
            csv, LocalImportOptions(name="later BAR coverage", symbol="BTCUSDT", interval="1m", timestamp_unit="ms"),
        )
        anchored_trade = service.create_run(
            {**json.loads(child["config_json"]), "dataset_id": other_anchor["dataset_id"]},
            idempotency_key="trade-with-later-bar-anchor",
        )
        queued = service.repository.claim_next_queued(owner="test", now_ms=3, lease_ms=10_000)
        runtime.worker._execute(service, queued, owner="test")
        assert service.get_run(anchored_trade["run_id"])["state"] == "COMPLETED"
        missing_bars = client.post(
            f"/backtests/runs/{anchored_trade['run_id']}/derive",
            headers={"Idempotency-Key": "missing-bars"},
            json={"overrides": {"fidelity_mode": "BAR_APPROX", "source_event_kind": "BAR"}},
        )
        assert missing_bars.status_code == 400, missing_bars.text
        assert missing_bars.json()["error"]["code"] == "DATA_QUALITY_FAILED"
        assert service.repository.get_run_by_idempotency("missing-bars") is None
    finally:
        runtime.shutdown()
