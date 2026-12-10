from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest
from app.exchanges.archive import ArchiveHttpStatusError
from app.replay.history_archive import SOURCE_BUCKET_ALIGNMENT_CALENDAR_MONTH
from app.replay.service import ReplayService
from app.replay.storage import ReplaySQLiteStore
from app.replay.training.commands import ReplayV2Command
from app.replay.training.errors import TrainingRunError
from app.replay.training.history import _resolve_native_display_context
from app.replay.training.models import (
    ReplayV2CommandType,
    TrainingCursor,
    TrainingRunCreateRequest,
)

from tests.fixtures.replay.service_fakes import (
    INTERVAL_MS,
    NOW_MS,
    START_MS,
    SessionIdFactory,
    replay_repository,
    replay_settings,
)
from tests.fixtures.replay.trade_service_fakes import (
    TRADE_NOW_MS,
    TRADE_REPLAY_MINUTES,
    TRADE_REPLAY_START_MS,
    trade_replay_repository,
    verified_trade_archive,
)

pytestmark = pytest.mark.anyio


async def test_calendar_month_history_requires_a_pinned_native_revision() -> None:
    snapshot = SimpleNamespace(
        provenance=SimpleNamespace(source_revision="sha256:" + "1" * 64)
    )
    for interval in ("1M", "2M"):
        config = SimpleNamespace(base_interval="1m", display_interval=interval)
        assert (
            _resolve_native_display_context(
                repository=object(),  # type: ignore[arg-type]
                config=config,  # type: ignore[arg-type]
                snapshot=snapshot,  # type: ignore[arg-type]
                actual_replay_start_ms=1_709_251_200_000,
            )
            is None
        )


async def test_pinned_calendar_month_history_uses_calendar_bucket_ordinals() -> None:
    source_revision = "sha256:" + "2" * 64
    actual_replay_start_ms = 1_709_251_200_000  # 2024-03-01T00:00:00Z
    public_replay_start_ms = 946_684_800_000  # 2000-01-01T00:00:00Z
    repository = SimpleNamespace(
        get_bounds_at_revision=lambda *_args, **_kwargs: {
            "source_revision": source_revision,
            "earliest_open_time": 1_577_836_800_000,
            "latest_open_time": actual_replay_start_ms,
            "source_bucket_anchor_ms": 0,
            "alignment_policy": SOURCE_BUCKET_ALIGNMENT_CALENDAR_MONTH,
        }
    )
    context = _resolve_native_display_context(
        repository=repository,  # type: ignore[arg-type]
        config=SimpleNamespace(  # type: ignore[arg-type]
            base_interval="1m",
            display_interval="1M",
            symbol="BTCUSDT",
            exchange="binance",
            market_type="spot",
        ),
        snapshot=SimpleNamespace(  # type: ignore[arg-type]
            provenance=SimpleNamespace(source_revision="sha256:" + "1" * 64),
            replay_start_ms=public_replay_start_ms,
        ),
        actual_replay_start_ms=actual_replay_start_ms,
        display_source_revision=source_revision,
        display_source_bucket_anchor_ms=0,
        display_alignment_policy=SOURCE_BUCKET_ALIGNMENT_CALENDAR_MONTH,
    )

    assert context is not None
    assert context.mapper.actual_anchor_ms == actual_replay_start_ms
    assert context.mapper.actual_bucket_open(-1) == 1_706_745_600_000
    assert context.mapper.public_bucket_end(
        context.mapper.public_bucket_open(-1)
    ) == context.mapper.public_bucket_open(0)


async def _service(path: Path, *, random_seed: int = 1) -> tuple[ReplayService, object]:
    repository = replay_repository()
    service = ReplayService(
        settings=replay_settings(path),
        store=ReplaySQLiteStore(path, now_ms=lambda: NOW_MS),
        repository=repository,
        now_ms=lambda: NOW_MS,
        session_id_factory=SessionIdFactory("adapter"),
        training_run_id_factory=SessionIdFactory("run"),
        native_intervals=lambda _identity: ("1m",),
        # The server, not the request, seeds a random start; pin it so the start is known.
        training_random_seed_factory=lambda: random_seed,
    )
    await service.start()
    return service, repository


async def _create_run(
    service: ReplayService,
    *,
    disclosure: str = "NONE",
    history_mode: str = "DURATION",
    requested_start_index: int = 4,
    random_start: bool = False,
) -> tuple[dict[str, object], dict[str, object]]:
    catalog = await service.catalog(
        warmup_bars=2,
        horizon_ms=5 * INTERVAL_MS,
        quality_mode="exact",
        blind_mode=disclosure != "NONE",
    )
    history_fields: dict[str, object]
    if history_mode == "ALL_AVAILABLE":
        history_fields = {
            "indicator_warmup_bars": 2,
            "visible_history_lookback": {
                "mode": "ALL_AVAILABLE",
                "duration_ms": None,
            },
        }
    else:
        history_fields = {"warmup_bars": 2}
    request = TrainingRunCreateRequest.from_dict(
        {
            "protocol": "replay.v3",
            "catalog_epoch": catalog["catalog_epoch"],
            "name": "Phase 2 history",
            "source_kind": "BAR",
            "start_mode": "RANDOM" if random_start else "MANUAL",
            "exchange": "binance",
            "market_type": "spot",
            "symbol": "BTCUSDT",
            "settlement_asset": "USDT",
            "base_interval": "1m",
            "display_interval": "1m",
            "requested_start_ms": (
                None if random_start else START_MS + requested_start_index * INTERVAL_MS
            ),
            **history_fields,
            "forward_cache_ms": 5 * INTERVAL_MS,
            "random_seed": 42,
            "initial_equity": "10000",
            "max_leverage": "3",
            "maker_fee_bps": "2",
            "taker_fee_bps": "5",
            "market_slippage_bps": "1",
            "integrity_mode": "PRACTICE" if random_start else "CHALLENGE",
            "allowed_mutations": ["reveal_time"] if random_start else [],
            "time_disclosure_policy": disclosure,
            "book_mode": "OFF",
            "margin_mode": "CROSS",
            "position_mode": "ONE_WAY",
            "account_data_mode": "APPROX_PROXY",
            "funding_mode": "OFF",
            "allow_rule_changes": random_start,
        }
    )
    training = service.training
    assert training is not None
    created = await training.create_run(request)
    session = await service.get_session("adapter-1")
    return created, session["snapshot"]  # type: ignore[return-value]


async def test_history_pages_are_snapshot_bound_revealed_only_and_repository_free(
    tmp_path: Path,
) -> None:
    service, repository = await _service(tmp_path / "history.db")
    try:
        _created, snapshot = await _create_run(service)
        training = service.training
        assert training is not None
        boundary = snapshot["cursor"]["virtual_time_ms"]  # type: ignore[index]
        data_epoch = snapshot["data_epoch"]
        repository_calls = len(repository.calls)  # type: ignore[attr-defined]

        first = await training.history_page(
            "adapter-1",
            track_id="track-1",
            before_ms=boundary + 1,
            revealed_boundary_ms=boundary,
            limit=1,
            data_epoch=data_epoch,
            history_epoch=None,
        )

        assert first["protocol"] == "replay.v3"
        assert first["schema_version"] == "replay.history.v3"
        assert first["excluded_ranges"] == []
        assert first["history_boundary_ms"] <= first["revealed_boundary_ms"]
        assert first["history_policy"]["schema_version"] == "replay.data-policy.v1"
        assert first["track_id"] == "track-1"
        assert first["data_epoch"] == data_epoch
        assert first["revealed_boundary_ms"] == boundary
        assert len(first["bars"]) == 1
        assert max(bar["close_time_ms"] for bar in first["bars"]) <= boundary
        assert len(repository.calls) == repository_calls  # type: ignore[attr-defined]

        second = await training.history_page(
            "adapter-1",
            track_id="track-1",
            before_ms=first["next_before_ms"],
            revealed_boundary_ms=boundary,
            limit=10,
            data_epoch=data_epoch,
            history_epoch=first["history_epoch"],
        )
        assert second["history_epoch"] == first["history_epoch"]
        assert {bar["open_time_ms"] for bar in first["bars"]}.isdisjoint(
            {bar["open_time_ms"] for bar in second["bars"]}
        )
        assert second["has_more"] is False
    finally:
        await service.shutdown(step_timeout=1.0)


async def test_all_available_history_pages_repository_to_the_bound_source_start(
    tmp_path: Path,
) -> None:
    service, repository = await _service(tmp_path / "all-history.db")
    try:
        _created, snapshot = await _create_run(
            service,
            history_mode="ALL_AVAILABLE",
            requested_start_index=12,
        )
        training = service.training
        assert training is not None
        cursor_before = dict(snapshot["cursor"])  # type: ignore[arg-type]
        data_epoch = str(snapshot["data_epoch"])
        before_ms = int(cursor_before["virtual_time_ms"]) + 1
        history_epoch = None
        opens: list[int] = []
        pages: list[dict[str, object]] = []

        while True:
            page = await training.history_page(
                "adapter-1",
                track_id="track-1",
                before_ms=before_ms,
                revealed_boundary_ms=int(cursor_before["virtual_time_ms"]),
                limit=3,
                data_epoch=data_epoch,
                history_epoch=history_epoch,
            )
            pages.append(page)
            history_epoch = str(page["history_epoch"])
            page_opens = [
                int(bar["open_time_ms"])
                for bar in page["bars"]  # type: ignore[union-attr]
            ]
            assert all(open_ms < before_ms for open_ms in page_opens)
            opens.extend(page_opens)
            if not page["has_more"]:
                break
            before_ms = int(page["next_before_ms"])

        assert sorted(opens) == [START_MS + index * INTERVAL_MS for index in range(12)]
        assert len(opens) == len(set(opens))
        assert pages[0]["history_boundary_ms"] == START_MS
        policy = pages[0]["history_policy"]
        assert policy["visible_history_lookback"]["mode"] == "ALL_AVAILABLE"
        assert policy["visible_history_rows"] == 12
        assert policy["effective_warmup_bars"] == 2
        assert any(
            name == "query_bars" and call["end_ms"] < START_MS + 12 * INTERVAL_MS
            for name, call in repository.calls  # type: ignore[attr-defined]
        )

        snapshot_after = (await service.get_session("adapter-1"))["snapshot"]
        assert snapshot_after["cursor"] == cursor_before
        assert snapshot_after["data_epoch"] == data_epoch
    finally:
        await service.shutdown(step_timeout=1.0)


async def test_all_available_run_fails_closed_when_bound_archive_is_unavailable(
    tmp_path: Path,
) -> None:
    service, repository = await _service(tmp_path / "archive-unavailable.db")
    try:
        _created, snapshot = await _create_run(
            service,
            history_mode="ALL_AVAILABLE",
            requested_start_index=12,
        )
        replacement_type = type(
            "ReplacementHistoryRepository",
            (type(repository),),
            {},
        )
        service._repository = replacement_type()
        training = service.training
        assert training is not None
        boundary = int(snapshot["cursor"]["virtual_time_ms"])  # type: ignore[index]

        with pytest.raises(TrainingRunError) as captured:
            await training.history_page(
                "adapter-1",
                track_id="track-1",
                before_ms=boundary + 1,
                revealed_boundary_ms=boundary,
                limit=3,
                data_epoch=str(snapshot["data_epoch"]),
                history_epoch=None,
            )
        assert captured.value.code == "HISTORY_SOURCE_UNAVAILABLE"
        assert captured.value.status_code == 503
    finally:
        await service.shutdown(step_timeout=1.0)


@pytest.mark.parametrize("reader", ["get_bounds_at_revision", "query_bars_at_revision"])
@pytest.mark.parametrize("temporary", [True, False])
async def test_history_preserves_temporary_source_failure_and_can_recover(
    tmp_path, monkeypatch, reader, temporary
):
    service, repository = await _service(tmp_path / "temporary-source.db")
    try:
        _created, snapshot = await _create_run(
            service, history_mode="ALL_AVAILABLE", requested_start_index=12
        )
        training = service.training
        boundary = int(snapshot["cursor"]["virtual_time_ms"])
        request = {
            "track_id": "track-1",
            "before_ms": boundary - 3 * INTERVAL_MS,
            "revealed_boundary_ms": boundary,
            "limit": 3,
            "data_epoch": str(snapshot["data_epoch"]),
            "history_epoch": None,
        }
        expected = await training.history_page("adapter-1", **request)
        error = (
            ArchiveHttpStatusError(503, "checksum")
            if temporary
            else ValueError("corrupt archive")
        )
        original = getattr(repository, reader)

        def unavailable(*_args, **_kwargs):
            raise error

        monkeypatch.setattr(repository, reader, unavailable)
        with pytest.raises(TrainingRunError) as failure:
            await training.history_page("adapter-1", **request)
        assert failure.value.code == "HISTORY_SOURCE_UNAVAILABLE"
        assert failure.value.status_code == 503
        assert failure.value.details == {"retryable": temporary}
        assert failure.value.__cause__ is error
        monkeypatch.setattr(repository, reader, original)
        assert await training.history_page("adapter-1", **request) == expected
        assert (await service.get_session("adapter-1"))["snapshot"] == snapshot
    finally:
        await service.shutdown(step_timeout=1.0)


async def test_history_rejects_epoch_boundary_and_source_identity_drift(
    tmp_path: Path,
) -> None:
    path = tmp_path / "drift.db"
    service, _repository = await _service(path)
    try:
        _created, snapshot = await _create_run(service)
        training = service.training
        assert training is not None
        boundary = snapshot["cursor"]["virtual_time_ms"]  # type: ignore[index]
        data_epoch = snapshot["data_epoch"]
        page = await training.history_page(
            "adapter-1",
            track_id="track-1",
            before_ms=boundary + 1,
            revealed_boundary_ms=boundary,
            limit=10,
            data_epoch=data_epoch,
            history_epoch=None,
        )

        checks = (
            ({"data_epoch": f"sha256:{'f' * 64}"}, "HISTORY_DATA_EPOCH_MISMATCH"),
            ({"history_epoch": f"sha256:{'e' * 64}"}, "HISTORY_EPOCH_MISMATCH"),
            ({"revealed_boundary_ms": boundary + 1}, "HISTORY_BOUNDARY_AHEAD"),
        )
        for overrides, expected_code in checks:
            arguments = {
                "track_id": "track-1",
                "before_ms": boundary + 1,
                "revealed_boundary_ms": boundary,
                "limit": 10,
                "data_epoch": data_epoch,
                "history_epoch": page["history_epoch"],
                **overrides,
            }
            with pytest.raises(TrainingRunError) as failure:
                await training.history_page("adapter-1", **arguments)
            assert failure.value.code == expected_code

        with sqlite3.connect(path) as connection:
            connection.execute(
                "UPDATE replay_training_market_track "
                "SET symbol = 'ETHUSDT' WHERE run_id = 'run-1'"
            )
            connection.commit()
        with pytest.raises(TrainingRunError) as drift:
            await training.history_page(
                "adapter-1",
                track_id="track-1",
                before_ms=boundary + 1,
                revealed_boundary_ms=boundary,
                limit=10,
                data_epoch=data_epoch,
                history_epoch=page["history_epoch"],
            )
        assert drift.value.code == "HISTORY_SOURCE_IDENTITY_DRIFT"
    finally:
        await service.shutdown(step_timeout=1.0)


async def test_blind_history_uses_only_the_public_synthetic_timeline(
    tmp_path: Path,
) -> None:
    service, _repository = await _service(tmp_path / "blind-history.db")
    try:
        _created, snapshot = await _create_run(service, disclosure="HIDE_ALL")
        training = service.training
        assert training is not None
        boundary = snapshot["cursor"]["virtual_time_ms"]  # type: ignore[index]
        page = await training.history_page(
            "adapter-1",
            track_id="track-1",
            before_ms=boundary + 1,
            revealed_boundary_ms=boundary,
            limit=10,
            data_epoch=snapshot["data_epoch"],
            history_epoch=None,
        )
        encoded = json.dumps(page, sort_keys=True)
        assert str(START_MS) not in encoded
        assert "actual_replay" not in encoded
        assert all(bar["close_time_ms"] <= boundary for bar in page["bars"])
    finally:
        await service.shutdown(step_timeout=1.0)


# Seed 1 starts with 12 earlier bars; seed 27 starts at the earliest eligible bar, where
# all available history is the 2-bar warmup cap itself.
@pytest.mark.parametrize(("random_seed", "earlier_bars"), [(1, 12), (27, 2)])
async def test_blind_all_available_history_is_capped_until_reveal(
    tmp_path: Path, random_seed: int, earlier_bars: int,
) -> None:
    service, _repository = await _service(
        tmp_path / "blind-all-history.db", random_seed=random_seed,
    )
    try:
        ordinary = await service.catalog(warmup_bars=2, horizon_ms=5 * INTERVAL_MS,
                                         quality_mode="exact", blind_mode=False)
        assert str(START_MS) in json.dumps(ordinary)
        created, snapshot = await _create_run(
            service, disclosure="HIDE_ALL", history_mode="ALL_AVAILABLE", random_start=True,
        )
        training = service.training
        assert training is not None
        run_id = created["run"]["run_id"]
        boundary = snapshot["cursor"]["virtual_time_ms"]

        async def page(before_ms, *, limit, history_epoch=None):
            return await training.history_page(
                "adapter-1", track_id="track-1", before_ms=before_ms,
                revealed_boundary_ms=boundary, limit=limit,
                data_epoch=snapshot["data_epoch"], history_epoch=history_epoch,
            )

        first = await page(boundary + 1, limit=1)
        assert first["history_policy"]["visible_history_rows"] == 2
        assert first["history_policy"]["visible_history_lookback"] == {
            "mode": "DURATION", "duration_ms": 2 * INTERVAL_MS,
        }
        assert first["history_boundary_ms"] == boundary - 2 * INTERVAL_MS
        assert first["has_more"]
        last = await page(first["next_before_ms"], limit=10, history_epoch=first["history_epoch"])
        assert [bar["open_time_ms"] for bar in last["bars"]] == [first["history_boundary_ms"]]
        assert not last["has_more"]
        empty = await page(last["next_before_ms"], limit=10, history_epoch=first["history_epoch"])
        assert not empty["bars"] and not empty["has_more"]

        for kind, payload in (
            (ReplayV2CommandType.ACQUIRE_CONTROLLER, {"takeover": False}),
            (ReplayV2CommandType.REVEAL_TIME, {"reason": "show all history"}),
        ):
            current = (await service.get_session("adapter-1"))["snapshot"]
            await training.command(run_id, ReplayV2Command(
                protocol="replay.v3", run_id=run_id, command_id=kind.value,
                client_instance_id="history-test", expected_revision=current["revision"],
                expected_cursor=TrainingCursor(
                    boundary, current["cursor"]["source_sequence"], current["revision"],
                ),
                type=kind, payload=payload,
            ))
        revealed = await page(boundary + 1, limit=24)
        assert revealed["history_policy"]["visible_history_lookback"]["mode"] == "ALL_AVAILABLE"
        assert len(revealed["bars"]) == earlier_bars
        assert revealed["history_boundary_ms"] == revealed["bars"][0]["open_time_ms"]
        assert revealed["history_epoch"] != first["history_epoch"]
        assert not revealed["has_more"]
        with pytest.raises(TrainingRunError) as stale:
            await page(boundary + 1, limit=24, history_epoch=first["history_epoch"])
        assert stale.value.code == "HISTORY_EPOCH_MISMATCH"
    finally:
        await service.shutdown(step_timeout=1.0)


async def test_agg_trade_training_all_available_history_uses_chart_only_bars(
    tmp_path: Path,
) -> None:
    archive = verified_trade_archive(tmp_path / "trade-archive")
    path = tmp_path / "trade-history.db"
    service = ReplayService(
        settings=replay_settings(path),
        store=ReplaySQLiteStore(path, now_ms=lambda: TRADE_NOW_MS),
        repository=trade_replay_repository(),
        raw_trade_archive=archive,
        now_ms=lambda: TRADE_NOW_MS,
        session_id_factory=SessionIdFactory("adapter"),
        training_run_id_factory=SessionIdFactory("run"),
        native_intervals=lambda _identity: ("1m",),
    )
    await service.start()
    try:
        catalog = await service.catalog(
            warmup_bars=2,
            horizon_ms=TRADE_REPLAY_MINUTES * INTERVAL_MS,
            quality_mode="exact",
            blind_mode=False,
            source_kind="AGG_TRADE",
        )
        request = TrainingRunCreateRequest.from_dict(
            {
                "protocol": "replay.v3",
                "catalog_epoch": catalog["catalog_epoch"],
                "name": "Trade history",
                "source_kind": "AGG_TRADE",
                "start_mode": "MANUAL",
                "exchange": "binance",
                "market_type": "futures",
                "symbol": "BTCUSDT",
                "settlement_asset": "USDT",
                "base_interval": "1m",
                "display_interval": "1m",
                "requested_start_ms": TRADE_REPLAY_START_MS,
                "indicator_warmup_bars": 2,
                "visible_history_lookback": {
                    "mode": "ALL_AVAILABLE",
                    "duration_ms": None,
                },
                "forward_cache_ms": TRADE_REPLAY_MINUTES * INTERVAL_MS,
                "random_seed": 7,
                "initial_equity": "10000",
                "max_leverage": "3",
                "maker_fee_bps": "2",
                "taker_fee_bps": "5",
                "market_slippage_bps": "1",
                "integrity_mode": "CHALLENGE",
                "time_disclosure_policy": "NONE",
                "book_mode": "OFF",
                "margin_mode": "CROSS",
                "position_mode": "ONE_WAY",
                "account_data_mode": "APPROX_PROXY",
                "funding_mode": "OFF",
                "allow_rule_changes": False,
            }
        )
        training = service.training
        assert training is not None
        await training.create_run(request)
        session = await service.get_session("adapter-1")
        snapshot = session["snapshot"]
        boundary = snapshot["cursor"]["virtual_time_ms"]
        page = await training.history_page(
            "adapter-1",
            track_id="track-1",
            before_ms=boundary + 1,
            revealed_boundary_ms=boundary,
            limit=10,
            data_epoch=snapshot["data_epoch"],
            history_epoch=None,
        )
        assert page["identity"]["source_kind"] == "AGG_TRADE"
        assert page["history_policy"]["visible_history_lookback"]["mode"] == (
            "ALL_AVAILABLE"
        )
        assert page["bars"]
        assert all(bar["close_time_ms"] <= boundary for bar in page["bars"])
    finally:
        await service.shutdown(step_timeout=1.0)


async def test_secondary_all_history_uses_its_own_later_listing_boundary(tmp_path):
    from tests.fixtures.replay.fakes import FixtureIdentity, make_bar
    from tests.fixtures.replay.service_fakes import ROW_COUNT
    from tests.test_replay_v2_training_phase5 import _add_track

    service, repository = await _service(tmp_path / "later-listing.db")
    repository.add_rows(
        FixtureIdentity("binance", "spot", "SOLUSDT"),
        "1m",
        [make_bar(START_MS + i * INTERVAL_MS) for i in range(4, ROW_COUNT)],
    )
    try:
        created, _ = await _create_run(
            service, history_mode="ALL_AVAILABLE", requested_start_index=12
        )
        run_id = created["run"]["run_id"]
        await _add_track(
            service,
            run_id=run_id,
            selected_session_id="adapter-1",
            symbol="SOLUSDT",
            tier="WARM",
            command_id="add-later-listing",
        )
        snapshot = (await service.get_session("adapter-2"))["snapshot"]
        page = await service.training.history_page(
            "adapter-2",
            track_id="track-2",
            before_ms=int(snapshot["cursor"]["virtual_time_ms"]) + 1,
            revealed_boundary_ms=int(snapshot["cursor"]["virtual_time_ms"]),
            limit=100,
            data_epoch=snapshot["data_epoch"],
            history_epoch=None,
        )
        assert page["history_boundary_ms"] == START_MS + 4 * INTERVAL_MS
        assert (
            min(b["open_time_ms"] for b in page["bars"]) == START_MS + 4 * INTERVAL_MS
        )
    finally:
        await service.shutdown(step_timeout=1.0)
