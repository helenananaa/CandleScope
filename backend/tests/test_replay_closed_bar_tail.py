"""Checkpoints and snapshots carry a closed-bar tail; old states keep v1.

New bar builders with a window longer than CHECKPOINT_TAIL_BARS write
replay-bar-builder-state.v2: the last 64 closed bars plus the prefix chain
before them. The in-memory window keeps its size for display. A builder
restored from a v1 state writes v1 for its whole life, so old checkpoints,
anchors, forks and in-progress runs reproduce the hashes they stored. A new
BAR builder whose warmup starts before the run's visible-history boundary
writes v1 too, because /history cannot give its chart those rows.

bar_builder_v1_window.json was written by the program before this change
(73a5d0f3f), with the builders and bars of _golden_builder: the v1 state after
300 (1m) and 402 (5m) bars, when the 72-bar window already evicts, and the
state hashes of the next 80 bars.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
from dataclasses import replace
from pathlib import Path

import pytest

from app.replay.bars import builder as builder_module
from app.replay.bars.builder import (
    BAR_BUILDER_STATE_SCHEMA_VERSION,
    BAR_BUILDER_TAIL_STATE_SCHEMA_VERSION,
    CHECKPOINT_TAIL_BARS,
    ReplayBarBuilder,
)
from app.replay.bars.trade_builder import (
    TRADE_BAR_BUILDER_STATE_SCHEMA_VERSION,
    TradeReplayBarBuilder,
)
from app.replay.checkpoints import CheckpointCodec
from app.replay.sources.trade_reader import ReplayTrade
from app.replay.storage import checkpoint_delta as delta
from app.replay.training.control_rules import virtual_event_time_ms
from app.replay.training.review import ReviewRecorder
from tests.fixtures.replay.bar_builder_fakes import INTERVAL_MS, REPLAY_START_MS, make_replay_bar
from tests.fixtures.replay.service_fakes import SessionIdFactory
from tests.test_replay_hedge_review_nodes import MARKS, _history, _read_only, _seven_minutes
from tests.test_replay_hedge_tape_cohort_batch import _assert_complete_global_prefix
from tests.test_replay_hedge_tape_interval import C, fixtures, make_run

GOLDEN = json.loads(
    (Path(__file__).parent / "fixtures" / "replay" / "bar_builder_v1_window.json").read_text()
)


def _golden_builder(display_interval):
    count = GOLDEN["warmup_bars"]
    warmup = [
        make_replay_bar(REPLAY_START_MS - (count - index) * INTERVAL_MS, 100 + index % 7)
        for index in range(count)
    ]
    bars = [make_replay_bar(REPLAY_START_MS + index * INTERVAL_MS, 100 + index % 13) for index in range(480)]
    builder = ReplayBarBuilder(
        base_interval="1m", display_interval=display_interval, replay_start_ms=REPLAY_START_MS,
        warmup_bars=warmup, max_closed_bars=GOLDEN["max_closed_bars"],
    )
    return builder, bars


@pytest.mark.parametrize("display_interval", ["1m", "5m"])
def test_v1_state_written_before_the_change_restores_with_the_same_hashes(display_interval):
    case = GOLDEN["bar"][display_interval]
    state = case["state"]
    assert state["schema_version"] == BAR_BUILDER_STATE_SCHEMA_VERSION
    assert state["max_closed_bars"] > CHECKPOINT_TAIL_BARS
    builder, bars = _golden_builder(display_interval)
    builder.restore(state)
    assert builder.snapshot() == state
    applied = case["applied"]
    for bar, expected in zip(bars[applied:], case["next_state_hashes"], strict=False):
        builder.apply_bar(bar)
        assert builder.state_hash == expected
        assert builder.snapshot()["schema_version"] == BAR_BUILDER_STATE_SCHEMA_VERSION
    # A fresh builder that saw the same bars writes the new tail instead,
    # over the same closed chain.
    fresh, _ = _golden_builder(display_interval)
    for bar in bars[:applied + len(case["next_state_hashes"])]:
        fresh.apply_bar(bar)
    tail, whole = fresh.snapshot(), builder.snapshot()
    assert tail["schema_version"] == BAR_BUILDER_TAIL_STATE_SCHEMA_VERSION
    assert tail["closed_chain_hash"] == whole["closed_chain_hash"]
    assert tail["closed_bars"] == whole["closed_bars"][-CHECKPOINT_TAIL_BARS:]


START_MS = REPLAY_START_MS


def _trade(index):
    price = str(100 + index % 17)
    return ReplayTrade(
        exchange="binance", market_type="futures", symbol="BTCUSDT",
        agg_trade_id=1_000 + index, first_trade_id=10_000 + index, last_trade_id=10_000 + index,
        price=price, quantity="1", quote_quantity=price,
        trade_time_ms=START_MS + index // 2 * INTERVAL_MS + 1_000 + index % 2,
        is_buyer_maker=index % 3 == 0,
    )


def _trade_builder(max_closed_bars=300):
    return TradeReplayBarBuilder(
        base_interval="1m", display_interval="1m", replay_start_ms=START_MS,
        replay_end_time_ms=START_MS + 600 * INTERVAL_MS - 1, max_closed_bars=max_closed_bars,
    )


def test_trade_wrapper_stays_v1_around_a_closed_tail():
    builder = _trade_builder()
    states = []
    for index in range(801):
        builder.apply_trade(_trade(index))
        states.append(builder.snapshot())
    state = states[-1]
    nested = state["bar_builder"]
    assert state["schema_version"] == TRADE_BAR_BUILDER_STATE_SCHEMA_VERSION
    assert nested["schema_version"] == BAR_BUILDER_TAIL_STATE_SCHEMA_VERSION
    assert state["max_closed_bars"] == nested["max_closed_bars"] == 300
    assert len(nested["closed_bars"]) == CHECKPOINT_TAIL_BARS
    assert len(builder.closed_bars) == 300
    # The public projection is the same tail plus the forming bar.
    projection = state["public_projection"]
    assert projection["bars"][:-1] == nested["closed_bars"]
    assert projection["bars"][-1]["is_closed"] is False
    assert projection["closed_prefix_count"] == nested["closed_prefix_count"]
    # The internal encoding shares the frozen closed rows of the nested state.
    internal, _ = builder._snapshot_with_encoding()
    assert all(left is right for left, right in zip(
        internal["public_projection"]["bars"], internal["bar_builder"]["closed_bars"],
    ))
    assert len(internal["public_projection"]["bars"]) == CHECKPOINT_TAIL_BARS + 1
    for at in (100, 500):
        restored = _trade_builder()
        restored.restore(states[at])
        assert restored.snapshot() == states[at]
        for index in range(at + 1, 801):
            restored.apply_trade(_trade(index))
            assert restored.snapshot() == states[index]


def test_v1_trade_state_restores_unchanged(monkeypatch):
    with monkeypatch.context() as patch:
        # The whole-window code path is the one the earlier program ran.
        patch.setattr(builder_module, "CHECKPOINT_TAIL_BARS", 10**9)
        old = _trade_builder()
        for index in range(701):
            old.apply_trade(_trade(index))
        v1 = old.snapshot()
        hashes = []
        for index in range(701, 801):
            old.apply_trade(_trade(index))
            hashes.append(old.state_hash)
    assert v1["bar_builder"]["schema_version"] == BAR_BUILDER_STATE_SCHEMA_VERSION
    assert len(v1["bar_builder"]["closed_bars"]) == 300
    restored = _trade_builder()
    restored.restore(v1)
    assert restored.snapshot() == v1
    for index, expected in zip(range(701, 801), hashes, strict=True):
        restored.apply_trade(_trade(index))
        assert restored.state_hash == expected
    assert restored.snapshot()["bar_builder"]["schema_version"] == BAR_BUILDER_STATE_SCHEMA_VERSION


# Service level. The HEDGE tape fixture keeps a 9-bar window (W = 9 dataset
# rows) and closes at most 7 bars, so these tests shorten the tail to 4 bars
# to make the serialized tail differ from the window. The earlier program is
# the whole-window code path with positional SQL deltas.


def _earlier_program(patch):
    patch.setattr(builder_module, "CHECKPOINT_TAIL_BARS", 10**9)
    patch.setattr(delta, "SHIFT_SCAN", 0)


def _tail_program(patch):
    patch.setattr(builder_module, "CHECKPOINT_TAIL_BARS", 4)


TABLES = (
    "replay_training_contract_ledger", "replay_training_contract_fill", "replay_training_contract_order",
    "replay_training_position_leg", "replay_training_contract_account", "replay_training_global_event",
    "replay_training_global_event_block", "replay_equity_sample", "replay_interval_curve",
    "replay_multi_bar_interval", "replay_prepared_curve", "replay_training_global_checkpoint",
    "replay_review_timeline_event", "replay_review_event_anchor", "replay_review_actor_anchor",
)
# Review events and anchors commit to the actors' state hashes. Equity
# samples name the state they were read from.
STATE_BOUND = {
    "replay_review_timeline_event": {
        "state_hash", "account_hash", "projection_json", "anchor_set_hash", "previous_event_hash", "event_hash",
    },
    "replay_equity_sample": {"state_hash"},
}


def _stored(path, run):
    with _read_only(path) as db:
        db.row_factory = sqlite3.Row
        rows = {}
        for table in TABLES:
            columns = ",".join(row[1] for row in db.execute(f"PRAGMA table_info({table})"))
            rows[table] = [dict(row) for row in db.execute(
                f"SELECT * FROM {table} WHERE run_id=? ORDER BY {columns}", (run,))]
        checkpoints = db.execute(
            "SELECT c.* FROM replay_checkpoint AS c JOIN replay_training_market_track AS t "
            "ON t.adapter_session_id=c.session_id WHERE t.run_id=? ORDER BY c.checkpoint_id", (run,)).fetchall()
        rows["checkpoints"] = [
            (row["checkpoint_id"], row["session_id"], row["payload_sha256"], row["state_hash"],
             CheckpointCodec().decode(delta.resolve(db, row)))
            for row in checkpoints
        ]
        rows["projections"] = [
            ReviewRecorder.decode_event_projection(db, event=row) for row in db.execute(
                "SELECT * FROM replay_review_timeline_event WHERE run_id=? ORDER BY timeline_sequence", (run,))
        ]
    return rows


def _nested(checkpoint):
    return checkpoint[4]["component_state"]["bar_builder"]["bar_builder"]


def _versions(stored):
    return {_nested(checkpoint)["schema_version"] for checkpoint in stored["checkpoints"]}


async def _session_hashes(service, run):
    tracks = (await service.training.get_market_tracks(run))["tracks"]
    return {track["adapter_session_id"]: (await service.get_session_state(track["adapter_session_id"]))["state_hash"]
            for track in tracks}


async def _open(folder):
    service = await fixtures._trade_service(
        folder / "run.db", archive_root=folder / "tape", symbols=("BTCUSDT", "ETHUSDT"), symbol_time_offset_ms=5,
    )
    service.settings = replace(service.settings, replay_fast_forward_optimization_enabled=True,
                               controller_ttl_seconds=600)
    return service


async def _start(tmp_path, name):
    """A two-track HEDGE tape run that closed a few bars past its funding."""
    service, run, sid, req, send = await make_run(
        tmp_path / name, enabled=True, track_count=2, track_marks=MARKS,
    )
    binding = await service.training.store.run_binding(run)
    start = virtual_event_time_ms(binding, req.requested_start_ms + 125000)
    await send("past-funding", C.ADVANCE_TO, dict(virtual_time_ms=start, stop_on_event=False))
    await send("first", C.ADVANCE_TO, dict(virtual_time_ms=start + 60000, stop_on_event=True))
    command = fixtures._command(run, "continue", C.ADVANCE_TO, await service.get_session(sid),
                                dict(virtual_time_ms=start + 180000, stop_on_event=True))
    return service, run, command


async def _continue(service, run, command):
    reply = await service.training.command(run, command)
    assert (await service.training.audit_account(run))["status"] == "PASS"
    await _assert_complete_global_prefix(service, run)
    return reply, await _history(service, run)


async def _fork_at_first_node(service, run):
    # A reopened test service would hand out its first IDs again.
    service._session_id_factory = SessionIdFactory("fork-session")
    service.training._run_id_factory = SessionIdFactory("fork-run")
    node = await service.store.run_extension_read(lambda c: c.execute(
        "SELECT event_id FROM replay_review_timeline_event WHERE run_id=? AND event_type='HEDGE_TAPE_INTERVAL' "
        "ORDER BY timeline_sequence LIMIT 1", (run,)).fetchone()[0])
    review = await service.training.start_review(run, event_id=node)
    child = (await service.training.fork_run(run, event_id=review["selected_event_id"]))["run"]["run_id"]
    assert (await service.training.audit_account(child))["status"] == "PASS"
    return child


@pytest.mark.anyio
async def test_hedge_run_written_before_the_tail_continues_unchanged_after_the_upgrade(tmp_path, monkeypatch):
    _seven_minutes(monkeypatch)
    with monkeypatch.context() as patch:
        _earlier_program(patch)
        service, run, command = await _start(tmp_path, "run")
        try:
            written = await _session_hashes(service, run)
        finally:
            await service.shutdown(step_timeout=5)
    before = _stored(tmp_path / "run" / "run.db", run)
    assert _versions(before) == {BAR_BUILDER_STATE_SCHEMA_VERSION}
    assert max(_nested(checkpoint)["closed_count"] for checkpoint in before["checkpoints"]) > 4
    # "earlier" continues the run with the earlier program, "run" with this one.
    shutil.copytree(tmp_path / "run", tmp_path / "earlier")
    continued = {}
    for name, program in (("earlier", _earlier_program), ("run", _tail_program)):
        with monkeypatch.context() as patch:
            program(patch)
            service = await _open(tmp_path / name)
            try:
                # Recovery restores the v1 states with the hashes they stored.
                assert await _session_hashes(service, run) == written
                reply, history = await _continue(service, run, command)
                continued[name] = (reply, history, _stored(tmp_path / name / "run.db", run))
            finally:
                await service.shutdown(step_timeout=5)
    assert continued["run"] == continued["earlier"]
    _, _, after = continued["run"]
    assert _versions(after) == {BAR_BUILDER_STATE_SCHEMA_VERSION}
    assert len(after["checkpoints"]) > len(before["checkpoints"])
    assert after["checkpoints"][:len(before["checkpoints"])] == before["checkpoints"]

    with monkeypatch.context() as patch:
        _tail_program(patch)
        service = await _open(tmp_path / "run")
        try:
            # A fork from an anchor the earlier program wrote keeps v1.
            child = await _fork_at_first_node(service, run)
            forked = _stored(tmp_path / "run" / "run.db", child)
            assert forked["checkpoints"] and _versions(forked) == {BAR_BUILDER_STATE_SCHEMA_VERSION}
        finally:
            await service.shutdown(step_timeout=5)


def _without_state(stored):
    rows = {
        table: [{key: value for key, value in row.items() if key not in STATE_BOUND.get(table, ())}
                for row in stored[table]]
        for table in TABLES if table not in ("replay_review_event_anchor", "replay_review_actor_anchor")
    }
    rows["projections"] = [
        {**projection, "account_hash": None,
         "tracks": [{**track, "state_hash": None} for track in projection["tracks"]]}
        for projection in stored["projections"]
    ]
    return rows


@pytest.mark.anyio
async def test_new_hedge_run_with_a_tail_keeps_money_events_curves_and_review_values(tmp_path, monkeypatch):
    _seven_minutes(monkeypatch)
    results = {}
    for name, program in (("whole", _earlier_program), ("tail", _tail_program)):
        for restart in (False, True):
            folder = f"{name}-restarted" if restart else name
            with monkeypatch.context() as patch:
                program(patch)
                service, run, command = await _start(tmp_path, folder)
                try:
                    if restart:
                        # A fresh restore starts each window at its tail.
                        written = await _session_hashes(service, run)
                        await service.shutdown(step_timeout=5)
                        service = await _open(tmp_path / folder)
                        assert await _session_hashes(service, run) == written
                    reply, history = await _continue(service, run, command)
                    results[folder] = (reply, history, _stored(tmp_path / folder / "run.db", run))
                    if folder == "tail":
                        # A fork from a v2 anchor restores and keeps writing v2.
                        child = await _fork_at_first_node(service, run)
                        forked = _stored(tmp_path / folder / "run.db", child)
                        assert forked["checkpoints"]
                        assert _versions(forked) == {BAR_BUILDER_TAIL_STATE_SCHEMA_VERSION}
                finally:
                    await service.shutdown(step_timeout=5)
    for suffix in ("", "-restarted"):
        _, whole_history, whole = results["whole" + suffix]
        _, tail_history, tail = results["tail" + suffix]
        assert _versions(whole) == {BAR_BUILDER_STATE_SCHEMA_VERSION}
        assert _versions(tail) == {BAR_BUILDER_TAIL_STATE_SCHEMA_VERSION}
        # Ledger rows and chain, fills, orders, legs, global events and
        # blocks, intervals, curves, global checkpoints and equity values are
        # identical. Review rows and samples differ only where they commit to
        # a state hash.
        assert _without_state(tail) == _without_state(whole)
        for key in whole_history:
            if not key.endswith("-states"):
                assert tail_history[key] == whole_history[key], key
        assert tail["projections"] != whole["projections"]
        # Checkpoints differ only in the serialized closed bars and the
        # hashes over them.
        for left, right in zip(whole["checkpoints"], tail["checkpoints"], strict=True):
            assert left[:2] == right[:2]
            old_state, new_state = left[4]["component_state"], right[4]["component_state"]
            old_nested = old_state["bar_builder"]["bar_builder"]
            new_nested = new_state["bar_builder"]["bar_builder"]
            retained = min(old_nested["closed_count"], 4)
            assert new_nested["closed_bars"] == old_nested["closed_bars"][len(old_nested["closed_bars"]) - retained:]
            assert new_nested["closed_prefix_count"] == old_nested["closed_count"] - retained
            for key in ("closed_count", "closed_chain_hash", "max_closed_bars", "active_bar"):
                assert new_nested[key] == old_nested[key], key
            assert {key: value for key, value in new_state.items() if key not in ("bar_builder", "state_hash")} == {
                key: value for key, value in old_state.items() if key not in ("bar_builder", "state_hash")}


@pytest.mark.anyio
@pytest.mark.parametrize("tail", [False, True], ids=["written-before-the-tail", "tail"])
async def test_recovery_replays_a_command_tail_over_either_state(tmp_path, monkeypatch, tail):
    from tests.test_replay_recovery import _durable_session, _service

    # The BAR fixture keeps a 24-bar window; a 2-bar tail makes the state differ.
    path = tmp_path / "replay.db"
    with monkeypatch.context() as patch:
        if tail:
            patch.setattr(builder_module, "CHECKPOINT_TAIL_BARS", 2)
        else:
            _earlier_program(patch)
        session_id, state_hash, source_sequence = await _durable_session(path)
    # Recovery starts from the initial checkpoint and replays every command,
    # comparing each result with the state hash stored for it.
    with sqlite3.connect(path) as connection:
        connection.execute("UPDATE replay_checkpoint SET payload = X'00' WHERE is_initial = 0")
    monkeypatch.setattr(builder_module, "CHECKPOINT_TAIL_BARS", 2)
    service = await _service(path)
    try:
        snapshot = (await service.get_session(session_id))["snapshot"]
        assert snapshot["state_hash"] == state_hash
        assert snapshot["cursor"]["source_sequence"] == source_sequence
        builder = snapshot["components"]["bar_builder"]
        assert builder["closed_count"] > 2
        assert builder["closed_prefix_count"] == (builder["closed_count"] - 2 if tail else 0)
        assert builder["schema_version"] == (
            BAR_BUILDER_TAIL_STATE_SCHEMA_VERSION if tail else BAR_BUILDER_STATE_SCHEMA_VERSION
        )
    finally:
        await service.shutdown(step_timeout=1.0)


@pytest.mark.anyio
async def test_period_summaries_written_before_the_tail_jump_to_the_same_v1_state(tmp_path, monkeypatch):
    from tests.test_replay_v2_training_phase15 import (
        INTERVAL_MS as BAR_MS,
        ReplayV2CommandType,
        _bar_service,
        _create_acquired_bar_run,
        _v2_command,
    )

    # The earlier program created both runs and the optimized run's summaries
    # (its BAR window is 182 bars). This program then continues both.
    paths = {name: tmp_path / f"{name}.db" for name in ("optimized", "reference")}
    with monkeypatch.context() as patch:
        _earlier_program(patch)
        services = {name: await _bar_service(path, optimized=name == "optimized") for name, path in paths.items()}
        try:
            runs = {name: await _create_acquired_bar_run(service) for name, service in services.items()}
            prepared = await services["optimized"].training.prepare_period_summaries(runs["optimized"][0])
            assert prepared["build"]["candidate_count"] >= 1
        finally:
            for service in services.values():
                await service.shutdown(step_timeout=1.0)
    services = {name: await _bar_service(path, optimized=name == "optimized") for name, path in paths.items()}
    try:
        results, after = {}, {}
        for name, service in services.items():
            run, session = runs[name]
            before = await service.get_session(session)
            await service.training.command(run, _v2_command(
                run, "reacquire", ReplayV2CommandType.ACQUIRE_CONTROLLER, before, {"takeover": False}))
            before = await service.get_session(session)
            target = int(before["snapshot"]["cursor"]["virtual_time_ms"]) + 150 * BAR_MS
            results[name] = await service.training.command(run, _v2_command(
                run, "advance", ReplayV2CommandType.ADVANCE_TO, before, {"virtual_time_ms": target}))
            after[name] = (await service.get_session(session))["snapshot"]
        assert results["optimized"]["data"]["plan"]["mode"] == "CHECKPOINT_JUMP"
        assert results["optimized"]["data"]["summary_skipped_events"] >= 64
        optimized, reference = after["optimized"], after["reference"]
        assert optimized["components"]["bar_builder"]["schema_version"] == BAR_BUILDER_STATE_SCHEMA_VERSION
        assert optimized["components"]["bar_builder"]["closed_count"] > CHECKPOINT_TAIL_BARS
        assert optimized["cursor"] == reference["cursor"]
        assert optimized["components"] == reference["components"]
        assert optimized["state_hash"] == reference["state_hash"] == results["optimized"]["state_hash"]
    finally:
        for service in services.values():
            await service.shutdown(step_timeout=1.0)


# A fixed visible-history duration stops /history at that boundary. A BAR
# chart whose warmup starts before it has only the snapshot for those rows.
BAR_SOURCE_START_MS = 1_710_000_000_000
BAR_ROWS = 260
BAR_WARMUP = 100
BAR_START_MS = BAR_SOURCE_START_MS + 150 * INTERVAL_MS
BAR_NOW_MS = BAR_SOURCE_START_MS + (BAR_ROWS + 2) * INTERVAL_MS


async def _bar_service(path):
    from app.replay.service import ReplayService
    from app.replay.storage import ReplaySQLiteStore
    from tests.fixtures.replay.fakes import FixtureIdentity, make_bar
    from tests.fixtures.replay.service_fakes import ImmutableReplayHistoryFake, replay_settings

    repository = ImmutableReplayHistoryFake()
    for offset, symbol in enumerate(("BTCUSDT", "ETHUSDT"), start=1):
        repository.add_rows(FixtureIdentity("binance", "spot", symbol), "1m", [
            make_bar(BAR_SOURCE_START_MS + index * INTERVAL_MS, price=str(100 * offset + index % 17))
            for index in range(BAR_ROWS)
        ])
    service = ReplayService(
        settings=replace(replay_settings(path), controller_ttl_seconds=600),
        store=ReplaySQLiteStore(path, now_ms=lambda: BAR_NOW_MS),
        repository=repository, now_ms=lambda: BAR_NOW_MS,
        session_id_factory=SessionIdFactory("adapter"), training_run_id_factory=SessionIdFactory("run"),
        native_intervals=lambda _identity: ("1m",),
    )
    await service.start()
    return service


async def _bar_run(service, lookback):
    """A 1m BAR run with a 100-bar warmup and a WARM second market."""
    from app.replay.training.models import TrainingRunCreateRequest

    catalog = await service.catalog(
        warmup_bars=BAR_WARMUP, horizon_ms=100 * INTERVAL_MS, quality_mode="exact", blind_mode=False,
    )
    created = await service.training.create_run(TrainingRunCreateRequest.from_dict({
        "protocol": "replay.v3", "catalog_epoch": catalog["catalog_epoch"], "name": "lookback",
        "source_kind": "BAR", "start_mode": "MANUAL", "exchange": "binance", "market_type": "spot",
        "symbol": "BTCUSDT", "settlement_asset": "USDT", "base_interval": "1m", "display_interval": "1m",
        "requested_start_ms": BAR_START_MS, "indicator_warmup_bars": BAR_WARMUP,
        "visible_history_lookback": lookback, "forward_cache_ms": 100 * INTERVAL_MS,
        "random_seed": None, "initial_equity": "10000", "max_leverage": "3", "maker_fee_bps": "2",
        "taker_fee_bps": "5", "market_slippage_bps": "1", "integrity_mode": "CHALLENGE",
        "time_disclosure_policy": "NONE", "book_mode": "OFF", "margin_mode": "CROSS",
        "position_mode": "ONE_WAY", "account_data_mode": "APPROX_PROXY", "funding_mode": "OFF",
        "allow_rule_changes": False,
    }))
    run, primary = created["run"]["run_id"], created["run"]["adapter_session_id"]
    added = await fixtures._add_track(
        service, run_id=run, selected_session_id=primary, symbol="ETHUSDT", tier="WARM", command_id="add-eth",
    )
    track = added["data"]["track"]
    return run, {"track-1": primary, track["track_id"]: track["adapter_session_id"]}


async def _bar_snapshots(service, sessions):
    return {track: (await service.get_session(session))["snapshot"] for track, session in sessions.items()}


async def _history_opens(service, session, snapshot, before_ms, track):
    page = await service.training.history_page(
        session, track_id=track, before_ms=before_ms,
        revealed_boundary_ms=int(snapshot["cursor"]["virtual_time_ms"]), limit=500,
        data_epoch=str(snapshot["data_epoch"]), history_epoch=None,
    )
    return page["history_boundary_ms"], [bar["open_time_ms"] for bar in page["bars"]]


def _bar_checkpoint_versions(path, sessions):
    with _read_only(path) as db:
        db.row_factory = sqlite3.Row
        rows = db.execute(
            f"SELECT * FROM replay_checkpoint WHERE session_id IN ({','.join('?' * len(sessions))})",
            tuple(sessions.values()),
        ).fetchall()
        return {
            CheckpointCodec().decode(delta.resolve(db, row))["component_state"]["bar_builder"]["schema_version"]
            for row in rows
        }


@pytest.mark.anyio
async def test_bar_run_with_a_lookback_shorter_than_its_warmup_keeps_the_whole_window(tmp_path, monkeypatch):
    # 30 minutes visible, 100 warmup bars: /history stops 70 bars after the
    # first warmup bar, which only the snapshot can show. Such a run writes
    # what the earlier program wrote, through advance and restart.
    lookback = {"mode": "DURATION", "duration_ms": 30 * INTERVAL_MS}
    results = {}
    for name, program in (("earlier", _earlier_program), ("now", lambda patch: None)):
        path = tmp_path / name / "run.db"
        path.parent.mkdir()
        with monkeypatch.context() as patch:
            program(patch)
            service = await _bar_service(path)
            try:
                run, sessions = await _bar_run(service, lookback)
                created = await _bar_snapshots(service, sessions)
                primary = sessions["track-1"]
                await fixtures._acquire(service, run_id=run, selected_session_id=primary, command_id="acquire")
                await service.training.command(run, fixtures._command(
                    run, "advance", C.ADVANCE_TO, await service.get_session(primary),
                    {"virtual_time_ms": BAR_START_MS + 40 * INTERVAL_MS},
                ))
                advanced = await _bar_snapshots(service, sessions)
            finally:
                await service.shutdown(step_timeout=5)
            service = await _bar_service(path)
            try:
                restored = await _bar_snapshots(service, sessions)
                histories = {
                    track: await _history_opens(
                        service, session, restored[track],
                        restored[track]["components"]["bar_builder"]["closed_bars"][0]["open_time_ms"], track,
                    )
                    for track, session in sessions.items()
                }
            finally:
                await service.shutdown(step_timeout=5)
        results[name] = (created, advanced, restored, histories, _bar_checkpoint_versions(path, sessions))
    assert results["now"] == results["earlier"]
    created, advanced, restored, histories, versions = results["now"]
    assert versions == {BAR_BUILDER_STATE_SCHEMA_VERSION}
    assert len(advanced["track-1"]["components"]["bar_builder"]["closed_bars"]) == BAR_WARMUP + 40
    first_warmup_ms = BAR_START_MS - BAR_WARMUP * INTERVAL_MS
    for track, snapshot in created.items():
        state = snapshot["components"]["bar_builder"]
        assert state["schema_version"] == BAR_BUILDER_STATE_SCHEMA_VERSION
        assert state["max_closed_bars"] > CHECKPOINT_TAIL_BARS
        assert [bar["open_time_ms"] for bar in state["closed_bars"]] == [
            first_warmup_ms + index * INTERVAL_MS for index in range(BAR_WARMUP)
        ]
        assert restored[track]["components"] == advanced[track]["components"]
        # History refuses what the snapshot shows before the lookback.
        boundary, opens = histories[track]
        assert boundary == BAR_START_MS - 30 * INTERVAL_MS > first_warmup_ms
        assert opens == []


@pytest.mark.anyio
@pytest.mark.parametrize("lookback", [
    {"mode": "DURATION", "duration_ms": BAR_WARMUP * INTERVAL_MS},
    {"mode": "ALL_AVAILABLE", "duration_ms": None},
], ids=["lookback-covers-the-warmup", "all-available"])
async def test_bar_run_whose_history_reaches_its_warmup_writes_the_tail(tmp_path, lookback):
    service = await _bar_service(tmp_path / "run.db")
    try:
        _, sessions = await _bar_run(service, lookback)
        first_warmup_ms = BAR_START_MS - BAR_WARMUP * INTERVAL_MS
        omitted = [first_warmup_ms + index * INTERVAL_MS for index in range(BAR_WARMUP - CHECKPOINT_TAIL_BARS)]
        for track, snapshot in (await _bar_snapshots(service, sessions)).items():
            state = snapshot["components"]["bar_builder"]
            assert state["schema_version"] == BAR_BUILDER_TAIL_STATE_SCHEMA_VERSION
            assert state["closed_prefix_count"] == len(omitted)
            tail_start_ms = state["closed_bars"][0]["open_time_ms"]
            assert tail_start_ms == first_warmup_ms + len(omitted) * INTERVAL_MS
            # History serves every warmup row the tail leaves out.
            boundary, opens = await _history_opens(service, sessions[track], snapshot, tail_start_ms, track)
            assert boundary <= first_warmup_ms
            assert opens[-len(omitted):] == omitted
    finally:
        await service.shutdown(step_timeout=5)
