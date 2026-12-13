"""ADR-BACKTEST-015 P5c: run again with changed settings, from a stored run's configuration."""
from __future__ import annotations

import json
from decimal import Decimal
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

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
from tests.test_backtest_contract_history_m3 import _bundle, _write_json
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


START = 1_704_067_200_000
END = START + 4 * 60_000 - 1


def _derive_env(tmp_path: Path, *, verified_trades: bool = True, contract: bool = False) -> SimpleNamespace:
    """A dataset of four 1m bars, its verified trades, and the backtest API over a runtime."""
    local = LocalDatasetService(tmp_path / "local")
    csv = tmp_path / "bars.csv"
    csv.write_text(
        "time,open,high,low,close,volume\n"
        + "".join(f"{START + index * 60_000},100,100,100,100,1\n" for index in range(4)),
        encoding="utf-8",
    )
    manifest = local.import_csv(
        csv, LocalImportOptions(name="derive", symbol="BTCUSDT", interval="1m", timestamp_unit="ms"),
    )
    if contract:
        manifest = local.import_contract_history(
            _write_json(tmp_path / "contract.json", _bundle(minutes=4)),
            dataset_id=str(manifest["dataset_id"]), data_epoch=str(manifest["data_epoch"]),
        )
    archive_dir = tmp_path / "agg-trades"
    archive = ParquetRawAggTradeArchive(archive_dir)
    if verified_trades:
        times = [*(START + index * 30_000 for index in range(8)), END]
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
                **market, date=datetime.fromtimestamp(START / 1000, tz=timezone.utc).date().isoformat(),
                source_url="https://data.binance.vision/fixture.zip", source_file="fixture.zip",
                source_checksum_sha256="a" * 64, row_count=len(times), first_agg_trade_id=1,
                last_agg_trade_id=len(times), first_trade_time_ms=START, last_trade_time_ms=END,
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
    app.state.backtest_service = runtime.service
    window = {
        "dataset_id": manifest["dataset_id"], "data_epoch": manifest["data_epoch"],
        "start_time_ms": START, "end_time_ms": END,
    }
    return SimpleNamespace(local=local, csv=csv, manifest=manifest, runtime=runtime, service=runtime.service,
                           client=TestClient(app), window=window)


ORDER_COMMANDS = {
    "strategy_revision_id": "builtin-order-command-v1", "output_mode": "ORDER_INTENT",
    "strategy_source": json.dumps({"commands": [{"sequence": 1, "action": "OPEN_LONG", "qty": "1"}]}),
}
TO_TRADES = {"overrides": {"fidelity_mode": "AGG_TRADE_EXECUTION", "source_event_kind": "AGG_TRADE"}}
TO_BARS = {"overrides": {"fidelity_mode": "BAR_APPROX", "source_event_kind": "BAR"}}


def _create(env: SimpleNamespace, key: str, values: dict) -> dict:
    response = env.client.post("/backtests/runs", headers={"Idempotency-Key": key}, json=values)
    assert response.status_code == 200, response.text
    return response.json()


def _derive(env: SimpleNamespace, run_id: str, key: str, body: dict):
    return env.client.post(f"/backtests/runs/{run_id}/derive", headers={"Idempotency-Key": key}, json=body)


@pytest.mark.parametrize("verified_trades", [True, False])
def test_derive_binds_trade_snapshot_before_admission(
    tmp_path: Path, verified_trades: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _derive_env(tmp_path, verified_trades=verified_trades)
    runtime, service, client, csv, local = env.runtime, env.service, env.client, env.csv, env.local
    start, end = START, END
    try:
        window = {**env.window, "interval": "1m"}
        bar = runtime.preview_snapshot(**window)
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


def _bar_parent(env: SimpleNamespace, key: str, **values) -> dict:
    window = {**env.window, **values.pop("window", {})}
    preview = env.runtime.preview_snapshot(**window, interval=values.get("interval"), **{
        name: values[name] for name in ("contract_data_mode", "account_model", "funding_mode") if name in values
    })
    return _create(env, key, {**window, **ORDER_COMMANDS, **values, "snapshot_hash": preview["snapshot_hash"],
                              "fidelity_mode": "BAR_APPROX"})


def test_a_rerun_on_trades_smokes_a_saved_strategy_on_its_new_snapshot(tmp_path: Path) -> None:
    env = _derive_env(tmp_path)
    try:
        revision = _revision(env.service)
        revision_id = str(revision["revision_id"])
        window = {**env.window, "interval": "1m"}
        preview = env.runtime.preview_snapshot(**window)
        parameters = {"length": 2, "oversold": 30, "overbought": 70}
        env.service.smoke_strategy_revision(revision_id, {
            **window, "snapshot_hash": preview["snapshot_hash"], "parameters": parameters,
        })
        parent = _create(env, "smoked-bar", {
            **window, "snapshot_hash": preview["snapshot_hash"], "fidelity_mode": "BAR_APPROX",
            "strategy_revision_id": revision_id, "parameters": parameters, "output_mode": "SIGNAL",
            "fixed_qty": "1",
        })
        response = _derive(env, parent["run_id"], "smoked-trade", TO_TRADES)
        assert response.status_code == 200, response.text
        child = response.json()
        assert child["snapshot_hash"] != parent["snapshot_hash"]
        smoke = env.service.repository.strategy_smoke_for_snapshot(
            revision_id, str(child["dataset_id"]), str(child["snapshot_hash"]))
        assert smoke is not None, "the rerun smoked its strategy on the trade snapshot"
        assert (smoke["start_time_ms"], smoke["end_time_ms"]) == (START, END)
        again = _derive(env, child["run_id"], "smoked-bar-again", TO_BARS)
        assert again.status_code == 200, again.text
        assert again.json()["snapshot_hash"] == parent["snapshot_hash"], "back on bars reuses the first smoke"
    finally:
        env.runtime.shutdown()


def test_a_rerun_on_bars_keeps_the_trade_run_s_decision_cadence(tmp_path: Path) -> None:
    env = _derive_env(tmp_path)
    try:
        window = {**env.window, "interval": "1m"}
        trade = env.runtime.preview_snapshot(**window, fidelity_mode="AGG_TRADE_EXECUTION")
        parent = _create(env, "trade-2m", {
            **window, **ORDER_COMMANDS, "snapshot_hash": trade["snapshot_hash"], "data_epoch": trade["data_epoch"],
            "fidelity_mode": "AGG_TRADE_EXECUTION", "source_event_kind": "AGG_TRADE", "signal_interval": "2m",
        })
        response = _derive(env, parent["run_id"], "bars-2m", TO_BARS)
        assert response.status_code == 200, response.text
        child = response.json()
        config = json.loads(child["config_json"])
        assert config["interval"] == "2m", "a BAR rerun decides on the parent's 2m signal bars"
        assert not {"signal_clock", "signal_interval", "execution_clock", "bar_builder"} & set(config)
        bars = env.runtime.preview_snapshot(**{**window, "interval": "2m"})
        assert child["snapshot_hash"] == bars["snapshot_hash"]
        for now_ms in (1, 2):  # the parent, then its rerun
            queued = env.service.repository.claim_next_queued(owner="test", now_ms=now_ms, lease_ms=10_000)
            env.runtime.worker._execute(env.service, queued, owner="test")
        assert env.service.get_run(parent["run_id"])["state"] == "COMPLETED"
        assert env.service.get_run(child["run_id"])["state"] == "COMPLETED"

        back = _derive(env, child["run_id"], "trades-2m", TO_TRADES)
        assert back.status_code == 200, back.text
        assert json.loads(back.json()["config_json"])["signal_interval"] == "2m"
    finally:
        env.runtime.shutdown()


def test_a_rerun_on_trades_keeps_the_bar_run_s_decision_cadence(tmp_path: Path) -> None:
    env = _derive_env(tmp_path)
    try:
        parent = _bar_parent(env, "bars-default")  # no interval: the dataset's own 1m bars
        response = _derive(env, parent["run_id"], "trades-default", TO_TRADES)
        assert response.status_code == 200, response.text
        child = response.json()
        assert json.loads(child["config_json"])["signal_interval"] == "1m"
        queued = env.service.repository.claim_next_queued(owner="test", now_ms=1, lease_ms=10_000)
        assert queued["run_id"] == parent["run_id"]
        env.runtime.worker._execute(env.service, queued, owner="test")
        queued = env.service.repository.claim_next_queued(owner="test", now_ms=2, lease_ms=10_000)
        env.runtime.worker._execute(env.service, queued, owner="test")
        assert env.service.get_run(child["run_id"])["state"] == "COMPLETED"
    finally:
        env.runtime.shutdown()


CONTRACT = {"contract_data_mode": "HISTORICAL_CONTRACT_V1", "account_model": "LINEAR_PERP_ONE_WAY_V2",
            "funding_mode": "OFF"}


def _new_contract_revision(env: SimpleNamespace, tmp_path: Path) -> dict:
    bundle = _bundle(minutes=4)
    for record in bundle["roles"]["MARK_INDEX"]["records"]:
        record["mark_price"] = str(Decimal(record["mark_price"]) + 1)
    return env.local.import_contract_history(
        _write_json(tmp_path / "contract-2.json", bundle),
        dataset_id=str(env.manifest["dataset_id"]), data_epoch=str(env.manifest["data_epoch"]),
    )


def test_a_rerun_on_trades_keeps_the_bar_run_s_contract_data_or_refuses(tmp_path: Path) -> None:
    env = _derive_env(tmp_path, contract=True)
    try:
        parent = _bar_parent(env, "contract-bars", interval="1m", **CONTRACT)
        same = _derive(env, parent["run_id"], "same-contract", TO_TRADES)
        assert same.status_code == 200, same.text

        _new_contract_revision(env, tmp_path)
        drifted = _derive(env, parent["run_id"], "newer-contract", TO_TRADES)
        assert drifted.status_code == 400, drifted.text
        error = drifted.json()["error"]
        assert error["code"] == "DATA_SNAPSHOT_MISMATCH"
        assert "contract data" in error["message"]
        assert env.service.repository.get_run_by_idempotency("newer-contract") is None

        env.local.activate_revision(
            str(env.manifest["dataset_id"]), data_epoch=str(parent["data_epoch"]),
            expected_current_epoch=str(env.local.get_manifest(str(env.manifest["dataset_id"]))["data_epoch"]),
        )
        restored = _derive(env, parent["run_id"], "restored-contract", TO_TRADES)
        assert restored.status_code == 200, restored.text
        assert restored.json()["snapshot_hash"] == same.json()["snapshot_hash"]
    finally:
        env.runtime.shutdown()


def test_a_rerun_on_bars_keeps_the_trade_run_s_contract_data_or_refuses(tmp_path: Path) -> None:
    env = _derive_env(tmp_path, contract=True)
    try:
        window = {**env.window, "interval": "1m"}
        trade = env.runtime.preview_snapshot(**window, **CONTRACT, fidelity_mode="AGG_TRADE_EXECUTION")
        parent = _create(env, "contract-trades", {
            **window, **ORDER_COMMANDS, **CONTRACT, "snapshot_hash": trade["snapshot_hash"], "data_epoch": trade["data_epoch"],
            "fidelity_mode": "AGG_TRADE_EXECUTION", "source_event_kind": "AGG_TRADE",
        })
        same = _derive(env, parent["run_id"], "same-contract", TO_BARS)
        assert same.status_code == 200, same.text
        assert same.json()["data_epoch"] == env.manifest["data_epoch"]

        _new_contract_revision(env, tmp_path)
        drifted = _derive(env, parent["run_id"], "newer-contract", TO_BARS)
        assert drifted.status_code == 400, drifted.text
        assert drifted.json()["error"]["code"] == "DATA_SNAPSHOT_MISMATCH"
        assert env.service.repository.get_run_by_idempotency("newer-contract") is None
    finally:
        env.runtime.shutdown()


def test_a_rerun_of_an_external_model_on_another_snapshot_is_refused_not_left_to_smoke(tmp_path: Path) -> None:
    from tests.test_external_provider_control import revision as external_revision
    from tests.test_external_provider_control import service as external_service

    owner = external_service(tmp_path)
    try:
        selected = external_revision(owner)
        parent = {"strategy_revision_id": selected["revision_id"], "dataset_id": "local_one",
                  "data_epoch": "sha256:bars", "snapshot_hash": "sha256:bars-snapshot", "fidelity_mode": "BAR_APPROX",
                  "start_time_ms": 0, "end_time_ms": 1000, "parameters": {}}
        owner._smoke_rerun({**parent, "fidelity_mode": "AGG_TRADE_EXECUTION"}, parent=parent)  # same snapshot
        with pytest.raises(BacktestError) as refused:
            owner._smoke_rerun({**parent, "fidelity_mode": "AGG_TRADE_EXECUTION", "data_epoch": "sha256:trades",
                                "snapshot_hash": "sha256:trades-snapshot"}, parent=parent)
        assert refused.value.code == "IDENTITY_MUTATION"
        assert "create a connection for this data" in str(refused.value)
        assert owner.repository.strategy_smoke_for_snapshot(
            selected["revision_id"], "local_one", "sha256:trades-snapshot") is None
    finally:
        owner.shutdown()


def test_a_bar_rerun_is_refused_when_the_trade_window_ends_inside_a_bar(tmp_path: Path) -> None:
    env = _derive_env(tmp_path)
    try:
        window = {**env.window, "end_time_ms": START + 210_000 - 1, "interval": "1m"}  # ends at 00:03:30
        trade = env.runtime.preview_snapshot(**window, fidelity_mode="AGG_TRADE_EXECUTION")
        parent = _create(env, "trade-mid-bar", {
            **window, **ORDER_COMMANDS, "snapshot_hash": trade["snapshot_hash"], "data_epoch": trade["data_epoch"],
            "fidelity_mode": "AGG_TRADE_EXECUTION", "source_event_kind": "AGG_TRADE",
        })
        response = _derive(env, parent["run_id"], "bars-mid-bar", TO_BARS)
        assert response.status_code == 400, response.text
        error = response.json()["error"]
        assert error["code"] == "DATA_QUALITY_FAILED"
        assert "inside a bar" in error["message"]
        assert env.service.repository.get_run_by_idempotency("bars-mid-bar") is None
    finally:
        env.runtime.shutdown()


def test_a_book_rerun_previews_its_bars_at_the_signal_interval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _derive_env(tmp_path)
    try:
        previews = []

        class Previewed(Exception):
            pass

        def preview(**values):
            previews.append(values)
            raise Previewed

        monkeypatch.setattr(env.runtime, "preview_snapshot", preview)
        parent = {**env.window, "interval": "1m", "signal_interval": "5m", "fidelity_mode": "AGG_TRADE_EXECUTION"}
        with pytest.raises(Previewed):
            env.runtime.bind_derived_run(
                {**parent, "fidelity_mode": "BOOK_DEPTH", "execution_data": {"frozen": True}},
                parent=parent,
            )
        assert previews[0]["interval"] == "5m", "the worker's chart_book.freeze() opens 5m bars"
    finally:
        env.runtime.shutdown()


def test_a_book_rerun_of_a_trade_run_starting_inside_a_bar_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _derive_env(tmp_path)
    try:
        def preview(**values):  # the 00:00 bar the book freeze validates the prints against
            return {"snapshot_hash": "sha256:book", "data_epoch": values["data_epoch"], "market_row_count": 4,
                    "coverage_start_ms": START, "coverage_end_ms": END, "quality": {},
                    "fidelity_capabilities": [values["fidelity_mode"]]}

        monkeypatch.setattr(env.runtime, "preview_snapshot", preview)
        parent = {**env.window, "start_time_ms": START + 30_000, "interval": "1m",
                  "fidelity_mode": "AGG_TRADE_EXECUTION"}
        with pytest.raises(BacktestError) as refused:
            env.runtime.bind_derived_run(
                {**parent, "fidelity_mode": "BOOK_DEPTH", "execution_data": {"frozen": True}}, parent=parent,
            )
        assert refused.value.code == "DATA_QUALITY_FAILED"
        assert "inside a bar" in str(refused.value)
    finally:
        env.runtime.shutdown()


def test_a_rerun_refuses_contract_data_imported_while_it_was_bound(tmp_path: Path) -> None:
    env = _derive_env(tmp_path, contract=True)
    try:
        window = {**env.window, "interval": "1m"}
        trade = env.runtime.preview_snapshot(**window, **CONTRACT, fidelity_mode="AGG_TRADE_EXECUTION")
        parent = _create(env, "contract-trades", {
            **window, **ORDER_COMMANDS, **CONTRACT, "snapshot_hash": trade["snapshot_hash"],
            "data_epoch": trade["data_epoch"], "fidelity_mode": "AGG_TRADE_EXECUTION", "source_event_kind": "AGG_TRADE",
        })
        original = env.runtime._preview_run
        imported = []

        def preview_run(values, **options):
            preview = original(values, **options)
            if not imported:  # another import lands between the parent's check and the child's preview
                imported.append(_new_contract_revision(env, tmp_path))
            return preview

        env.runtime._preview_run = preview_run
        response = _derive(env, parent["run_id"], "raced-contract",
                           {"overrides": {"funding_mode": "HISTORICAL_REQUIRED"}})
        assert imported, "the parent's contract data was checked"
        assert response.status_code == 400, response.text
        assert response.json()["error"]["code"] == "DATA_SNAPSHOT_MISMATCH"
        assert env.service.repository.get_run_by_idempotency("raced-contract") is None
    finally:
        env.runtime.shutdown()


def test_a_bar_rerun_is_refused_when_the_bars_start_after_the_trade_window(tmp_path: Path) -> None:
    env = _derive_env(tmp_path)
    try:
        env.csv.write_text(
            "time,open,high,low,close,volume\n"
            + "".join(f"{START + index * 60_000},100,100,100,100,1\n" for index in (2, 3)),
            encoding="utf-8",
        )
        later = env.local.import_csv(
            env.csv, LocalImportOptions(name="bars from 00:02", symbol="BTCUSDT", interval="1m", timestamp_unit="ms"),
        )
        window = {**env.window, "dataset_id": later["dataset_id"], "interval": "1m"}
        trade = env.runtime.preview_snapshot(**{**window, "data_epoch": later["data_epoch"]},
                                             fidelity_mode="AGG_TRADE_EXECUTION")
        parent = _create(env, "trade-full-window", {
            **window, **ORDER_COMMANDS, "snapshot_hash": trade["snapshot_hash"], "data_epoch": trade["data_epoch"],
            "fidelity_mode": "AGG_TRADE_EXECUTION", "source_event_kind": "AGG_TRADE",
        })
        response = _derive(env, parent["run_id"], "bars-from-two", TO_BARS)
        assert response.status_code == 400, response.text
        assert "whole bars" in response.json()["error"]["message"]
        assert env.service.repository.get_run_by_idempotency("bars-from-two") is None
    finally:
        env.runtime.shutdown()


def test_a_book_rerun_previews_the_canonical_signal_interval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _derive_env(tmp_path)
    try:
        previews = []

        class Previewed(Exception):
            pass

        def preview(**values):
            previews.append(values)
            raise Previewed

        monkeypatch.setattr(env.runtime, "preview_snapshot", preview)
        parent = {**env.window, "interval": "60s", "fidelity_mode": "BAR_APPROX"}
        with pytest.raises(Previewed):
            env.runtime.bind_derived_run(
                {**parent, "fidelity_mode": "BOOK_DEPTH", "execution_data": {"frozen": True}}, parent=parent,
            )
        assert previews[0]["interval"] == "1m", "admission stores the canonical signal interval"
    finally:
        env.runtime.shutdown()


def test_a_trade_rerun_is_refused_when_the_bar_window_starts_inside_a_bar(tmp_path: Path) -> None:
    env = _derive_env(tmp_path)
    try:
        # The BAR run reads the whole 00:00 bar; trades from 00:00:30 would build it without its first half.
        parent = _bar_parent(env, "bars-mid-bar", interval="1m", window={"start_time_ms": START + 30_000})
        response = _derive(env, parent["run_id"], "trades-mid-bar", TO_TRADES)
        assert response.status_code == 400, response.text
        assert "whole bars" in response.json()["error"]["message"]
        assert env.service.repository.get_run_by_idempotency("trades-mid-bar") is None
    finally:
        env.runtime.shutdown()


def test_a_bar_rerun_changes_its_funding_role_on_its_own_dataset_revision(tmp_path: Path) -> None:
    env = _derive_env(tmp_path, contract=True)
    try:
        parent = _bar_parent(env, "bars-no-funding", interval="1m", **CONTRACT)
        _new_contract_revision(env, tmp_path)  # another revision becomes current
        response = _derive(env, parent["run_id"], "bars-funding",
                           {"overrides": {"funding_mode": "HISTORICAL_REQUIRED"}})
        assert response.status_code == 200, response.text
        child = response.json()
        assert child["data_epoch"] == parent["data_epoch"], "the rerun keeps the parent's prices and contract data"
        queued = env.service.repository.claim_next_queued(owner="test", now_ms=1, lease_ms=10_000)
        env.runtime.worker._execute(env.service, queued, owner="test")
        queued = env.service.repository.claim_next_queued(owner="test", now_ms=2, lease_ms=10_000)
        assert queued["run_id"] == child["run_id"]
        env.runtime.worker._execute(env.service, queued, owner="test")
        assert env.service.get_run(child["run_id"])["state"] == "COMPLETED"
    finally:
        env.runtime.shutdown()


def test_a_trade_rerun_reads_trades_at_the_bar_run_s_default_interval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _derive_env(tmp_path)
    try:
        previews = []

        class Previewed(Exception):
            pass

        def preview(**values):
            previews.append(values)
            raise Previewed

        monkeypatch.setattr(env.runtime, "preview_snapshot", preview)
        parent = {**env.window, "fidelity_mode": "BAR_APPROX"}  # no interval: the dataset's 1m
        with pytest.raises(Previewed):
            env.runtime.bind_derived_run({**parent, "fidelity_mode": "AGG_TRADE_EXECUTION"}, parent=parent)
        assert previews[0]["interval"] == "1m", "imported market trades are read by the input interval"
    finally:
        env.runtime.shutdown()


def test_a_bar_rerun_is_refused_when_its_bars_have_a_gap(tmp_path: Path) -> None:
    env = _derive_env(tmp_path)
    try:
        env.csv.write_text(
            "time,open,high,low,close,volume\n"
            + "".join(f"{START + index * 60_000},100,100,100,100,1\n" for index in (0, 1, 3)),
            encoding="utf-8",
        )
        gapped = env.local.import_csv(
            env.csv, LocalImportOptions(name="no 00:02 bar", symbol="BTCUSDT", interval="1m", timestamp_unit="ms"),
        )
        window = {**env.window, "dataset_id": gapped["dataset_id"], "interval": "1m"}
        trade = env.runtime.preview_snapshot(**{**window, "data_epoch": gapped["data_epoch"]},
                                             fidelity_mode="AGG_TRADE_EXECUTION")
        parent = _create(env, "trade-over-gap", {
            **window, **ORDER_COMMANDS, "snapshot_hash": trade["snapshot_hash"], "data_epoch": trade["data_epoch"],
            "fidelity_mode": "AGG_TRADE_EXECUTION", "source_event_kind": "AGG_TRADE",
        })
        response = _derive(env, parent["run_id"], "bars-over-gap", TO_BARS)
        assert response.status_code == 400, response.text
        assert response.json()["error"]["code"] == "DATA_GAP_REJECTED"
        assert env.service.repository.get_run_by_idempotency("bars-over-gap") is None
    finally:
        env.runtime.shutdown()
