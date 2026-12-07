from types import SimpleNamespace as NS

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.v1.manual_history import router
from app.replay import manual_history_import as bridge
from app.replay.catalog import ReplayCatalog, ReplaySeriesIdentity
from app.replay.history_archive import ReplayHistoryArchiveWriter, ReplayHistoryRepository
from tests.fixtures.replay.fakes import make_bar

START = 1_710_000_000_000


def setup_job(tmp_path, monkeypatch, count=2000):
    collection = NS(exchange='binance', market_type='spot')
    target = NS(symbol='BTCUSDT', canonical_interval='1m', state='READY',
                sealed_end_open_ms=START+(count-1)*60_000)
    coverage = NS(symbol='BTCUSDT', canonical_interval='1m', status='READY', effective_start_ms=START,
                  series_identity=None)
    job = NS(state='SUCCEEDED', collection_id='collection')
    repo = NS(get_job=lambda _: job, get_collection=lambda _: collection,
              list_job_targets=lambda _: [target], list_collection_targets=lambda _: [coverage])
    service = NS(settings=NS(replay_history_origin_uri=None, replay_history_archive_dir=tmp_path/'archive'))
    rows = [make_bar(START+i*60_000) for i in range(count)]
    calls = []
    def query(symbol, interval, **kwargs):
        calls.append((symbol, interval, kwargs))
        return list(rows)
    monkeypatch.setattr(bridge, 'query_klines', query)
    return repo, service, rows, calls, job, target, coverage


def test_completed_download_becomes_eligible_without_live_db_reader(tmp_path, monkeypatch):
    pytest.importorskip('pyarrow')
    repo, service, rows, calls, *_ = setup_job(tmp_path, monkeypatch)
    reader = ReplayHistoryRepository(service.settings.replay_history_archive_dir)
    catalog = ReplayCatalog(reader, native_intervals=lambda _: ('1m',), now_ms=lambda: START+3000*60_000)
    assert not catalog.build(warmup_bars=200, horizon_ms=86_400_000).entries
    result = bridge.import_completed_download(repo, service, 'job:test')
    assert result['rows'] == 2000
    assert calls[0][2]['end_ms'] == START+1999*60_000
    snapshot = catalog.build(warmup_bars=200, horizon_ms=86_400_000)
    assert snapshot.entries[0].eligible_window_count > 0
    revision = result['imported'][0]['source_revision']
    again = bridge.import_completed_download(repo, service, 'job:test')
    assert again['imported'][0]['source_revision'] == revision
    assert reader.get_bounds('BTCUSDT','1m',exchange='binance',market_type='spot')['total_count'] == 2000
    rows[0]['close'] = 123.0
    pinned = reader.query_bars_at_revision(revision, 'BTCUSDT', '1m', start_ms=START, end_ms=START,
                                             exchange='binance', market_type='spot')
    assert float(pinned[0]['close']) == 100.5


def test_multi_symbol_import_rejection_leaves_current_catalogs_unchanged(tmp_path, monkeypatch):
    pytest.importorskip("pyarrow")
    repo, service, rows, _, _, target, coverage = setup_job(tmp_path, monkeypatch, count=60)
    target.symbol = coverage.symbol = "ETHUSDT"
    rows[:] = [{**row, "symbol": "ETHUSDT"} for row in rows]
    previous = bridge.import_completed_download(repo, service, "job:first")["imported"][0]["source_revision"]

    def set_range(offset):
        start = START + offset * 60_000
        coverage.effective_start_ms = start
        target.sealed_end_open_ms = start + 59 * 60_000
        btc_target = NS(**{**vars(target), "symbol": "BTCUSDT"})
        btc_coverage = NS(**{**vars(coverage), "symbol": "BTCUSDT"})
        repo.list_job_targets = lambda _: [btc_target, target]
        repo.list_collection_targets = lambda _: [btc_coverage, coverage]

    monkeypatch.setattr(bridge, "query_klines", lambda symbol, interval, *, start_ms, **kwargs: [
        {**make_bar(start_ms + offset * 60_000), "symbol": symbol} for offset in range(60)
    ])
    app = FastAPI()
    app.include_router(router, prefix="/api/v1")
    app.state.replay_service = service
    app.state.data_engine_runtime = NS(manual_history_service=NS(repository=repo))
    monkeypatch.setattr("app.api.v1.manual_history.MANUAL_HISTORY_DOWNLOAD_ENABLED", True)
    writer = ReplayHistoryArchiveWriter(service.settings.replay_history_archive_dir)
    btc, eth = (ReplaySeriesIdentity("binance", "spot", symbol) for symbol in ("BTCUSDT", "ETHUSDT"))
    set_range(30)
    with TestClient(app) as client:
        for _ in range(2):
            response = client.post("/api/v1/settings/storage/manual-downloads/job:second/replay-archive")
            assert response.status_code == 503, response.text
            assert response.json()["detail"]["code"] == "replay_archive_write_failed"
            assert writer.current_manifest(btc, "1m") is None
            assert writer.current_manifest(eth, "1m").catalog_epoch == previous

        set_range(60)
        response = client.post("/api/v1/settings/storage/manual-downloads/job:third/replay-archive")
        assert response.status_code == 200, response.text
        assert [item["symbol"] for item in response.json()["imported"]] == ["BTCUSDT", "ETHUSDT"]
        assert writer.current_manifest(btc, "1m").total_count == 60
        assert writer.current_manifest(eth, "1m").total_count == 120


@pytest.mark.parametrize('mutation,reason', [
    ('running','download_not_succeeded'), ('no1m','one_minute_download_required'),
    ('released','download_coverage_unavailable'), ('gap','download_coverage_changed'),
    ('duplicate','download_coverage_changed'), ('badclose','download_coverage_changed'),
    ('rowlimit','replay_import_row_limit'), ('remote','remote_archive_read_only'),
    ('dependency','parquet_dependency_missing'),
])
def test_rejects_invalid_sources_without_publishing(tmp_path, monkeypatch, mutation, reason):
    repo, service, rows, calls, job, target, coverage = setup_job(tmp_path, monkeypatch)
    if mutation == 'running': job.state = 'RUNNING'
    if mutation == 'no1m': target.canonical_interval = '15m'
    if mutation == 'released': coverage.status = 'RELEASED'
    if mutation == 'gap': rows.pop(12)
    if mutation == 'duplicate': rows[12] = rows[11]
    if mutation == 'badclose': rows[12]['close_time'] += 1
    if mutation == 'rowlimit': monkeypatch.setattr(bridge, 'MAX_IMPORT_ROWS', 20)
    if mutation == 'remote': service.settings.replay_history_origin_uri = 'https://archive.invalid'
    if mutation == 'dependency': monkeypatch.setattr(bridge, 'find_spec', lambda _: None)
    with pytest.raises(bridge.ManualReplayImportError, match=reason):
        bridge.import_completed_download(repo, service, 'job:test')
    assert not service.settings.replay_history_archive_dir.exists()
    if mutation in ('rowlimit', 'remote', 'dependency'): assert not calls


def test_concurrent_import_fails_without_reading(tmp_path, monkeypatch):
    repo, service, _, calls, *_ = setup_job(tmp_path, monkeypatch)
    bridge._IMPORT_LOCK.acquire()
    try:
        with pytest.raises(bridge.ManualReplayImportError, match='replay_import_busy'):
            bridge.import_completed_download(repo, service, 'job:test')
    finally:
        bridge._IMPORT_LOCK.release()
    assert not calls


def test_endpoint_flag_gate_and_capabilities(tmp_path, monkeypatch):
    repo, service, *_ = setup_job(tmp_path, monkeypatch)
    app = FastAPI()
    app.include_router(router)
    app.state.replay_service = service
    app.state.data_engine_runtime = NS(manual_history_service=NS(repository=repo))
    client = TestClient(app)
    monkeypatch.setattr('app.api.v1.manual_history.MANUAL_HISTORY_DOWNLOAD_ENABLED', False)
    assert client.post('/settings/storage/manual-downloads/job:test/replay-archive').status_code == 403
    monkeypatch.setattr('app.api.v1.manual_history.MANUAL_HISTORY_DOWNLOAD_ENABLED', True)
    service.settings.replay_history_origin_uri = 'https://archive.invalid'
    cap = client.get('/settings/storage/manual-downloads/capabilities').json()['replay_import']
    assert cap['enabled'] is False
    assert cap['reason'] == 'remote_archive_read_only'
    response = client.post('/settings/storage/manual-downloads/job:test/replay-archive')
    assert response.status_code == 409
    assert response.json()['detail']['code'] == 'remote_archive_read_only'
