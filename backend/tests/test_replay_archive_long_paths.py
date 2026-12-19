"""Archive I/O must keep the same public keys under nested Windows roots."""

import os
import sqlite3
from contextlib import closing

import pytest

from app.data_engine.storage.archive_paths import archive_io_path, archive_tree_root, readonly_archive_uri
from app.replay.history_archive import ReplayHistoryArchiveWriter, ReplayHistoryRepository
from app.replay.remote_history import RemoteReplayHistoryRepository, publish_remote_history_index
from app.replay.remote_trade_archive import RemoteRawAggTradeArchive, publish_remote_agg_trade_index
from app.replay.shared_market_index import _close_index_connections, index_path
from tests.fixtures.replay.trade_service_fakes import (
    TRADE_REPLAY_MINUTES,
    TRADE_REPLAY_START_MS,
    verified_trade_archive,
)
from tests.test_replay_history_archive import IDENTITY, INTERVAL_MS, NOW_MS, START_MS, _batch


def _nested(tmp_path):
    # Include URL-reserved characters in the SQLite path as well as a long prefix.
    return tmp_path / ("a" * 80) / ("b" * 67 + " #20%")


def test_nested_history_indexes_stay_readonly_and_can_be_reopened(tmp_path):
    root = _nested(tmp_path)
    origin = root / "bars"
    writer = ReplayHistoryArchiveWriter(origin, now_ms=lambda: NOW_MS)
    manifest = writer.import_batches(
        IDENTITY, "1m", [_batch([0, 1, 2], price_base=100, source_key="nested", digest_character="1")]
    )
    item, = manifest.objects
    assert item.relative_path.startswith("objects/sha256/")
    assert index_path(writer.root / item.relative_path).is_file()
    assert writer.current_manifest(IDENTITY, "1m") == manifest
    publish_remote_history_index(origin, now_ms=NOW_MS)
    local = ReplayHistoryRepository(origin)
    remote = RemoteReplayHistoryRepository(root / "mirror", origin)
    for store in (local, remote):
        assert store.list_all_series()[0]["source_revision"] == manifest.catalog_epoch
        market = store.shared_market_at_revision(
            manifest.catalog_epoch, "BTCUSDT", "1m", exchange="binance", market_type="spot",
            start_ms=START_MS, end_ms=START_MS + 3 * INTERVAL_MS,
        )
        assert market is not None and market.count == 3
        index = market.parts[0][0].path
        try:
            assert market.row(2)[5] == "102.5"
            with closing(sqlite3.connect(readonly_archive_uri(index), uri=True)) as db:
                assert db.execute("SELECT COUNT(*) FROM blocks").fetchone() == (1,)
                with pytest.raises(sqlite3.OperationalError, match="readonly"):
                    db.execute("CREATE TABLE writable(id)")
        finally:
            _close_index_connections(index)


def test_nested_trade_mirror_round_trip_keeps_object_ids_and_checksums(tmp_path):
    root = _nested(tmp_path)
    origin = root / "trades"
    local = verified_trade_archive(origin)
    request = dict(
        exchange="binance", market_type="futures", symbol="BTCUSDT",
        start_time_ms=TRADE_REPLAY_START_MS,
        end_time_ms=TRADE_REPLAY_START_MS + TRADE_REPLAY_MINUTES * INTERVAL_MS - 1,
    )
    expected = local.freeze_dataset(**request)
    publish_remote_agg_trade_index(origin)
    remote = RemoteRawAggTradeArchive(root / "mirror", origin)
    assert remote.freeze_dataset(**request) == expected
    item = expected.objects[0]
    assert item.object_id.startswith("exchange=binance/")
    cached = remote.cache.root / item.object_id
    cached.write_bytes(b"damaged")
    assert remote.freeze_dataset(**request) == expected
    assert cached.read_bytes() == (local.root / item.object_id).read_bytes()


@pytest.mark.skipif(os.name != "nt", reason="extended paths are Windows-specific")
def test_archive_path_prefixes_and_aliases_do_not_bypass_origin_check(tmp_path):
    path = archive_tree_root(tmp_path)
    assert path == archive_io_path(path)
    assert path.samefile(tmp_path)
    unc = archive_tree_root(type(tmp_path)(r"\\server\share\archive"))
    assert str(unc) == r"\\?\UNC\server\share\archive"
    for cls in (RemoteRawAggTradeArchive, RemoteReplayHistoryRepository):
        with pytest.raises(ValueError, match="must be different"):
            cls(path, tmp_path)


def test_nested_dataset_files_survive_reopening_and_cleanup(tmp_path):
    from app.replay.storage.sqlite_store import _DatasetObjectStore

    root = _nested(tmp_path) / "snapshots"
    payload = b"immutable replay dataset"
    store = _DatasetObjectStore(root)
    object_id = store.put(payload)
    assert object_id == store.put(payload)
    assert not list(store.root.rglob("*.tmp"))
    reopened = _DatasetObjectStore(root)
    assert reopened.get(object_id) == payload
    assert reopened.collect({object_id})["objects_removed"] == 0
    assert reopened.collect(set())["objects_removed"] == 1
    with pytest.raises(RuntimeError, match="unavailable"):
        reopened.get(object_id)


def test_nested_mark_index_can_read_a_prepared_range(tmp_path):
    from hashlib import sha256
    from types import SimpleNamespace

    from app.replay.training.public_price_blocks import prepare_price_blocks, read_price_blocks

    source = archive_io_path(_nested(tmp_path) / ("mark" * 30 + ".json"))
    source.parent.mkdir(parents=True)
    source.write_bytes(b"frozen marks")
    checksum = "sha256:" + sha256(source.read_bytes()).hexdigest()
    events = tuple(
        SimpleNamespace(
            event_time_ms=i * INTERVAL_MS, event_phase=30, event_kind="MARK_INDEX",
            event_sequence=i + 1, payload={"mark_price": str(i + 1)},
        )
        for i in range(1026)
    )
    prepare_price_blocks(source, checksum, events)
    assert [row[-1] for row in read_price_blocks(source, checksum, 1023, 1026)] == ["1024", "1025", "1026"]
