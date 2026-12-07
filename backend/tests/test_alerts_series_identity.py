"""Alert targets keep the series they were made on (ADR-DATA-002, #455).

A target of the exchange's own series keeps the shape it always had; another
series is stored, watched and shown as that series; an identity the alert
cannot represent is refused, never watched as the exchange's own series.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import replace
from pathlib import Path

import pytest
from candlescope_plugin_sdk import ExecuteBatchResult, RenderOutput
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.alerts.facade import AlertFacade
from app.alerts.indicator_requests import request_for
from app.alerts.runtime import AlertRuntimeEngine
from app.api.v1.alerts import router as alerts_router
from app.data_engine.bar_basis import GATE_INVERSE_CONTRACTS
from app.data_engine.data_manager.models import BarData, DataEvent, DataEventType, SeriesKey
from app.indicator.pine_alerts import PineAlerts
from tests.test_alerts_runtime import FakeDataManager
from tests.test_pine_host_completion import request as pine_request

GATE_INVERSE_WIRE = GATE_INVERSE_CONTRACTS.to_dict()


def _payload(*, identity=None, left: str = "close", **target_overrides) -> dict:
    target = {"exchange": "gate", "marketType": "swap.inverse", "symbol": "btc_usd", "interval": "5m",
              **target_overrides}
    if identity is not None:
        target["identity"] = identity
    return {
        "name": "Gate inverse break",
        "target": target,
        "triggerOn": "bar_close",
        "expression": {"left": left, "comparator": ">", "right": {"type": "number", "value": 100}},
        "actions": [{"type": "in_app", "enabled": True, "config": {}}],
        "cooldownMs": 0,
        "maxTriggers": 3,
    }


def _client(path: Path) -> TestClient:
    app = FastAPI()
    app.include_router(alerts_router, prefix="/api/v1")
    app.state.alert_facade = AlertFacade(store_path=path)
    app.state.alert_manual_trigger_enabled = False
    return TestClient(app)


def test_api_accepts_a_series_identity_and_stores_it_on_the_target(tmp_path: Path) -> None:
    client = _client(tmp_path / "alerts.json")
    # Values are normalized as every other identity reader does.
    sent = {**GATE_INVERSE_WIRE, "volume_semantics": " Contract_Count "}

    created = client.post("/api/v1/alerts/rules", json=_payload(identity=sent))

    assert created.status_code == 200, created.text
    rule = created.json()
    assert rule["target"] == {"exchange": "gate", "marketType": "swap.inverse", "symbol": "BTC_USD",
                              "interval": "5m", "identity": GATE_INVERSE_WIRE}
    stored = json.loads((tmp_path / "alerts.json").read_text())["rules"][0]
    assert stored["target"]["identity"] == GATE_INVERSE_WIRE
    # Editing other fields keeps the series; the target is not sent again.
    renamed = client.put(f"/api/v1/alerts/rules/{rule['id']}", json={"name": "Renamed"})
    assert renamed.status_code == 200
    assert renamed.json()["target"]["identity"] == GATE_INVERSE_WIRE
    assert renamed.json()["definitionRevision"] != rule["definitionRevision"]


def test_exchange_own_series_keeps_the_legacy_target_shape(tmp_path: Path) -> None:
    client = _client(tmp_path / "alerts.json")
    default = {"provider_id": "gate", "venue": "gate", "asset_class": "crypto", "series_variant": "native",
               "price_adjustment": "raw", "session_variant": "continuous", "volume_semantics": "base_asset"}

    explicit = client.post("/api/v1/alerts/rules", json=_payload(identity=default, interval="1h"))
    absent = client.post("/api/v1/alerts/rules", json=_payload(interval="1h"))

    assert explicit.status_code == 200 and absent.status_code == 200
    assert "identity" not in explicit.json()["target"]
    assert explicit.json()["target"] == absent.json()["target"]


def test_rules_saved_before_identities_stay_readable_and_unchanged(tmp_path: Path) -> None:
    async def run() -> None:
        path = tmp_path / "alerts.json"
        legacy_target = {"exchange": "gate", "marketType": "swap.inverse", "symbol": "BTC_USD", "interval": "1h"}
        legacy = {**_payload(), "id": "alert-legacy", "target": legacy_target, "enabled": True}
        path.write_text(json.dumps({"schemaVersion": 1, "rules": [legacy], "history": []}))
        facade = AlertFacade(store_path=path)
        assert facade.get_rule("alert-legacy")["target"] == legacy_target

        dm = FakeDataManager()
        runtime = AlertRuntimeEngine(facade=facade, data_manager=dm)
        await runtime.start()
        assert dm.ensure_calls[0]["symbol"] == "BTC_USD" and "series_identity" not in dm.ensure_calls[0]
        assert "series_identity" not in dm.subscriptions[0]
        assert "identity" not in runtime.snapshot()["subscriptions"][0]["target"]
        await runtime.stop()
        assert "series_identity" not in dm.release_calls[0]
        # Reading never rewrote the file.
        assert json.loads(path.read_text())["rules"][0]["target"] == legacy_target

    asyncio.run(run())


def test_resaving_a_rule_of_the_exchange_own_series_keeps_its_definition(tmp_path: Path) -> None:
    path = tmp_path / "alerts.json"
    seed = AlertFacade(store_path=path).save_rule(_payload(interval="1h"))
    # The shape every version before identities wrote.
    assert set(seed["target"]) == {"exchange", "marketType", "symbol", "interval"}
    facade = AlertFacade(store_path=path)
    before = facade.get_rule(seed["id"])

    resaved = facade.save_rule({"id": seed["id"], "enabled": True})

    assert resaved["target"] == before["target"]
    assert resaved["definitionRevision"] == before["definitionRevision"]


@pytest.mark.parametrize(
    ("identity", "detail"),
    [
        ({**GATE_INVERSE_WIRE, "contract_size": "1"}, "identity has unknown fields: contract_size"),
        ({**GATE_INVERSE_WIRE, "volume_semantics": 1}, "identity fields must be strings"),
        ({**GATE_INVERSE_WIRE, "venue": "x" * 65}, "venue must not exceed 64 characters"),
    ],
)
def test_api_refuses_an_identity_it_cannot_represent(tmp_path: Path, identity: dict, detail: str) -> None:
    client = _client(tmp_path / "alerts.json")

    response = client.post("/api/v1/alerts/rules", json=_payload(identity=identity))

    assert response.status_code == 400
    assert response.json()["detail"] == f"Alert target identity is invalid: {detail}"
    assert client.get("/api/v1/alerts/rules").json() == []


def test_a_series_is_refused_at_an_interval_its_source_does_not_serve(tmp_path: Path) -> None:
    client = _client(tmp_path / "alerts.json")

    # Gate serves the contract-count series at 5m only; at 1m the alert would never see a bar.
    refused = client.post("/api/v1/alerts/rules", json=_payload(identity=GATE_INVERSE_WIRE, interval="1m"))
    created = client.post("/api/v1/alerts/rules", json=_payload(identity=GATE_INVERSE_WIRE))
    moved = client.put(f"/api/v1/alerts/rules/{created.json()['id']}", json={
        "target": {"exchange": "gate", "marketType": "swap.inverse", "symbol": "BTC_USD", "interval": "1h",
                   "identity": GATE_INVERSE_WIRE},
    })

    assert refused.status_code == 400
    assert refused.json()["detail"] == (
        "Alert target series (gate/gate, contract_count volume) cannot be watched live at 1m on gate "
        "swap.inverse: Native candle boundaries have not been declared for gate/swap.inverse/1m")
    assert created.status_code == 200
    assert moved.status_code == 400
    assert client.get(f"/api/v1/alerts/rules/{created.json()['id']}").json()["target"]["interval"] == "5m"


def test_a_series_from_a_history_only_source_is_refused(tmp_path: Path) -> None:
    from app.exchanges.plugins.twelvedata.identity import identity_for_instrument

    client = _client(tmp_path / "alerts.json")
    aapl = identity_for_instrument(market_type="stock", venue="XNAS").to_dict()

    # Twelve Data K-lines are history-only here: the alert could seed but never see a live bar.
    response = client.post("/api/v1/alerts/rules", json=_payload(
        identity=aapl, exchange="twelvedata", marketType="stock", symbol="AAPL:NASDAQ", interval="1d"))

    assert response.status_code == 400
    assert response.json()["detail"] == (
        "Alert target series (twelvedata/xnas, shares volume) cannot be watched live at 1d on twelvedata "
        "stock: K-line realtime is unavailable for market 'stock'")


def test_indicator_conditions_on_another_series_are_refused_not_moved_to_the_default(tmp_path: Path) -> None:
    client = _client(tmp_path / "alerts.json")

    refused = client.post("/api/v1/alerts/rules", json=_payload(identity=GATE_INVERSE_WIRE, left="rsi"))
    created = client.post("/api/v1/alerts/rules", json=_payload(identity=GATE_INVERSE_WIRE))
    edited = client.put(f"/api/v1/alerts/rules/{created.json()['id']}", json={
        "expression": {"left": "rsi", "comparator": ">", "right": {"type": "number", "value": 70}},
    })

    assert refused.status_code == 400
    assert refused.json()["detail"].startswith("Alert indicator conditions are not available for this series yet")
    assert "gate/gate, contract_count volume" in refused.json()["detail"]
    assert edited.status_code == 400
    stored = client.get(f"/api/v1/alerts/rules/{created.json()['id']}").json()
    assert stored["expression"]["left"] == "close"
    # The exchange's own series still takes indicator conditions.
    assert client.post("/api/v1/alerts/rules", json=_payload(left="rsi", interval="1h")).status_code == 200


def test_runtime_watches_the_target_series_and_triggers_with_it(tmp_path: Path) -> None:
    async def run() -> None:
        facade = AlertFacade(store_path=tmp_path / "alerts.json")
        rule = facade.save_rule(_payload(identity=GATE_INVERSE_WIRE))
        dm = FakeDataManager([BarData(time=1, open=99, high=99, low=99, close=99, volume=1)])
        seeds: list[dict] = []
        dm.query_latest = lambda *args, **kwargs: seeds.append(kwargs) or FakeDataManager.query_latest(dm)
        runtime = AlertRuntimeEngine(facade=facade, data_manager=dm)

        await runtime.start()
        assert dm.ensure_calls[0]["series_identity"] == GATE_INVERSE_CONTRACTS
        assert dm.subscriptions[0]["series_identity"] == GATE_INVERSE_CONTRACTS
        assert seeds[0]["series_identity"] == GATE_INVERSE_CONTRACTS
        status = runtime.snapshot()["subscriptions"][0]["target"]
        assert status["identity"] == GATE_INVERSE_WIRE

        event = DataEvent(event_type=DataEventType.BAR_CLOSED,
            key=SeriesKey.create("BTC_USD", "5m", exchange="gate", market_type="swap.inverse",
                                 identity=GATE_INVERSE_CONTRACTS),
            bar=BarData(time=600, open=101, high=101, low=101, close=101, volume=7), timestamp_ms=600_000)
        emitted = await runtime.evaluate_event(rule["id"], event)
        assert emitted is not None
        assert emitted["target"]["identity"] == GATE_INVERSE_WIRE
        assert facade.list_history(rule_id=rule["id"])[0]["target"]["identity"] == GATE_INVERSE_WIRE

        await runtime.stop()
        assert dm.release_calls[0]["series_identity"] == GATE_INVERSE_CONTRACTS

    asyncio.run(run())


def test_runtime_refuses_a_stored_identity_it_cannot_read(tmp_path: Path) -> None:
    async def run() -> None:
        path = tmp_path / "alerts.json"
        facade = AlertFacade(store_path=path)
        rule = facade.save_rule(_payload(identity=GATE_INVERSE_WIRE))
        # Hand-edited file: the series no longer parses.
        data = json.loads(path.read_text())
        data["rules"][0]["target"]["identity"] = {"volume": "contracts"}
        path.write_text(json.dumps(data))
        dm = FakeDataManager()
        runtime = AlertRuntimeEngine(facade=facade, data_manager=dm)

        await runtime.start()
        assert dm.ensure_calls == [] and dm.subscriptions == []
        state = {item["ruleId"]: item for item in runtime.snapshot()["rules"]}[rule["id"]]
        assert state["state"] == "degraded"
        assert "Alert target identity is invalid" in state["lastError"]
        await runtime.stop()

    asyncio.run(run())


def test_indicator_request_names_the_target_series() -> None:
    target = {"exchange": "gate", "marketType": "swap.inverse", "symbol": "BTC_USD", "interval": "5m",
              "identity": GATE_INVERSE_WIRE}

    assert request_for(target, {"rsi"}).source.identity == GATE_INVERSE_CONTRACTS
    legacy = {key: value for key, value in target.items() if key != "identity"}
    assert request_for(legacy, {"rsi"}).source == SeriesKey("BTC_USD", "5m", exchange="gate",
                                                            market_type="swap.inverse")


def test_pine_alert_rule_names_the_series_its_script_ran_on(tmp_path: Path) -> None:
    facade = AlertFacade(store_path=tmp_path / "alerts.json")
    observer = PineAlerts(lambda: facade)
    result = ExecuteBatchResult(ok=True, output=RenderOutput(), meta={})
    request = replace(pine_request(options={"pineAlerts": True}, transport="websocket.snapshot"),
                      exchange="gate", market_type="swap.inverse", symbol="BTC_USD", interval="5m",
                      series_identity=GATE_INVERSE_CONTRACTS)

    asyncio.run(observer.observe(request, result))

    rule = facade.get_rule(result.meta["pineAlertRuleId"])
    assert rule["target"]["identity"] == GATE_INVERSE_WIRE
    assert result.meta["pineAlertStatus"] == "armed"


def test_pine_alert_rule_on_the_exchange_own_series_keeps_its_id(tmp_path: Path) -> None:
    facade = AlertFacade(store_path=tmp_path / "alerts.json")
    observer = PineAlerts(lambda: facade)
    result = ExecuteBatchResult(ok=True, output=RenderOutput(), meta={})
    request = pine_request(options={"pineAlerts": True}, transport="websocket.snapshot")

    asyncio.run(observer.observe(request, result))

    target = {"exchange": "binance", "marketType": "spot", "symbol": "BTCUSDT", "interval": "1m"}
    seed = json.dumps([request.source, request.params, None, target], sort_keys=True, separators=(",", ":"))
    assert result.meta["pineAlertRuleId"] == "pine-" + hashlib.sha256(seed.encode()).hexdigest()[:32]
    assert facade.get_rule(result.meta["pineAlertRuleId"])["target"] == target
