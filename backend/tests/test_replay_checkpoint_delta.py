import pytest

from app.replay.checkpoints import CheckpointCodec
from app.replay.storage import checkpoint_delta as delta
from app.replay.training.models import ReplayV2CommandType
from tests.test_replay_hedge_wave_commit import seed
from tests.test_replay_v2_training_phase6 import _risk_service, _send


@pytest.mark.parametrize("base,current", [
    ({"a": [1, {"b": 2}], "old": 1}, {"a": [1, {"b": 3}, 4], "new": None}),
    ([1, 2, 3], [4]), (None, [1]), ({}, {}),
    ({"a": [True, 1]}, {"a": [1, True]}),
])
def test_delta_patch_round_trip(base, current):
    from app.replay.canonical import canonical_json_bytes
    assert canonical_json_bytes(delta.apply(base, delta.difference(base, current))) == canonical_json_bytes(current)


def _rows(start, stop):
    return [{"open_time_ms": index * 60_000, "close": str(100 + index % 7)} for index in range(start, stop)]


@pytest.mark.parametrize("base,current,shift", [
    (_rows(0, 64), _rows(1, 65), 1),
    (_rows(0, 64), _rows(5, 70), 5),
    (_rows(0, 64), _rows(3, 64), 3),
    (_rows(0, 64), _rows(80, 90), None),
    (_rows(0, 64), [{"open_time_ms": 0, "close": "999"}, *_rows(1, 64)], None),
    ({"bars": _rows(0, 64), "n": 1}, {"bars": _rows(2, 66), "n": 2}, 2),
    ([[1, 2], [3, 4], [5, 6]], [[3, 4], [5, 7]], 1),
    ([1, 2, 3], [2, 3], 1),
])
def test_shift_patch_round_trip(base, current, shift):
    from app.replay.canonical import canonical_json_bytes

    patch = delta.difference(base, current)
    assert canonical_json_bytes(delta.apply(base, patch)) == canonical_json_bytes(current)
    found = patch[2]["bars"] if isinstance(base, dict) else patch
    assert (found[1] if found[0] == "s" else None) == shift


def test_shift_scan_is_bounded_and_a_sliding_tail_stays_small(monkeypatch):
    from app.replay.canonical import canonical_json_bytes

    base = _rows(0, 3000)
    current = _rows(1500, 3001)
    # The new first row sits past the scan bound: positional diff instead.
    assert delta.difference(base, current)[0] == "l"
    monkeypatch.setattr(delta, "SHIFT_SCAN", 0)
    assert delta.difference(_rows(0, 64), _rows(1, 65))[0] == "l"
    monkeypatch.undo()
    # A 64-row tail that slid by 16 rows keeps every unchanged row out of the patch.
    shifted = canonical_json_bytes(delta.difference(_rows(0, 64), _rows(16, 80)))
    assert len(shifted) < len(canonical_json_bytes(_rows(64, 80))) + 32
    monkeypatch.setattr(delta, "SHIFT_SCAN", 0)
    assert len(canonical_json_bytes(delta.difference(_rows(0, 64), _rows(16, 80)))) > 3 * len(shifted)


@pytest.mark.parametrize("drop", [0, 4, -1, True, "1", 1.0])
def test_invalid_shift_is_rejected(drop):
    from app.replay.checkpoints import CheckpointError

    with pytest.raises(CheckpointError):
        delta.apply([1, 2, 3], ["s", drop, None])
    assert delta.apply([1, 2, 3], ["s", 3, ["l", 0, {}, [9]]]) == [9]


def test_phase_batch_matches_scalar_across_rotation_rollback_and_damage(monkeypatch):
    import random
    import sqlite3
    from contextlib import closing

    monkeypatch.setattr(delta, "BASE_INTERVAL", 4)
    codec = CheckpointCodec()
    history = random.Random(822).randbytes(14000).hex()
    wires = [codec.encode(dict(history=history, index=i)) for i in range(11)]
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.executescript(delta.SCHEMA)
        for sid in ("a", "b"):
            delta.compact(db, sid, wires[0])
        db.execute("UPDATE replay_checkpoint_base SET payload=? WHERE session_id='b'", (b"bad",))
        db.commit()
        batch = delta.CheckpointBatch()

        def attempt(group):
            db.execute("BEGIN IMMEDIATE")
            statements = []
            db.set_trace_callback(statements.append)
            stored = [delta.compact(db, sid, wire, batch=group) for wire in wires[1:] for sid in ("a", "b")]
            if group is not None:
                group.flush(db)
            db.set_trace_callback(None)
            bases = list(map(tuple, db.execute("SELECT * FROM replay_checkpoint_base ORDER BY base_id")))
            db.rollback()
            return (stored, bases), sum("SELECT * FROM replay_checkpoint_base" in sql for sql in statements)

        expected, reads = attempt(None)
        assert reads == 20
        for _ in range(2):
            batch.reset()
            actual, reads = attempt(batch)
            assert actual == expected
            assert reads == 3  # Reload b after rejecting its corrupt base.


@pytest.mark.parametrize("compressed", [False, True])
def test_small_tape_delta_recovers_exact_wire_and_rejects_wrong_digest(compressed):
    import random
    import sqlite3
    from contextlib import closing
    from app.replay.checkpoints import CheckpointError

    codec = CheckpointCodec()
    data = {"rows": random.Random(822).randbytes(10_000).hex()}
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.executescript(delta.SCHEMA)
        delta.compact(db, "sid", codec.encode(data, compress_small=True))
        current = codec.encode(dict(data, index=1), compress_small=compressed)
        stored, ref = delta.compact(db, "sid", current)
        assert ref is not None and stored.startswith(delta.MAGIC)
        db.execute("INSERT INTO replay_checkpoint_delta_ref VALUES(1,?)", (ref,))
        row = dict(session_id="sid", checkpoint_id=1, payload=stored, payload_sha256=delta.digest(current))
        assert delta.resolve(db, row) == current
        with pytest.raises(CheckpointError, match="checksum"):
            delta.resolve(db, dict(row, payload_sha256=delta.digest(b"wrong")))


def test_prepared_patch_rechecks_basis_after_rollback_and_rotation(monkeypatch):
    import random
    import sqlite3
    from contextlib import closing
    from app.replay.canonical import canonical_json_bytes
    from app.replay.checkpoints import plan_checkpoint
    from app.replay.training.anchor_codec import PreparedAnchor, decode_anchor_payload

    history = random.Random(822).randbytes(18000).hex()
    def candidate(index):
        state = dict(history=history, index=index)
        if index == 3:
            state["only_in_replacement"] = True
        return plan_checkpoint({"component_state": state}, canonical_json_bytes(state))

    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.executescript(delta.SCHEMA)
        delta.compact(db, "sid", candidate(1))
        basis = delta.read_delta_basis(db, "sid")
        source = candidate(2)
        prepared = delta.prepare_delta(source, basis, 0)
        assert prepared.packed is not None
        with monkeypatch.context() as patch:
            patch.setattr(delta, "_pack_delta", lambda *args: pytest.fail("writer repeated compression"))
            packed, ref = delta.compact(db, "sid", source, prepared=prepared)
        assert packed == prepared.packed and ref == 1

        db.rollback()
        # SQLite can reuse the exact integer ID for a different basis.
        other = candidate(3)
        delta.compact(db, "sid", other)
        packed, ref = delta.compact(db, "sid", source, prepared=prepared)
        assert ref == 1 and packed != prepared.packed
        assert delta.expand(other.full(), delta.decode_patch(packed)["patch"],
                            source.sha256, plain=True) == bytes(source)
        db.execute("UPDATE replay_checkpoint_base SET uses=?", (delta.BASE_INTERVAL,))
        rotation = delta.prepare_delta(source, delta.read_delta_basis(db, "sid"), 0)
        anchor = PreparedAnchor.prepare(source, delta=rotation)
        wire, ref = delta.compact(db, "sid", source, prepared=rotation)
        assert ref is None and wire is rotation.full_wire
        assert decode_anchor_payload(
            anchor.encoded.payload, encoding=anchor.encoded.encoding,
            raw_bytes=anchor.encoded.raw_bytes, stored_bytes=anchor.encoded.stored_bytes,
            raw_sha256=anchor.encoded.raw_sha256,
        ) == wire
        fresh = delta.prepare_delta(other, delta.read_delta_basis(db, "sid"), 0)
        db.execute("UPDATE replay_checkpoint_base SET payload=?", (b"damaged",))
        assert delta.compact(db, "sid", other, prepared=fresh) == (other.full(), None)


async def advance(service, run, session, count):
    for i in range(count):
        await _send(service, run_id=run, session_id=session, command_id=f"delta-advance-{i}",
                    command_type=ReplayV2CommandType.ADVANCE,
                    payload={"basis": "BASE_BAR", "count": 1})


@pytest.mark.parametrize("fallback", [True, False])
def test_planned_tape_delta_never_materializes_large_history_until_read(monkeypatch, fallback):
    import random
    import sqlite3
    from contextlib import closing
    from app.replay import canonical
    from app.replay.checkpoints import CheckpointError, CheckpointPlan, plan_checkpoint

    if fallback:
        monkeypatch.setattr(canonical, "orjson", None)
    codec = CheckpointCodec()
    component = {"history": random.Random(822).randbytes(50000).hex(), "large": 2**95}
    encoded = canonical.canonical_json_bytes(component)
    parent = {"component_state": component, "cursor": {"sequence": 3}}
    changed = {"component_state": component, "cursor": {"sequence": 4}}
    candidate = plan_checkpoint(changed, encoded)
    expected = codec._decode_wire(codec.encode(changed))
    assert bytes(candidate) == expected
    assert candidate.sha256 == delta.digest(expected)
    assert candidate.full() == codec.encode(changed)
    changed["cursor"]["sequence"] = 5
    assert candidate.payload["cursor"]["sequence"] == 4

    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.executescript(delta.SCHEMA)
        wire, ref = delta.compact(db, "sid", plan_checkpoint(parent, encoded))
        assert ref is None and wire == codec.encode(parent)

        def forbidden(*args, **kwargs):
            raise AssertionError("a small patch re-encoded the entire checkpoint")

        with monkeypatch.context() as patch:
            patch.setattr(CheckpointPlan, "__bytes__", forbidden)
            patch.setattr(CheckpointCodec, "_encode", forbidden)
            packed, base_id = delta.compact(db, "sid", candidate)
        assert base_id is not None and delta.decode_patch(packed)["wire"] == "plain-v1"
        db.execute("INSERT INTO replay_checkpoint_delta_ref VALUES (1, ?)", (base_id,))
        row = dict(checkpoint_id=1, session_id="sid", payload=packed, payload_sha256=candidate.sha256)
        assert delta.resolve(db, row) == expected
        with pytest.raises(CheckpointError, match="checksum"):
            delta.resolve(db, dict(row, payload_sha256=delta.digest(packed)))
        db.execute("UPDATE replay_checkpoint_base SET uses=?", (delta.BASE_INTERVAL,))
        full, ref = delta.compact(db, "sid", candidate)
        assert ref is None and full == candidate.full()
        db.execute("UPDATE replay_checkpoint_base SET payload=?", (b"damaged",))
        full, ref = delta.compact(db, "sid", candidate)
        assert ref is None and full == candidate.full()


def eager_plan(payload, component_bytes):
    """The plan as it was hashed on the event loop before #918."""
    import hashlib
    from app.replay.canonical import _canonical_object_parts, _canonical_object_sha256
    from app.replay.checkpoints import CHECKPOINT_SCHEMA_VERSION
    from app.replay.immutable_json import freeze

    frozen = freeze(payload)
    inner = tuple(_canonical_object_parts(frozen, encoded_fields={"component_state": component_bytes}))
    material = {"payload": frozen, "schema_version": CHECKPOINT_SCHEMA_VERSION}
    checksum = _canonical_object_sha256(material, encoded_fields={"payload": inner})
    raw = b"".join(_canonical_object_parts({"checksum": checksum, **material}, encoded_fields={"payload": inner}))
    return raw, "sha256:" + hashlib.sha256(raw).hexdigest()


@pytest.mark.parametrize("fallback", [True, False])
def test_planned_checkpoint_hashes_on_first_use_with_the_eager_bytes(monkeypatch, fallback):
    import random
    import threading
    from app.replay import canonical, checkpoints

    if fallback:
        monkeypatch.setattr(canonical, "orjson", None)
    codec = CheckpointCodec()
    component = {"history": random.Random(918).randbytes(40000).hex(), "large": 2**95, "text": "价格"}
    encoded = canonical.canonical_json_bytes(component)
    payload = {"component_state": component, "cursor": {"sequence": 7}, "note": "標記"}
    expected_raw, expected_digest = eager_plan(payload, encoded)
    assert expected_raw == codec._decode_wire(codec.encode(payload))

    def forbidden(*args, **kwargs):
        raise AssertionError("planning hashed the retained history")

    with monkeypatch.context() as patch:
        patch.setattr(checkpoints, "_canonical_object_sha256", forbidden)
        patch.setattr(checkpoints.hashlib, "sha256", forbidden)
        plans = [checkpoints.plan_checkpoint(payload, encoded) for _ in range(5)]
    # The size is known before the checksum, so the byte budget is still
    # enforced while planning.
    assert {len(plan) for plan in plans} == {len(expected_raw)}

    sealed = plans[0].seal()
    assert plans[0].seal() is sealed
    assert plans[0].sha256 == expected_digest == delta.digest(expected_raw)
    assert bytes(plans[0]) == expected_raw
    assert plans[0].full() == codec.encode(payload, compress_small=True)
    # Racing workers agree on the same immutable values.
    results = []
    threads = [threading.Thread(target=lambda plan=plan: results.append(
        (plan.seal()[1], bytes(plan)))) for plan in plans[1:] for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert results == [(expected_digest, expected_raw)] * 8

    monkeypatch.setattr(checkpoints, "CHECKPOINT_MAX_RAW_BYTES", len(expected_raw) - 1)
    with pytest.raises(checkpoints.CheckpointError, match="budget"):
        checkpoints.plan_checkpoint(payload, encoded)


@pytest.mark.anyio
async def test_real_commands_write_deltas_and_restart_recovers(tmp_path, monkeypatch):
    monkeypatch.setattr(delta, "MIN_BYTES", 0)
    monkeypatch.setattr(delta, "BASE_INTERVAL", 4)
    path = tmp_path / "run.db"
    service, run, session = await seed(path)
    service.store._max_recent_checkpoints = 4
    try:
        await advance(service, run, session, 10)
        expected = await service.get_session_state(session)
        def inspect(c):
            rows = c.execute("SELECT * FROM replay_checkpoint WHERE session_id=?", (session,)).fetchall()
            deltas = [r for r in rows if bytes(r["payload"]).startswith(delta.MAGIC)]
            assert deltas
            full_bytes = sum(len(delta.resolve(c, row)) for row in rows)
            stored_bytes = sum(len(row["payload"]) for row in rows)
            assert stored_bytes < full_bytes
            for row in rows:
                CheckpointCodec().decode(delta.resolve(c, row))
            assert c.execute("PRAGMA foreign_key_check").fetchall() == []
            assert c.execute("SELECT COUNT(*) FROM replay_checkpoint_base WHERE session_id=?", (session,)).fetchone()[0] <= 3
        await service.store.run_extension_read(inspect)
        # Review anchors must be independently decodable after checkpoint pruning.
        def anchors(c):
            from app.replay.training.anchor_codec import decode_anchor_payload
            rows = c.execute("SELECT * FROM replay_review_actor_anchor WHERE run_id=?", (run,)).fetchall()
            for row in rows:
                payload = decode_anchor_payload(bytes(row["payload"]), encoding=row["payload_encoding"],
                                                raw_bytes=row["payload_bytes"], stored_bytes=row["stored_bytes"],
                                                raw_sha256=row["payload_sha256"])
                CheckpointCodec().decode(payload)
                assert not payload.startswith(delta.MAGIC)
            return len(rows)
        assert await service.store.run_extension_read(anchors) > 0
    finally:
        await service.shutdown(step_timeout=1)
    recovered = await _risk_service(path)
    try:
        actual = await recovered.get_session_state(session)
        assert actual["cursor"] == expected["cursor"]
        assert actual["state_hash"] == expected["state_hash"]
    finally:
        await recovered.shutdown(step_timeout=1)


@pytest.mark.anyio
async def test_corrupt_base_skips_dependent_deltas_but_retains_full_fallback(tmp_path, monkeypatch):
    monkeypatch.setattr(delta, "MIN_BYTES", 0)
    service, run, session = await seed(tmp_path / "bad.db")
    try:
        await advance(service, run, session, 4)
        def corrupt(c):
            row = c.execute("SELECT MAX(base_id) FROM replay_checkpoint_delta_ref").fetchone()
            assert row[0] is not None
            ids = {r[0] for r in c.execute("SELECT checkpoint_id FROM replay_checkpoint_delta_ref WHERE base_id=?", (row[0],))}
            c.execute("UPDATE replay_checkpoint_base SET payload=? WHERE base_id=?", (b"bad", row[0]))
            return ids
        corrupt_ids = await service.store.run_extension_write(corrupt)
        valid = await service.store.load_valid_checkpoints(session)
        assert valid
        assert not corrupt_ids.intersection(c.checkpoint_id for c in valid)
        for checkpoint in valid:
            CheckpointCodec().decode(checkpoint.payload)
    finally:
        await service.shutdown(step_timeout=1)


@pytest.mark.anyio
async def test_delta_transaction_rollback_and_session_delete(tmp_path, monkeypatch):
    monkeypatch.setattr(delta, "MIN_BYTES", 0)
    service, run, session = await seed(tmp_path / "atomic.db")
    try:
        await advance(service, run, session, 3)
        def counts(c):
            return [c.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] for table in
                    ("replay_checkpoint", "replay_checkpoint_base", "replay_checkpoint_delta_ref")]
        before = await service.store.run_extension_read(counts)
        def snapshot(c):
            return [[tuple(row) for row in c.execute(f"SELECT * FROM {table}")] for table in
                    ("replay_checkpoint", "replay_checkpoint_base", "replay_checkpoint_delta_ref")]
        persisted = await service.store.run_extension_read(snapshot)
        def rollback(c):
            row = c.execute("SELECT * FROM replay_checkpoint ORDER BY checkpoint_id DESC LIMIT 1").fetchone()
            payload = delta.resolve(c, row)
            service.store._insert_checkpoint(c, session_id=session, state=dict(row), payload=payload,
                                             initial=False, mutation_id=row["mutation_id"], now_ms=0)
            raise RuntimeError("interrupt before commit")
        with pytest.raises(RuntimeError):
            await service.store.run_extension_write(rollback)
        assert await service.store.run_extension_read(counts) == before
        assert await service.store.run_extension_read(snapshot) == persisted
        await service.training.delete_run(run)
        assert await service.store.run_extension_read(counts) == [0, 0, 0]
    finally:
        await service.shutdown(step_timeout=1)


def _checkpoint_rows(path):
    import sqlite3
    from contextlib import closing

    with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)) as c:
        return [tuple(row) for row in c.execute(
            "SELECT checkpoint_id,session_id,payload,payload_sha256,state_hash FROM replay_checkpoint "
            "ORDER BY checkpoint_id")]


def _nested_builder_versions(path, session):
    import sqlite3
    from contextlib import closing

    with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)) as c:
        c.row_factory = sqlite3.Row
        rows = c.execute("SELECT * FROM replay_checkpoint WHERE session_id=? ORDER BY checkpoint_id",
                         (session,)).fetchall()
        return [CheckpointCodec().decode(delta.resolve(c, row))["component_state"]["bar_builder"]["schema_version"]
                for row in rows]


@pytest.mark.anyio
@pytest.mark.parametrize("version", [4, 5, 6])
async def test_old_database_upgrades_without_rewriting_checkpoints(tmp_path, version, monkeypatch):
    import sqlite3
    from app.replay.bars import builder as builder_module
    from app.replay.storage.schema import REPLAY_SCHEMA_VERSION

    path = tmp_path / "old.db"
    with monkeypatch.context() as patch:
        # Write what the older program wrote: whole-window v1 builder states
        # and no shift patches.
        patch.setattr(builder_module, "CHECKPOINT_TAIL_BARS", 10**9)
        patch.setattr(delta, "SHIFT_SCAN", 0)
        service, run_id, session = await seed(path)
        if version >= 5:
            patch.setattr(delta, "MIN_BYTES", 0)
            await advance(service, run_id, session, 2)
        before = await service.get_session_state(session)
        await service.shutdown(step_timeout=1)
    with sqlite3.connect(path) as c:
        if version == 4:
            c.execute("DROP TABLE replay_checkpoint_delta_ref")
            c.execute("DROP TABLE replay_checkpoint_base")
        else:
            assert c.execute("SELECT COUNT(*) FROM replay_checkpoint_delta_ref").fetchone()[0] > 0
        c.execute("UPDATE replay_schema_version SET version=?", (version,))
    stored = _checkpoint_rows(path)
    versions = _nested_builder_versions(path, session)
    assert set(versions) == {"replay-bar-builder-state.v1"}
    # The upgraded program would write a tail for a new builder of this size.
    monkeypatch.setattr(builder_module, "CHECKPOINT_TAIL_BARS", 1)
    upgraded = await _risk_service(path)
    try:
        copy = path.with_name(f"{path.name}.pre-replay-v{version}-to-v{REPLAY_SCHEMA_VERSION}.sqlite")
        with sqlite3.connect(f"{copy.resolve().as_uri()}?mode=ro", uri=True) as c:
            assert c.execute("SELECT version FROM replay_schema_version").fetchone() == (version,)
        assert _checkpoint_rows(path) == stored
        after = await upgraded.get_session_state(session)
        assert after["state_hash"] == before["state_hash"]
        assert after["cursor"] == before["cursor"]
        if version == 6:
            await _send(upgraded, run_id=run_id, session_id=session, command_id="after-upgrade",
                        command_type=ReplayV2CommandType.ADVANCE,
                        payload={"basis": "BASE_BAR", "count": 1})
    finally:
        await upgraded.shutdown(step_timeout=1)
    with sqlite3.connect(path) as c:
        assert c.execute("SELECT version FROM replay_schema_version").fetchone() == (REPLAY_SCHEMA_VERSION,)
    if version == 6:
        # The session restored from v1 keeps writing v1.
        assert _checkpoint_rows(path)[:len(stored)] == stored
        assert set(_nested_builder_versions(path, session)) == {"replay-bar-builder-state.v1"}
