"""Public chart UI is derived from a verified activation, never a second plugin owner."""
from __future__ import annotations

import asyncio
import json
import shutil

import httpx
import pytest
from fastapi import FastAPI

from app.plugins.capabilities.series.contract import ExtensionError
from app.plugins.capabilities.series.presentation import project_events
from app.plugins.lifecycle import build_package
from app.plugins.lifecycle.api import create_unified_router
from app.plugins.lifecycle.bundle import PackageError
from app.plugins.security.management import LocalManagementGuard
from tests.plugin_signing_testkit import sign_fixture
from tests.test_extension_consumers import training_service
from tests.test_extension_history import review, stamp
from tests.test_unified_extensions import MARKET, windows
from tests.test_unified_providers import EXAMPLES, approve, owner, provider_package
from tests import test_replay_v2_training_phase3 as training_fixture

pytestmark = pytest.mark.usefixtures("signed_plugin_host")
CALENDAR = "example.economic-calendar"
HEATMAP = "example.market-heatmap"
URL = "/api/v2/plugins/manage/unified/extensions"


def calendar(tmp_path):
    package = tmp_path / "calendar.cspkg"
    build_package(EXAMPLES / "economic-calendar", package, signer=sign_fixture)
    return package


def events(source, clock=None):
    return {"pluginId": CALENDAR, "id": "releases", "instanceId": source["instanceId"],
            "approvalId": source.get("approvalId", "stale"), "market": MARKET,
            "mode": "live" if clock is None else "replay", "clock": clock}


def test_earlier_anchor_later_release_and_revision_rewind():
    data = json.loads((EXAMPLES / "economic-calendar" / "events.json").read_bytes())

    def at(when):
        return {v["eventId"]: v for v in project_events(data, stamp(1), when, 0)}

    assert not at(stamp(3, 8, 30) - 1)
    release = at(stamp(3, 8, 30))["activity"]
    assert release["displayTimeMs"] == stamp(3, 8, 29)
    assert "observedAtMs" not in release and release["value"] == 60
    assert at(stamp(10, 8, 30))["activity"]["value"] == 54
    assert at(stamp(5))["activity"] == release
    assert at(stamp(5))["prices"]["value"] == 0
    assert at(stamp(6))["claims"]["value"] == 213
    assert at(stamp(8))["claims"]["status"] == "withdrawn"
    assert at(stamp(8))["claims"]["value"] is None
    assert at(stamp(8))["orders"]["status"] == "published"
    assert at(stamp(8))["orders"]["value"] is None
    assert not project_events(data, stamp(3, 8, 30), stamp(4), 0)
    data["basis"] = "observation"
    assert not at(stamp(3, 8, 30))
    assert at(stamp(3, 8, 31))["activity"] == release
    data["revisions"][0]["observedAtMs"] = stamp(12)
    shifted = project_events(data, stamp(1), stamp(12), 50_000)
    last = next(row for row in shifted if row["eventId"] == "activity")
    assert last["value"] == 54 and last["displayTimeMs"] == stamp(3, 8, 29) - 50_000
    with pytest.raises(ExtensionError, match="NO_COVERAGE"):
        at(stamp(1) - 1)


@pytest.mark.parametrize("fault", ["missing", "future"])
def test_invalid_event_file_rejected_before_activation(tmp_path, fault):
    package = tmp_path / "bad.cspkg"
    source = tmp_path / "author"
    shutil.copytree(EXAMPLES / "economic-calendar", source)
    archive = json.loads((source / "events.json").read_bytes())
    if fault == "future":
        archive["throughMs"] = stamp(31) + 100 * 366 * 86_400_000
    else:
        archive["revisions"][0]["availableAtMs"] = None
    (source / "events.json").write_text(json.dumps(archive))
    with pytest.raises(PackageError):
        build_package(source, package, signer=sign_fixture)
    assert not package.exists()


@pytest.mark.anyio
async def test_data_only_authorization_restart_disable_and_revocation(tmp_path):
    async with owner(tmp_path) as runtime:
        approve(runtime.store, calendar(tmp_path))
        await runtime.reconcile()
        assert not runtime.errors
        assert not any(k[0] == CALENDAR for k in runtime.running)
        ext = runtime.providers.extensions
        source, *rest = await ext.catalog()
        assert len(rest) == 4 and all(item["modes"] == [] for item in [source, *rest])
        assert "eventTimeMs" not in json.dumps([source, *rest])
        with pytest.raises(ExtensionError, match="EVIDENCE_REQUIRED"):
            await ext.events(None, events(source))
        await ext.review_history(review(source))
        current = (await ext.catalog())[0]
        body = events(current)
        result = await ext.events(None, body)
        assert len(result["events"]) == 6 and result["events"][-1]["value"] == 54
        assert result["asOfMs"] == stamp(31) + 86_400_000 - 1
        with pytest.raises(ExtensionError, match="NO_COVERAGE"):
            await ext.events(None, {**body, "market": {**MARKET, "symbol": "ADAUSDT"}})
        with pytest.raises(ExtensionError, match="MODE_UNSUPPORTED"):
            await ext.events(None, {**body, "clock": {}})
        with pytest.raises(ExtensionError, match="INVALID_TARGET"):
            await ext.query({**{k: body[k] for k in ("id", "pluginId", "instanceId", "market", "mode")},
                             "credentialRevision": ""})
        await ext.review_history({**review(current), "approved": False})
        await ext.review_history(review(current))
        with pytest.raises(ExtensionError, match="EVIDENCE_REQUIRED"):
            await ext.events(None, body)
    async with owner(tmp_path) as runtime:
        ext = runtime.providers.extensions
        second = (await ext.catalog())[0]
        assert second["instanceId"] != source["instanceId"]
        assert second["viewKey"] == source["viewKey"] and "approvalId" not in second
        with pytest.raises(ExtensionError, match="ACTIVATION_CHANGED"):
            await ext.review_history(review(current))
        await ext.review_history(review(second))
        second = (await ext.catalog())[0]
        runtime.store.disable(CALENDAR, expected_revision=runtime.store.snapshot()["revision"])
        with pytest.raises(ExtensionError, match="ACTIVATION_CHANGED"):
            await ext.events(None, events(second))
        await runtime.reconcile()
        assert not (ext._events or ext._approved or ext._archives or ext._references or await ext.catalog())


@pytest.mark.anyio
async def test_event_http_checks_real_training_product_and_never_sends_future_rows(tmp_path, monkeypatch):
    async with owner(tmp_path) as runtime:
        approve(runtime.store, calendar(tmp_path))
        await runtime.reconcile()
        service = await training_service(tmp_path / "training.db", monkeypatch)
        try:
            run = (await service.training.create_run(await training_fixture._request(service, display_interval="1m")))["run"]
            session = run["adapter_session_id"]
            b = await service.training.store.history_binding(session_id=session, track_id="track-1")
            clock = {"runId": b["run_id"], "sessionId": session, "trackId": "track-1",
                     "dataEpoch": b["session_data_epoch"], "cursorMs": b["virtual_time_ms"],
                     "sourceSequence": b["source_sequence"], "firstOpenMs": stamp(3, 8, 29)}
            app = FastAPI()
            app.state.unified_plugin_runtime = runtime
            app.state.replay_service = service
            guard = app.state.unified_management_guard = LocalManagementGuard(["http://127.0.0.1:15173"])
            app.include_router(create_unified_router())
            headers = guard.trusted_headers(user_action="calendar-review")
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 3210)),
                                         base_url="http://127.0.0.1:18080") as client:
                listing = (await client.post(URL, json={}, headers=headers)).json()
                assert not listing["contributions"] and len(listing["presentations"]) == 5
                source = listing["presentations"][0]
                assert (await client.post(URL + "/history", json=review(source), headers=headers)).is_success
                ext = runtime.providers.extensions
                body = events((await ext.catalog())[0], clock)
                assert (await client.post(URL + "/events", json=body)).status_code == 403

                async def query(**changes):
                    return await client.post(URL + "/events", json={**body, "clock": {**clock, **changes}}, headers=headers)

                result = await query()
                assert result.is_success, result.text
                assert len(result.json()["events"]) == 1 and result.json()["events"][0]["value"] == 60
                assert "observedAtMs" not in result.text and "v2" not in result.text
                assert not (await query(cursorMs=stamp(3, 8, 30) - 1)).json()["events"]
                for change in ({"cursorMs": b["virtual_time_ms"] + 1}, {"trackId": "missing"}, {"runId": "stale"},
                               {"dataEpoch": "newer"}, {"sourceSequence": b["source_sequence"] + 1},
                               {"firstOpenMs": True}, {"offset": -1}, {"cursorMs": 0}):
                    assert (await query(**change)).status_code == 409, change
                check = ext._check
                calls = 0

                async def withdraw(*args):
                    nonlocal calls
                    calls += 1
                    if calls == 2:
                        ext._approved.clear()
                    return await check(*args)

                monkeypatch.setattr(ext, "_check", withdraw)
                assert (await query()).json()["detail"]["code"] == "EVIDENCE_REQUIRED"
                assert calls == 2 and not ext._history_pending
        finally:
            await service.shutdown(step_timeout=2)


@windows
@pytest.mark.anyio
async def test_heatmap_shares_inflight_reads_and_does_not_take_over_calendar(tmp_path):
    async with owner(tmp_path) as runtime:
        approve(runtime.store, calendar(tmp_path))
        approve(runtime.store, provider_package(tmp_path, "market-heatmap"))
        await runtime.reconcile()
        assert not runtime.errors
        ext = runtime.providers.extensions
        entries = await ext.catalog()
        assert len(entries) == 8 and not ext._reads and not ext._cache
        source = next(item for item in entries if item["kind"] == "series-provider/1")
        target = {key: source[key] for key in ("pluginId", "id", "instanceId", "credentialRevision")}
        base = {**target, "market": MARKET, "mode": "live"}
        body = {**base, "panelId": "map"}
        plain, cell = await asyncio.gather(ext.query(base), ext.query(body))
        assert plain["result"]["observedAtMs"] == cell["result"]["observedAtMs"]
        assert cell["result"]["value"] == 2.84 and "observations" not in cell["result"]
        for symbol, state, expected in (("ADAUSDT", "value", 0), ("DOTUSDT", "missing", None)):
            result = (await ext.query({**body, "market": {**MARKET, "symbol": symbol}}))["result"]
            assert (result["state"], result["value"]) == (state, expected)
        for change in ({"mode": "replay"}, {"panelId": "schedule"}, {"pluginId": CALENDAR},
                       {"credentialRevision": "stale"}, {"instanceId": "stale"}, {"field": "password"}):
            with pytest.raises(ExtensionError):
                await ext.query({**body, **change})
        runtime.store.disable(HEATMAP, expected_revision=runtime.store.snapshot()["revision"])
        await runtime.reconcile()
        assert len(await ext.catalog()) == 5 and not ext._cache and not ext._reads
        assert all(k[0] == CALENDAR for k in ext._references)
