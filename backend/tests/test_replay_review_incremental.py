"""Committed review snapshots outlive the short-lived actor checkpoint ring."""

import asyncio
import json
import sqlite3
import threading
from contextlib import closing

import pytest

from app.replay.checkpoints import CheckpointCodec
from app.replay.storage import checkpoint_delta
from app.replay.training.anchor_codec import DELTA_MAGIC, resolve_anchor
from app.replay.training.errors import TrainingRunError
from app.replay.training.review import ReviewRecorder
from app.replay.training.schema import TRAINING_SCHEMA_VERSION, migrate_training_schema
from tests.test_replay_hedge_tape_interval import C, fixtures, make_run


@pytest.mark.anyio
async def test_review_worker_rechecks_same_count_edits_and_never_owns_writer(tmp_path, monkeypatch):
    from app.replay.training import review, tape_phases
    from app.replay.training.control_rules import virtual_event_time_ms
    from tests.test_replay_tape_phases import arguments

    source = fixtures._multi_trade_sources
    monkeypatch.setattr(fixtures, "TRADE_REPLAY_MINUTES", 7)
    monkeypatch.setattr(fixtures, "TRADE_NOW_MS", fixtures.TRADE_REPLAY_START_MS + 10 * 60000)
    monkeypatch.setattr(fixtures, "_multi_trade_sources",
                        lambda *a, **kw: source(*a, trades_per_minute=16, **kw))
    service, run, sid, request, send = await make_run(
        tmp_path / "history", enabled=True, track_count=2,
        track_marks=["200", "200", "200", "206", "201", "209", "210", "211"],
    )
    release, entered = threading.Event(), threading.Event()
    task = None
    try:
        binding = await service.training.store.run_binding(run)
        start = virtual_event_time_ms(binding, request.requested_start_ms + 125000)
        await send("funding", C.ADVANCE_TO, dict(virtual_time_ms=start, stop_on_event=False))
        kwargs = await arguments(service, run, sid)
        kwargs.update(target=start + 180000,
                      runtime_snapshot=await service.training.hedge_inputs.runtime_snapshot(run))
        await service.store.run_extension_write(lambda db: db.execute(
            "INSERT INTO replay_review_marker VALUES(?,?,?,?,?,?,?,?)",
            (run, "test", "marker", "old", "sha256:" + "a"*64, start, 1, 1),
        ).rowcount)
        original = review.PreparedReview.prepare
        main = threading.get_ident()

        def refuse(db, owner):
            raise RuntimeError("review worker failed")

        before = [await service.get_session_state(key) for key in service._sessions]
        with monkeypatch.context() as failing:
            failing.setattr(review.PreparedReview, "prepare", staticmethod(refuse))
            with pytest.raises(RuntimeError, match="review worker failed"):
                await asyncio.wait_for(tape_phases.try_advance(service.training, **kwargs), 5)
        assert [await service.get_session_state(key) for key in service._sessions] == before
        assert not service._multi_mutation_groups

        def gated(db, owner):
            assert threading.get_ident() != main and db.execute("PRAGMA query_only").fetchone()[0]
            prepared = original(db, owner)
            assert prepared.fields["markers"][0]["text"] == "old"
            entered.set()
            assert release.wait(10)
            return prepared

        monkeypatch.setattr(review.PreparedReview, "prepare", staticmethod(gated))
        task = asyncio.create_task(tape_phases.try_advance(service.training, **kwargs))
        assert await asyncio.to_thread(entered.wait, 5)
        changed = await asyncio.wait_for(service.store.run_extension_write(lambda db: db.execute(
            "UPDATE replay_review_marker SET text=?,content_hash=? WHERE run_id=?",
            ("updated", "sha256:" + "b"*64, run),
        ).rowcount), 2)
        assert changed == 1
        release.set()
        assert await task is not None

        def check(db):
            event = db.execute(
                "SELECT * FROM replay_review_timeline_event WHERE run_id=? ORDER BY timeline_sequence DESC LIMIT 1",
                (run,),
            ).fetchone()
            frame = ReviewRecorder.decode_event_projection(db, event=event)
            assert frame["markers"][0]["text"] == "updated"
        await service.store.run_extension_read(check)
    finally:
        release.set()
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
        await service.shutdown(step_timeout=5)


@pytest.mark.anyio
@pytest.mark.parametrize("nodes", [1, 2])
@pytest.mark.parametrize("margin", ["CROSS", "ISOLATED"])
async def test_mark_batch_restarts_budgets_and_fee_totals_on_busy_retry(tmp_path, monkeypatch, margin, nodes):
    from app.replay.training import review, tape_phases
    from app.replay.training.control_rules import virtual_event_time_ms
    from app.replay.training.persistence import account_marks, liquidation
    from tests.test_replay_tape_phases import arguments

    source = fixtures._multi_trade_sources
    monkeypatch.setattr(fixtures, "TRADE_REPLAY_MINUTES", 7)
    monkeypatch.setattr(fixtures, "TRADE_NOW_MS", fixtures.TRADE_REPLAY_START_MS + 10 * 60000)
    monkeypatch.setattr(fixtures, "_multi_trade_sources",
                        lambda *a, **kw: source(*a, trades_per_minute=16, **kw))
    service, run, sid, request, send = await make_run(
        tmp_path / "batch", enabled=True, track_count=2, margin=margin,
        track_marks=["200", "200", "200", "206", "201", "209", "210", "211"],
        review_nodes=nodes,
    )
    try:
        store = service.training.store
        binding = await store.run_binding(run)
        start = virtual_event_time_ms(binding, request.requested_start_ms + 125000)
        await send("funding", C.ADVANCE_TO, dict(virtual_time_ms=start, stop_on_event=False))
        kwargs = await arguments(service, run, sid)
        kwargs.update(target=start + 180000,
                      runtime_snapshot=await service.training.hedge_inputs.runtime_snapshot(run))
        service.store._max_recent_checkpoints = 1
        original = service.store.commit_command_phases
        prune = service.store._prune_checkpoints
        load = review._AnchorBatch.load
        detect = liquidation.detect_contract_liquidations
        totals = account_marks.hedge_accounting_totals_by_leg
        budgets, inputs, checks, pruned = [], [], [], []
        attempts = 0

        def count_totals(db, **kw):
            result = totals(db, **kw)
            inputs.append(result)
            return result

        def count_checks(db, **kw):
            result = detect(db, **kw)
            shared = kw["mark_accounting"]
            assert shared.totals == totals(db, run_id=run)
            checks.append(shared)
            return result

        def count_budget(db, owner):
            batch = load(db, owner)
            budgets.append(batch.used_bytes)
            return batch

        def prune_once(db, session):
            pruned.append(session)
            return prune(db, session)

        async def inject_busy(phases):
            # Three mark windows, one or two phases each.
            assert len(phases) == 3 * nodes
            wrapped = []
            for i, (rows, pre, post) in enumerate(phases):
                def verify(db, i=i, post=post):
                    nonlocal attempts
                    post(db)
                    used = db.execute(
                        "SELECT SUM(stored_bytes) FROM replay_review_actor_anchor WHERE run_id=?", (run,)
                    ).fetchone()[0]
                    assert store._review._tape_tail.anchor_bytes == used
                    if i == len(phases) - 1:
                        attempts += 1
                        if attempts == 1:
                            raise sqlite3.OperationalError("database is locked")
                wrapped.append((rows, pre, verify))
            return await original(wrapped)

        with monkeypatch.context() as patch:
            patch.setattr(service.store, "commit_command_phases", inject_busy)
            patch.setattr(service.store, "_prune_checkpoints", prune_once)
            patch.setattr(review._AnchorBatch, "load", staticmethod(count_budget))
            patch.setattr(account_marks, "hedge_accounting_totals_by_leg", count_totals)
            patch.setattr(liquidation, "detect_contract_liquidations", count_checks)
            assert await tape_phases.try_advance(service.training, **kwargs) is not None
        assert attempts == 2 and len(budgets) == 2 and budgets[0] == budgets[1]
        assert len(inputs) == 2 and inputs[0] is not inputs[1]
        # Every mark is still checked once per attempt under either rule.
        assert len(checks) == 6
        assert all(item.totals is inputs[i // 3] for i, item in enumerate(checks))
        assert sorted(pruned) == sorted(service._sessions)
        for session in pruned:
            points = await service.store.load_valid_checkpoints(session)
            assert len(points) == 2 and sum(p.is_initial for p in points) == 1
        assert (await service.training.audit_account(run))["status"] == "PASS"
    finally:
        await service.shutdown(step_timeout=5)


@pytest.mark.anyio
@pytest.mark.parametrize("margin", ["CROSS", "ISOLATED"])
async def test_pinned_review_matches_full_account_and_rechecks_changed_mark_inputs(tmp_path, margin):
    from app.replay.training.persistence.account_marks import apply_hedge_mark_projection
    from app.replay.training.review_account import capture_account

    service, run, _, _, _ = await make_run(
        tmp_path / "pinned", enabled=True, track_count=2, margin=margin,
    )
    try:
        def verify(db):
            full = capture_account(db, run)
            assert full["status"] == "EXACT_SNAPSHOT"
            assert capture_account(db, run, tape_review=True) == full
            cache = {}
            def project():
                apply_hedge_mark_projection(db, run_id=run, now_ms=fixtures.TRADE_NOW_MS, phase_marks=cache)
            db.execute("SAVEPOINT mark_inputs")
            project()
            project()
            first = dict(cache)
            project()
            assert len(first) == 2 and all(cache[key] is value for key, value in first.items())
            db.execute("""UPDATE replay_training_market_track
                          SET account_json=json_set(account_json, '$.cash_balance', '9876')
                          WHERE run_id=? AND track_id='track-2'""", (run,))
            project()
            assert cache["track-1"] is first["track-1"]
            assert cache["track-2"] is not first["track-2"]
            assert json.loads(cache["track-2"][1][1])["cash_balance"] == "9876"
            db.execute("""UPDATE replay_hedge_track_public_projection SET state_json='{}'
                          WHERE run_id=? AND track_id='track-1'""", (run,))
            with pytest.raises(TrainingRunError) as error:
                project()
            assert error.value.code == "HEDGE_PINNED_MARK_UNAVAILABLE"
            db.execute("ROLLBACK TO mark_inputs")
            db.execute("RELEASE mark_inputs")

        await service.store.run_extension_write(verify)
    finally:
        await service.shutdown(step_timeout=5)


def test_training_30_adds_review_lookup_and_preserves_schema_on_reopen():
    with closing(sqlite3.connect(":memory:")) as db:
        migrate_training_schema(db, now_ms=1)
        db.execute("DROP INDEX idx_replay_review_anchor_digest")
        db.execute("UPDATE replay_training_schema_version SET version=30")
        migrate_training_schema(db, now_ms=2)
        migrate_training_schema(db, now_ms=3)
        assert db.execute("SELECT version,applied_at_ms FROM replay_training_schema_version").fetchone() == (
            TRAINING_SCHEMA_VERSION, 2)
        assert db.execute("SELECT 1 FROM sqlite_master WHERE name='idx_replay_review_anchor_digest'").fetchone()


@pytest.mark.anyio
@pytest.mark.parametrize(
    "policy,early_rotation",
    [("NONE", False), ("HIDE_ALL", False), ("NONE", True)],
    ids=["NONE", "HIDE_ALL", "early-rotation"],
)
async def test_independent_review_after_prune_restart_and_damage(tmp_path, monkeypatch, policy, early_rotation):
    from app.replay import multi_actor_batch
    from app.replay.training.control_rules import virtual_event_time_ms

    monkeypatch.setattr(checkpoint_delta, "MIN_BYTES", 0)
    monkeypatch.setattr(checkpoint_delta, "BASE_INTERVAL", 4)
    monkeypatch.setattr(multi_actor_batch, "_MIN_PLAN_BYTES", 0)
    predicted = set()
    if early_rotation:
        # A small checkpoint can advance the phase ordinal without using
        # the base. Force that prediction for every eligible plan. SQLite
        # still decides when the actual base changes.
        from app.replay.checkpoints import CheckpointPlan

        prepare = checkpoint_delta.prepare_delta

        def predict_rotation(payload, basis, ordinal):
            if basis is not None and isinstance(payload, CheckpointPlan):
                ordinal = checkpoint_delta.BASE_INTERVAL - basis[1]
                predicted.add(payload.sha256)
            return prepare(payload, basis, ordinal)

        monkeypatch.setattr(checkpoint_delta, "prepare_delta", predict_rotation)
    source = fixtures._multi_trade_sources
    monkeypatch.setattr(fixtures, "TRADE_REPLAY_MINUTES", 10)
    monkeypatch.setattr(fixtures, "TRADE_NOW_MS", fixtures.TRADE_REPLAY_START_MS + 15 * 60000)
    monkeypatch.setattr(fixtures, "_multi_trade_sources",
                        lambda *a, **kw: source(*a, trades_per_minute=12, **kw))
    root = tmp_path / "run"
    service, run, _, request, send = await make_run(
        root, enabled=True, track_count=2, time_policy=policy,
        track_marks=[str(200 + i) for i in range(11)],
    )
    try:
        service.store._max_recent_checkpoints = 1
        for session in service._sessions.values():
            session.actor._checkpoint_event_interval = 10_000
        binding = await service.training.store.run_binding(run)
        target = virtual_event_time_ms(binding, request.requested_start_ms + 9 * 60000 - 1)
        await send("advance", C.ADVANCE_TO, {"virtual_time_ms": target, "stop_on_event": False})

        def inspect(db):
            events = db.execute(
                "SELECT * FROM replay_review_timeline_event WHERE run_id=? ORDER BY timeline_sequence", (run,),
            ).fetchall()
            candidates = []
            planned = 0
            for event in events:
                frame = ReviewRecorder.decode_event_projection(db, event=event)
                assert "_shared_frame" not in frame
                if "_shared_frame" not in json.loads(event["projection_json"]):
                    continue
                for row in db.execute(
                    """SELECT a.* FROM replay_review_actor_anchor a JOIN replay_review_event_anchor l
                       USING(run_id,anchor_id) WHERE a.run_id=? AND l.timeline_sequence=?""",
                    (run, event["timeline_sequence"]),
                ):
                    raw = resolve_anchor(db, row)
                    assert CheckpointCodec().decode(raw)["state_hash"] == row["state_hash"]
                    if bytes(row["payload"]).startswith(DELTA_MAGIC) and not db.execute(
                        "SELECT 1 FROM replay_checkpoint WHERE checkpoint_id=?", (row["checkpoint_id"],)
                    ).fetchone():
                        if raw.startswith(b"{") and (not early_rotation or row["payload_sha256"] in predicted):
                            planned += 1
                        candidates.append((event["event_id"], row["anchor_id"], raw, frame["domain"]["portfolio"]))
            assert candidates
            assert planned
            return candidates[0]

        event_id, anchor_id, raw, expected = await service.store.run_extension_read(inspect)
        await service.shutdown(step_timeout=5)
        monkeypatch.setattr(checkpoint_delta, "_base_cache", type(checkpoint_delta._base_cache)())
        factory = fixtures.SessionIdFactory
        monkeypatch.setattr(fixtures, "SessionIdFactory", lambda prefix: factory("new-" + prefix))
        service = await fixtures._trade_service(
            root / "run.db", archive_root=root / "tape", symbols=("BTCUSDT", "ETHUSDT"), symbol_time_offset_ms=5,
        )
        selected = await service.training.store.checkpoint_for_event(run, event_id)
        assert next(a["payload"] for a in selected["anchors"] if a["anchor_id"] == anchor_id) == raw
        review = await service.training.start_review(run, event_id=event_id)
        assert review["projection"]["domain"]["portfolio"] == expected
        assert "_shared_frame" not in review["projection"]
        fork = await service.training.fork_run(run, event_id=event_id)
        child = fork["run"]["run_id"]
        portfolio = (await service.training.get_market_tracks(child))["portfolio"]
        assert portfolio["equity"] == expected["equity"]
        assert (await service.training.audit_account(child))["status"] == "PASS"

        def damage(db):
            row = db.execute("SELECT * FROM replay_review_actor_anchor WHERE run_id=? AND anchor_id=?",
                             (run, anchor_id)).fetchone()
            offset = len(DELTA_MAGIC) + 32
            base_id = int.from_bytes(row["payload"][offset:offset + 8], "big")
            for checkpoint_id in (row["checkpoint_id"], base_id):
                db.execute("SAVEPOINT corrupt")
                db.execute("UPDATE replay_review_actor_anchor SET payload=zeroblob(stored_bytes) "
                           "WHERE run_id=? AND checkpoint_id=?", (run, checkpoint_id))
                damaged = db.execute("SELECT * FROM replay_review_actor_anchor WHERE run_id=? AND anchor_id=?",
                                     (run, anchor_id)).fetchone()
                with pytest.raises(ValueError):
                    resolve_anchor(db, damaged)
                db.execute("ROLLBACK TO corrupt")
                db.execute("RELEASE corrupt")
            event = db.execute("SELECT * FROM replay_review_timeline_event WHERE run_id=? AND event_id=?",
                               (run, event_id)).fetchone()
            sequence = json.loads(event["projection_json"])["_shared_frame"]["sequence"]
            db.execute("SAVEPOINT corrupt")
            db.execute("UPDATE replay_review_timeline_event SET projection_json='{}' "
                       "WHERE run_id=? AND timeline_sequence=?", (run, sequence))
            with pytest.raises(TrainingRunError) as error:
                ReviewRecorder.decode_event_projection(db, event=event)
            assert error.value.code == "REVIEW_PROJECTION_CORRUPT"
            db.execute("ROLLBACK TO corrupt")
            db.execute("RELEASE corrupt")

        await service.store.run_extension_write(damage)
        assert (await service.training.audit_account(run))["status"] == "PASS"
    finally:
        await service.shutdown(step_timeout=5)


@pytest.mark.parametrize("version", [30, TRAINING_SCHEMA_VERSION])
def test_global_order_index_retirement_preserves_durable_rows_and_unique_lookups(version):
    with closing(sqlite3.connect(":memory:")) as db:
        migrate_training_schema(db, now_ms=1)
        db.execute("""CREATE INDEX idx_replay_training_global_event_order
            ON replay_training_global_event(run_id,actual_event_time_ms,event_phase,track_id,source_sequence)""")
        record = ("run", 1, "replay.global-order.v1", 10, 20, "one", 1, "hash", 99)
        insert = "INSERT INTO replay_training_global_event VALUES(?,?,?,?,?,?,?,?,?)"
        db.execute(insert, record)
        db.execute("UPDATE replay_training_schema_version SET version=?", (version,))
        migrate_training_schema(db, now_ms=2)
        migrate_training_schema(db, now_ms=3)
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='idx_replay_training_global_event_order'").fetchone()
        assert db.execute("SELECT * FROM replay_training_global_event").fetchall() == [record]
        for duplicate in (dict(global_sequence=2), dict(source_sequence=2)):
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(insert, (record[0], duplicate.get("global_sequence", 1), *record[2:6],
                                    duplicate.get("source_sequence", 1), *record[7:]))


@pytest.mark.parametrize("name", ["instrument_rule", "leverage_policy", "fee_policy", "funding_policy"])
def test_review_rules_expire_at_either_window_boundary_and_keep_individual_cursors(name, monkeypatch):
    from app.replay.training.review import TapeReviewWindow
    with closing(sqlite3.connect(":memory:")) as db:
        for table in ("instrument_rule", "leverage_policy", "fee_policy", "funding_policy"):
            db.execute(f"CREATE TABLE replay_training_{table}(run_id,effective_virtual_time_ms)")
        recorder = ReviewRecorder(None)
        calls = []

        def projection(db, *, run_id, virtual_time_ms, source_sequence, include_history):
            calls.append(virtual_time_ms)
            return dict(run_id=run_id, effective_cursor=dict(
                virtual_time_ms=virtual_time_ms, source_sequence=source_sequence,
            ), instrument_rules=[{"revision": len(calls)}])

        monkeypatch.setattr(recorder, "rules_projection", projection)
        db.executemany(f"INSERT INTO replay_training_{name} VALUES(?,?)", [("run", 5), ("other", 10), ("run", 21)])
        window = TapeReviewWindow.open(db, "run", 10, 20)
        assert window is not None
        first = recorder._frame_rules(db, "run", 10, 1, window)
        second = recorder._frame_rules(db, "run", 20, 9, window)
        assert first["effective_cursor"] == {"virtual_time_ms": 10, "source_sequence": 1}
        assert second["effective_cursor"] == {"virtual_time_ms": 20, "source_sequence": 9}
        assert first["instrument_rules"] == second["instrument_rules"]
        assert calls == [10]
        recorder._frame_rules(db, "run", 21, 10, window)
        recorder._frame_rules(db, "other", 10, 1, window)
        assert calls == [10, 21, 10]
        for at in (10, 15, 20):
            db.execute(f"UPDATE replay_training_{name} SET effective_virtual_time_ms=? WHERE run_id='run'", (at,))
            assert TapeReviewWindow.open(db, "run", 10, 20) is None
