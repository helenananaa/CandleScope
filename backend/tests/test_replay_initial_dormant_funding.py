"""A newly attached HEDGE lane can sleep before it ever receives a print."""

import json
import sqlite3
from decimal import Decimal

import pytest

from app.replay.training.errors import TrainingRunError
from app.replay.training.models import ReplayV2CommandType as C
from tests.fixtures.replay import hedge_input_fakes
from tests.test_replay_hedge_dormant_account_inputs import _rows
from tests.test_replay_hedge_track_readmission import _dormant_run
from tests.test_replay_v2_training_phase6 import _command, _risk_service, _send

pytestmark = pytest.mark.anyio
SYMBOLS = ("BTCUSDT", "ETHUSDT")


async def _switch_back(service, root, policy="HIDE_ALL"):
    run, primary, other = await _dormant_run(
        service, root, initial_count=0, other_count=0, time_disclosure_policy=policy,
    )
    await _send(service, run_id=run, session_id=other, command_id="switch-back",
                command_type=C.SELECT_TRACK, payload={"track_id": "track-1", "expected_viewer_revision": 1})
    await _send(service, run_id=run, session_id=primary, command_id="open-primary",
                command_type=C.PLACE_ORDER, payload={
                    "client_order_id": "first", "side": "BUY", "position_side": "LONG",
                    "order_type": "MARKET", "quantity": "1", "reduce_only": False,
                    "limit_price": None, "stop_price": None,
                })
    legs = await _rows(service, run, "replay_training_position_leg")
    assert [(leg["track_id"], leg["signed_quantity"]) for leg in legs if leg["position_side"] == "LONG"] == [
        ("track-1", "1")
    ]
    assert not any(leg["track_id"] == "track-2" for leg in legs)
    return run, primary


def _additional_funding(monkeypatch):
    build = hedge_input_fakes.build_hedge_public_history_archive

    def later(path, **kwargs):
        events = list(kwargs["events"])
        fee = next(e for e in events if e["event_kind"] == "FUNDING")
        events.append({**fee, "event_time_ms": kwargs["range_start_ms"] + 4 * 60000,
                       "payload": {**fee["payload"], "funding_rate": "-0.0002"}})
        events.sort(key=lambda e: (e["event_time_ms"], e["event_kind"] == "FUNDING"))
        return build(path, **{**kwargs, "events": events})

    monkeypatch.setattr(hedge_input_fakes, "build_hedge_public_history_archive", later)


@pytest.mark.parametrize("tier,policy", [("WARM", "HIDE_ALL"), ("NONE", "NONE")])
async def test_first_funding_seeds_only_the_untraded_sides_and_survives_restart(tmp_path, monkeypatch, tier, policy):
    _additional_funding(monkeypatch)
    path = tmp_path / "initial.db"
    service = await _risk_service(path, symbols=SYMBOLS)
    try:
        run, primary = await _switch_back(service, tmp_path, policy)
        if tier == "NONE":
            await _send(service, run_id=run, session_id=primary, command_id="detach",
                        command_type=C.SET_SUBSCRIPTION_TIER,
                        payload={"track_id": "track-2", "subscription_tier": "NONE"})
        step = _command(run, "two", C.STEP_BASE, await service.get_session(primary), {"count": 2})
        first_reply = await service.training.command(run, step)
        repeated = await service.training.command(run, step)
        assert first_reply["cursor"] == repeated["cursor"]
        first = await _rows(service, run, "replay_training_hedge_funding_settlement")
        assert len(first) == 4
        assert any(r["track_id"] == "track-1" and Decimal(r["cash_delta"]) < 0 for r in first)
        assert (await service.training.audit_account(run))["status"] == "PASS"
    finally:
        await service.shutdown(step_timeout=2)

    service = await _risk_service(path, symbols=SYMBOLS)
    try:
        await _send(service, run_id=run, session_id=primary, command_id="later",
                    command_type=C.STEP_BASE, payload={"count": 3})
        after = await _rows(service, run, "replay_training_hedge_funding_settlement")
        assert len(after) == 8
        assert all(r in after for r in first)
        dormant = [r for r in after if r["track_id"] == "track-2"]
        assert sorted(r["position_side"] for r in dormant) == ["LONG", "LONG", "SHORT", "SHORT"]
        assert all(r["cash_delta"] == r["pre_settlement_absolute_quantity"] == "0" for r in dormant)
        track = (await service.training.get_market_tracks(run))["tracks"][1]
        assert track["subscription_tier"] == tier and track["cursor"]["source_sequence"] == 0
        await _send(service, run_id=run, session_id=primary, command_id="select-again",
                    command_type=C.SELECT_TRACK, payload={"track_id": "track-2", "expected_viewer_revision": 2})
        assert after == await _rows(service, run, "replay_training_hedge_funding_settlement")
        assert (await service.training.audit_account(run))["status"] == "PASS"
    finally:
        await service.shutdown(step_timeout=2)


@pytest.mark.parametrize("change", ["missing", "held", "partial", "old-mutation"])
async def test_incomplete_dormant_evidence_never_settles_as_zero(tmp_path, change):
    service = await _risk_service(tmp_path / "bad.db", symbols=SYMBOLS)
    try:
        run, primary = await _switch_back(service, tmp_path)

        def break_proof(c):
            if change in ("partial", "old-mutation"):
                from app.replay.training.persistence.liquidation import detect_contract_liquidations
                detect_contract_liquidations(c, run_id=run, now_ms=1, include_dormant=True,
                                             detect_new_cases=False, record_valuation_history=change != "partial")
                c.execute("DELETE FROM replay_training_position_leg WHERE track_id='track-2' "
                          "AND (position_side='SHORT' OR ?)", (change == "old-mutation",))
            else:
                saved = json.loads(c.execute("SELECT position_json FROM replay_training_market_track "
                                             "WHERE track_id='track-2'").fetchone()[0])
                if change == "held":
                    saved["long"]["quantity"] = "1"
                else:
                    del saved["short"]
                c.execute("UPDATE replay_training_market_track SET position_json=? WHERE track_id='track-2'",
                          (json.dumps(saved),))

        await service.store.run_extension_write(break_proof)
        with pytest.raises(TrainingRunError) as failure:
            await _send(service, run_id=run, session_id=primary, command_id="step-invalid",
                        command_type=C.STEP_BASE, payload={"count": 2})
        assert failure.value.__cause__.code == "HEDGE_FUNDING_POSITION_SNAPSHOT_MISSING"
        assert not await _rows(service, run, "replay_training_hedge_funding_settlement")
    finally:
        await service.shutdown(step_timeout=2)


async def test_first_settlement_failure_rolls_back_new_legs_and_can_retry(tmp_path):
    service = await _risk_service(tmp_path / "rollback.db", symbols=SYMBOLS)
    try:
        run, primary = await _switch_back(service, tmp_path)
        await service.store.run_extension_write(lambda c: c.execute(
            """CREATE TRIGGER fail_first BEFORE INSERT ON replay_training_hedge_funding_settlement
               WHEN NEW.track_id='track-2' AND NEW.position_side='SHORT'
               BEGIN SELECT RAISE(ABORT, 'funding rollback'); END"""
        ))
        with pytest.raises(sqlite3.IntegrityError, match="funding rollback"):
            await _send(service, run_id=run, session_id=primary, command_id="rollback",
                        command_type=C.STEP_BASE, payload={"count": 2})
        assert not await _rows(service, run, "replay_training_hedge_funding_settlement")
        for table in ("replay_training_position_leg", "replay_training_margin_bucket", "replay_training_contract_ledger"):
            assert all(r["track_id"] != "track-2" for r in await _rows(service, run, table))
        await service.store.run_extension_write(lambda c: c.execute("DROP TRIGGER fail_first"))
        await _send(service, run_id=run, session_id=primary, command_id="retry",
                    command_type=C.STEP_BASE, payload={"count": 2})
        assert len(await _rows(service, run, "replay_training_hedge_funding_settlement")) == 4
        assert (await service.training.audit_account(run))["status"] == "PASS"
    finally:
        await service.shutdown(step_timeout=2)
