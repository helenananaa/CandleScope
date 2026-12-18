"""HEDGE tape review nodes per mark window: one for new runs, two for older ones.

Training schema v33 records the rule per run in replay_training_run.hedge_review_nodes.
Runs written before v33, and their forks, keep a node at the median trade time
and one at the end of each tape range. New runs keep only the end. Money,
ledger, global events, curves and every other review event are the same under
both rules.
"""

from __future__ import annotations

import shutil
import sqlite3
from contextlib import closing
from dataclasses import replace

import pytest

from app.replay.canonical import canonical_sha256
from app.replay.training.control_rules import virtual_event_time_ms
from app.replay.training.review import ReviewRecorder
from app.replay.training.schema import TRAINING_SCHEMA_VERSION
from tests.fixtures.replay.service_fakes import SessionIdFactory
from tests.test_replay_hedge_tape_cohort_batch import _assert_complete_global_prefix
from tests.test_replay_hedge_tape_interval import C, fixtures, make_run

pytestmark = pytest.mark.anyio

MARKS = ["200", "200", "200", "206", "201", "209", "210", "211"]


def _seven_minutes(monkeypatch):
    source = fixtures._multi_trade_sources
    monkeypatch.setattr(fixtures, "TRADE_REPLAY_MINUTES", 7)
    monkeypatch.setattr(fixtures, "TRADE_NOW_MS", fixtures.TRADE_REPLAY_START_MS + 10 * 60000)
    monkeypatch.setattr(fixtures, "_multi_trade_sources",
                        lambda *a, **kw: source(*a, trades_per_minute=16, **kw))


def _read_only(path):
    return closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True))


async def _history(service, run):
    """Everything the review rule may change, and everything it must not."""

    def read(c):
        def rows(sql):
            return [tuple(r) for r in c.execute(sql, (run,))]

        others = [
            (row["category"], row["event_type"], row["ledger_tail_hash"],
             ReviewRecorder.decode_event_projection(c, event=row)["domain"]["equity"])
            for row in c.execute(
                "SELECT * FROM replay_review_timeline_event WHERE run_id=? "
                "AND event_type<>'HEDGE_TAPE_INTERVAL' ORDER BY timeline_sequence", (run,))
        ]
        return dict(
            nodes=rows("SELECT virtual_time_ms,source_sequence FROM replay_review_timeline_event "
                       "WHERE run_id=? AND event_type='HEDGE_TAPE_INTERVAL' ORDER BY timeline_sequence"),
            node_anchors=rows("SELECT COUNT(*) FROM replay_review_event_anchor AS a "
                              "JOIN replay_review_timeline_event AS e USING(run_id,timeline_sequence) "
                              "WHERE a.run_id=? AND e.event_type='HEDGE_TAPE_INTERVAL' "
                              "GROUP BY a.timeline_sequence ORDER BY a.timeline_sequence"),
            intervals=rows("SELECT command_id,start_time_ms,end_time_ms FROM replay_multi_bar_interval "
                           "WHERE run_id=? AND json_extract(basis_json,'$.schema')='multi-tape-interval.v2' "
                           "ORDER BY end_time_ms"),
            curves=rows("SELECT COUNT(*) FROM replay_prepared_curve WHERE run_id=?")[0][0],
            others=others,
            ledger=rows("SELECT ledger_sequence,posting_id,track_id,kind,cash_delta,virtual_time_ms,"
                        "source_sequence,entry_hash FROM replay_training_contract_ledger "
                        "WHERE run_id=? ORDER BY ledger_sequence"),
            excursions=rows("SELECT track_id,position_side,highest_mark,lowest_mark "
                            "FROM replay_training_trade_projection WHERE run_id=? ORDER BY track_id,position_side"),
        )

    history = await service.store.run_extension_read(read)
    history["events"] = await service.training.store.global_events(run)
    portfolio = (await service.training.get_market_tracks(run))["portfolio"]
    history["portfolio"] = {key: portfolio[key] for key in (
        "equity", "cash_balance", "unrealized_pnl", "fees_paid", "positions", "orders", "fills")}
    for resolution in ("EVENT", "1M"):
        samples = (await service.training.equity(run, resolution=resolution, limit=1000))["samples"]
        # Revision, state hash and interval reference say where a sample was
        # read from: a node's checkpoint or an interval. Values must not move.
        history[resolution] = [
            {key: value for key, value in sample.items()
             if key not in ("revision", "state_hash", "interval_reference")}
            for sample in samples
        ]
        history[resolution + "-states"] = {
            sample["source_sequence"]: sample["state_hash"] for sample in samples if sample.get("state_hash")
        }
    history["audit"] = (await service.training.audit_account(run))["status"]
    return history


def _assert_nodes_at_range_ends(one, two):
    for history in (one, two):
        assert history["audit"] == "PASS"
        # Each node sits at the end of its own interval, with one anchor per
        # track. Each interval has one curve.
        assert history["nodes"] == [] or history["node_anchors"] == [(2,)] * len(history["nodes"])
        assert [at for at, _ in history["nodes"]] == [end for _, _, end in history["intervals"]]
        assert history["curves"] == len(history["intervals"])
    # The older rule adds one node inside each range. Both keep its end.
    assert not [cid for cid, _, _ in one["intervals"] if ":tape:0:" in cid]
    assert [cid for cid, _, _ in two["intervals"][1::2]] == [cid for cid, _, _ in one["intervals"]]
    assert all(":tape:0:" in cid for cid, _, _ in two["intervals"][::2])
    assert two["nodes"][1::2] == one["nodes"]
    for key in ("events", "ledger", "excursions", "portfolio", "others", "EVENT", "1M"):
        assert one[key] == two[key], key
    for resolution in ("EVENT", "1M"):
        # A sample at a dropped node now refers to its interval instead.
        assert one[resolution + "-states"].items() <= two[resolution + "-states"].items()


async def test_one_review_node_per_hedge_mark_window_keeps_money_events_and_curves(tmp_path, monkeypatch):
    _seven_minutes(monkeypatch)
    results = {}
    for nodes in (2, 1):
        service, run, _sid, req, send = await make_run(
            tmp_path / str(nodes), enabled=True, track_count=2, track_marks=MARKS, review_nodes=nodes,
        )
        try:
            binding = await service.training.store.run_binding(run)
            assert binding["hedge_review_nodes"] == nodes
            start = virtual_event_time_ms(binding, req.requested_start_ms + 125000)
            await send("past-funding", C.ADVANCE_TO, dict(virtual_time_ms=start, stop_on_event=False))
            await send("advance", C.ADVANCE_TO, dict(virtual_time_ms=start + 180000, stop_on_event=True))
            await _assert_complete_global_prefix(service, run)
            results[nodes] = await _history(service, run)
        finally:
            await service.shutdown(step_timeout=5)
    one, two = results[1], results[2]
    # Ranges before and inside three mark windows.
    assert len(one["nodes"]) >= 4
    assert len(two["nodes"]) == 2 * len(one["nodes"])
    _assert_nodes_at_range_ends(one, two)


async def test_fill_inside_a_mark_window_is_a_boundary_under_both_rules(tmp_path, monkeypatch):
    source = fixtures._multi_trade_sources
    monkeypatch.setattr(fixtures, "_multi_trade_sources",
                        lambda *a, **kw: source(*a, trades_per_minute=60, **kw))
    results = {}
    for nodes in (2, 1):
        service, run, _sid, req, send = await make_run(
            tmp_path / str(nodes), enabled=True, track_count=2, sides=("LONG",), review_nodes=nodes,
        )
        try:
            # Track 2 trades 5 ms after track 1 and moves up one step a minute.
            # Its first print through 202 fills this order after track 1 has
            # already traded in the same mark window.
            await send("limit", C.PLACE_ORDER, {
                "client_order_id": "limit", "side": "SELL", "position_side": "LONG", "order_type": "LIMIT",
                "quantity": "1", "reduce_only": True, "limit_price": "202", "stop_price": None,
            })
            await send("advance", C.ADVANCE_TO, dict(
                virtual_time_ms=req.requested_start_ms + 4 * 60000 - 1, stop_on_event=False))
            await _assert_complete_global_prefix(service, run)
            results[nodes] = history = await _history(service, run)
            timeline = await service.store.run_extension_read(lambda c: [tuple(row) for row in c.execute(
                "SELECT category,event_type,virtual_time_ms FROM replay_review_timeline_event "
                "WHERE run_id=? ORDER BY timeline_sequence", (run,))])
        finally:
            await service.shutdown(step_timeout=5)
        fill = next(at for category, _, at in timeline if category == "FILL" and at > req.requested_start_ms + 60000)
        group = {kind for category, kind, at in timeline if at == fill and category != "SYSTEM"}
        assert {"FILL", "LEDGER_POSTING", "ORDER_STATE", "POSITION_STATE"} <= group
        # A tape range of the same mark window stops before the fill and the
        # next one starts with it.
        assert not any(start < fill <= end for _, start, end in history["intervals"])
        assert any(end < fill and end // 60000 == fill // 60000 for _, _, end in history["intervals"])
        assert any(start == fill for _, start, _ in history["intervals"])
    _assert_nodes_at_range_ends(results[1], results[2])


@pytest.mark.parametrize("budget", [34, 8], ids=["partial-last-window", "window-over-budget"])
@pytest.mark.parametrize("nodes", [1, 2])
async def test_batch_limit_does_not_add_a_review_point_inside_a_mark_window(tmp_path, monkeypatch, nodes, budget):
    from app.replay.sources import prepared_tape
    from app.replay.training import tape_phases

    generate = fixtures._multi_trade_sources
    monkeypatch.setattr(fixtures, "_multi_trade_sources", lambda *a, **kw: generate(
        *a, **kw, trades_per_minute=12,
    ))
    monkeypatch.setattr(fixtures, "TRADE_REPLAY_MINUTES", 14)
    monkeypatch.setattr(fixtures, "TRADE_NOW_MS", fixtures.TRADE_REPLAY_START_MS + 20 * 60000)
    # With 34 trades per track, two complete minutes fit, followed by a
    # partial third minute on both markets. With 8, every mark window is
    # larger than one batch. The number of speculative minutes must not
    # change review nodes, anchors, ordering or valuation history.
    monkeypatch.setattr(tape_phases, "MAX_EVENTS_PER_TRACK", budget)

    async def run_to_limit(limit):
        service, run, _, req, send = await make_run(
            tmp_path / str(limit), enabled=True, track_count=2, sides=("LONG",),
            track_marks=[str(200 + i % 4) for i in range(15)], review_nodes=nodes,
        )
        try:
            binding = await service.training.store.run_binding(run)
            start = virtual_event_time_ms(binding, req.requested_start_ms + 125000)
            await send("start", C.ADVANCE_TO, dict(virtual_time_ms=start, stop_on_event=False))
            target = virtual_event_time_ms(binding, req.requested_start_ms + 12 * 60000 - 1)
            init = prepared_tape.TapeReadAhead.__init__

            def choose(ahead):
                init(ahead)
                ahead.window_limit = limit

            with monkeypatch.context() as patch:
                patch.setattr(prepared_tape.TapeReadAhead, "__init__", choose)
                patch.setattr(prepared_tape, "next_window_limit", lambda *a, **kw: limit)
                reply = await send("go", C.ADVANCE_TO, dict(virtual_time_ms=target, stop_on_event=True))
            assert reply["cursor"]["source_sequence"] == 144
            assert (await service.training.audit_account(run))["status"] == "PASS"

            def frames(c):
                return [(row["event_type"], row["virtual_time_ms"], row["event_hash"],
                         canonical_sha256(ReviewRecorder.decode_event_projection(c, event=row)))
                        for row in c.execute("SELECT * FROM replay_review_timeline_event "
                                             "WHERE run_id=? ORDER BY timeline_sequence", (run,))]

            def ends(c):
                return [row[0] for row in c.execute(
                    "SELECT end_time_ms FROM replay_multi_bar_interval WHERE run_id=? "
                    "AND json_extract(basis_json,'$.schema')='multi-tape-interval.v2' ORDER BY end_time_ms",
                    (run,))]

            return (reply["cursor"], await service.training.store.global_events(run),
                    await service.store.run_extension_read(frames),
                    await service.store.run_extension_read(ends))
        finally:
            await service.shutdown(step_timeout=3)

    reference = await run_to_limit(1)
    assert await run_to_limit(6) == reference
    _, _, frames, ends = reference
    assert [at for kind, at, _, _ in frames if kind == "HEDGE_TAPE_INTERVAL"] == ends
    if budget == 8:
        # A window larger than the per-track budget is cut at the budget,
        # and the cut keeps a node, as the first range of an advance does.
        minutes = [end // 60000 for end in ends]
        assert max(minutes.count(minute) for minute in minutes) > nodes


def _history_rows(path, run):
    tables = (
        "replay_review_timeline_event", "replay_review_event_anchor", "replay_review_actor_anchor",
        "replay_training_contract_ledger", "replay_multi_bar_interval", "replay_prepared_curve",
        "replay_training_global_checkpoint",
    )
    with _read_only(path) as db:
        rows = {table: [tuple(row) for row in db.execute(
            f"SELECT * FROM {table} WHERE run_id=? ORDER BY 1,2,3", (run,))] for table in tables}
        rows["replay_checkpoint"] = [tuple(row) for row in db.execute(
            "SELECT c.* FROM replay_checkpoint AS c JOIN replay_training_market_track AS t "
            "ON t.adapter_session_id=c.session_id WHERE t.run_id=? ORDER BY 1,2", (run,))]
    return rows


async def test_v32_database_keeps_two_review_nodes_for_existing_hedge_runs(tmp_path, monkeypatch):
    _seven_minutes(monkeypatch)
    root = tmp_path / "run"
    path = root / "run.db"
    # A run created by a v32 release keeps two nodes from its first advance.
    service, run, sid, req, send = await make_run(
        root, enabled=True, track_count=2, track_marks=MARKS, review_nodes=2,
    )
    try:
        binding = await service.training.store.run_binding(run)
        start = virtual_event_time_ms(binding, req.requested_start_ms + 125000)
        await send("past-funding", C.ADVANCE_TO, dict(virtual_time_ms=start, stop_on_event=False))
        await send("first", C.ADVANCE_TO, dict(virtual_time_ms=start + 60000, stop_on_event=True))
        command = fixtures._command(run, "continue", C.ADVANCE_TO, await service.get_session(sid),
                                    dict(virtual_time_ms=start + 180000, stop_on_event=True))
    finally:
        await service.shutdown(step_timeout=5)
    # "current" continues the same run in a v33 database that stores 2.
    shutil.copytree(root, tmp_path / "current")
    with closing(sqlite3.connect(path, isolation_level=None)) as db:
        db.execute("ALTER TABLE replay_training_run DROP COLUMN hedge_review_nodes")
        db.execute("UPDATE replay_training_schema_version SET version=32")
        run_row = tuple(db.execute("SELECT * FROM replay_training_run WHERE run_id=?", (run,)).fetchone())
    before = _history_rows(path, run)
    written = len(before["replay_review_timeline_event"])
    assert [row for row in before["replay_review_timeline_event"] if row[4] == "HEDGE_TAPE_INTERVAL"]

    async def open_service(folder):
        opened = await fixtures._trade_service(
            folder / "run.db", archive_root=folder / "tape",
            symbols=("BTCUSDT", "ETHUSDT"), symbol_time_offset_ms=5,
        )
        opened.settings = replace(opened.settings, replay_fast_forward_optimization_enabled=True,
                                  controller_ttl_seconds=600)
        return opened

    continued = {}
    for folder in (root, tmp_path / "current"):
        service = await open_service(folder)
        try:
            if folder == root:
                copy = path.with_name(f"{path.name}.pre-replay-training-v32-to-v{TRAINING_SCHEMA_VERSION}.sqlite")
                with _read_only(copy) as db:
                    assert db.execute("SELECT version FROM replay_training_schema_version").fetchone() == (32,)
                    assert "hedge_review_nodes" not in {
                        row[1] for row in db.execute("PRAGMA table_info(replay_training_run)")}
                # The upgrade adds the column with 2 and rewrites no history.
                assert _history_rows(path, run) == before
                with _read_only(path) as db:
                    upgraded = tuple(db.execute("SELECT * FROM replay_training_run WHERE run_id=?", (run,)).fetchone())
                assert upgraded == (*run_row, 2)
            assert (await service.training.store.run_binding(run))["hedge_review_nodes"] == 2
            reply = await service.training.command(run, command)
            assert (await service.training.audit_account(run))["status"] == "PASS"
            await _assert_complete_global_prefix(service, run)
            continued[folder.name] = (reply, _history_rows(folder / "run.db", run))
        finally:
            await service.shutdown(step_timeout=5)
    # The upgraded run continues exactly like a run that already stores 2.
    assert continued["run"] == continued["current"]
    reply, after = continued["run"]
    intervals = [row for row in after["replay_multi_bar_interval"] if row not in before["replay_multi_bar_interval"]]
    tape = sorted((row[3], row[1]) for row in intervals if ":tape:" in row[1])
    assert len(tape) >= 4
    # Two nodes per range: one inside it, then its end.
    assert all(":tape:0:" in cid for _, cid in tape[::2]) and all(":tape:1:" in cid for _, cid in tape[1::2])
    nodes = [row for row in after["replay_review_timeline_event"][written:] if row[4] == "HEDGE_TAPE_INTERVAL"]
    assert sorted(row[7] for row in nodes) == [end for end, _ in tape]

    service = await open_service(root)
    try:
        # A restart returns the stored reply for the same command.
        assert await service.training.command(run, command) == reply
        # A fork from a node inside a range inherits the two-node rule. The
        # reopened test service would hand out its first IDs again.
        service._session_id_factory = SessionIdFactory("fork-session")
        service.training._run_id_factory = SessionIdFactory("fork-run")
        review = await service.training.start_review(run, event_id=nodes[0][2])
        fork = await service.training.fork_run(run, event_id=review["selected_event_id"])
        child = fork["run"]["run_id"]
        assert (await service.training.store.run_binding(child))["hedge_review_nodes"] == 2
        assert (await service.training.audit_account(child))["status"] == "PASS"
    finally:
        await service.shutdown(step_timeout=5)
