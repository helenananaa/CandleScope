import random

import pytest

from app.replay import canonical
from app.replay.training.multitrack import (
    GLOBAL_ORDERING_VERSION, PreparedGlobalEventHashes, StableMarketEvent,
    global_ordering_hash, _single_event_middle,
)
from app.replay.training.tape_interval import PreparedIntervalRecord


@pytest.mark.parametrize("native", [False, True])
def test_single_event_hash_matches_reference_bytes(native, monkeypatch):
    if not native:
        monkeypatch.setattr(canonical, "orjson", None)
    _single_event_middle.cache_clear()
    rng = random.Random(761)
    for i in range(150):
        event = StableMarketEvent(
            rng.randrange(1000000000), rng.randrange(100),
            ['track-1', 'track:a', 'track.b'][i % 3] + str(i),
            2 ** (i % 52) + i + 1,
        )
        expected = canonical.canonical_sha256(dict(
            schema_version=GLOBAL_ORDERING_VERSION, events=[event.to_dict()],
        ))
        assert global_ordering_hash((event,)) == expected
        assert global_ordering_hash(iter((event,))) == expected
    assert _single_event_middle.cache_info().currsize <= 64


def test_prepared_global_hashes_reject_different_event_basis():
    events = (StableMarketEvent(1, 20, "track-1", 1),)
    prepared = PreparedGlobalEventHashes.prepare(events)
    prepared.validate(events)
    with pytest.raises(ValueError, match="event basis"):
        prepared.validate((StableMarketEvent(2, 20, "track-1", 1),))
    assert prepared.values == (global_ordering_hash(events),)


def test_prepared_event_ranges_include_duplicate_and_out_of_order_identities():
    events = tuple(StableMarketEvent(i, 20, track, seq) for i, (track, seq) in enumerate(
        [("a", 7), ("b", 3), ("a", 1), ("b", 3), ("a", 9), ("a", 4)]
    ))
    assert PreparedGlobalEventHashes.prepare(events).ranges == (("a", 1, 9), ("b", 3, 3))


def test_prepared_blocks_require_monotone_identities_even_in_partial_tail():
    events = tuple(StableMarketEvent(i, 20, "track", i) for i in range(1, 129))
    assert PreparedGlobalEventHashes.prepare(events).blocks
    for tail in (events[0], StableMarketEvent(129, 20, "track", 1), StableMarketEvent(1, 20, "other", 2)):
        assert not PreparedGlobalEventHashes.prepare((*events, tail)).blocks


def test_prepared_interval_encoding_is_exact_and_command_bound():
    interval = dict(summary={"last": "100"}, basis={"events": [[1, "中"]]},
                    curves=[{"basis": {"times": [1], "prices": ["1.20"]}}])
    prepared = PreparedIntervalRecord.prepare(interval, "run", "command")
    prepared.validate(interval, "run", "command")
    assert prepared.summary_json == canonical.canonical_json(interval["summary"])
    assert prepared.basis_json == canonical.canonical_json(interval["basis"])
    assert prepared.curves == ((canonical.canonical_sha256(dict(
        run_id="run", command_id="command", data=interval["curves"][0]["basis"],
    )), canonical.canonical_json(interval["curves"][0]["basis"])),)
    for value, run, command in ((dict(interval), "run", "command"),
                                (interval, "other", "command"),
                                (interval, "run", "other")):
        with pytest.raises(ValueError, match="lost its basis"):
            prepared.validate(value, run, command)


@pytest.mark.parametrize("native", [False, True])
def test_tape_key_blocks_preserve_ties_offsets_retry_checks_and_public_tail(monkeypatch, native):
    from app.replay import tape_acceleration
    from app.replay.training.multitrack import TapeEventKeys

    if not native:
        monkeypatch.setattr(tape_acceleration, "_native_tape", None)
    rows = [[200 + i // 4, 20, f"market-{i % 4}", 901 + i // 4, "3"] for i in range(1027)]
    batch = TapeEventKeys.from_basis(rows, -100)
    expected = tuple(StableMarketEvent(at - 100, phase, tid, seq) for at, phase, tid, seq, _ in rows)
    rows[0][0] = 999
    assert tuple(batch) == expected
    assert batch[-512:] == expected[-512:]
    left = PreparedGlobalEventHashes.prepare(batch)
    right = PreparedGlobalEventHashes.prepare(expected)
    assert left.values == right.values
    assert left.ranges == right.ranges and left.blocks == right.blocks
    with pytest.raises(ValueError, match="basis"):
        left.validate(TapeEventKeys(batch.keys))
    duplicate = TapeEventKeys((*batch.keys, batch.keys[-1]))
    assert not PreparedGlobalEventHashes.prepare(duplicate).blocks


def test_tape_key_validation_keeps_original_domain_errors_and_sort_order():
    from app.replay.training.multitrack import TapeEventKeys

    rows = [[10, 20, "b", 4, "2"], [10, 20, "a", 3, "3"]]
    assert TapeEventKeys.from_basis(rows, 9).keys == ((19, 20, "a", 3), (19, 20, "b", 4))
    with pytest.raises(ValueError, match="unique"):
        TapeEventKeys.from_basis(rows + rows, 0)
    for field, value in ((0, -1), (1, -1), (2, "bad id"), (3, 0), (3, 2**53)):
        bad = rows[0].copy()
        bad[field] = value
        with pytest.raises(ValueError):
            TapeEventKeys.from_basis([bad], 0)
