import pickle
from dataclasses import dataclass
from decimal import Decimal

import pytest

from app.backtest import spawn_events
from app.backtest.spawn_events import pack_events, _PackedEvents
from app.market_dataset.snapshot import MarketEvent


def test_compact_roundtrip_preserves_values_types_and_internal_aliases():
    payload = {"close": "1.000", "extra": "中文\x7f\ud800", "n": 2**100, "flag": True, "none": None, "float": 1e-12}
    first = MarketEvent(1, 60000, "BARS", payload)
    second = MarketEvent(2, 120000, "BARS", payload)
    events = (first, second, first)
    actual = pickle.loads(pickle.dumps(pack_events(events)))
    assert actual == events
    assert type(actual) is tuple and all(type(event) is MarketEvent for event in actual)
    assert actual[0] is actual[2]
    assert actual[0].payload is actual[1].payload
    assert actual[0].payload is not payload


def test_contiguous_slice_skips_identity_index_but_duplicate_sequences_keep_aliases(monkeypatch):
    rows = tuple(MarketEvent(i, i, "TRADES", {"price": "10"}) for i in range(301, 501))
    with monkeypatch.context() as patch:
        def unexpected_id(_):
            pytest.fail("contiguous frozen rows do not need an identity index")

        patch.setattr(spawn_events, "id", unexpected_id, raising=False)
        assert pickle.loads(pickle.dumps(pack_events(rows))) == rows

    other = MarketEvent(301, 301, "TRADES", {"price": "10"})
    duplicates = (rows[0], other, rows[0])
    restored = pickle.loads(pickle.dumps(pack_events(duplicates)))
    assert restored == duplicates
    assert restored[0] is restored[2] and restored[0] is not restored[1]


@pytest.mark.parametrize("columnar", ["0", "1"])
def test_non_builtin_values_keep_original_pickle(monkeypatch, columnar):
    monkeypatch.setenv("BACKTEST_COLUMNAR_SPAWN_ENABLED", columnar)
    events = (MarketEvent(1, 1, "BARS", {"close": Decimal("1.2")}),)
    packed = pack_events(events)
    assert packed.__reduce__()[1][0] is events
    assert pickle.loads(pickle.dumps(packed)) == events


@pytest.mark.parametrize("value", [{"nested": 1}, [1, 2], (1, "2"), b"x", 1.5j])
def test_nested_builtin_values_round_trip_exactly(monkeypatch, value):
    monkeypatch.setenv("BACKTEST_COLUMNAR_SPAWN_ENABLED", "0")
    events = (MarketEvent(1, 1, "BARS", {"close": value}),)
    assert pack_events(events).__reduce__()[1][0] is events
    monkeypatch.setenv("BACKTEST_COLUMNAR_SPAWN_ENABLED", "1")
    restore, arguments = pack_events(events).__reduce__()
    assert restore is spawn_events._restore_columnar
    actual = pickle.loads(pickle.dumps(pack_events(events)))
    assert actual == events and type(actual[0].payload["close"]) is type(value)


def test_columnar_keeps_mixed_roles_order_types_and_aliases():
    shared = {"rate": "0.0001", "period_id": "p"}
    rules = MarketEvent(1, 0, "INSTRUMENT_RULES", {"tick": "0.1", "tiers": [{"max": "1"}]})
    events = (rules,) + tuple(
        MarketEvent(i, i * 1000, "TRADES", {"price": str(100 + i % 7), "qty": "1", "is_buyer_maker": bool(i % 2),
                                            "agg_trade_id": i, "first_trade_id": None, "f": i / 3})
        for i in range(2, 2000)
    ) + (MarketEvent(2000, 2_000_000, "FUNDING", shared), MarketEvent(2001, 2_000_001, "FUNDING", shared), rules)
    restore, arguments = pack_events(events).__reduce__()
    assert restore is spawn_events._restore_columnar
    actual = pickle.loads(pickle.dumps(pack_events(events)))
    assert actual == events
    assert [list(e.payload) for e in actual] == [list(e.payload) for e in events]
    assert [type(v) for e in actual for v in e.payload.values()] == [type(v) for e in events for v in e.payload.values()]
    assert actual[-3].payload is actual[-2].payload and actual[0] is actual[-1]


def test_columnar_buffer_is_verified_before_decoding():
    events = (MarketEvent(1, 1, "BARS", {"close": "1"}), MarketEvent(2, 2, "BARS", {"close": "2"}))
    restore, (buffer, digest, count) = pack_events(events).__reduce__()
    assert restore(buffer, digest, count) == events
    damaged = bytearray(buffer)
    damaged[-5] ^= 1
    with pytest.raises(ValueError, match="identity"):
        restore(bytes(damaged), digest, count)
    with pytest.raises(ValueError, match="count"):
        restore(buffer, digest, count + 1)


def test_cyclic_payload_falls_back_without_losing_graph():
    payload = {}
    event = MarketEvent(1, 1, "BARS", payload)
    payload["event"] = event
    actual = pickle.loads(pickle.dumps(pack_events((event,))))
    assert actual[0].payload["event"] is actual[0]


@dataclass(frozen=True, slots=True)
class ExtendedEvent(MarketEvent):
    extra: int = 1


def test_subclass_keeps_custom_state():
    events = (ExtendedEvent(1, 1, "BARS", {}),)
    actual = pickle.loads(pickle.dumps(pack_events(events)))
    assert actual == events and type(actual[0]) is ExtendedEvent


def test_disabled_or_altered_constructor_preserves_original_tuple(monkeypatch):
    events = (MarketEvent(1, 1, "BARS", {}),)
    monkeypatch.setenv("BACKTEST_COMPACT_SPAWN_ENABLED", "0")
    assert pack_events(events) is events
    monkeypatch.setenv("BACKTEST_COMPACT_SPAWN_ENABLED", "1")
    original = MarketEvent.__init__
    monkeypatch.setattr(MarketEvent, "__init__", lambda self, *args: original(self, *args))
    assert pack_events(events) is events


def test_empty_and_invalid_clock_values_are_not_rejected_early():
    assert pickle.loads(pickle.dumps(pack_events(()))) == ()
    for sequence in ("bad", True, -1, 2**100):
        events = (MarketEvent(sequence, 1, "BARS", {}),)
        assert pickle.loads(pickle.dumps(pack_events(events))) == events


@pytest.mark.parametrize("enabled,threads", [(True, 1), (False, 1), (True, 2)])
def test_large_spawn_restores_collection_policy_even_on_failure(monkeypatch, enabled, threads):
    import gc
    import sys

    events = (MarketEvent(1, 10, "TRADES", {"price": "1"}),)
    restore, (buffer, digest, count) = pack_events(events).__reduce__()
    monkeypatch.setattr(spawn_events, "_LARGE_BATCH", 1)
    monkeypatch.setattr(spawn_events.threading, "active_count", lambda: threads)
    decode = spawn_events._decode_columnar
    states = []

    def observe(*args):
        states.append(gc.isenabled())
        return decode(*args)

    monkeypatch.setattr(spawn_events, "_decode_columnar", observe)
    original = gc.isenabled()
    try:
        (gc.enable if enabled else gc.disable)()
        assert restore(buffer, digest, count) == events
        assert gc.isenabled() == enabled
        with pytest.raises(ValueError, match="count"):
            restore(buffer, digest, count + 1)
        assert gc.isenabled() == enabled
        assert states == [enabled and (threads != 1 or sys.implementation.name != "cpython")] * 2
    finally:
        (gc.enable if original else gc.disable)()


def _flat_trades(count):
    return tuple(MarketEvent(i, i // 3, "TRADES", {
        "source_sequence": i, "price": f"{i}.000", "qty": "1.2300",
        "maker": bool(i % 2), "optional": None, "id": i + 2**70,
    }) for i in range(1, count + 1))


@pytest.mark.parametrize("bad_digest", [True, False])
def test_mapping_lifetime_identity_and_detachment(monkeypatch, bad_digest):
    import multiprocessing
    import os

    if os.name != "nt" and not hasattr(os, "memfd_create"):
        pytest.skip("anonymous event mappings are not supported")
    monkeypatch.setattr(spawn_events, "_LARGE_BATCH", 1)
    owner = spawn_events.SpawnMapping(multiprocessing.get_context("spawn"))
    rows = _flat_trades(123)
    try:
        restore, args = pack_events(rows, mapping=owner).__reduce__()
        assert restore is spawn_events._restore_mapped
        reference, size, digest, count, ticket = args
        assert size and count == len(rows)
        assert not owner.attached.value
        if bad_digest:
            with pytest.raises(ValueError, match="identity"):
                restore(reference, size, "sha256:wrong", count, ticket)
        else:
            restored = restore(*args)
            assert restored == rows and restored[0].payload is not rows[0].payload
            assert list(restored[-1].payload) == list(rows[-1].payload)
        assert owner.attached.value
    finally:
        owner.close()
        owner.close()
    if os.name == "nt":
        from multiprocessing.shared_memory import SharedMemory
        with pytest.raises(FileNotFoundError):
            SharedMemory(name=reference)


def test_skipped_unavailable_and_small_mapping_fall_back_to_the_pipe(monkeypatch):
    import multiprocessing
    import os

    rows = _flat_trades(5)
    owner = spawn_events.SpawnMapping(multiprocessing.get_context("spawn"))
    assert pack_events(rows, mapping=owner).__reduce__()[0] is spawn_events._restore_columnar
    monkeypatch.setattr(spawn_events, "_LARGE_BATCH", 1)
    monkeypatch.setenv("BACKTEST_MAPPED_SPAWN_ENABLED", "0")
    assert pickle.loads(pickle.dumps(pack_events(rows, mapping=owner))) == rows
    monkeypatch.setenv("BACKTEST_MAPPED_SPAWN_ENABLED", "1")
    def unavailable(*args, **kwargs):
        raise OSError("allocation failed")
    if os.name == "nt":
        import multiprocessing.shared_memory
        monkeypatch.setattr(multiprocessing.shared_memory, "SharedMemory", unavailable)
    else:
        monkeypatch.setattr(os, "memfd_create", unavailable, raising=False)
    restore, args = pack_events(rows, mapping=owner).__reduce__()
    assert restore is spawn_events._restore_columnar
    assert restore(*args) == rows
    assert owner._resource is None


def test_segments_prove_independence_across_boundaries_and_reject_damage(monkeypatch):
    import hashlib
    from app.backtest.strategy import qualified_json

    if not hasattr(qualified_json._tape, "spawn_columns"):
        pytest.skip("optional native spawn accelerator not installed")
    monkeypatch.setattr(qualified_json, "_ENABLED", True)
    rows = _flat_trades(spawn_events._CHUNK + 2)
    data = spawn_events._encode_segments(rows)
    assert data.startswith(spawn_events._SEGMENTED)
    actual = spawn_events._decode_columnar(data, len(rows))
    assert actual == rows
    assert [list(row.payload) for row in rows] == [list(row.payload) for row in actual]
    with pytest.raises(ValueError, match="truncated"):
        spawn_events._decode_columnar(data[:-1], len(rows))
    with pytest.raises(ValueError, match="count"):
        spawn_events._decode_columnar(data, len(rows) - 1)
    with pytest.raises(ValueError, match="identity"):
        spawn_events._restore_columnar(data[:-2], "sha256:" + hashlib.sha256(data).hexdigest(), len(rows))
    # All of these are unsupported in the second chunk, after the first
    # chunk has been qualified. A retry must preserve the entire graph.
    for other in (
        rows[0], MarketEvent(8000, 50, "TRADES", rows[0].payload),
        MarketEvent(8000, 50, "TRADES", {"source_sequence": True}),
        MarketEvent(8000, 50, "TRADES", {"source_sequence": 2**80}),
        MarketEvent(8000, 50, "TRADES", {"source_sequence": 8000, "nested": []}),
        ExtendedEvent(8000, 50, "TRADES", {"source_sequence": 8000}),
    ):
        assert spawn_events._encode_segments(rows[:-1] + (other,)) is None
    monkeypatch.setattr(qualified_json, "_tape", None)
    assert spawn_events._encode_segments(rows) is None


def _check_spawned_events(events):
    expected = _flat_trades(len(events))
    assert type(events) is tuple and events == expected
    assert all(tuple(a.payload) == tuple(b.payload) for a, b in zip(events, expected, strict=True))
    events[-1].payload["child"] = True


def test_spawn_mapping_transfers_to_an_independent_process(monkeypatch):
    import multiprocessing
    import os

    if os.name != "nt" and not hasattr(os, "memfd_create"):
        pytest.skip("anonymous event mappings are not supported")
    for name in ("COMPACT", "COLUMNAR", "MAPPED"):
        monkeypatch.setenv(f"BACKTEST_{name}_SPAWN_ENABLED", "1")
    # Transfer multiple complete segments plus a tail through the platform's
    # actual spawn reducer, including a duplicated file descriptor on Linux.
    rows = _flat_trades(2 * spawn_events._CHUNK + 1)
    monkeypatch.setattr(spawn_events, "_LARGE_BATCH", len(rows))
    context = multiprocessing.get_context("spawn")
    owner = spawn_events.SpawnMapping(context)
    worker = context.Process(target=_check_spawned_events, args=(pack_events(rows, mapping=owner),))
    try:
        worker.start()
        worker.join(timeout=45)
        assert worker.exitcode == 0
        assert owner.attached.value == 1
        assert "child" not in rows[-1].payload
    finally:
        owner.close()
        if worker.is_alive():
            worker.kill()
            worker.join()
        worker.close()
