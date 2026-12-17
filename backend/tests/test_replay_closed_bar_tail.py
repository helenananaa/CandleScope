"""Checkpoints and snapshots carry a closed-bar tail; old states keep v1.

New bar builders with a window longer than CHECKPOINT_TAIL_BARS write
replay-bar-builder-state.v2: the last 64 closed bars plus the prefix chain
before them. The in-memory window keeps its size for display. A builder
restored from a v1 state writes v1 for its whole life, so old checkpoints,
anchors, forks and in-progress runs reproduce the hashes they stored.

bar_builder_v1_window.json was written by the program before this change
(73a5d0f3f), with the builders and bars of _golden_builder: the v1 state after
300 (1m) and 402 (5m) bars, when the 72-bar window already evicts, and the
state hashes of the next 80 bars.
"""

from __future__ import annotations

import json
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
from app.replay.sources.trade_reader import ReplayTrade
from tests.fixtures.replay.bar_builder_fakes import INTERVAL_MS, REPLAY_START_MS, make_replay_bar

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
