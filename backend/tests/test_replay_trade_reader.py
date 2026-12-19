from __future__ import annotations

from dataclasses import replace

import pytest

from app.data_engine.storage.raw_trade_archive import RawAggTradeCursor
from app.replay.errors import ReplayDomainError, ReplayErrorCode
from app.replay.sources.trade_reader import PagedReplayTradeReader
from tests.fixtures.replay.trade_fakes import (
    START_MS,
    FakeRawAggTradeArchive,
    make_trade_dataset,
    make_trade_row,
)


def test_native_replay_columns_match_exact_scalar_rows_and_types():
    pa = pytest.importorskip("pyarrow")
    from app.data_engine.storage.raw_trade_archive import (
        _parquet_schema, _raw_trade_payload, _validated_replay_rows,
    )

    schema = _parquet_schema(pa)
    rows = [dict(make_trade_row(i), symbol=" btcusdt ", exchange=" BINANCE ",
                 source=" UPSTREAM ", market_type=" FUTURES ",
                 first_trade_id=2**55 + i, last_trade_id=2**55 + i + 1)
            for i in range(1025)]
    batch = pa.RecordBatch.from_pylist(rows, schema=schema).slice(7, 999)
    actual = list(_validated_replay_rows(batch, schema))
    expected = [_raw_trade_payload(row) for row in batch.to_pylist()]
    assert actual == expected
    assert all(type(row[k]) is type(reference[k]) for row, reference in zip(actual, expected)
               for k in reference)


@pytest.mark.parametrize("key,value", [
    ("exchange", "other"), ("source", "other"), ("price", float("nan")),
    ("quote_quantity", float("inf")), ("quantity", 0), ("agg_trade_id", -1),
    ("first_trade_id", 100000), ("received_at_ms", -1), ("is_buyer_maker", None),
])
def test_replay_column_scan_defers_mixed_or_invalid_rows_to_scalar_reader(key, value):
    pa = pytest.importorskip("pyarrow")
    from app.data_engine.storage.raw_trade_archive import _parquet_schema, _validated_replay_rows

    schema = _parquet_schema(pa)
    rows = [make_trade_row(i) for i in range(256)]
    rows[-1][key] = value
    batch = pa.RecordBatch.from_pylist(rows, schema=schema)
    assert _validated_replay_rows(batch, schema) is None


def test_large_replay_page_preserves_ties_and_checks_across_decode_blocks():
    rows = [make_trade_row(i, trade_time_ms=START_MS + i // 3) for i in range(1026)]
    reader = PagedReplayTradeReader(FakeRawAggTradeArchive(rows), make_trade_dataset(1026),
                                    page_rows=1026, validate_generation=False)
    page = reader.read_page()
    assert page.exhausted and [trade.agg_trade_id for trade in page.trades] == list(range(100, 1126))
    assert reader.read_page(read_ahead=True) == page
    rows[512]["agg_trade_id"] = rows[511]["agg_trade_id"]
    with pytest.raises(ReplayDomainError) as gap:
        reader.read_page(read_ahead=True)
    assert gap.value.code == ReplayErrorCode.DATA_GAP


@pytest.mark.parametrize("read_ahead", [False, True])
def test_resident_page_decodes_without_temporary_trade_objects(monkeypatch, read_ahead):
    from app.replay.sources.trade_reader import ReplayTrade
    from app.replay.sources.trade_source import TradeReplaySource

    rows = [dict(make_trade_row(i, trade_time_ms=START_MS + i // 3),
                 source=" LOCAL ", symbol=" btcusdt ", exchange=" Binance ",
                 quantity=1e-9, quote_quantity=1.2345678901234567, first_trade_id=2**54+i,
                 last_trade_id=2**54+i+1) for i in range(2049)]
    reader = PagedReplayTradeReader(FakeRawAggTradeArchive(rows), make_trade_dataset(len(rows)))
    public = reader.read_page()

    def unexpected(*args):
        raise AssertionError("resident page materialized an intermediate ReplayTrade")

    monkeypatch.setattr(ReplayTrade, "from_archive_row", unexpected)
    resident = TradeReplaySource(reader)._read_page(read_ahead=read_ahead)
    rows[0]["price"] = -1
    assert tuple(resident.trades) == public.trades
    assert resident.next_cursor == public.next_cursor
    assert resident.exhausted == public.exhausted


@pytest.mark.parametrize("field,value", [
    ("quantity", "1.00"), ("quote_quantity", float("nan")), ("price", -1.0),
    ("quantity", float("inf")), ("symbol", "other"), ("exchange", " "),
    ("is_buyer_maker", 0), ("agg_trade_id", True), ("agg_trade_id", 610),
    ("first_trade_id", 99999999), ("trade_time_ms", START_MS - 1), ("source", None),
])
def test_resident_page_matches_public_schema_errors(field, value):
    from app.replay.sources.trade_source import TradeReplaySource

    rows = [make_trade_row(i) for i in range(2048)]
    rows[512][field] = value
    reader = PagedReplayTradeReader(FakeRawAggTradeArchive(rows), make_trade_dataset(len(rows)))
    source = TradeReplaySource(reader)
    try:
        expected = reader.read_page()
    except ReplayDomainError as error:
        with pytest.raises(ReplayDomainError) as packed:
            source._read_page(read_ahead=True)
        assert (packed.value.code, str(packed.value), packed.value.details) == (error.code, str(error), error.details)
    else:
        assert tuple(source._read_page().trades) == expected.trades


def test_repeated_trade_decimals_reuse_only_validated_short_literals():
    from app.replay.sources.trade_reader import ReplayTrade, _cached_decimal

    row = {**make_trade_row(0), "price": "0.000000012300", "quantity": "1500.000"}
    _cached_decimal.cache_clear()
    first = ReplayTrade.from_archive_row(row)
    assert first.price == "0.0000000123" and first.quantity == "1500"
    assert ReplayTrade.from_archive_row(row) == first
    assert _cached_decimal.cache_info().hits >= 2
    count = _cached_decimal.cache_info().currsize
    for price in ("1.23e-8", "0.0000000123" + "0" * 70):
        assert ReplayTrade.from_archive_row({**row, "price": price}) == first
    for price in ("0", "-1", "NaN", "invalid"):
        with pytest.raises(ReplayDomainError) as exc:
            ReplayTrade.from_archive_row({**row, "price": price})
        assert exc.value.code == ReplayErrorCode.DATASET_MISMATCH
    assert _cached_decimal.cache_info().currsize == count


def test_archive_floats_keep_the_decimal_spelling_without_a_round_trip():
    import math
    import random
    import struct

    from app.replay.sources.trade_reader import _archive_number, _canonical_decimal

    def reference(value):
        try:
            return _canonical_decimal(str(value), "price")
        except ValueError as error:
            return str(error)

    def actual(value):
        _archive_number.cache_clear()
        try:
            return _archive_number(value, "price")
        except ValueError as error:
            return str(error)

    rng = random.Random(917)
    values = [0.0, -0.0, -1.5, 1e-4, 9.999e-5, 1e16, 9999999999999998.0, 1e15, 100.0, 0.1,
              65003.2, 5e-324, 1.7976931348623157e308, math.inf, -math.inf, math.nan, 7, True]
    for _ in range(20_000):
        values.append(struct.unpack("d", struct.pack("Q", rng.getrandbits(64)))[0])
        values.append(round(rng.uniform(0, 10 ** rng.randint(-6, 17)), rng.randint(0, 12)))
        values.append(float(rng.randrange(1, 10 ** rng.randint(1, 20))))
    assert [actual(value) for value in values] == [reference(value) for value in values]


@pytest.mark.parametrize("page_rows", [1, 2, 50_000])
def test_paged_reader_handles_same_millisecond_ids_and_final_page(
    page_rows: int,
) -> None:
    rows = [
        make_trade_row(0, trade_time_ms=START_MS),
        make_trade_row(1, trade_time_ms=START_MS),
        make_trade_row(2, trade_time_ms=START_MS),
        make_trade_row(3, trade_time_ms=START_MS + 1),
    ]
    reader = PagedReplayTradeReader(
        FakeRawAggTradeArchive(rows),  # type: ignore[arg-type]
        make_trade_dataset(len(rows)),
        page_rows=page_rows,
        validate_generation=False,
    )

    trades = list(reader.iter_trades())

    assert [item.agg_trade_id for item in trades] == [100, 101, 102, 103]
    assert [item.trade_time_ms for item in trades[:3]] == [START_MS] * 3
    assert trades[-1].cursor == RawAggTradeCursor(START_MS + 1, 103)


def test_paged_reader_rejects_gap_overlap_and_epoch_change() -> None:
    rows = [make_trade_row(index) for index in range(4)]
    gap_rows = [*rows[:2], {**rows[2], "agg_trade_id": 103}, rows[3]]
    reader = PagedReplayTradeReader(
        FakeRawAggTradeArchive(gap_rows),  # type: ignore[arg-type]
        make_trade_dataset(4),
        page_rows=4,
        validate_generation=False,
    )
    with pytest.raises(ReplayDomainError) as gap:
        reader.read_page()
    assert gap.value.code is ReplayErrorCode.DATA_GAP

    overlap_archive = FakeRawAggTradeArchive(rows)
    overlap_archive.inject_overlap = True
    overlap_reader = PagedReplayTradeReader(
        overlap_archive,  # type: ignore[arg-type]
        make_trade_dataset(4),
        page_rows=2,
        validate_generation=False,
    )
    first = overlap_reader.read_page()
    with pytest.raises(ReplayDomainError) as overlap:
        overlap_reader.read_page(first.next_cursor)
    assert overlap.value.code is ReplayErrorCode.DATA_GAP

    epoch_archive = FakeRawAggTradeArchive(rows)
    epoch_archive.epoch_override = "sha256:" + "f" * 64
    epoch_reader = PagedReplayTradeReader(
        epoch_archive,  # type: ignore[arg-type]
        make_trade_dataset(4),
        page_rows=2,
        validate_generation=False,
    )
    with pytest.raises(ReplayDomainError) as epoch:
        epoch_reader.read_page()
    assert epoch.value.code is ReplayErrorCode.DATASET_MISMATCH


def test_paged_reader_rejects_unknown_or_inconsistent_expected_bounds() -> None:
    rows = [make_trade_row(index) for index in range(2)]
    reference = make_trade_dataset(2)
    bad = replace(
        reference,
        expected_last_agg_trade_id=102,
        row_count=3,
    )
    reader = PagedReplayTradeReader(
        FakeRawAggTradeArchive(rows),  # type: ignore[arg-type]
        bad,
        page_rows=2,
        validate_generation=False,
    )
    with pytest.raises(ReplayDomainError) as raised:
        reader.read_page()
    assert raised.value.code is ReplayErrorCode.DATA_GAP


def test_revealed_prefix_reads_only_intersecting_objects_and_rows(tmp_path, monkeypatch):
    import app.data_engine.storage.raw_trade_archive as raw_archive
    from tests.fixtures.replay.trade_service_fakes import (
        INTERVAL_MS,
        TRADE_REPLAY_MINUTES,
        TRADE_REPLAY_START_MS,
        verified_trade_archive,
    )

    archive = verified_trade_archive(tmp_path)
    ref = archive.freeze_dataset(
        exchange="binance", market_type="futures", symbol="BTCUSDT",
        start_time_ms=TRADE_REPLAY_START_MS,
        end_time_ms=TRADE_REPLAY_START_MS + TRADE_REPLAY_MINUTES * INTERVAL_MS - 1,
    )
    converted = []
    original = raw_archive._raw_trade_payload

    def count_conversion(row):
        converted.append(row["agg_trade_id"])
        return original(row)

    monkeypatch.setattr(raw_archive, "_raw_trade_payload", count_conversion)
    # The full reference contains three files, but this revealed prefix needs
    # only one. A one-file budget must still allow the bounded read.
    archive.max_scan_files = 1
    reader = PagedReplayTradeReader(archive, ref, page_rows=10, validate_generation=False)
    page = reader.read_sequence_page(after_sequence=0, revealed_sequence=1, limit=10)
    assert [trade.agg_trade_id for trade in page.trades] == [1000]
    assert converted == [1000]
    assert page.has_more is False


@pytest.mark.parametrize("mode", ["sorted", "interleaved", "duplicate", "conflict"])
def test_frozen_archive_cursor_order_matches_full_sort(tmp_path, mode):
    from types import SimpleNamespace
    from tests.fixtures.replay.trade_service_fakes import verified_trade_archive

    pa = pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")
    archive = verified_trade_archive(tmp_path / "archive")
    archive.scan_batch_size = 256
    rows = [make_trade_row(i, trade_time_ms=START_MS + i // 5) for i in range(1100)]
    parts = [rows[:550], rows[550:]]
    if mode == "interleaved":
        parts = [rows[::2], rows[1::2]]
    elif mode in ("duplicate", "conflict"):
        duplicate = dict(rows[300], received_at_ms=START_MS + 9999)
        if mode == "conflict":
            duplicate["price"] += 1
        parts[1].insert(0, duplicate)
    files = []
    for i, part in enumerate(parts):
        path = tmp_path / f"part{i}.parquet"
        pq.write_table(pa.Table.from_pylist(part, schema=archive._schema), path)
        files.append(SimpleNamespace(
            path=path, row_count=len(part),
            first_order_key=(part[0]["trade_time_ms"], part[0]["agg_trade_id"]),
            max_trade_time_ms=part[-1]["trade_time_ms"], max_agg_trade_id=part[-1]["agg_trade_id"],
        ))

    def scan(after, epoch, columnar=False):
        return archive._scan_manifests(files, (None,) * 4, after, 401, filter_arrow=True,
                                       reject_id_conflicts=True, data_epoch=epoch, replay_columns=columnar)

    if mode == "conflict":
        with pytest.raises(RuntimeError, match="conflicting"):
            scan(None, "epoch")
        with pytest.raises(RuntimeError, match="conflicting"):
            scan(None, "epoch", columnar=True)
        return
    cursor = None
    seen = []
    while True:
        page = scan(cursor, "epoch")
        assert replace(page, data_epoch=None) == scan(cursor, None)
        columns = scan(cursor, "epoch", columnar=True)
        assert columns.rows == page.rows
        assert columns.next_cursor == page.next_cursor and columns.exhausted == page.exhausted
        seen.extend(page.rows)
        if page.exhausted:
            break
        cursor = page.next_cursor
    assert [row["agg_trade_id"] for row in seen] == list(range(100, 1200))
    if mode == "duplicate":
        assert seen[300]["received_at_ms"] == START_MS + 9999


def _parquet_page_reader(root, rows, *, page_rows):
    pa = pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")
    from app.data_engine.storage.raw_trade_archive import ParquetRawAggTradeArchive

    archive = ParquetRawAggTradeArchive(root, max_scan_rows=10000, max_physical_scan_rows=10000)
    ref = make_trade_dataset(len(rows))
    path = root / ref.objects[0].object_id
    path.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(pa.Table.from_pylist(rows, schema=archive._schema), path)
    archive.scan_batch_size = 257
    return PagedReplayTradeReader(archive, ref, page_rows=page_rows, validate_generation=False)


@pytest.mark.parametrize("ahead", [False, True])
def test_resident_archive_keeps_columns_through_ties_and_page_cutoff(tmp_path, monkeypatch, ahead):
    from app.data_engine.storage.raw_trade_archive import _ReplayTradeColumns
    from app.replay.sources import trade_reader

    rows = [dict(make_trade_row(i, trade_time_ms=START_MS + i // 5),
                 first_trade_id=2**54 + i, last_trade_id=2**54 + i + 1,
                 quantity=1e-9, quote_quantity=1.2345678901234567, price=3.5e12 + i)
            for i in range(3097)]
    reader = _parquet_page_reader(tmp_path, rows, page_rows=1031)
    cursor = None
    seen = 0

    def forbidden(*args):
        pytest.fail("consecutive archive page materialized temporary row dictionaries")

    while True:
        public = reader.read_page(cursor)
        with monkeypatch.context() as patch:
            patch.setattr(_ReplayTradeColumns, "rows", forbidden)
            patch.setattr(trade_reader, "_packed_row", forbidden)
            page = reader.read_page(cursor, read_ahead=ahead, _pack_threshold=1)
        assert tuple(page.trades) == public.trades
        assert page.next_cursor == public.next_cursor and page.exhausted == public.exhausted
        assert page.trades[0].agg_trade_id == 100 + seen
        seen += len(page.trades)
        if page.exhausted:
            break
        cursor = page.next_cursor
    assert seen == len(rows)


@pytest.mark.parametrize("problem,code", [
    ("gap", ReplayErrorCode.DATA_GAP), ("identity", ReplayErrorCode.DATASET_MISMATCH),
    ("invalid", ReplayErrorCode.ARCHIVE_DEGRADED), ("budget", ReplayErrorCode.ARCHIVE_DEGRADED),
])
def test_resident_archive_retains_scalar_errors_and_physical_scan_budget(tmp_path, problem, code):
    rows = [make_trade_row(i) for i in range(1600)]
    if problem == "gap":
        del rows[514]
    elif problem == "identity":
        for item in rows[514:771]:
            item["symbol"] = "ETHUSDT"
    elif problem == "invalid":
        rows[515]["price"] = float("nan")
    reader = _parquet_page_reader(tmp_path, rows, page_rows=1031)
    if problem == "budget":
        reader.archive.max_physical_scan_rows = 770
    errors = []
    for threshold in (None, 1):
        with pytest.raises(ReplayDomainError) as caught:
            reader.read_page(_pack_threshold=threshold)
        assert caught.value.code == code
        errors.append(str(caught.value))
    assert errors[0] == errors[1]

@pytest.mark.parametrize("page_rows", [1, 2, 5])
def test_freeze_counts_verified_columns_without_converting_every_trade(tmp_path, monkeypatch, page_rows):
    from app.data_engine.storage import raw_trade_archive as raw
    from tests.fixtures.replay.trade_service_fakes import TRADE_REPLAY_START_MS, verified_trade_archive

    archive = verified_trade_archive(tmp_path / "data")
    request = dict(exchange="binance", market_type="futures", symbol="BTCUSDT",
                   start_time_ms=TRADE_REPLAY_START_MS + 1001,
                   end_time_ms=TRADE_REPLAY_START_MS + 3 * 60_000 + 1000)
    expected, rows = archive.read_verified_range(**request, limit=6)
    assert [row["agg_trade_id"] for row in rows] == list(range(1001, 1007))
    with pytest.raises(raw.RawAggTradeScanLimitError):
        archive.read_verified_daily_slice(**request, limit=5)

    def unexpected(_):
        pytest.fail("ordered freeze re-materialized row dictionaries")

    monkeypatch.setattr(raw._ReplayTradeColumns, "rows", unexpected)
    assert archive.freeze_dataset(**request, page_rows=page_rows) == expected


@pytest.mark.parametrize("jump", [-1, 1])
def test_freeze_retains_column_page_junction_checks(tmp_path, monkeypatch, jump):
    from app.data_engine.storage import raw_trade_archive as raw
    from tests.fixtures.replay.trade_service_fakes import TRADE_REPLAY_START_MS, verified_trade_archive

    archive = verified_trade_archive(tmp_path / "data")
    scan = archive.scan_page

    def changed(**kwargs):
        page = scan(**kwargs)
        if kwargs["after"] is None:
            return page
        assert isinstance(page, raw._ReplayColumnPage)
        part = page.parts[0]
        arrays = dict(part.arrays)
        arrays["agg_trade_id"] = arrays["agg_trade_id"] + jump
        return replace(page, parts=(replace(part, arrays=arrays), *page.parts[1:]))

    monkeypatch.setattr(archive, "scan_page", changed)
    with pytest.raises(RuntimeError, match="aggregate-ID gap|not strictly ordered"):
        archive.freeze_dataset(exchange="binance", market_type="futures", symbol="BTCUSDT",
                               start_time_ms=TRADE_REPLAY_START_MS, end_time_ms=TRADE_REPLAY_START_MS + 239999,
                               page_rows=1)


def test_each_validation_rechecks_files_and_binds_the_parsed_sidecar(tmp_path, monkeypatch):
    from pathlib import Path
    from app.data_engine.storage import raw_trade_archive as raw
    from tests.fixtures.replay.trade_service_fakes import TRADE_REPLAY_START_MS, verified_trade_archive

    archive = verified_trade_archive(tmp_path / "data")
    args = dict(exchange="binance", market_type="futures", symbol="BTCUSDT",
                start_time_ms=TRADE_REPLAY_START_MS, end_time_ms=TRADE_REPLAY_START_MS + 239999)
    ref = archive.freeze_dataset(**args)
    first = archive.root / ref.objects[0].object_id
    sidecar = raw._manifest_path(first)
    reads = []
    old_open = Path.open

    def track(path, *a, **kw):
        if path == first or path == sidecar:
            reads.append(path)
        return old_open(path, *a, **kw)

    with monkeypatch.context() as scope:
        scope.setattr(Path, "open", track)
        archive.validate_dataset(ref)
        assert reads.count(first) == reads.count(sidecar) == 1
    content = sidecar.read_bytes()
    sidecar.write_bytes(content + b" ")
    with pytest.raises(RuntimeError, match="manifest checksum changed"):
        archive.validate_dataset(ref)
    sidecar.write_bytes(content)
    archive.validate_dataset(ref)
    payload = first.read_bytes()
    first.write_bytes(bytes([payload[0] ^ 1]) + payload[1:])
    with pytest.raises(RuntimeError, match="Parquet checksum changed"):
        archive.pin_dataset(ref)


@pytest.mark.parametrize("remote", [False, True])
def test_revealed_slices_reuse_only_identical_live_pages_and_never_the_future(tmp_path, monkeypatch, remote):
    import gc
    import weakref

    from app.data_engine.storage.raw_trade_archive import _ReplayTradeColumns
    from app.replay.remote_trade_archive import RemoteRawAggTradeArchive
    from app.replay.sources.trade_reader import ResidentTradePages

    rows = [dict(make_trade_row(i, trade_time_ms=START_MS + i // 3),
                 first_trade_id=2**54 + i, last_trade_id=2**54 + i + 1,
                 quantity=1e-9, quote_quantity=1.2345678901234567) for i in range(3072)]
    reader = _parquet_page_reader(tmp_path, rows, page_rows=2048)
    archive, dataset = reader.archive, reader.dataset_ref
    reference = reader.read_page().trades
    monkeypatch.setattr(archive, "validate_dataset", lambda ref: None)
    if remote:
        archive = object.__new__(RemoteRawAggTradeArchive)
        archive.cache = reader.archive
    pool = ResidentTradePages()
    source = PagedReplayTradeReader(archive, dataset, page_rows=2048, publish_pages=pool)
    chart = PagedReplayTradeReader(archive, dataset, page_rows=1024, display_pages=pool)
    query = dict(after_sequence=17, revealed_sequence=1901, limit=1024)

    def no_rows(*args):
        pytest.fail("the chart rebuilt row mappings for a contiguous frozen slice")

    with monkeypatch.context() as patch:
        patch.setattr(_ReplayTradeColumns, "rows", no_rows)
        cold = chart.read_sequence_page(**query)
        page = source.read_page(_pack_threshold=1)
    assert cold.trades == reference[17:1041] and cold.has_more
    original = archive.scan_page
    scans = []

    def count(**kwargs):
        scans.append(kwargs["end_agg_trade_id"])
        return original(**kwargs)

    monkeypatch.setattr(archive, "scan_page", count)
    assert chart.read_sequence_page(**query) == cold
    tail = chart.read_sequence_page(after_sequence=1041, revealed_sequence=1901, limit=1024)
    assert tail.trades == reference[1041:1901] and not tail.has_more
    assert scans == []
    assert pool.lookup(object(), dataset, 117, 1024) is None
    altered = replace(dataset, objects=(replace(dataset.objects[0], parquet_sha256="b" * 64),))
    assert altered != dataset
    assert pool.lookup(archive, altered, 117, 1024) is None
    assert pool.lookup(archive, dataset, 100 + 2047, 2) is None
    assert chart.read_sequence_page(after_sequence=2047, revealed_sequence=2050, limit=3).next_sequence == 2050
    assert len(scans) == 1
    ref = weakref.ref(page.trades)
    del page
    gc.collect()
    assert ref() is None
    assert chart.read_sequence_page(**query) == cold
    assert scans[-1] == reference[1040].agg_trade_id and len(scans) == 2
