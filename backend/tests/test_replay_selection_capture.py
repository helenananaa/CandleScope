"""Bound official trade coverage to one catalog read, never across calls."""

import threading

import pytest

from app.replay.errors import ReplayDomainError, ReplayErrorCode
from app.replay.official_trade_catalog import OfficialAggTradeArchive
from app.replay.official_trade_history import OfficialTradeHistoryRepository
from app.replay.service import ReplayService
from app.replay.storage import ReplaySQLiteStore
from tests.fixtures.replay.service_fakes import replay_settings
from tests.fixtures.replay.trade_service_fakes import (
    TRADE_NOW_MS,
    trade_replay_config,
    verified_trade_archive,
)


@pytest.fixture
async def official_service(tmp_path):
    settings = replay_settings(tmp_path / "replay.db")
    verified_trade_archive(settings.replay_agg_trade_archive_dir)
    archive = OfficialAggTradeArchive(settings.replay_agg_trade_archive_dir, defer_refresh=True)
    service = ReplayService(
        settings=settings,
        store=ReplaySQLiteStore(settings.db_path, now_ms=lambda: TRADE_NOW_MS),
        raw_trade_archive=archive,
        now_ms=lambda: TRADE_NOW_MS,
    )
    await service.start()
    try:
        yield service
    finally:
        await service.shutdown(step_timeout=2)


async def _catalog(service):
    config = trade_replay_config()
    return await service.catalog(
        warmup_bars=config.warmup_bars, horizon_ms=config.horizon_ms,
        quality_mode=config.quality_mode.value, blind_mode=False, source_kind="agg_trade",
    )


@pytest.mark.anyio
async def test_one_coverage_read_per_official_catalog_even_on_cache_hit(official_service, monkeypatch):
    archive = official_service.raw_trade_archive
    snapshot = archive.selection_snapshot
    plan = archive.cache._planned_receipt
    validate = archive.cache._validate_verified_receipt_objects
    selections, readers, bodies = [], [], []

    def select(**identity):
        value = snapshot(**identity)
        selections.append(value)
        return value

    def check(*args, **kwargs):
        readers.append(threading.get_ident())
        return plan(*args, **kwargs)

    def check_objects(*args, **kwargs):
        bodies.append(threading.get_ident())
        return validate(*args, **kwargs)

    monkeypatch.setattr(archive, "selection_snapshot", select)
    monkeypatch.setattr(archive.cache, "_planned_receipt", check)
    monkeypatch.setattr(archive.cache, "_validate_verified_receipt_objects", check_objects)
    first = await _catalog(official_service)
    second = await _catalog(official_service)
    assert first == second
    assert [row["identity"]["symbol"] for row in first["entries"]] == ["BTCUSDT"]
    assert len(selections) == 2
    # One availability check and one set of metadata checks per request.
    assert len(readers) == 4
    # Only the first check reads the sidecars; unchanged files reuse it.
    assert len(bodies) == 1
    assert threading.get_ident() not in readers + bodies


@pytest.mark.anyio
async def test_catalog_capture_does_not_mask_a_changed_day_during_selection(official_service, monkeypatch):
    catalog = await _catalog(official_service)
    archive = official_service.raw_trade_archive
    snapshot = archive.selection_snapshot
    reads = 0

    def changed(**identity):
        nonlocal reads
        epoch, windows = snapshot(**identity)
        reads += 1
        return (epoch if reads == 1 else "sha256:" + "d" * 64), windows

    monkeypatch.setattr(archive, "selection_snapshot", changed)
    with pytest.raises(ReplayDomainError) as conflict:
        await official_service.select_training_window(
            trade_replay_config(), expected_catalog_epoch=catalog["catalog_epoch"],
        )
    assert conflict.value.code == ReplayErrorCode.DATASET_MISMATCH
    assert reads >= 2


def test_candidates_cannot_advertise_missing_or_quarantined_local_files(tmp_path):
    local = verified_trade_archive(tmp_path / "cache")
    archive = OfficialAggTradeArchive(local.root, defer_refresh=True)
    history = OfficialTradeHistoryRepository(tmp_path / "history", archive)
    saved = history.list_all_series()
    assert len(saved) == 1
    body = next(local.root.rglob("*.parquet"))
    for path in (body, body.with_suffix(".parquet.manifest.json")):
        missing = path.rename(path.with_name("removed"))
        try:
            assert not archive.cache.has_verified_identity()
            assert archive.list_verified_identities() == []
            assert history.list_all_series() == []
        finally:
            missing.rename(path)
        assert history.list_all_series() == saved
    (body.parent / "_verified_import_conflict.json").write_text("{}", encoding="utf-8")
    assert history.list_all_series() == []


@pytest.mark.anyio
async def test_capability_http_request_keeps_local_inventory_off_the_event_loop(
    official_service, monkeypatch
):
    import httpx
    from fastapi import FastAPI

    from app.api.v1.replay import router

    app = FastAPI()
    app.state.replay_service = official_service
    app.include_router(router, prefix="/api/v1")
    readers = []
    original = official_service.raw_trade_archive.diagnostics

    def read():
        readers.append(threading.get_ident())
        return original()

    monkeypatch.setattr(official_service.raw_trade_archive, "diagnostics", read)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/v1/replay/capabilities")
    assert response.status_code == 200
    assert response.json()["sources"]["agg_trade"]["enabled"]
    assert readers and threading.get_ident() not in readers
