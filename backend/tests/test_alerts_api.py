from __future__ import annotations

import asyncio
import threading
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from candlescope_plugin_sdk import ExecuteBatchResult, RenderOutput

from app.alerts.facade import AlertFacade
from app.api.v1.alerts import router as alerts_router
from app.indicator.pine_alerts import PineAlerts
from tests.test_pine_host_completion import request as pine_request


def _client(path: Path, *, manual_trigger: bool = False) -> TestClient:
    app = FastAPI()
    app.include_router(alerts_router, prefix="/api/v1")
    app.state.alert_facade = AlertFacade(store_path=path)
    app.state.alert_manual_trigger_enabled = manual_trigger
    return TestClient(app)


class FakeAlertRuntime:
    def __init__(self) -> None:
        self.synced: list[str] = []
        self.removed: list[str] = []

    async def sync_rule(self, rule: dict) -> None:
        self.synced.append(rule["id"])

    async def remove_rule(self, rule_id: str) -> None:
        self.removed.append(rule_id)


def _rule_payload() -> dict:
    return {
        "name": "BTC price break",
        "target": {
            "exchange": "binance",
            "marketType": "spot",
            "symbol": "btcusdt",
            "interval": "1m",
        },
        "triggerOn": "bar_close",
        "expression": {
            "left": "close",
            "comparator": "crossesAbove",
            "right": {"type": "number", "value": 68000},
        },
        "actions": [
            {"type": "in_app", "enabled": True, "config": {}},
            {"type": "telegram", "enabled": False, "config": {"chatId": "demo"}},
        ],
        "cooldownMs": 1000,
        "maxTriggers": 3,
    }


def test_alert_rule_crud_and_enabled_patch(tmp_path: Path) -> None:
    client = _client(tmp_path / "alerts.json")

    created = client.post("/api/v1/alerts/rules", json=_rule_payload())
    assert created.status_code == 200
    rule = created.json()
    assert rule["id"].startswith("alert-")
    assert rule["target"]["symbol"] == "BTCUSDT"
    assert rule["enabled"] is True
    assert rule["actions"][1]["type"] == "telegram"

    listed = client.get("/api/v1/alerts/rules")
    assert listed.status_code == 200
    assert [item["id"] for item in listed.json()] == [rule["id"]]

    patched = client.patch(f"/api/v1/alerts/rules/{rule['id']}/enabled", json={"enabled": False})
    assert patched.status_code == 200
    assert patched.json()["enabled"] is False

    updated_payload = _rule_payload()
    updated_payload["name"] = "BTC price break edited"
    updated = client.put(f"/api/v1/alerts/rules/{rule['id']}", json=updated_payload)
    assert updated.status_code == 200
    assert updated.json()["name"] == "BTC price break edited"
    assert updated.json()["id"] == rule["id"]

    deleted = client.delete(f"/api/v1/alerts/rules/{rule['id']}")
    assert deleted.status_code == 200
    assert deleted.json() == {"ok": True, "id": rule["id"]}

    missing = client.get(f"/api/v1/alerts/rules/{rule['id']}")
    assert missing.status_code == 404


@pytest.mark.parametrize('max_triggers', [None, 3])
def test_alert_api_preserves_null_and_omitted_limits(tmp_path: Path, max_triggers: int | None) -> None:
    client = _client(tmp_path / 'alerts.json')
    path = '/api/v1/alerts/rules'
    payload = _rule_payload()
    del payload['maxTriggers']
    defaults = client.post(path, json=payload)
    assert defaults.status_code == 200
    assert (defaults.json()['maxTriggers'], defaults.json()['expiresAt']) == (1, None)

    expiry = 1_900_000_000_000
    created = client.post(path, json={**payload, 'maxTriggers': max_triggers, 'expiresAt': expiry})
    assert created.status_code == 200
    assert (created.json()['maxTriggers'], created.json()['expiresAt']) == (max_triggers, expiry)
    rule_url = f"{path}/{created.json()['id']}"

    omitted = client.put(rule_url, json={**payload, 'name': 'Renamed'})
    assert omitted.status_code == 200
    assert (omitted.json()['maxTriggers'], omitted.json()['expiresAt']) == (max_triggers, expiry)

    never = client.put(rule_url, json={'expiresAt': None})
    assert never.status_code == 200
    assert (never.json()['maxTriggers'], never.json()['expiresAt']) == (max_triggers, None)
    unlimited = client.put(rule_url, json={'maxTriggers': None})
    assert unlimited.status_code == 200
    assert (unlimited.json()['maxTriggers'], unlimited.json()['expiresAt']) == (None, None)


def test_alert_rule_validation_rejects_empty_expression(tmp_path: Path) -> None:
    client = _client(tmp_path / "alerts.json")
    payload = _rule_payload()
    payload["expression"] = {}

    response = client.post("/api/v1/alerts/rules", json=payload)

    assert response.status_code == 400
    assert "expression" in response.json()["detail"]


@pytest.mark.parametrize('condition, location', [
    ({'left': 'pineAlert', 'comparator': '==', 'right': {'type': 'number', 'value': 1}}, 'left'),
    ({'left': 'close', 'comparator': '>', 'right': {'type': 'field', 'value': 'pineAlert'}}, 'right.value'),
])
def test_alert_create_rejects_pine_operands(tmp_path: Path, condition: dict, location: str) -> None:
    client = _client(tmp_path / 'alerts.json')
    payload = {**_rule_payload(), 'expression': {'op': 'AND', 'children': [condition]}}
    response = client.post('/api/v1/alerts/rules', json=payload)
    assert response.status_code == 400
    assert response.json()['detail'] == f'Unsupported alert value field at expression.children[0].{location}: pineAlert'
    created = client.post('/api/v1/alerts/rules', json=_rule_payload())
    assert created.status_code == 200
    updated = client.put(f"/api/v1/alerts/rules/{created.json()['id']}", json={'expression': payload['expression']})
    assert updated.status_code == 400


def test_pine_observer_creates_a_rule_that_alert_api_can_update(tmp_path: Path) -> None:
    client = _client(tmp_path / 'alerts.json')
    facade = client.app.state.alert_facade
    observer = PineAlerts(lambda: facade)
    request = pine_request(options={'pineAlerts': True}, transport='websocket.snapshot')
    result = ExecuteBatchResult(ok=True, output=RenderOutput(), meta={})
    asyncio.run(observer.observe(request, result))

    rule_id = result.meta['pineAlertRuleId']
    rule_url = f'/api/v1/alerts/rules/{rule_id}'
    response = client.get(rule_url)
    assert response.status_code == 200
    rule = response.json()
    assert rule['id'].startswith('pine-') and rule['expression']['left'] == 'pineAlert'
    updated = client.put(rule_url, json={'name': 'My Pine alert'})
    assert updated.status_code == 200
    assert updated.json()['name'] == 'My Pine alert'
    assert updated.json()['afterTrigger'] == 'keep'
    asyncio.run(observer.observe(request, result))
    assert result.meta['pineAlertStatus'] == 'armed'
    assert len(facade.list_rules()) == 1


def test_alert_rule_rejects_enabled_unimplemented_channel(tmp_path: Path) -> None:
    client = _client(tmp_path / "alerts.json")
    payload = _rule_payload()
    payload["actions"][1]["enabled"] = True

    response = client.post("/api/v1/alerts/rules", json=payload)

    assert response.status_code == 400
    assert "not available" in response.json()["detail"]


def test_alert_update_rejects_unknown_rule(tmp_path: Path) -> None:
    client = _client(tmp_path / "alerts.json")

    response = client.put("/api/v1/alerts/rules/missing", json=_rule_payload())

    assert response.status_code == 404


def test_alert_rule_changes_sync_runtime(tmp_path: Path) -> None:
    app = FastAPI()
    app.include_router(alerts_router, prefix="/api/v1")
    app.state.alert_facade = AlertFacade(store_path=tmp_path / "alerts.json")
    app.state.alert_runtime = FakeAlertRuntime()
    client = TestClient(app)

    created = client.post("/api/v1/alerts/rules", json=_rule_payload())
    assert created.status_code == 200
    rule_id = created.json()["id"]

    patched = client.patch(f"/api/v1/alerts/rules/{rule_id}/enabled", json={"enabled": False})
    assert patched.status_code == 200

    deleted = client.delete(f"/api/v1/alerts/rules/{rule_id}")
    assert deleted.status_code == 200

    assert app.state.alert_runtime.synced == [rule_id, rule_id]
    assert app.state.alert_runtime.removed == [rule_id]


def test_alert_trigger_records_history_and_dispatch_outcomes(tmp_path: Path) -> None:
    client = _client(tmp_path / "alerts.json", manual_trigger=True)
    rule = client.post("/api/v1/alerts/rules", json=_rule_payload()).json()

    triggered = client.post("/api/v1/alerts/events/triggered", json={
        "ruleId": rule["id"],
        "message": "BTCUSDT crossed above 68000",
        "values": {"close": 68123.4},
    })

    assert triggered.status_code == 200
    event = triggered.json()
    assert event["id"].startswith("alert-event-")
    assert event["ruleId"] == rule["id"]
    assert event["dispatch"][0]["type"] == "in_app"
    assert event["dispatch"][0]["status"] == "unavailable"
    assert event["dispatch"][0]["reason"] == "no_active_clients"
    assert event["dispatch"][1]["status"] == "skipped"

    history = client.get(f"/api/v1/alerts/history?rule_id={rule['id']}")
    assert history.status_code == 200
    assert history.json()[0]["message"] == "BTCUSDT crossed above 68000"
    assert history.json()[0]["dispatch"][0]["status"] == "unavailable"

    refreshed = client.get(f"/api/v1/alerts/rules/{rule['id']}")
    assert refreshed.status_code == 200
    assert refreshed.json()["triggerCount"] == 1
    assert refreshed.json()["lastTriggeredAt"] == event["createdAt"]


def test_alert_trigger_endpoint_cannot_bypass_rule_limit(tmp_path: Path) -> None:
    client = _client(tmp_path / "alerts.json", manual_trigger=True)
    payload = _rule_payload()
    payload["afterTrigger"] = "auto_disable"
    payload["maxTriggers"] = 1
    rule = client.post("/api/v1/alerts/rules", json=payload).json()
    event = {"ruleId": rule["id"], "message": "limit probe", "values": {"close": 1}}

    first = client.post("/api/v1/alerts/events/triggered", json=event)
    second = client.post("/api/v1/alerts/events/triggered", json=event)

    assert first.status_code == 200
    assert second.status_code == 409
    assert client.get(f"/api/v1/alerts/rules/{rule['id']}").json()["enabled"] is False
    assert len(client.get(f"/api/v1/alerts/history?rule_id={rule['id']}").json()) == 1


def test_alert_evaluate_endpoint_returns_trace(tmp_path: Path) -> None:
    client = _client(tmp_path / "alerts.json")

    response = client.post("/api/v1/alerts/evaluate", json={
        "expression": {
            "op": "AND",
            "children": [
                {"left": "close", "comparator": "crossesAbove", "right": {"type": "number", "value": 100}},
                {"left": "rsi", "comparator": ">", "right": {"type": "number", "value": 70}},
            ],
        },
        "context": {
            "previous": {"close": 99, "rsi": 69},
            "values": {"close": 101, "rsi": 72},
        },
    })

    assert response.status_code == 200
    payload = response.json()
    assert payload["result"] is True
    assert payload["trace"]["children"][0]["status"] == "matched"


def test_alert_api_rejects_invalid_recursive_expressions(tmp_path: Path) -> None:
    client = _client(tmp_path / "alerts.json")
    payload = _rule_payload()
    payload["expression"] = {"op": "AND", "children": []}

    saved = client.post("/api/v1/alerts/rules", json=payload)
    evaluated = client.post("/api/v1/alerts/evaluate", json={
        "expression": payload["expression"],
        "context": {"values": {"close": 1}},
    })

    assert saved.status_code == 400
    assert "requires children" in saved.json()["detail"]
    assert evaluated.status_code == 400
    assert "requires children" in evaluated.json()["detail"]

    reversed_range = client.post("/api/v1/alerts/evaluate", json={
        "expression": {
            "left": "close",
            "comparator": "between",
            "right": {"type": "range", "min": 2, "max": 1},
        },
        "context": {"values": {"close": 1.5}},
    })
    assert reversed_range.status_code == 400
    assert "minimum exceeds maximum" in reversed_range.json()["detail"]


def test_alert_history_acknowledgement_and_dispatch_receipt(tmp_path: Path) -> None:
    client = _client(tmp_path / "alerts.json", manual_trigger=True)
    rule = client.post("/api/v1/alerts/rules", json=_rule_payload()).json()
    event = client.post("/api/v1/alerts/events/triggered", json={
        "ruleId": rule["id"],
        "message": "probe",
        "values": {"close": 1},
    }).json()
    dispatch_id = event["dispatch"][0]["dispatchId"]

    acknowledged = client.patch(
        f"/api/v1/alerts/history/{event['id']}/acknowledged",
        json={"acknowledged": True},
    )
    receipt = client.post(
        f"/api/v1/alerts/events/{event['id']}/dispatch/{dispatch_id}/receipt",
        json={"status": "delivered", "detail": "toast_rendered"},
    )

    assert acknowledged.status_code == 200
    assert acknowledged.json()["acknowledgedAt"] is not None
    assert receipt.status_code == 200
    assert receipt.json()["dispatch"][0]["status"] == "delivered"
    assert receipt.json()["dispatch"][0]["detail"] == "toast_rendered"
    assert client.get("/api/v1/alerts/history?acknowledged=true").json()[0]["id"] == event["id"]
    assert client.get("/api/v1/alerts/history?acknowledged=false").json() == []


def test_alert_status_exposes_registered_channels(tmp_path: Path) -> None:
    client = _client(tmp_path / "alerts.json")

    response = client.get("/api/v1/alerts/status")

    assert response.status_code == 200
    payload = response.json()
    assert payload["registeredChannels"] == ["browser", "in_app", "sound"]
    assert payload["notificationBroker"]["subscribers"] == 0
    assert payload["webhook"]["enabled"] is False
    assert payload["webhook"]["ready"] is False
    assert payload["webhook"]["allowedHostCount"] == 0
    assert payload["outbox"]["running"] is False
    assert payload["outbox"]["queued"] == 0
    assert payload["runtime"]["status"] == "unavailable"


def test_alert_manual_trigger_endpoint_is_disabled_by_default(tmp_path: Path) -> None:
    client = _client(tmp_path / "alerts.json")
    rule = client.post("/api/v1/alerts/rules", json=_rule_payload()).json()

    response = client.post("/api/v1/alerts/events/triggered", json={
        "ruleId": rule["id"],
        "message": "must not be accepted",
        "values": {"close": 1},
    })

    assert response.status_code == 404
    assert client.get(f"/api/v1/alerts/history?rule_id={rule['id']}").json() == []


@pytest.mark.anyio
async def test_slow_api_write_allows_other_requests_and_drains_after_cancellation(tmp_path, monkeypatch):
    app = FastAPI()
    app.include_router(alerts_router, prefix="/api/v1")
    facade = app.state.alert_facade = AlertFacade(store_path=tmp_path / "alerts.json")
    entered, resume = threading.Event(), threading.Event()
    original = facade.save_rule
    def slow_save(payload, **kwargs):
        entered.set()
        assert resume.wait(3)
        return original(payload, **kwargs)
    monkeypatch.setattr(facade, "save_rule", slow_save)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        pending = asyncio.create_task(client.post("/api/v1/alerts/rules", json=_rule_payload()))
        try:
            assert await asyncio.to_thread(entered.wait, 3)
            response = await asyncio.wait_for(client.post("/api/v1/alerts/evaluate", json={
                "expression": _rule_payload()["expression"], "context": {"values": {"close": 100001}},
            }), timeout=1)
            assert response.status_code == 200
            pending.cancel()
            await asyncio.sleep(0)
            assert not pending.done()
        finally:
            resume.set()
        with pytest.raises(asyncio.CancelledError):
            await pending
    assert len(facade.list_rules()) == 1
