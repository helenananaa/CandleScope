"""P4 product boundaries with real approved packages, clocks and workers."""
from __future__ import annotations

import asyncio
import json
import time
from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from app.alerts.facade import AlertFacade
from app.alerts.runtime import AlertRuntimeEngine
from app.backtest.errors import BacktestError
from app.backtest.reports import verify_report_hash
from app.backtest.runtime import BacktestRuntime
from app.backtest.strategy.builtin import BUILTIN_RELEASE_REVISION
from app.core.config import load_backtest_settings
from app.local_data.service import LocalDatasetService, LocalImportOptions
from app.plugins.capabilities.series.contract import ExtensionError
from app.plugins.capabilities.series.replay import replay_values
from app.plugins.capabilities.series.projection import Timeline
from app.plugins.lifecycle.api import create_unified_router
from app.plugins.security.management import LocalManagementGuard
from tests.fixtures.replay import service_fakes
from tests import test_replay_v2_training_phase3 as training_fixture
from tests.test_alerts_runtime import FakeDataManager, _bar_event, _rule_payload
from tests.test_extension_history import MARKET, example, review, stamp, windows
from tests.test_unified_providers import EXAMPLES, approve, owner, provider_package


def _rule(signal_id, comparator="crossesBelow", value=55, **kwargs):
    return _rule_payload(expression={"left": "ext:" + signal_id, "comparator": comparator,
                                     "right": {"type": "number", "value": value}}, **kwargs)


def test_only_canonical_local_closed_alerts(tmp_path):
    facade = AlertFacade(store_path=tmp_path / "alerts.json")
    with pytest.raises(ValueError, match="Unsupported"):
        facade.save_rule(_rule("adhoc"))
    with pytest.raises(ValueError, match="bar_close"):
        facade.save_rule(_rule("a" * 64, triggerOn="realtime"))
    with pytest.raises(ValueError, match="local alert"):
        facade.save_rule(_rule("a" * 64, actions=[{"type": "webhook", "enabled": True}]))


@pytest.mark.anyio
async def test_alert_gap_and_stale_definition_do_not_trigger(tmp_path):
    signal = "b" * 64
    facade = AlertFacade(store_path=tmp_path / "alerts.json")
    rule = facade.save_rule(_rule(signal))
    states = [60, None, 54, 60, 54]
    paused = asyncio.Event()
    resume = asyncio.Event()

    async def read(keys, market, at, prior):
        assert keys == [signal] and market == MARKET
        if len(states) == 1:
            paused.set()
            await resume.wait()
        return {signal: states.pop(0)}, {}, ("same",)

    engine = AlertRuntimeEngine(facade=facade, data_manager=FakeDataManager(), signal_reader=read)
    await engine.start()
    try:
        for when in range(1, 5):
            assert await engine.evaluate_event(rule["id"], _bar_event(10, timestamp_ms=when * 60_000)) is None
        job = asyncio.create_task(engine.evaluate_event(rule["id"], _bar_event(10, timestamp_ms=300_000)))
        await asyncio.wait_for(paused.wait(), 2)
        facade.set_enabled(rule["id"], False)
        resume.set()
        assert await job is None
        assert not facade.list_history(rule_id=rule["id"])
    finally:
        await engine.stop()


@pytest.mark.anyio
async def test_replay_rechecks_the_authoritative_track_and_approval_at_publication():
    data, _, spec = example()
    frozen = SimpleNamespace(timeline=Timeline.build(data["revisions"], spec, archive=data))
    body = {"sessionId": "s", "runId": "r", "trackId": "t", "dataEpoch": "d",
            "market": MARKET, "cursorMs": stamp(11), "sourceSequence": 3,
            "opensMs": [stamp(3, 8, 30) - 1, stamp(3, 8, 30), stamp(5), stamp(10, 8, 30)],
            "snapshotId": "approved", "approvalId": "active"}
    base = {"session_id": "s", "primary_adapter_session_id": "s", "run_id": "r", "track_id": "t",
            "session_data_epoch": "d", "track_dataset_epoch": "d", "run_dataset_epoch": "d",
            "exchange": "binance", "market_type": "spot", "symbol": "BTCUSDT",
            "time_disclosure_policy": "NONE", "virtual_time_ms": stamp(11), "source_sequence": 3,
            "history_policy": {"visible_history_lookback": {"mode": "DURATION"},
                               "actual_visible_history_start_ms": stamp(2)},
            "subscription_tier": "FULL", "revision": 8}
    async def read(change):
        states = iter((base, {**base, **change}))
        async def binding(**kwargs):
            return next(states)
        training = SimpleNamespace(store=SimpleNamespace(history_binding=binding))
        pins = iter((frozen, replace_frozen if change.get("revoke") else frozen))
        return await replay_values(SimpleNamespace(activation_snapshot=lambda: asyncio.sleep(0, {}),
                                                   prepare=lambda *a, **k: next(pins)), training, body)

    replace_frozen = SimpleNamespace(timeline=frozen.timeline)
    result = await read({"virtual_time_ms": stamp(12), "revision": 9})
    assert result["points"] == [["unreleased", None], ["value", 60], ["value", 60], ["value", 54]]
    for change in ({"revoke": True}, {"revision": 7}, {"source_sequence": 1}, {"virtual_time_ms": stamp(5)},
                   {"track_dataset_epoch": "new"}, {"track_id": "other"}, {"subscription_tier": "NONE"},
                   {"time_disclosure_policy": "HIDE_YEAR"}, {"time_disclosure_policy": "HIDE_ALL"},
                   {"degraded_reason": "unavailable"}, {"run_dataset_epoch": "new"}):
        with pytest.raises(ExtensionError, match="REPLAY_CHANGED|CLOCK_HIDDEN"):
            await read(change)


@pytest.mark.anyio
async def test_replay_limits_and_cancellation_release_the_slot(monkeypatch):
    from app.plugins.capabilities.series import runtime, replay

    entered = asyncio.Event()
    async def slow(*args):
        entered.set()
        await asyncio.Event().wait()

    ext = runtime.ExtensionRuntime(None, None, None)
    monkeypatch.setattr(replay, "replay_values", slow)
    monkeypatch.setattr(runtime, "MAX_PENDING", 1)
    request = asyncio.create_task(ext.replay(None, {}))
    await asyncio.wait_for(entered.wait(), 2)
    with pytest.raises(ExtensionError, match="BUSY"):
        await ext.replay(None, {})
    request.cancel()
    with pytest.raises(asyncio.CancelledError):
        await request
    monkeypatch.setattr(runtime, "CALL_TIMEOUT_SECONDS", 0.01)
    with pytest.raises(ExtensionError, match="TIMEOUT"):
        await ext.replay(None, {})
    assert ext._history_pending == 0 and not ext._history_slots.locked()


def test_provider_requires_an_explicit_feature_and_preserves_checkpoint_identity():
    from app.backtest.strategy.builtin import build_builtin_provider, BUILTIN_EXPRESSION_REVISION
    from app.backtest.strategy.protocol import ObservationFrame, StrategyProviderError
    provider = build_builtin_provider(BUILTIN_RELEASE_REVISION)
    params = {"expression": "signal - 55", "extension_snapshot": "sha256:" + "a" * 64}
    with pytest.raises(StrategyProviderError):
        build_builtin_provider(BUILTIN_EXPRESSION_REVISION).prepare({"parameters": params})
    provider.prepare({"parameters": params})
    frame = ObservationFrame("test", 1, stamp(3, 10), stamp(3, 10), "EVALUATION", {}, "",
                             bar={"open_time_ms": stamp(3, 9), "close": 7})
    with pytest.raises(StrategyProviderError, match="signal missing"):
        provider.step(frame)
    assert provider.step(replace(frame, features={"signal": None})) is None
    assert provider.step(replace(frame, sequence=2, features={"signal": 60})).payload["targetExposure"] == "1"
    saved = provider.snapshot()
    with pytest.raises(StrategyProviderError, match="snapshot changed"):
        provider.restore({**saved, "extension_snapshot": "sha256:" + "e" * 64})
    with pytest.raises(StrategyProviderError, match="parameters changed"):
        provider.restore({**saved, "source": "signal + 1"})
    with pytest.raises(StrategyProviderError, match="invalid projection checkpoint"):
        provider.restore({**saved, "transitions": [{}] * 513})
    clone = build_builtin_provider(BUILTIN_RELEASE_REVISION)
    clone.restore(saved)
    zero = replace(frame, sequence=3, features={"signal": 0})
    output = provider.step(zero)
    assert output.payload["targetExposure"] == "0" and output == clone.step(zero)
    assert provider.close() == clone.close()


async def _real_alert(path, ext, indicator):
    signal_id = indicator["signalId"]
    facade = AlertFacade(store_path=path)
    rule = facade.save_rule(_rule(signal_id))
    first = _bar_event(100, timestamp_ms=stamp(10, 8))
    manager = FakeDataManager([first.bar])
    engine = AlertRuntimeEngine(facade=facade, data_manager=manager, signal_reader=ext.alert_read)
    await engine.start()
    try:
        event = _bar_event(100, timestamp_ms=stamp(10, 9))
        emitted = await engine.evaluate_event(rule["id"], event)
        assert emitted and emitted["values"]["ext:" + signal_id] == 54
        assert facade.list_history(rule_id=rule["id"])[0]["values"]["ext:" + signal_id] == 54
    finally:
        await engine.stop()
    assert manager.release_calls


async def training_service(path, monkeypatch):
    first = stamp(3, 8, 27)
    monkeypatch.setattr(service_fakes, "START_MS", first)
    monkeypatch.setattr(training_fixture, "START_MS", first)
    monkeypatch.setattr(training_fixture, "NOW_MS", first + 100 * 60_000)
    return await training_fixture._service(path)


@pytest.mark.anyio
async def test_only_a_user_reveal_maps_a_shifted_session_to_release_utc(tmp_path, monkeypatch):
    from tests import test_replay_v2_training_phase4 as disclosure
    from app.replay.training.models import ReplayV2CommandType

    data, _, spec = example()
    frozen = SimpleNamespace(timeline=Timeline.build(data["revisions"], spec, archive=data))
    service = await training_service(tmp_path / "hidden.db", monkeypatch)
    monkeypatch.setattr(disclosure, "START_MS", stamp(3, 8, 27))
    try:
        training = service.training
        run = (await training.create_run(await disclosure._request(
            service, integrity_mode="PRACTICE", disclosure="HIDE_ALL", allowed_mutations=("reveal_time",),
        )))["run"]
        sid, rid = run["adapter_session_id"], run["run_id"]
        b = await training.store.history_binding(session_id=sid, track_id="track-1")
        integrity = await training.integrity(rid)
        origin = integrity["start_selection"]["public_start"]["timeline_ms"]
        assert origin != stamp(3, 8, 31)
        body = {"sessionId": sid, "runId": rid, "trackId": b["track_id"], "dataEpoch": b["session_data_epoch"],
                "market": MARKET, "cursorMs": b["virtual_time_ms"], "sourceSequence": b["source_sequence"],
                "opensMs": [origin - 120_000, origin - 60_000], "snapshotId": "fixed", "approvalId": "a"}
        calls = []
        def prepare(pin, market, start, end, **kwargs):
            calls.append((start, end))
            return frozen

        ext = SimpleNamespace(activation_snapshot=lambda: asyncio.sleep(0, {}), prepare=prepare)
        with pytest.raises(ExtensionError, match="CLOCK_HIDDEN"):
            await replay_values(ext, training, body)
        assert not calls
        for command, payload in (
            (ReplayV2CommandType.ACQUIRE_CONTROLLER, {"takeover": False}),
            (ReplayV2CommandType.REVEAL_TIME, {"reason": "fixture calendar disclosure"}),
        ):
            await training.command(rid, disclosure._command(
                rid, command.value, command, await service.get_session(sid), payload,
            ))
        result = await replay_values(ext, training, body)
        assert calls == [(stamp(3, 8, 29), stamp(3, 8, 30))] * 2
        assert result["points"] == [["unreleased", None], ["value", 60]]
        assert result["cursorMs"] == body["cursorMs"]
    finally:
        await service.shutdown(step_timeout=2)


async def _replay_product(path, runtime, source, monkeypatch, *, consumer=None):
    service = await training_service(path, monkeypatch)
    try:
        run = (await service.training.create_run(await training_fixture._request(
            service, display_interval="1m"
        )))["run"]
        session = run["adapter_session_id"]
        binding = await service.training.store.history_binding(session_id=session, track_id="track-1")
        app = FastAPI()
        app.state.replay_service = service
        app.state.unified_plugin_runtime = runtime
        guard = LocalManagementGuard(["http://127.0.0.1:15173"])
        app.state.unified_management_guard = guard
        app.include_router(create_unified_router())
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 12345)),
            base_url="http://127.0.0.1:18080",
        ) as client:
            url = "/api/v2/plugins/manage/unified/extensions"
            headers = guard.trusted_headers(user_action="review-history")
            assert (await client.post(url + "/history", json=review(source))).status_code == 403
            result = await client.post(url + "/history", json=review(source), headers=headers)
            assert result.status_code == 200, result.text
            indicator = next(row for row in await runtime.providers.extensions.catalog()
                             if row["id"] in ("score", "activity") and "history" in row
                             and (consumer is None or row["pluginId"] == consumer))
            body = {
                **{k: indicator["history"][0][k] for k in ("snapshotId", "approvalId")}, "runId": run["run_id"], "sessionId": session,
                "trackId": "track-1", "dataEpoch": binding["session_data_epoch"], "market": MARKET,
                "cursorMs": binding["virtual_time_ms"], "sourceSequence": binding["source_sequence"],
                "opensMs": [stamp(3, 8, 29), stamp(3, 8, 30)],
            }
            assert (await client.post(url + "/replay", json=body)).status_code == 403
            result = await client.post(url + "/replay", json=body, headers=headers)
            assert result.status_code == 200, (result.text, body)
            assert result.json()["points"] == [["unreleased", None], ["value", 60]]
            assert "revisions" not in result.text and "observedAtMs" not in result.text
            for change in (
                {"runId": "elsewhere"}, {"trackId": "different"}, {"dataEpoch": "outdated"},
                {"market": {**MARKET, "symbol": "ETHUSDT"}}, {"cursorMs": body["cursorMs"] + 1},
                {"sourceSequence": body["sourceSequence"] + 1}, {"opensMs": [body["cursorMs"] + 1]},
                {"opensMs": [1, 1]}, {"opensMs": [1] * 4097}, {"mode": "live"},
                {"snapshotId": "sha256:" + "a" * 64}, {"approvalId": "another"},
            ):
                rejected = await client.post(url + "/replay", json={**body, **change}, headers=headers)
                assert rejected.status_code == 409, (change, rejected.text)
            return indicator
    finally:
        await service.shutdown(step_timeout=2)


async def _repeat_backtest(root, extension, indicator, *, expected=None):
    csv = EXAMPLES.parent / "Release-demo-BTCUSDT-1h.csv"
    start, stop = stamp(3, 5), stamp(10, 13)
    local = LocalDatasetService(root / "library")
    manifest = local.import_csv(csv, LocalImportOptions(
        name="release test", symbol="BTCUSDT", interval="1h", timestamp_unit="ms",
    ))
    settings = load_backtest_settings(
        {"BACKTEST_ENABLED": "1", "BACKTEST_BAR_ENABLED": "1"}, data_dir=root,
        klines_db_path=root / "candlescope.db", replay_db_path=root / "offline.db",
    )
    runtime = BacktestRuntime.start(settings, local_data_dir=local.root, extension_prepare=extension.prepare)
    try:
        window = {"dataset_id": manifest["dataset_id"], "data_epoch": manifest["data_epoch"],
                  "start_time_ms": start, "end_time_ms": stop - 1, "interval": "1h"}
        preview = runtime.preview_snapshot(**window)
        params = {"expression": "signal - 55", "extension_snapshot": (
                        indicator.get("candleSnapshot") or indicator["history"][0]["snapshotId"]),
                  "long_target": 1, "short_target": 0}
        payload = {**window, "strategy_revision_id": BUILTIN_RELEASE_REVISION,
                   "snapshot_hash": preview["snapshot_hash"], "fidelity_mode": "BAR_APPROX",
                   "exchange": "local", "market_type": "spot", "symbol": "BTCUSDT",
                   "parameters": params, "signal_trace_mode": "PAGED_V1"}
        service = runtime.service
        for change in ({"symbol": "ETHUSDT"}, {"exchange": "binance"}, {"end_time_ms": stamp(31) + 86_400_000},
                       {"parameters": {**params, "extension_snapshot": "sha256:" + "c" * 64}},
                       {"parameters": {"expression": "signal"}}, {"parameters": {**params, "expression": "close"}}):
            with pytest.raises(BacktestError):
                service.create_run({**payload, **change}, idempotency_key="bad")
        if expected is not None:
            payload["checkpoint_interval"] = 128
        runs = []
        run_ids = set()
        for idx in range(2):
            created = service.create_run(runtime.bind_run_snapshot(payload), idempotency_key=f"run-{idx}")
            run_id = created["run_id"]
            run_ids.add(run_id)
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline:
                row = service.get_run(run_id)
                if row["state"] in ("COMPLETED", "FAILED"):
                    break
                await asyncio.sleep(0.05)
            assert row["state"] == "COMPLETED", {k: v for k, v in row.items() if "error" in k or "fail" in k}
            receipt = json.loads(row["config_json"])["release_input"]
            assert receipt["snapshotId"] == params["extension_snapshot"]
            report = service.get_report(run_id)
            assert verify_report_hash(report)
            if expected is None:
                assert report["metrics"]["fill_count"] == 2
                assert report["metrics"]["trade_count"] == 1
            trace = service.get_signal_trace(run_id, limit=500)["items"]
            assert [(s["payload"]["barOpenMs"], s["payload"]["signal"]) for s in trace] == (expected or [
                (stamp(3, 5), None), (stamp(3, 9), 60), (stamp(10, 9), 54),
            ])
            runs.append((row["config_hash"], receipt, [s["payload"] for s in trace], report["hashes"]))
        assert len(run_ids) == 2
        assert runs[0] == runs[1]
        if expected is not None:
            runtime.shutdown()
            _check_candle_resume(settings, local.root, extension, payload, runs[0])
    finally:
        runtime.shutdown()


def _check_candle_resume(settings, folder, extension, payload, uninterrupted):
    from tests.test_backtest_recovery_m10 import _InjectedWorkerDeath

    def run_one(runtime):
        claim = runtime.service.repository.claim_next_queued(
            owner="window-test", now_ms=time.time_ns() // 1_000_000, lease_ms=30000,
        )
        assert claim["run_id"] == run_id
        runtime.worker._execute(runtime.service, claim, owner="window-test")

    def stop(point, details):
        if point == "before_decision" and details["sequence"] == 148:
            raise _InjectedWorkerDeath("after a full window checkpoint")

    def start():
        return BacktestRuntime.start(settings, local_data_dir=folder, extension_prepare=extension.prepare,
                                     start_worker=False)

    runtime = start()
    try:
        runtime.service._fault_injector = stop
        run_id = runtime.service.create_run(runtime.bind_run_snapshot(payload), idempotency_key="interrupt")["run_id"]
        run_one(runtime)
        interrupted = runtime.service.get_run(run_id)
        assert interrupted["state"] == "QUEUED" and interrupted["generation"] == 2
    finally:
        runtime.shutdown()
    runtime = start()
    try:
        service = runtime.service
        assert service.get_run(run_id)["generation"] == 2
        resumed = []
        service._fault_injector = lambda point, details: (
            resumed.append(details["sequence"]) if point == "before_decision" else None
        )
        run_one(runtime)
        row = service.get_run(run_id)
        assert row["state"] == "COMPLETED", {k: v for k, v in row.items() if "error" in k or "fail" in k}
        assert resumed[0] == 129
        report = service.get_report(run_id)
        assert verify_report_hash(report)
        trace = service.get_signal_trace(run_id, limit=500)["items"]
        receipt = json.loads(row["config_json"])["release_input"]
        assert (row["config_hash"], receipt, [s["payload"] for s in trace], report["hashes"]) == uninterrupted
    finally:
        runtime.shutdown()


@windows
@pytest.mark.anyio
@pytest.mark.usefixtures("signed_plugin_host")
@pytest.mark.parametrize("project", ["public-releases", "layered-releases"])
async def test_signed_alert_replay_and_repeat_offline_strategy(tmp_path, monkeypatch, project):
    async with owner(tmp_path) as runtime:
        approve(runtime.store, provider_package(tmp_path, project))
        await runtime.reconcile()
        assert not runtime.errors
        ext = runtime.providers.extensions
        items = await ext.catalog()
        source = items[0]
        indicator = next(row for row in items if "signalId" in row)
        await _real_alert(tmp_path / "alerts.json", ext, indicator)

        async def forbidden(*args, **kwargs):
            pytest.fail("historical decisions must never call the live sidecar")

        monkeypatch.setattr(ext, "_invoke", forbidden)
        ext._cache.clear()
        approved = await _replay_product(tmp_path / "replay.sqlite", runtime, source, monkeypatch)
        await _repeat_backtest(tmp_path, ext, approved)
