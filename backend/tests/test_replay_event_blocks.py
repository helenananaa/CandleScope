"""Storage compatibility and transactional checks for dense global tape events."""

from __future__ import annotations

from contextlib import closing
import sqlite3

import pytest

from app.replay.training.errors import TrainingRunError
from app.replay.training.event_blocks import iter_global_events
from app.replay.training.multitrack import (
    GLOBAL_ORDERING_VERSION, PreparedGlobalEventHashes, StableMarketEvent,
    TapeEventKeys, global_ordering_hash,
)
from app.replay.training.schema import TRAINING_SCHEMA_VERSION
from tests.test_replay_v2_training_phase5 import START_MS, _request, _service


def _tape(start=1, end=96):
    # Repeated millisecond cohorts across tracks and within each track.
    return tuple(sorted(
        (START_MS + (i - 1) // 3, 20, track, i)
        for i in range(start, end + 1) for track in ("A", "B")
    ))


def _append(store, run, keys, *, prefix=()):
    batch = TapeEventKeys(prefix + keys)
    prepared = PreparedGlobalEventHashes.prepare(batch, market_count=len(keys))
    if len(keys) >= 128:
        assert prepared.packed is not None

    def write(c):
        return store._record_global_events_in_transaction(
            c, run_id=run, ordered=batch, materialize_portfolio=False,
            checkpoint_boundary=False, prepared_hashes=prepared,
        )["inserted"]

    return store.base_store.run_extension_write(write)


def _expected(keys):
    return [dict(
        global_sequence=i, ordering_version=GLOBAL_ORDERING_VERSION,
        actual_event_time_ms=key[0], event_phase=key[1], track_id=key[2],
        source_sequence=key[3], ordering_hash=global_ordering_hash((StableMarketEvent(*key),)),
    ) for i, key in enumerate(keys, 1)]


@pytest.mark.anyio
async def test_dense_tape_mixed_storage_upgrade_retry_and_reopen(tmp_path):
    path = tmp_path / "events.db"
    service = await _service(path)
    try:
        run = (await service.training.create_run(await _request(service)))["run"]["run_id"]
        early = ((START_MS - 1, 10, "legacy", 1),)
        assert await _append(service.training.store, run, early) == 1
    finally:
        await service.shutdown(step_timeout=5)
    with closing(sqlite3.connect(path, isolation_level=None)) as c:
        c.execute("DROP TABLE replay_training_global_event_block")
        c.execute("UPDATE replay_training_schema_version SET version=31")

    service = await _service(path)
    prefix = ((START_MS, 10, "mark", 1), (START_MS, 10, "mark", 2))
    try:
        backup = path.with_name(f"{path.name}.pre-replay-training-v31-to-v{TRAINING_SCHEMA_VERSION}.sqlite")
        assert backup.is_file()
        with closing(sqlite3.connect(backup)) as c:
            assert c.execute("SELECT version FROM replay_training_schema_version").fetchone() == (31,)
            assert c.execute("SELECT track_id FROM replay_training_global_event").fetchall() == [("legacy",)]
        store = service.training.store
        assert await _append(store, run, _tape(), prefix=prefix) == 194
        assert await _append(store, run, _tape(), prefix=prefix) == 0
        assert await _append(store, run, _tape(3, 3)) == 0
        with pytest.raises(TrainingRunError) as caught:
            await _append(store, run, ((START_MS + 999, 20, "B", 8),))
        assert caught.value.code == "GLOBAL_EVENT_IDENTITY_MISMATCH"
        with pytest.raises(TrainingRunError) as caught:
            await _append(store, run, ((START_MS + 1, 20, "C", 1),))
        assert caught.value.code == "GLOBAL_EVENT_ORDER_VIOLATION"
        # Part overlap with a packed lane must also append the fresh tail.
        assert await _append(store, run, _tape(27, 99)) == 6
        assert await _append(store, run, _tape(100, 200)) == 202
        expected = _expected(early + prefix + _tape(1, 200))
        assert await store.global_events(run) == expected
    finally:
        await service.shutdown(step_timeout=5)

    service = await _service(path)
    try:
        assert await service.training.store.global_events(run) == expected
    finally:
        await service.shutdown(step_timeout=5)
    with closing(sqlite3.connect(path)) as c:
        c.execute("PRAGMA foreign_keys=ON")
        assert not c.execute("PRAGMA foreign_key_check").fetchall()
        assert c.execute("SELECT COUNT(*) FROM replay_training_global_event").fetchone()[0] == 11
        assert c.execute("SELECT COUNT(*) FROM replay_training_global_event_block").fetchone()[0] == 4
        c.execute("DELETE FROM replay_training_global_event WHERE run_id=?", (run,))
        assert not c.execute("SELECT 1 FROM replay_training_global_event_block").fetchone()


@pytest.mark.anyio
async def test_dense_tape_atomic_failure_and_corrupt_read(tmp_path):
    service = await _service(tmp_path / "transaction.db")
    try:
        run = (await service.training.create_run(await _request(service)))["run"]["run_id"]
        store = service.training.store
        await store.base_store.run_extension_write(lambda c: c.execute(
            """CREATE TRIGGER fail_second BEFORE INSERT ON replay_training_global_event_block
               WHEN NEW.track_id='B' BEGIN SELECT RAISE(ABORT, 'second track'); END"""
        ))
        with pytest.raises(sqlite3.IntegrityError, match="second track"):
            await _append(store, run, _tape())
        assert await store.global_events(run) == []
        await store.base_store.run_extension_write(lambda c: c.execute("DROP TRIGGER fail_second"))
        assert await _append(store, run, _tape()) == 192
        await store.base_store.run_extension_write(lambda c: c.execute(
            "UPDATE replay_training_global_event_block SET times=zeroblob(length(times)) WHERE track_id='A'"
        ))
        with pytest.raises(TrainingRunError) as caught:
            await store.global_events(run)
        assert caught.value.code == "GLOBAL_EVENT_BLOCK_CORRUPT"
        with pytest.raises(TrainingRunError) as caught:
            await _append(store, run, _tape(2, 2))
        assert caught.value.code == "GLOBAL_EVENT_BLOCK_CORRUPT"
        await store.base_store.run_extension_write(lambda c: c.execute(
            "DELETE FROM replay_training_global_event_block WHERE track_id='A'"
        ))
        with pytest.raises(TrainingRunError) as caught:
            await store.base_store.run_extension_read(lambda c: list(iter_global_events(c, run)))
        assert caught.value.code == "GLOBAL_EVENT_BLOCK_CORRUPT"
    finally:
        await service.shutdown(step_timeout=5)


def test_non_contiguous_or_unordered_tape_uses_original_identity_checks():
    keys = _tape()
    for sample in (
        keys[1:] + keys[:1], keys[:1] + keys, keys[:10] + keys[11:],
        ((START_MS, 10, "mark", 1),) + keys,
    ):
        prepared = PreparedGlobalEventHashes.prepare(TapeEventKeys(sample), market_count=len(sample))
        assert prepared.packed is None
        assert prepared.values == tuple(row["ordering_hash"] for row in _expected(sample))
