"""The opt-in tape transport must reconstruct every ordinary replay.v1 frame."""

import asyncio
import copy
import json

import pytest
from fastapi.testclient import TestClient

from app.api.v1.stream_replay_bars import TapeSnapshotEncoder
from app.replay.constants import REPLAY_PROTOCOL, ReplayEventType
from app.replay.immutable_json import freeze
from app.replay.models import ReplayEvent
from app.replay.projection import ProjectionBatch
from tests.test_replay_stream import DIGEST, FakeReplayService, _app


def frame(sequence, rows, *, offset=0, preview=True, public=None, epoch=DIGEST,
          session="session-1", reason="tape_cohort_batch_complete"):
    shown = rows if public is None else public
    if preview:
        shown = [*shown, freeze({"price": str(sequence), "closed": False})]
    snapshot = {
        "status_reason": reason,
        "components": {
            "account": {"cash": str(100 + sequence)},
            "bar_builder": {
                "schema_version": "replay-trade-bar-builder-state.v1",
                "bar_builder": {
                    "closed_count": offset + len(rows),
                    "closed_prefix_count": offset,
                    "max_closed_bars": 2048,
                    "closed_bars": freeze(rows),
                },
                "public_projection": {"bars": freeze(shown)},
            },
        },
        "cursor": {"source_sequence": sequence * 100},
    }
    event = ReplayEvent(
        type=ReplayEventType.SNAPSHOT,
        protocol=REPLAY_PROTOCOL,
        session_id=session,
        sequence=sequence,
        revision=sequence + 3,
        virtual_time_ms=1_200 + sequence * 100,
        state_hash=f"sha256:{sequence:064x}",
        data_epoch=epoch,
        data={"reset": True, "snapshot": snapshot},
    )
    return ProjectionBatch(sequence, sequence, event, True)


def builder(event):
    return event["data"]["snapshot"]["components"]["bar_builder"]


def decode(previous, packet):
    assert packet["encoding"] == "replay.tape-bars.v1"
    assert packet["base_state_hash"] == previous["state_hash"]
    assert packet["base_sequence"] == previous["sequence"]
    frame = copy.deepcopy(packet["event"])
    old, new = builder(previous)["bar_builder"], builder(frame)
    nested = new["bar_builder"]
    offset = nested["closed_prefix_count"] - old["closed_prefix_count"]
    closed = old["closed_bars"][offset:] + nested["closed_bars"]
    nested["closed_bars"] = closed
    new["public_projection"]["bars"] = closed + new["public_projection"]["bars"]
    return frame


@pytest.mark.parametrize("query", ["", "?snapshot_bars=unknown", "?snapshot_bars=prefix-v1"])
def test_tape_stream_preserves_each_frame_and_restarts_with_full_history(query):
    rows = [freeze({"price": str(i), "closed": True}) for i in range(35)]
    batches = [
        frame(10, rows[:32]),
        frame(11, rows[:32]),
        frame(12, rows[1:33], offset=1),
        frame(13, rows[1:], offset=1, preview=False),
    ]
    expected = [batch.to_wire_dict() for batch in batches]
    service = FakeReplayService()
    service.subscription.initial_events = (batches[0].latest_event,)

    async def next_event():
        if pending:
            return pending.pop(0)
        await asyncio.Event().wait()

    service.subscription.next_event = next_event
    compact = query.endswith("prefix-v1")
    with TestClient(_app(service)) as client:
        for _ in range(2):
            pending = list(batches[1:])
            with client.websocket_connect("/api/v1/stream/replay/session-1" + query) as socket:
                previous = socket.receive_json()
                assert previous == expected[0]
                for index in range(1, len(batches)):
                    packet = socket.receive_json()
                    if compact and index > 1:
                        assert len(json.dumps(packet)) < len(json.dumps(expected[index])) // 2
                        packet = decode(previous, packet)
                    assert packet == expected[index]
                    previous = packet
    assert [batch.to_wire_dict() for batch in batches] == expected


def test_tape_compression_never_guesses_when_snapshot_or_prefix_changes():
    rows = [freeze({"close": str(i)}) for i in range(32)]
    changed = [*rows[:10], freeze({"close": "999"}), *rows[11:]]
    for different in (
        frame(6, changed), frame(6, rows, public=changed),
        frame(6, rows, reason="seek_complete"), frame(7, rows),
        frame(6, rows, session="session-2"), frame(6, rows, epoch="sha256:" + "b" * 64),
        frame(6, rows, offset=32),
    ):
        encoder = TapeSnapshotEncoder()
        encoder.encode(frame(5, rows))
        assert encoder.encode(different) == different.to_wire_dict()
    encoder = TapeSnapshotEncoder()
    encoder.encode(frame(3, rows, reason="seek_complete"))
    assert encoder.encode(frame(4, rows)) == frame(4, rows).to_wire_dict()
    packet = encoder.encode(frame(5, rows))
    assert builder(packet["event"])["bar_builder"]["closed_bars"] == []
    assert len(builder(packet["event"])["public_projection"]["bars"]) == 1


def test_a_sliding_closed_tail_compresses_one_bar_per_phase():
    # New trade builders write a 64-bar closed tail
    # (replay-bar-builder-state.v2). Each phase that closes a bar moves the
    # tail by one row; the frame still sends only the new row.
    from app.replay.bars.builder import BAR_BUILDER_TAIL_STATE_SCHEMA_VERSION, CHECKPOINT_TAIL_BARS
    from tests.test_replay_closed_bar_tail import _trade, _trade_builder

    trade_builder = _trade_builder()
    trades = iter(range(10**6))
    for _ in range(200):
        trade_builder.apply_trade(_trade(next(trades)))
    encoder = TapeSnapshotEncoder()
    previous = None
    for sequence in range(1, 30):
        # Two trades a minute: the first closes the previous minute.
        for _ in range(2):
            trade_builder.apply_trade(_trade(next(trades)))
        state, _ = trade_builder._snapshot_with_encoding()
        nested = state["bar_builder"]
        assert nested["schema_version"] == BAR_BUILDER_TAIL_STATE_SCHEMA_VERSION
        assert len(nested["closed_bars"]) == CHECKPOINT_TAIL_BARS and nested["closed_prefix_count"] > 0
        event = ReplayEvent(
            type=ReplayEventType.SNAPSHOT, protocol=REPLAY_PROTOCOL, session_id="session-1",
            sequence=sequence, revision=sequence, virtual_time_ms=sequence, state_hash=f"sha256:{sequence:064x}",
            data_epoch=DIGEST, data={"reset": True, "snapshot": {
                "status_reason": "tape_cohort_batch_complete", "components": {"bar_builder": state},
                "cursor": {"source_sequence": sequence}}},
        )
        batch = ProjectionBatch(sequence, sequence, event, True)
        expected = batch.to_wire_dict()
        packet = encoder.encode(batch)
        if previous is not None:
            assert packet["encoding"] == "replay.tape-bars.v1"
            assert len(builder(packet["event"])["bar_builder"]["closed_bars"]) == 1
            packet = decode(previous, packet)
        assert packet == expected
        previous = expected
