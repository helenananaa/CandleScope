from __future__ import annotations

from copy import deepcopy
from decimal import Decimal

import pytest

from app.replay import canonical
import app.replay.bars.builder as builder_module
from app.replay.bars.builder import BAR_BUILDER_STATE_HASH_SCHEMA_VERSION
from app.replay.broker.execution import BROKER_STATE_HASH_SCHEMA_VERSION
from tests.test_replay_bar_builder import _builder
from tests.fixtures.replay.bar_builder_fakes import make_replay_bar, REPLAY_START_MS, INTERVAL_MS
from tests.test_replay_v2_training_phase6 import _bar_broker


@pytest.mark.parametrize("fallback", [False, True])
def test_composed_canonical_fields_are_exact(fallback, monkeypatch):
    if fallback:
        monkeypatch.setattr(canonical, "orjson", None)
    value = {"z": [None, True, 2**90], "a": {"x": Decimal("1.2500")}, "中": "😀\n"}
    fields = {"z": canonical.canonical_json_bytes(value["z"])}
    assert canonical._canonical_object_bytes(value, encoded_fields=fields) == canonical.canonical_json(value).encode("utf-8")
    with pytest.raises(TypeError):
        canonical._canonical_object_bytes({"bad": 1.25, **value}, encoded_fields=fields)
    with pytest.raises(ValueError):
        canonical._canonical_object_bytes(value, encoded_fields={"missing": b"null"})


@pytest.mark.parametrize("fallback", [False, True])
def test_cached_bars_remain_byte_exact_bounded_and_detached(fallback, monkeypatch):
    if fallback:
        monkeypatch.setattr(canonical, "orjson", None)
    builder = _builder(display_interval="1m", max_closed_bars=3)
    calls = 0
    original = builder_module.canonical_json_bytes
    def counted(value):
        nonlocal calls
        if isinstance(value, dict) and "open_time_ms" in value:
            calls += 1
        return original(value)
    monkeypatch.setattr(builder_module, "canonical_json_bytes", counted)
    prior = None
    for i in range(8):
        builder.apply_bar(make_replay_bar(REPLAY_START_MS + i * INTERVAL_MS, i + 10))
        snapshot, encoded = builder._snapshot_with_encoding()
        assert encoded == canonical.canonical_json_bytes(snapshot)
        unhashed = dict(snapshot)
        state_hash = unhashed.pop("state_hash")
        assert state_hash == canonical.canonical_sha256({"schema_version": BAR_BUILDER_STATE_HASH_SCHEMA_VERSION, "state": unhashed})
        assert calls == i + 1
        assert len(builder._closed_encoding_cache) <= 3
        assert builder.snapshot() == snapshot
        prior = deepcopy(snapshot)
        snapshot["closed_bars"][0]["close"] = "caller mutation"
        assert builder.snapshot() == prior
    restored = _builder(display_interval="1m", max_closed_bars=3)
    restored.restore(prior)
    assert restored.snapshot() == prior
    builder.restore(prior)
    assert builder._closed_encoding_cache == {}
    assert builder.snapshot() == prior


@pytest.mark.parametrize("v2", [False, True])
def test_broker_nested_hash_keeps_reference_contract(v2):
    broker = _bar_broker(v2=v2)
    state = broker.snapshot()
    original = deepcopy(state)
    digest = state.pop("state_hash")
    assert digest == canonical.canonical_sha256({"schema_version": BROKER_STATE_HASH_SCHEMA_VERSION, "state": state})
    state["bar_builder"]["closed_bars"].append({"invalid": True})
    assert broker.snapshot() == original
    broker.restore(original)
    assert broker.snapshot() == original


@pytest.mark.parametrize("fallback", [False, True])
@pytest.mark.parametrize("interval", ["1m", "5m"])
def test_trade_snapshot_shares_only_closed_rows_and_preserves_preview(interval, fallback, monkeypatch):
    from app.replay.bars.trade_builder import TradeReplayBarBuilder
    from tests.test_replay_trade_bar_parity import START_MS, _trade

    if fallback:
        monkeypatch.setattr(canonical, "orjson", None)
    options = dict(base_interval="1m", display_interval=interval, max_closed_bars=3,
                   replay_start_ms=START_MS, replay_end_time_ms=START_MS + 25 * INTERVAL_MS - 1)
    builder = TradeReplayBarBuilder(**options)
    previous = {}
    for index, minute in enumerate((0, 1, 3, 5, 6, 10, 14, 15, 20, 21)):
        builder.apply_trade(_trade(index, minute=minute))
        owned, raw = builder._snapshot_with_encoding()
        public = builder.snapshot()
        assert owned == public
        assert raw == canonical.canonical_json(public).encode("utf-8")
        closed = owned["bar_builder"]["closed_bars"]
        assert len(closed) <= 3
        for offset, row in enumerate(closed):
            assert owned["public_projection"]["bars"][offset] is row
            if row["open_time_ms"] in previous:
                assert previous[row["open_time_ms"]] is row
            with pytest.raises(TypeError):
                row["close"] = "changed"
            public["bar_builder"]["closed_bars"][offset]["close"] = "changed"
            assert public["public_projection"]["bars"][offset] == row
        previous = {row["open_time_ms"]: row for row in closed}
        assert builder.snapshot() == owned
    restored = TradeReplayBarBuilder(**options)
    restored.restore(owned)
    assert restored._snapshot_with_encoding() == (owned, raw)
    builder.reset()
    assert builder._snapshot_with_encoding()[0] == TradeReplayBarBuilder(**options).snapshot()


def test_trade_snapshot_reuses_only_the_unchanged_base_builder():
    from app.replay.bars.trade_builder import TradeReplayBarBuilder
    from tests.test_replay_trade_bar_parity import START_MS, _trade

    builder = TradeReplayBarBuilder(
        base_interval="1m", display_interval="5m", max_closed_bars=3,
        replay_start_ms=START_MS, replay_end_time_ms=START_MS + 10 * INTERVAL_MS - 1,
    )
    builder.apply_trade(_trade(0, minute=0))
    first, first_wire = builder._snapshot_with_encoding()
    builder.apply_trade(_trade(1, minute=0, offset_ms=2000, price="123"))
    second, second_wire = builder._snapshot_with_encoding()
    assert second["bar_builder"] is first["bar_builder"]
    assert second_wire != first_wire
    assert second_wire == canonical.canonical_json_bytes(builder.snapshot())
    with pytest.raises(TypeError):
        first["bar_builder"]["closed_bars"].clear()
    builder.apply_trade(_trade(2, minute=1))
    third, third_wire = builder._snapshot_with_encoding()
    assert third["bar_builder"] is not second["bar_builder"]
    assert third_wire == canonical.canonical_json_bytes(builder.snapshot())
    builder.restore(first)
    assert builder._snapshot_with_encoding() == (first, first_wire)


def test_incremental_closed_snapshot_avoids_full_window_rebuild_and_expires(monkeypatch):
    from app.replay.bars.trade_builder import TradeReplayBarBuilder
    from tests.test_replay_trade_bar_parity import START_MS, _trade

    builder = TradeReplayBarBuilder(
        base_interval="1m", display_interval="1m", max_closed_bars=4,
        replay_start_ms=START_MS, replay_end_time_ms=START_MS + 12 * INTERVAL_MS - 1,
    )
    original = builder._bar_builder._snapshot_parts
    rebuilt = []
    def count(**kwargs):
        rebuilt.append(len(builder._bar_builder._closed_bars))
        return original(**kwargs)
    monkeypatch.setattr(builder._bar_builder, "_snapshot_parts", count)
    snapshots = []
    for minute in range(6):
        builder.apply_trade(_trade(minute, minute=minute))
        state, encoded = builder._snapshot_with_encoding()
        snapshots.append((state, encoded))
        assert encoded == canonical.canonical_json_bytes(state)
    assert rebuilt == [0, 4]
    for state, encoded in snapshots:
        assert canonical.canonical_json_bytes(state) == encoded
        with pytest.raises(TypeError):
            state["public_projection"]["bars"].clear()
    assert encoded == canonical.canonical_json_bytes(builder.snapshot())


def test_nested_event_views_share_frozen_rows_and_keep_public_copies_detached():
    from app.replay.immutable_json import freeze
    from app.replay.models import _freeze_json, _thaw_json

    original = freeze({"bars": [{"open": "1", "values": [1, 2]}]})
    a = _freeze_json(original, field_name="state")
    assert _freeze_json(original, field_name="state") is a
    b = _freeze_json(original["bars"].with_appended({"open": "2"}), field_name="bars")
    assert b[0] is a["bars"][0] and len(a["bars"]) == 1
    assert b[0]["values"] == (1, 2)
    with pytest.raises(TypeError):
        b[0]["open"] = "3"
    copied = _thaw_json(b)
    copied[0]["values"].clear()
    assert _thaw_json(a)["bars"][0]["values"] == [1, 2]


def test_tape_broker_event_preserves_detached_wire_rows():
    from app.replay.constants import REPLAY_PROTOCOL, ReplayEventType
    from app.replay.models import ReplayEvent
    from dataclasses import replace
    from tests.test_replay_execution_tape import _broker, _trade

    broker = _broker()
    broker.apply_trade(_trade(0))
    broker.apply_trade(_trade(1, time_offset_ms=INTERVAL_MS))
    state, raw = broker._owned_snapshot_with_encoding()
    event = ReplayEvent(type=ReplayEventType.SNAPSHOT, protocol=REPLAY_PROTOCOL, session_id="test",
                        sequence=1, revision=1, virtual_time_ms=REPLAY_START_MS + INTERVAL_MS,
                        data_epoch=state["state_hash"], state_hash=state["state_hash"], data=state)
    bars = event.data["bar_builder"]["public_projection"]["bars"]
    assert isinstance(bars, tuple)
    later = replace(event, sequence=2, data=state)
    assert bars[0] is later.data["bar_builder"]["public_projection"]["bars"][0]
    assert bars[0] is event.data["bar_builder"]["bar_builder"]["closed_bars"][0]
    with pytest.raises(TypeError):
        bars[0]["close"] = "changed"
    wire = event.to_dict()["data"]
    assert raw == canonical.canonical_json(wire).encode("utf-8")
    wire["bar_builder"]["public_projection"]["bars"][0]["close"] = "changed"
    assert event.to_dict()["data"] == broker.snapshot()


@pytest.mark.parametrize("fallback", [False, True])
def test_tape_checkpoint_reuses_current_revision_without_changing_bytes(monkeypatch, fallback):
    from app.replay.checkpoints import CheckpointCodec
    from tests.test_replay_execution_tape import _broker, _trade

    if fallback:
        monkeypatch.setattr(canonical, "orjson", None)
    codec = CheckpointCodec()
    broker = _broker(minutes=130)
    for i in range(125):
        broker.apply_trade(_trade(i, time_offset_ms=i * INTERVAL_MS))
        if i not in (0, 2, 124):
            continue
        components, raw = broker._owned_snapshot_with_encoding()
        payload = {"component_state": dict(components), "revision": i, "note": "检查点", "large": 2**90}
        checkpoint = codec._encode(payload, compress_small=True, component_bytes=raw)
        assert checkpoint == codec.encode(payload, compress_small=True)
        assert codec.decode(checkpoint) == payload


def test_mark_only_snapshot_reuses_fill_and_ledger_encodings():
    from tests.fixtures.replay.broker_fakes import bar, make_broker, request

    broker = make_broker()
    broker.place_order(request(client_order_id="entry"), command_id="cmd-entry")
    broker.apply_bar(bar(0, 100))
    broker.snapshot()
    fills = broker._snapshot_component_encodes["fills"]
    ledger = broker._snapshot_component_encodes["ledger"]
    encoded_entries = broker._ledger.entry_encodes
    broker.apply_bar(bar(1, 101))
    after = broker.snapshot()
    assert broker._snapshot_component_encodes["fills"] == fills
    assert broker._snapshot_component_encodes["ledger"] == ledger
    assert broker._ledger.entry_encodes == encoded_entries
    restored = make_broker()
    restored.restore(after)
    assert restored.account.cash_balance == broker.account.cash_balance
    assert restored.position.to_dict() == broker.position.to_dict()
    assert restored.fills == broker.fills
    assert restored._ledger.tail_hash == broker._ledger.tail_hash
    broker.close_position(command_id="cmd-close")
    broker.apply_bar(bar(2, 102))
    broker.snapshot()
    assert broker._snapshot_component_encodes["fills"] == fills + 1
    assert broker._snapshot_component_encodes["ledger"] == ledger + 1


@pytest.mark.parametrize("available", [True, False])
def test_sealed_snapshot_views_release_rows_without_changing_cycle_policy(monkeypatch, available):
    import gc
    import sys
    from types import MappingProxyType

    from app.core import gc_policy
    from app.replay.immutable_json import freeze
    from app.replay.models import _thaw_json

    if available and gc_policy._untrack is None:
        pytest.skip("CPython cycle exclusion unavailable")
    original = gc_policy._untrack
    observed = set()

    def check_storage(value):
        assert type(value) in (dict, tuple)
        observed.add(type(value))
        original(value)

    monkeypatch.setattr(gc_policy, "_untrack", check_storage if available else None)
    policy = (gc.isenabled(), gc.get_threshold())
    marker = str(id(observed)) + "-owned"
    references = sys.getrefcount(marker) if hasattr(sys, "getrefcount") else None

    def exercise():
        first = freeze([{"price": marker, "values": [None, True, 1], "side": {"name": "BUY"}}])
        before = first.event_view()
        longer = first.with_appended({"price": "2"})
        event = freeze({"rows": longer}).event_view()
        assert event["rows"][0] is before[0]
        assert isinstance(event, MappingProxyType)
        assert len(event["rows"]) == 2 and len(before) == 1
        assert gc.is_tracked(first) and gc.is_tracked(longer)
        if available:
            assert not gc.is_tracked(before) and not gc.is_tracked(event["rows"])
            assert observed == {tuple, dict}
        with pytest.raises(TypeError):
            event["rows"][0]["price"] = "changed"
        wire = _thaw_json(event)
        wire["rows"][0]["values"].clear()
        assert before[0]["values"] == (None, True, 1)
        gc.collect(2)
        assert event["rows"][0]["price"] == marker

    exercise()
    if references is not None:
        assert sys.getrefcount(marker) == references
    assert (gc.isenabled(), gc.get_threshold()) == policy
