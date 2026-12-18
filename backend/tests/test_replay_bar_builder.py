from __future__ import annotations

from copy import deepcopy

import pytest

from app.replay.bars import builder as builder_module
from app.replay.bars.builder import (
    BAR_BUILDER_STATE_HASH_SCHEMA_VERSION,
    BAR_BUILDER_STATE_SCHEMA_VERSION,
    BAR_BUILDER_TAIL_STATE_SCHEMA_VERSION,
    CHECKPOINT_TAIL_BARS,
    BarProjectionAction,
    ReplayBarBuilder,
)
from app.replay.canonical import canonical_sha256
from app.replay.errors import ReplayDomainError, ReplayErrorCode
from app.replay.market_halts import (
    MAINTENANCE_NOTICE,
    OFFICIAL_KLINES_BOUNDARY,
    ReplayBarHalt,
    ReplayBarHaltEvidence,
)
from app.replay.sources.bar_source import BarReplaySource
from tests.fixtures.replay.bar_builder_fakes import (
    INTERVAL_MS,
    REPLAY_START_MS,
    make_bar_snapshot,
    make_replay_bar,
)


def _builder(
    *,
    display_interval: str = "5m",
    replay_start_ms: int = REPLAY_START_MS,
    warmup=(),
    max_closed_bars: int = 32,
    verified_halts=(),
) -> ReplayBarBuilder:
    return ReplayBarBuilder(
        base_interval="1m",
        display_interval=display_interval,
        replay_start_ms=replay_start_ms,
        warmup_bars=warmup,
        max_closed_bars=max_closed_bars,
        verified_halts=verified_halts,
    )


def _fixture_halt_evidence(label: str) -> tuple[ReplayBarHaltEvidence, ...]:
    return (
        ReplayBarHaltEvidence(
            MAINTENANCE_NOTICE,
            f"https://example.com/{label}-notice",
        ),
        ReplayBarHaltEvidence(
            OFFICIAL_KLINES_BOUNDARY,
            f"https://example.com/{label}-boundary",
        ),
    )


def test_warmup_builds_display_history_without_advancing_source_cursor() -> None:
    snapshot = make_bar_snapshot(warmup_count=7, replay_count=5)
    source = BarReplaySource(snapshot)
    builder = _builder(warmup=source.warmup_rows())

    assert source.cursor().source_sequence == 0
    assert builder.replay_events_applied == 0
    assert builder.active_bar is None
    assert len(builder.closed_bars) == 1
    assert builder.closed_bars[0].open_time_ms == REPLAY_START_MS - 5 * INTERVAL_MS
    assert builder.closed_bars[0].is_closed is True
    assert builder.closed_bars[0].synthetic is False
    replacement = builder.replace_projection()
    assert replacement["action"] == "replace"
    assert len(replacement["bars"]) == 1
    assert (
        max(bar["last_base_open_ms"] for bar in replacement["bars"]) < REPLAY_START_MS
    )


def test_warmup_prefix_can_seed_an_active_display_bar_without_future_components() -> (
    None
):
    replay_start_ms = REPLAY_START_MS + 2 * INTERVAL_MS
    snapshot = make_bar_snapshot(
        warmup_count=2,
        replay_count=5,
        replay_start_ms=replay_start_ms,
    )
    source = BarReplaySource(snapshot)
    builder = _builder(
        replay_start_ms=replay_start_ms,
        warmup=source.warmup_rows(),
    )

    active = builder.active_bar
    assert active is not None
    assert active.open_time_ms == REPLAY_START_MS
    assert active.last_base_open_ms == replay_start_ms - INTERVAL_MS
    assert active.component_count == 2
    assert active.is_closed is False
    assert source.cursor().source_sequence == 0

    with pytest.raises(ReplayDomainError) as incomplete:
        _builder(replay_start_ms=replay_start_ms)
    assert incomplete.value.code is ReplayErrorCode.DATASET_INCOMPLETE


def test_base_equals_display_appends_one_closed_bar_per_source_event() -> None:
    builder = _builder(display_interval="1m")
    bar = make_replay_bar(REPLAY_START_MS, 100, volume=0, quote_volume=0, trades=0)

    update = builder.apply_bar(bar)

    assert update.action is BarProjectionAction.APPEND
    assert update.bar.is_closed is True
    assert update.bar.open_time_ms == REPLAY_START_MS
    assert update.bar.volume == "0"
    assert update.bar.synthetic is False
    assert builder.active_bar is None
    assert builder.closed_bars == (update.bar,)
    assert builder.replay_events_applied == 1


def test_one_source_step_consumes_exactly_one_base_bar() -> None:
    snapshot = make_bar_snapshot(warmup_count=5, replay_count=3)
    source = BarReplaySource(snapshot)
    builder = _builder(warmup=source.warmup_rows())
    before_remaining = source.remaining_count()

    event = source.next()
    assert event is not None
    update = builder.apply_bar(event)

    assert source.remaining_count() == before_remaining - 1
    assert source.cursor().source_sequence == 1
    assert builder.replay_events_applied == 1
    assert update.source_sequence == 1
    assert update.base_open_time_ms == event.open_time_ms


def test_larger_display_uses_append_then_stable_time_ticks_and_closes_on_last_component() -> (
    None
):
    builder = _builder()
    updates = [
        builder.apply_bar(
            make_replay_bar(
                REPLAY_START_MS + index * INTERVAL_MS,
                100 + index,
                volume=index + 1,
            )
        )
        for index in range(5)
    ]

    assert [update.action for update in updates] == [
        BarProjectionAction.APPEND,
        BarProjectionAction.TICK,
        BarProjectionAction.TICK,
        BarProjectionAction.TICK,
        BarProjectionAction.TICK,
    ]
    assert {update.bar.open_time_ms for update in updates} == {REPLAY_START_MS}
    assert [update.bar.is_closed for update in updates] == [
        False,
        False,
        False,
        False,
        True,
    ]
    assert [update.bar.component_count for update in updates] == [1, 2, 3, 4, 5]
    closed = updates[-1].bar
    assert closed.open == "100"
    assert closed.high == "106"
    assert closed.low == "99"
    assert closed.close == "105"
    assert closed.volume == "15"
    assert closed.expected_components == 5
    assert closed.synthetic is False
    assert builder.active_bar is None
    assert builder.closed_bars == (closed,)
    assert updates[-1].to_dict()["bar"]["synthetic"] is False
    assert updates[-1].to_dict()["gap_policy"] == "reject"


def test_duplicate_out_of_order_gap_and_malformed_bar_fail_without_partial_state() -> (
    None
):
    first = make_replay_bar(REPLAY_START_MS, 100)
    cases = (
        (first, ReplayErrorCode.DATASET_MISMATCH),
        (
            make_replay_bar(REPLAY_START_MS - INTERVAL_MS, 99),
            ReplayErrorCode.DATASET_MISMATCH,
        ),
        (
            make_replay_bar(REPLAY_START_MS + 2 * INTERVAL_MS, 102),
            ReplayErrorCode.DATA_GAP,
        ),
        (
            make_replay_bar(REPLAY_START_MS + INTERVAL_MS, 101).__class__(
                **{
                    **make_replay_bar(
                        REPLAY_START_MS + INTERVAL_MS,
                        101,
                    ).to_dict(),
                    "close_time_ms": REPLAY_START_MS + 2 * INTERVAL_MS - 2,
                }
            ),
            ReplayErrorCode.DATASET_INCOMPLETE,
        ),
    )
    for invalid, expected_code in cases:
        builder = _builder()
        builder.apply_bar(first)
        before = builder.state_hash
        with pytest.raises(ReplayDomainError) as error:
            builder.apply_bar(invalid)
        assert error.value.code is expected_code
        assert builder.state_hash == before
        assert builder.replay_events_applied == 1

    builder = _builder()
    before = builder.state_hash
    with pytest.raises(ReplayDomainError) as forming:
        builder.apply_source_event(
            {
                "open_time_ms": REPLAY_START_MS,
                "close_time_ms": REPLAY_START_MS + INTERVAL_MS - 1,
                "is_closed": False,
            }
        )
    assert forming.value.code is ReplayErrorCode.DATASET_INCOMPLETE
    assert builder.state_hash == before


def test_verified_halt_skips_missing_opens_without_fabricating_display_components() -> (
    None
):
    halt = ReplayBarHalt(
        start_open_ms=REPLAY_START_MS + 2 * INTERVAL_MS,
        end_open_ms=REPLAY_START_MS + 3 * INTERVAL_MS,
        halt_id="fixture-reviewed-halt",
        resume_ms=REPLAY_START_MS + 4 * INTERVAL_MS,
        reason="exchange_scheduled_system_upgrade",
        boundary_source="fixture_exact_gap.v1",
        evidence=_fixture_halt_evidence("reviewed-halt"),
    )
    builder = _builder(verified_halts=(halt,))

    updates = [
        builder.apply_bar(
            make_replay_bar(REPLAY_START_MS + offset * INTERVAL_MS, 100 + offset)
        )
        for offset in (0, 1, 4)
    ]

    closed = updates[-1].bar
    assert closed.is_closed is True
    assert closed.first_base_open_ms == REPLAY_START_MS
    assert closed.last_base_open_ms == REPLAY_START_MS + 4 * INTERVAL_MS
    assert closed.component_count == 3
    assert closed.expected_components == 3
    assert updates[-1].gap_policy == "verified_market_halts_v2"
    assert builder.replay_events_applied == 3

    snapshot = builder.snapshot()
    restored = _builder(verified_halts=(halt,))
    restored.restore(snapshot)
    assert restored.snapshot() == snapshot

    with pytest.raises(ReplayDomainError) as wrong_schedule:
        _builder().restore(snapshot)
    assert wrong_schedule.value.code is ReplayErrorCode.DATASET_MISMATCH


def test_verified_halt_can_skip_whole_display_buckets_and_restore_closed_tail() -> None:
    halt = ReplayBarHalt(
        start_open_ms=REPLAY_START_MS + 5 * INTERVAL_MS,
        end_open_ms=REPLAY_START_MS + 9 * INTERVAL_MS,
        halt_id="fixture-full-bucket-halt",
        resume_ms=REPLAY_START_MS + 10 * INTERVAL_MS,
        reason="exchange_scheduled_system_upgrade",
        boundary_source="fixture_exact_gap.v1",
        evidence=_fixture_halt_evidence("full-bucket-halt"),
    )
    builder = _builder(verified_halts=(halt,))
    for offset in (*range(5), *range(10, 15)):
        builder.apply_bar(
            make_replay_bar(REPLAY_START_MS + offset * INTERVAL_MS, 100 + offset)
        )

    assert [bar.open_time_ms for bar in builder.closed_bars] == [
        REPLAY_START_MS,
        REPLAY_START_MS + 10 * INTERVAL_MS,
    ]
    assert builder.replay_events_applied == 10
    restored = _builder(verified_halts=(halt,))
    restored.restore(builder.snapshot())
    assert restored.snapshot() == builder.snapshot()


def test_replay_can_start_at_resume_after_a_fully_halted_display_prefix() -> None:
    halt = ReplayBarHalt(
        start_open_ms=REPLAY_START_MS,
        end_open_ms=REPLAY_START_MS + 2 * INTERVAL_MS,
        halt_id="fixture-halted-display-prefix",
        resume_ms=REPLAY_START_MS + 3 * INTERVAL_MS,
        reason="exchange_scheduled_system_upgrade",
        boundary_source="fixture_exact_gap.v1",
        evidence=_fixture_halt_evidence("halted-display-prefix"),
    )
    builder = _builder(
        replay_start_ms=halt.resume_ms,
        verified_halts=(halt,),
    )

    builder.apply_bar(make_replay_bar(halt.resume_ms, 103))
    closed = builder.apply_bar(make_replay_bar(halt.resume_ms + INTERVAL_MS, 104)).bar

    assert closed.is_closed is True
    assert closed.open_time_ms == REPLAY_START_MS
    assert closed.component_count == 2
    assert closed.expected_components == 2


@pytest.mark.parametrize("component_position", [1, 2, 3, 4])
def test_snapshot_restore_preserves_active_bar_at_every_subperiod_position(
    component_position: int,
) -> None:
    bars = tuple(
        make_replay_bar(REPLAY_START_MS + index * INTERVAL_MS, 100 + index)
        for index in range(5)
    )
    builder = _builder()
    for bar in bars[:component_position]:
        builder.apply_bar(bar)

    snapshot = builder.snapshot()
    restored = _builder()
    restored.restore(snapshot)

    assert snapshot["schema_version"] == BAR_BUILDER_STATE_SCHEMA_VERSION
    assert restored.snapshot() == snapshot
    assert restored.state_hash == builder.state_hash
    assert restored.active_bar == builder.active_bar
    assert restored.apply_bar(bars[component_position]) == builder.apply_bar(
        bars[component_position]
    )
    assert restored.state_hash == builder.state_hash


def test_snapshot_restore_validates_hash_and_bounded_closed_chain() -> None:
    builder = _builder(display_interval="1m", max_closed_bars=2)
    for index in range(5):
        builder.apply_bar(
            make_replay_bar(REPLAY_START_MS + index * INTERVAL_MS, 100 + index)
        )

    assert builder.closed_count == 5
    assert len(builder.closed_bars) == 2
    snapshot = builder.snapshot()
    assert snapshot["closed_prefix_count"] == 3
    restored = _builder(display_interval="1m", max_closed_bars=2)
    restored.restore(snapshot)
    assert restored.snapshot() == snapshot

    corrupted = deepcopy(snapshot)
    corrupted["closed_bars"][-1]["close"] = "999"
    with pytest.raises(ReplayDomainError) as mismatch:
        _builder(display_interval="1m", max_closed_bars=2).restore(corrupted)
    assert mismatch.value.code is ReplayErrorCode.DATASET_MISMATCH


def test_snapshot_restore_binds_the_exact_warmup_prefix() -> None:
    snapshot = make_bar_snapshot(warmup_count=7, replay_count=5)
    source = BarReplaySource(snapshot)
    builder = _builder(warmup=source.warmup_rows())
    for _ in range(3):
        event = source.next()
        assert event is not None
        builder.apply_bar(event)

    checkpoint = builder.snapshot()
    restored = _builder(warmup=source.warmup_rows())
    restored.restore(checkpoint)
    assert restored.snapshot() == checkpoint

    wrong_warmup = source.warmup_rows()[1:]
    with pytest.raises(ReplayDomainError) as mismatch:
        _builder(warmup=wrong_warmup).restore(checkpoint)
    assert mismatch.value.code is ReplayErrorCode.DATASET_MISMATCH


def _tail_run(display_interval="1m", *, max_closed_bars=500, warmup_count=100, count=900):
    warmup = [
        make_replay_bar(REPLAY_START_MS - (warmup_count - index) * INTERVAL_MS, 90 + index % 7)
        for index in range(warmup_count)
    ]
    bars = [
        make_replay_bar(REPLAY_START_MS + index * INTERVAL_MS, 100 + index % 13)
        for index in range(count)
    ]

    def make():
        return _builder(
            display_interval=display_interval, warmup=warmup, max_closed_bars=max_closed_bars,
        )

    return make, bars


def _rehash(state):
    payload = {key: value for key, value in state.items() if key != "state_hash"}
    return {**payload, "state_hash": canonical_sha256(
        {"schema_version": BAR_BUILDER_STATE_HASH_SCHEMA_VERSION, "state": payload}
    )}


@pytest.mark.parametrize("display_interval", ["1m", "5m"])
def test_new_builder_writes_a_closed_tail_and_keeps_its_window(display_interval) -> None:
    make, bars = _tail_run(display_interval)
    builder = make()
    for count, bar in enumerate(bars, start=1):
        builder.apply_bar(bar)
        if count % 97 and count != len(bars):
            continue
        state = builder.snapshot()
        assert state["schema_version"] == BAR_BUILDER_TAIL_STATE_SCHEMA_VERSION
        assert state["max_closed_bars"] == 500
        assert len(state["closed_bars"]) == min(state["closed_count"], CHECKPOINT_TAIL_BARS)
        assert state["closed_prefix_count"] + len(state["closed_bars"]) == state["closed_count"]
        # The in-memory window keeps its size for display.
        window = builder.closed_bars
        assert len(window) == min(state["closed_count"], 500)
        assert [bar.to_dict() for bar in window[-len(state["closed_bars"]):]] == state["closed_bars"]
        projection = builder.replace_projection()
        assert projection["closed_prefix_count"] == state["closed_prefix_count"]
        assert projection["bars"][:len(state["closed_bars"])] == state["closed_bars"]
    # Links cover only the serialized tail.
    assert len(builder._prepared_closed_hashes) <= CHECKPOINT_TAIL_BARS


def test_tail_and_whole_window_states_share_the_closed_chain(monkeypatch) -> None:
    make, bars = _tail_run()
    tail = make()
    with monkeypatch.context() as patch:
        patch.setattr(builder_module, "CHECKPOINT_TAIL_BARS", 10**9)
        whole = make()
        for bar in bars:
            whole.apply_bar(bar)
        whole_state = whole.snapshot()
    for bar in bars:
        tail.apply_bar(bar)
    tail_state = tail.snapshot()
    assert whole_state["schema_version"] == BAR_BUILDER_STATE_SCHEMA_VERSION
    assert len(whole_state["closed_bars"]) == 500
    for key in ("closed_count", "closed_chain_hash", "active_bar", "replay_events_applied"):
        assert tail_state[key] == whole_state[key]
    assert tail_state["closed_bars"] == whole_state["closed_bars"][-CHECKPOINT_TAIL_BARS:]
    assert tail.closed_bars == whole.closed_bars


@pytest.mark.parametrize("display_interval", ["1m", "5m"])
def test_tail_restore_reproduces_every_later_hash(display_interval) -> None:
    make, bars = _tail_run(display_interval)
    reference = make()
    states, windows = [], []
    for bar in bars:
        reference.apply_bar(bar)
        states.append(reference.snapshot())
        windows.append(reference.closed_bars)
    for at in (0, 40, 63, 64, 65, 333):
        # A fresh builder (restart, fork) starts its window at the tail.
        fresh = make()
        fresh.restore(states[at])
        assert fresh.snapshot() == states[at]
        assert fresh.closed_bars == windows[at][-len(fresh.closed_bars):]
        for index in range(at + 1, at + 450):
            fresh.apply_bar(bars[index])
            assert fresh.snapshot() == states[index]
        # It refills as bars close, up to the full window.
        assert fresh.closed_bars == windows[at + 449][-len(fresh.closed_bars):]
        if display_interval == "1m":
            assert fresh.closed_bars == windows[at + 449]
    # Before eviction a live builder keeps its rows on a backward restore.
    live = make()
    for bar in bars[:350]:
        live.apply_bar(bar)
    live.restore(states[200])
    assert live.snapshot() == states[200]
    assert live.closed_bars == windows[200]


def test_live_restore_after_eviction_keeps_the_live_rows_before_the_tail() -> None:
    make, bars = _tail_run()
    reference = make()
    states, windows = [], []
    for bar in bars:
        reference.apply_bar(bar)
        states.append(reference.snapshot())
        windows.append(reference.closed_bars)
    live = make()
    for bar in bars[:800]:
        live.apply_bar(bar)
    first_live = live.closed_bars[0].open_time_ms
    live.restore(states[700])
    assert live.snapshot() == states[700]
    # The window holds the live rows up to the tail, a contiguous suffix of
    # the uninterrupted window, and grows back as bars close.
    window = live.closed_bars
    assert window[0].open_time_ms == first_live
    assert window == windows[700][-len(window):]
    assert len(window) < 500
    for index in range(701, 860):
        live.apply_bar(bars[index])
        assert live.snapshot() == states[index]
    assert live.closed_bars == windows[859]


def test_restore_keeps_only_the_tail_when_the_live_row_differs() -> None:
    make, bars = _tail_run()
    reference = make()
    for bar in bars[:400]:
        reference.apply_bar(bar)
    state = reference.snapshot()
    other = make()
    for index, bar in enumerate(bars[:420]):
        # Same times, different prices: a different lineage.
        other.apply_bar(make_replay_bar(bar.open_time_ms, 300 + index % 5))
    other.restore(state)
    assert other.snapshot() == state
    assert [bar.to_dict() for bar in other.closed_bars] == state["closed_bars"]
    # A window that ends exactly before the tail must agree on the prefix hash.
    ahead = make()
    for bar in bars[:400 - CHECKPOINT_TAIL_BARS]:
        ahead.apply_bar(bar)
    ahead.restore(state)
    assert ahead.closed_bars == reference.closed_bars


def test_tail_state_is_rejected_by_a_short_window_or_a_wrong_length() -> None:
    make, bars = _tail_run()
    builder = make()
    for bar in bars[:300]:
        builder.apply_bar(bar)
    state = builder.snapshot()
    short = _builder(display_interval="1m", warmup=make()._warmup_bars, max_closed_bars=64)
    with pytest.raises(ReplayDomainError, match="(different configuration|longer window)"):
        short.restore(_rehash({**state, "max_closed_bars": 64}))
    trimmed = _rehash({
        **state,
        "closed_bars": state["closed_bars"][1:],
        "closed_prefix_count": state["closed_prefix_count"] + 1,
        "closed_prefix_hash": builder._next_closed_chain_hash(
            state["closed_prefix_hash"], state["closed_prefix_count"] + 1,
            builder.closed_bars[-CHECKPOINT_TAIL_BARS],
        ),
    })
    with pytest.raises(ReplayDomainError, match="closed-bar tail"):
        make().restore(trimmed)
    # The same rows are a valid v2 state, but not a v1 state of this window.
    with pytest.raises(ReplayDomainError, match="closed-bar tail"):
        make().restore(_rehash({**state, "schema_version": BAR_BUILDER_STATE_SCHEMA_VERSION}))


def test_short_window_keeps_writing_v1_byte_for_byte(monkeypatch) -> None:
    make, bars = _tail_run(max_closed_bars=CHECKPOINT_TAIL_BARS)
    current = make()
    with monkeypatch.context() as patch:
        patch.setattr(builder_module, "CHECKPOINT_TAIL_BARS", 10**9)
        legacy = make()
        for bar in bars[:300]:
            legacy.apply_bar(bar)
        expected = legacy.snapshot()
    for bar in bars[:300]:
        current.apply_bar(bar)
    assert expected["schema_version"] == BAR_BUILDER_STATE_SCHEMA_VERSION
    assert current.snapshot() == expected


def test_builder_restored_from_v1_writes_v1_for_its_whole_life(monkeypatch) -> None:
    make, bars = _tail_run()
    with monkeypatch.context() as patch:
        patch.setattr(builder_module, "CHECKPOINT_TAIL_BARS", 10**9)
        old = make()
        for bar in bars[:300]:
            old.apply_bar(bar)
        v1 = old.snapshot()
        reset_v1 = make().snapshot()
        hashes = []
        for bar in bars[300:400]:
            old.apply_bar(bar)
            hashes.append(old.state_hash)
    assert v1["schema_version"] == BAR_BUILDER_STATE_SCHEMA_VERSION
    builder = make()
    builder.restore(v1)
    assert builder.snapshot() == v1
    for bar, expected in zip(bars[300:400], hashes, strict=True):
        builder.apply_bar(bar)
        assert builder.state_hash == expected
    # A replayed old command may reset the builder. It still writes v1.
    builder.reset()
    assert builder.snapshot() == reset_v1
    assert builder.rebuild_for_display_interval("5m", bars[:200]).snapshot()["schema_version"] == (
        BAR_BUILDER_STATE_SCHEMA_VERSION
    )
