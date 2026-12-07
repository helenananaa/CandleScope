from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from app.replay.training.control import (
    MAX_PLAYBACK_BATCH_UNITS,
    discrete_playback_units,
    supported_advance_bases,
    supported_playback_bases,
    virtual_duration_ms,
)
from app.replay.internal_commands import InternalCommandType
from app.replay.training.errors import TrainingRunError
from app.replay.training.models import AdvanceBasis, ReplayV2CommandType
from tests.fixtures.replay.service_fakes import INTERVAL_MS
from tests.fixtures.replay.trade_service_fakes import TRADE_REPLAY_START_MS
from tests.test_replay_v2_training_phase5 import (
    _acquire,
    _add_track,
    _command,
    _request,
    _service,
    _trade_request,
    _trade_service,
)


pytestmark = pytest.mark.anyio


def test_phase13_basis_capabilities_and_discrete_cadence_are_explicit() -> None:
    assert supported_advance_bases(
        source_kind="BAR",
        full_track_count=1,
    ) == (
        AdvanceBasis.DISPLAY_BAR,
        AdvanceBasis.BASE_BAR,
        AdvanceBasis.SOURCE_EVENT,
        AdvanceBasis.VIRTUAL_TIME,
    )
    assert supported_playback_bases(
        source_kind="BAR",
        full_track_count=1,
    ) == (
        AdvanceBasis.DISPLAY_BAR,
        AdvanceBasis.BASE_BAR,
        AdvanceBasis.SOURCE_EVENT,
    )
    assert supported_advance_bases(
        source_kind="AGG_TRADE",
        full_track_count=2,
    ) == (
        AdvanceBasis.DISPLAY_BAR,
        AdvanceBasis.BASE_BAR,
        AdvanceBasis.VIRTUAL_TIME,
    )
    assert discrete_playback_units(0.099, rate=10) == 0
    assert discrete_playback_units(0.1, rate=10) == 1
    assert discrete_playback_units(100, rate=10_000) == MAX_PLAYBACK_BATCH_UNITS
    assert virtual_duration_ms(
        INTERVAL_MS,
        source_kind="BAR",
        base_interval="1m",
    ) == INTERVAL_MS
    with pytest.raises(TrainingRunError, match="multiple"):
        virtual_duration_ms(
            500,
            source_kind="BAR",
            base_interval="1m",
        )
    assert virtual_duration_ms(
        500,
        source_kind="AGG_TRADE",
        base_interval="1m",
    ) == 500


async def _create_and_acquire(service, *, command_suffix: str):
    created = await service.training.create_run(await _request(service))
    run = created["run"]
    await _acquire(
        service,
        run_id=str(run["run_id"]),
        selected_session_id=str(run["adapter_session_id"]),
        command_id=f"acquire-{command_suffix}",
    )
    return run


async def test_phase13_bar_canonical_advance_matches_reference_paths(
    tmp_path: Path,
) -> None:
    service = await _service(tmp_path / "bar-contract.db")
    try:
        source_run = await _create_and_acquire(service, command_suffix="source")
        base_run = await _create_and_acquire(service, command_suffix="base")
        source_before = await service.get_session(source_run["adapter_session_id"])
        base_before = await service.get_session(base_run["adapter_session_id"])
        slow_profile = await service.training.command(
            source_run["run_id"],
            _command(
                source_run["run_id"],
                "source-rate-one",
                ReplayV2CommandType.SET_SPEED,
                source_before,
                {"basis": "BASE_BAR", "rate": 1},
            ),
        )
        fast_profile = await service.training.command(
            base_run["run_id"],
            _command(
                base_run["run_id"],
                "base-rate-six-hundred",
                ReplayV2CommandType.SET_SPEED,
                base_before,
                {"basis": "BASE_BAR", "rate": 600},
            ),
        )
        assert slow_profile["state_hash"] == fast_profile["state_hash"]
        source_before = await service.get_session(source_run["adapter_session_id"])
        base_before = await service.get_session(base_run["adapter_session_id"])

        source_result = await service.training.command(
            source_run["run_id"],
            _command(
                source_run["run_id"],
                "canonical-source-two",
                ReplayV2CommandType.ADVANCE,
                source_before,
                {"basis": "SOURCE_EVENT", "count": 2},
            ),
        )
        base_result = await service.training.command(
            base_run["run_id"],
            _command(
                base_run["run_id"],
                "canonical-base-two",
                ReplayV2CommandType.ADVANCE,
                base_before,
                {"basis": "BASE_BAR", "count": 2},
            ),
        )
        assert source_result["data"]["plan"] == {
            "contract": "replay.advance.v1",
            "mode": "DIRECT_ADAPTER",
            "cancelable": False,
            "source_kind": "BAR",
            "basis": "SOURCE_EVENT",
            "count": 2,
        }
        assert base_result["data"]["plan"]["basis"] == "BASE_BAR"
        source_final = await service.get_session(source_run["adapter_session_id"])
        base_final = await service.get_session(base_run["adapter_session_id"])
        assert source_final["snapshot"]["cursor"] == base_final["snapshot"]["cursor"]
        assert (
            source_final["snapshot"]["state_hash"]
            == base_final["snapshot"]["state_hash"]
        )

        switched = await service.training.command(
            source_run["run_id"],
            _command(
                source_run["run_id"],
                "phase13-view-15m",
                ReplayV2CommandType.SET_DISPLAY_INTERVAL,
                source_final,
                {
                    "display_interval": "15m",
                    "expected_viewer_revision": 0,
                },
            ),
        )
        assert switched["viewer_state"]["semantic_view_revision"] == 1
        display = await service.training.command(
            source_run["run_id"],
            _command(
                source_run["run_id"],
                "canonical-display",
                ReplayV2CommandType.ADVANCE,
                source_final,
                {
                    "basis": "DISPLAY_BAR",
                    "count": 1,
                    "display_interval": "15m",
                    "viewer_revision": 1,
                },
            ),
        )
        assert display["data"]["plan"]["basis"] == "DISPLAY_BAR"
        assert display["cursor"]["virtual_time_ms"] % (15 * INTERVAL_MS) == (
            15 * INTERVAL_MS - 1
        )

        latest = await service.get_session(source_run["adapter_session_id"])
        with pytest.raises(TrainingRunError, match="multiple"):
            await service.training.command(
                source_run["run_id"],
                _command(
                    source_run["run_id"],
                    "canonical-bad-bar-duration",
                    ReplayV2CommandType.ADVANCE,
                    latest,
                    {"basis": "VIRTUAL_TIME", "duration_ms": 500},
                ),
            )
        advanced = await service.training.command(
            source_run["run_id"],
            _command(
                source_run["run_id"],
                "canonical-bar-duration",
                ReplayV2CommandType.ADVANCE,
                latest,
                {"basis": "VIRTUAL_TIME", "duration_ms": INTERVAL_MS},
            ),
        )
        assert advanced["data"]["plan"]["basis"] == "VIRTUAL_TIME"
        assert advanced["data"]["plan"]["contract"] == "replay.advance.v1"

        alias_before = await service.get_session(base_run["adapter_session_id"])
        alias = await service.training.command(
            base_run["run_id"],
            _command(
                base_run["run_id"],
                "legacy-base-alias",
                ReplayV2CommandType.STEP_BASE,
                alias_before,
                {"count": 1},
            ),
        )
        assert alias["data"]["plan"]["legacy_alias"] == "step_base"
        assert alias["data"]["plan"]["basis"] == "BASE_BAR"
    finally:
        await service.shutdown(step_timeout=1.0)


async def test_phase13_agg_trade_keeps_exact_event_and_millisecond_time(
    tmp_path: Path,
) -> None:
    service = await _trade_service(
        tmp_path / "agg-contract.db",
        archive_root=tmp_path / "agg-archive",
        symbols=("BTCUSDT",),
    )
    try:
        created = await service.training.create_run(await _trade_request(service))
        run = created["run"]
        await _acquire(
            service,
            run_id=str(run["run_id"]),
            selected_session_id=str(run["adapter_session_id"]),
            command_id="acquire-agg-phase13",
        )
        before = await service.get_session(run["adapter_session_id"])
        event = await service.training.command(
            run["run_id"],
            _command(
                run["run_id"],
                "agg-source-one",
                ReplayV2CommandType.ADVANCE,
                before,
                {"basis": "SOURCE_EVENT", "count": 1},
            ),
        )
        assert event["cursor"]["last_agg_trade_id"] == 100_000
        after_event = await service.get_session(run["adapter_session_id"])
        timed = await service.training.command(
            run["run_id"],
            _command(
                run["run_id"],
                "agg-time-500ms",
                ReplayV2CommandType.ADVANCE,
                after_event,
                {"basis": "VIRTUAL_TIME", "duration_ms": 500},
            ),
        )
        assert timed["cursor"]["virtual_time_ms"] == (
            after_event["snapshot"]["cursor"]["virtual_time_ms"] + 500
        )
        assert timed["data"]["plan"]["basis"] == "VIRTUAL_TIME"
        assert timed["data"]["plan"]["duration_ms"] == 500
        tracks = await service.training.get_market_tracks(run["run_id"])
        assert tracks["global_clock"]["supported_bases"] == [
            "DISPLAY_BAR",
            "BASE_BAR",
            "SOURCE_EVENT",
            "VIRTUAL_TIME",
        ]
        assert tracks["global_clock"]["playback_bases"] == [
            "DISPLAY_BAR",
            "BASE_BAR",
            "SOURCE_EVENT",
            "VIRTUAL_TIME",
        ]
        assert event["cursor"]["virtual_time_ms"] == TRADE_REPLAY_START_MS + 1_000
    finally:
        await service.shutdown(step_timeout=1.0)


async def test_phase13_multi_track_source_event_fails_closed(
    tmp_path: Path,
) -> None:
    service = await _service(
        tmp_path / "multi-source.db",
        symbols=("ETHUSDT",),
    )
    try:
        run = await _create_and_acquire(service, command_suffix="multi")
        await _add_track(
            service,
            run_id=str(run["run_id"]),
            selected_session_id=str(run["adapter_session_id"]),
            symbol="ETHUSDT",
            tier="FULL",
            command_id="add-phase13-full",
        )
        before = await service.get_session(run["adapter_session_id"])
        projection = await service.training.get_market_tracks(run["run_id"])
        assert "SOURCE_EVENT" not in projection["global_clock"]["supported_bases"]
        assert "SOURCE_EVENT" not in projection["global_clock"]["playback_bases"]
        with pytest.raises(TrainingRunError, match="cohort"):
            await service.training.command(
                run["run_id"],
                _command(
                    run["run_id"],
                    "forbidden-multi-source",
                    ReplayV2CommandType.ADVANCE,
                    before,
                    {"basis": "SOURCE_EVENT", "count": 1},
                ),
            )
        after = await service.get_session(run["adapter_session_id"])
        assert after["snapshot"]["cursor"] == before["snapshot"]["cursor"]
        assert after["snapshot"]["state_hash"] == before["snapshot"]["state_hash"]
    finally:
        await service.shutdown(step_timeout=1.0)


async def test_phase13_canonical_play_rate_pause_barrier_and_restart_defaults(
    tmp_path: Path,
) -> None:
    path = tmp_path / "playback.db"
    service = await _service(path)
    run = None
    try:
        run = await _create_and_acquire(service, command_suffix="play")
        before = await service.get_session(run["adapter_session_id"])
        profiled = await service.training.command(
            run["run_id"],
            _command(
                run["run_id"],
                "profile-base-forty",
                ReplayV2CommandType.SET_SPEED,
                before,
                {"basis": "BASE_BAR", "rate": 40},
            ),
        )
        assert profiled["data"]["profile_only"] is True
        assert profiled["data"]["global_clock"]["basis"] == "BASE_BAR"
        assert profiled["data"]["global_clock"]["rate"] == 40
        after_profile = await service.get_session(run["adapter_session_id"])
        assert (
            after_profile["snapshot"]["state_hash"]
            == before["snapshot"]["state_hash"]
        )

        playing = await service.training.command(
            run["run_id"],
            _command(
                run["run_id"],
                "play-base-forty",
                ReplayV2CommandType.PLAY,
                after_profile,
                {"basis": "BASE_BAR", "rate": 40},
            ),
        )
        assert playing["state"] == "PLAYING"
        assert playing["data"]["global_clock"]["contract"] == "replay.playback.v1"
        await asyncio.sleep(0.08)
        paused = await service.training.command(
            run["run_id"],
            _command(
                run["run_id"],
                "pause-base-forty",
                ReplayV2CommandType.PAUSE,
                after_profile,
                {},
            ),
        )
        assert paused["state"] == "PAUSED"
        at_barrier = await service.get_session(run["adapter_session_id"])
        assert at_barrier["snapshot"]["cursor"]["source_sequence"] >= 1
        barrier_cursor = dict(at_barrier["snapshot"]["cursor"])
        await asyncio.sleep(0.05)
        stable = await service.get_session(run["adapter_session_id"])
        assert stable["snapshot"]["cursor"] == barrier_cursor

        repeated = await service.training.command(
            run["run_id"],
            _command(
                run["run_id"],
                "pause-base-forty",
                ReplayV2CommandType.PAUSE,
                after_profile,
                {},
            ),
        )
        assert repeated == paused
    finally:
        await service.shutdown(step_timeout=1.0)

    assert run is not None
    restored = await _service(path)
    try:
        projection = await restored.training.get_market_tracks(run["run_id"])
        clock = projection["global_clock"]
        assert clock["state"] == "PAUSED"
        assert clock["basis"] == "BASE_BAR"
        assert clock["rate"] == 1
        assert clock["profile_revision"] == 0
    finally:
        await restored.shutdown(step_timeout=1.0)


async def test_delayed_pause_retry_does_not_stop_new_playback(tmp_path, monkeypatch):
    service = await _service(tmp_path / "pause-retry.db", controller_ttl_seconds=60)
    try:
        units = iter(())
        monkeypatch.setattr(
            "app.replay.training.ordered_playback.discrete_playback_units",
            lambda _elapsed, *, rate: next(units, 0),
        )
        run = await _create_and_acquire(service, command_suffix="pause-retry")
        run_id, session = run["run_id"], run["adapter_session_id"]
        before = await service.get_session(session)
        profile = {"basis": "BASE_BAR", "rate": 1}
        await service.training.command(
            run_id, _command(run_id, "play-first", ReplayV2CommandType.PLAY, before, profile),
        )
        pause = _command(run_id, "pause-first", ReplayV2CommandType.PAUSE, before, {})
        paused = await service.training.command(run_id, pause)
        at_barrier = await service.get_session(session)
        await service.training.command(
            run_id,
            _command(run_id, "play-again", ReplayV2CommandType.PLAY, at_barrier, profile),
        )
        assert await service.training.command(run_id, pause) == paused

        units = iter([1])
        async with asyncio.timeout(15):
            while True:
                projection = await service.training.get_market_tracks(run_id)
                clock = projection["global_clock"]
                assert clock["state"] == "PLAYING", clock["reason"]
                state = await service.get_session_state(session)
                if state["cursor"]["source_sequence"] > paused["cursor"]["source_sequence"]:
                    break
                await asyncio.sleep(0.05)
    finally:
        await service.shutdown(step_timeout=1.0)


async def test_delayed_pause_does_not_stop_new_generation(tmp_path, monkeypatch):
    service = await _service(tmp_path / "stale-pause.db", controller_ttl_seconds=60)
    lookup_started = asyncio.Event()
    release_lookup = asyncio.Event()
    delayed = None
    try:
        monkeypatch.setattr(
            "app.replay.training.ordered_playback.discrete_playback_units",
            lambda _elapsed, *, rate: 0,
        )
        run = await _create_and_acquire(service, command_suffix="stale-pause")
        run_id, session = run["run_id"], run["adapter_session_id"]

        async def send(command_id, kind, payload):
            current = await service.get_session(session)
            return await service.training.command(
                run_id, _command(run_id, command_id, kind, current, payload),
            )

        get_result = service.training.store.get_command_result

        async def lookup(run_id, command_id, command):
            if command_id == "delayed-pause":
                lookup_started.set()
                await release_lookup.wait()
            return await get_result(run_id, command_id, command)

        monkeypatch.setattr(service.training.store, "get_command_result", lookup)
        profile = {"basis": "BASE_BAR", "rate": 1}
        assert (await send("first-play", ReplayV2CommandType.PLAY, profile))["state"] == "PLAYING"
        delayed = asyncio.create_task(send("delayed-pause", ReplayV2CommandType.PAUSE, {}))
        await asyncio.wait_for(lookup_started.wait(), 2)
        assert (await send("winning-pause", ReplayV2CommandType.PAUSE, {}))["state"] == "PAUSED"
        playing = await send("second-play", ReplayV2CommandType.PLAY, profile)
        assert playing["state"] == "PLAYING"
        release_lookup.set()
        with pytest.raises(TrainingRunError) as rejected:
            await asyncio.wait_for(delayed, 2)
        assert rejected.value.code == "REVISION_CONFLICT"
        actor = service.training._run_actors[run_id]
        assert actor.playback_is_active(playing["data"]["global_clock"]["generation"])
        assert not actor._playback_stop.is_set()
    finally:
        release_lookup.set()
        if delayed is not None:
            await asyncio.gather(delayed, return_exceptions=True)
        await service.shutdown(step_timeout=1.0)


@pytest.mark.parametrize("lookup", ["fresh", "retry", "cancelled"])
async def test_pause_lookup_holds_final_wave_until_resolved(tmp_path, monkeypatch, lookup):
    service = await _service(tmp_path / "pause-lookup.db", controller_ttl_seconds=60)
    first_wave_done = asyncio.Event()
    release_first_wave = asyncio.Event()
    lookup_started = asyncio.Event()
    release_lookup = asyncio.Event()
    pause_task = None
    units = 0
    try:
        monkeypatch.setattr(
            "app.replay.training.ordered_playback.discrete_playback_units",
            lambda _elapsed, *, rate: units,
        )
        run = await _create_and_acquire(service, command_suffix="pause-lookup")
        run_id, session = run["run_id"], run["adapter_session_id"]
        before = await service.get_session(session)
        if lookup == "retry":
            await service.training.command(
                run_id,
                _command(run_id, "play-earlier", ReplayV2CommandType.PLAY, before,
                         {"basis": "BASE_BAR", "rate": 1}),
            )
            pause = _command(run_id, "pause-lookup", ReplayV2CommandType.PAUSE, before, {})
            saved_reply = await service.training.command(run_id, pause)
            before = await service.get_session(session)
        source = await service.scan_source_goal(session, max_events=100)
        await service.training.command(
            run_id,
            _command(run_id, "leave-two-bars", ReplayV2CommandType.STEP_BASE, before,
                     {"count": source["event_count"] - 2}),
        )
        before_play = await service.get_session(session)
        advance = service.training._ordered_playback._advance_full_tracks_to
        get_result = service.training.store.get_command_result

        async def observe_wave(**kwargs):
            result = await advance(**kwargs)
            if not first_wave_done.is_set():
                first_wave_done.set()
                await release_first_wave.wait()
            return result

        async def delayed_lookup(run_id, command_id, command):
            if command_id == "pause-lookup" and not lookup_started.is_set():
                lookup_started.set()
                await release_lookup.wait()
            return await get_result(run_id, command_id, command)

        monkeypatch.setattr(
            service.training._ordered_playback, "_advance_full_tracks_to", observe_wave,
        )
        monkeypatch.setattr(
            service.training._ordered_playback, "_ordered_final_state_batch_profile", lambda **_: None,
        )
        monkeypatch.setattr(service.training.store, "get_command_result", delayed_lookup)
        units = 1
        await service.training.command(
            run_id,
            _command(run_id, "play-last-two", ReplayV2CommandType.PLAY, before_play,
                     {"basis": "BASE_BAR", "rate": 10_000}),
        )
        await asyncio.wait_for(first_wave_done.wait(), timeout=2)
        playback_task = service.training._run_actors[run_id]._playback_task
        assert playback_task is not None
        barrier = await service.get_session(session)
        assert barrier["snapshot"]["cursor"]["source_sequence"] == source["event_count"] - 1
        if lookup != "retry":
            pause = _command(run_id, "pause-lookup", ReplayV2CommandType.PAUSE, barrier, {})
        pause_task = asyncio.create_task(service.training.command(run_id, pause))
        await asyncio.wait_for(lookup_started.wait(), timeout=2)
        release_first_wave.set()
        done, _ = await asyncio.wait({playback_task}, timeout=0.5)
        if lookup == "fresh":
            release_lookup.set()
            paused = await asyncio.wait_for(pause_task, timeout=2)
            assert paused["state"] == "PAUSED"
            assert paused["cursor"] == barrier["snapshot"]["cursor"]
        else:
            assert not done
            if lookup == "retry":
                release_lookup.set()
                assert await asyncio.wait_for(pause_task, timeout=2) == saved_reply
            else:
                pause_task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await pause_task
            await asyncio.wait_for(playback_task, timeout=2)
            final = await service.get_session_state(session)
            assert final["state"] == "ENDED"
            assert final["cursor"]["source_sequence"] == source["event_count"]
    finally:
        release_first_wave.set()
        release_lookup.set()
        if pause_task is not None:
            pause_task.cancel()
            await asyncio.gather(pause_task, return_exceptions=True)
        await service.shutdown(step_timeout=1.0)


async def test_phase13_contract_position_disables_ordered_final_state_batch(
    tmp_path: Path,
) -> None:
    service = await _service(tmp_path / "playback-position-boundary.db")
    try:
        run = await _create_and_acquire(service, command_suffix="position-boundary")
        selected = await service.get_session(run["adapter_session_id"])
        await service.training.command(
            run["run_id"],
            _command(
                run["run_id"],
                "open-position-boundary",
                ReplayV2CommandType.PLACE_ORDER,
                selected,
                {
                    "client_order_id": "open-position-boundary",
                    "side": "BUY",
                    "order_type": "MARKET",
                    "quantity": "1",
                    "reduce_only": False,
                    "limit_price": None,
                    "stop_price": None,
                },
            ),
        )
        binding = await service.training.store.run_binding(run["run_id"])
        projection = await service.training.get_market_tracks(run["run_id"])
        tracks = tuple(
            track
            for track in projection["tracks"]
            if track["subscription_tier"] == "FULL"
        )
        snapshot = (await service.get_session(run["adapter_session_id"]))[
            "snapshot"
        ]
        assert tracks[0]["position"]["quantity"] == "1"
        assert binding["account_model"] == "TOUCH_OR_TAPE_V2"
        assert (
            service.training._ordered_playback._ordered_final_state_batch_profile(
                binding=binding,
                tracks=tracks,
                snapshot=snapshot,
                target_virtual_time_ms=(
                    int(snapshot["cursor"]["virtual_time_ms"]) + INTERVAL_MS
                ),
                enabled=True,
            )
            is None
        )
    finally:
        await service.shutdown(step_timeout=1.0)


async def test_phase13_pause_interrupts_high_rate_batch_at_committed_wave(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = await _service(tmp_path / "playback-pause-barrier.db")
    pause_task: asyncio.Task[dict[str, object]] | None = None
    release_first_wave = asyncio.Event()
    never_release_second_wave = asyncio.Event()
    try:
        run = await _create_and_acquire(service, command_suffix="pause-barrier")
        before = await service.get_session(run["adapter_session_id"])
        await service.training.command(
            run["run_id"],
            _command(
                run["run_id"],
                "profile-pause-barrier",
                ReplayV2CommandType.SET_SPEED,
                before,
                {"basis": "BASE_BAR", "rate": 10_000},
            ),
        )
        after_profile = await service.get_session(run["adapter_session_id"])

        original_advance = service.training._ordered_playback._advance_adapter_to
        original_adapter_command = service.command
        first_wave_advanced = asyncio.Event()
        second_wave_started = asyncio.Event()
        advance_calls = 0
        advance_kwargs: list[dict[str, object]] = []
        adapter_command_types: list[object] = []

        async def recorded_adapter_command(session_id, command, **kwargs):
            adapter_command_types.append(command.type)
            return await original_adapter_command(session_id, command, **kwargs)

        async def controlled_advance(**kwargs):
            nonlocal advance_calls
            advance_calls += 1
            advance_kwargs.append(dict(kwargs))
            if advance_calls > 1:
                second_wave_started.set()
                await never_release_second_wave.wait()
            result = await original_advance(**kwargs)
            first_wave_advanced.set()
            await release_first_wave.wait()
            return result

        monkeypatch.setattr(
            service.training._ordered_playback,
            "_advance_adapter_to",
            controlled_advance,
        )
        monkeypatch.setattr(service, "command", recorded_adapter_command)
        monkeypatch.setattr(
            "app.replay.training.ordered_playback.discrete_playback_units",
            lambda _elapsed_seconds, *, rate: 0,
        )

        playing = await service.training.command(
            run["run_id"],
            _command(
                run["run_id"],
                "play-pause-barrier",
                ReplayV2CommandType.PLAY,
                after_profile,
                {"basis": "BASE_BAR", "rate": 10_000},
            ),
        )
        assert playing["state"] == "PLAYING"
        await asyncio.wait_for(first_wave_advanced.wait(), timeout=1.0)

        pause_task = asyncio.create_task(
            service.training.command(
                run["run_id"],
                _command(
                    run["run_id"],
                    "pause-in-flight-batch",
                    ReplayV2CommandType.PAUSE,
                    after_profile,
                    {},
                ),
            )
        )
        actor = service.training._run_actors[str(run["run_id"])]
        # PAUSE checks its stored reply in a worker thread before it signals playback.
        async def playback_stop_signalled():
            while not actor._playback_stop.is_set():
                await asyncio.sleep(0.001)

        await asyncio.wait_for(playback_stop_signalled(), timeout=1.0)
        release_first_wave.set()

        paused = await asyncio.wait_for(pause_task, timeout=1.0)
        pause_task = None
        assert paused["state"] == "PAUSED"
        assert advance_calls == 1
        assert second_wave_started.is_set() is False
        assert advance_kwargs[0]["final_state_max_events"] == 64
        assert advance_kwargs[0]["require_empty_account"] is True
        assert adapter_command_types == [
            InternalCommandType.FAST_FORWARD_FINAL_STATE
        ]

        at_barrier = await service.get_session(run["adapter_session_id"])
        barrier_cursor = dict(at_barrier["snapshot"]["cursor"])
        assert barrier_cursor["source_sequence"] > 1
        events = await service.training.store.global_events(run["run_id"])
        assert [event["source_sequence"] for event in events] == list(
            range(1, int(barrier_cursor["source_sequence"]) + 1)
        )
        await asyncio.sleep(0.02)
        stable = await service.get_session(run["adapter_session_id"])
        assert stable["snapshot"]["cursor"] == barrier_cursor
    finally:
        release_first_wave.set()
        never_release_second_wave.set()
        if pause_task is not None:
            pause_task.cancel()
            await asyncio.gather(pause_task, return_exceptions=True)
        await service.shutdown(step_timeout=1.0)
