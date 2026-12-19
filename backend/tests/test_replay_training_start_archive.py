"""Training start archive work: planning reuse, one hash per freeze, pins (#922)."""

from __future__ import annotations

import logging
import os
import shutil
import threading
import time
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path

import pytest

from app.data_engine.storage import raw_trade_archive as raw
from app.data_engine.storage.raw_trade_archive import (
    ParquetRawAggTradeArchive,
    VerifiedRawAggTradeDay,
)
from app.replay.errors import ReplayDomainError, ReplayErrorCode
from app.replay.remote_trade_archive import (
    RemoteRawAggTradeArchive,
    publish_remote_agg_trade_index,
)
from app.replay.sources.trade_reader import PagedReplayTradeReader
from tests.fixtures.replay.trade_fakes import FakeRawAggTradeArchive, make_trade_dataset, make_trade_row
from tests.fixtures.replay.trade_service_fakes import (
    INTERVAL_MS,
    TRADE_REPLAY_START_MS,
    verified_trade_archive,
)

IDENTITY = {"exchange": "binance", "market_type": "futures", "symbol": "BTCUSDT"}
DAYS = ("2026-06-01", "2026-06-02")


def _day_ms(day: str) -> int:
    return int(datetime.fromisoformat(day).replace(tzinfo=timezone.utc).timestamp() * 1_000)


def _import_day(archive, day: str, first_id: int, *, count: int = 7, symbol: str = "BTCUSDT") -> None:
    start = _day_ms(day)
    rows = []
    for index in range(count):
        timestamp = start + index * INTERVAL_MS + 1_000
        rows.append({
            "exchange": "binance", "market_type": "futures", "symbol": symbol,
            "agg_trade_id": first_id + index,
            "first_trade_id": 10_000 + first_id + index, "last_trade_id": 10_000 + first_id + index,
            "price": 100 + index, "quantity": 1, "quote_quantity": 100 + index,
            "trade_time_ms": timestamp, "event_time_ms": timestamp, "received_at_ms": timestamp,
            "is_buyer_maker": index % 2 == 0, "source": "binance_public",
        })
    archive.import_verified_day(rows, VerifiedRawAggTradeDay(
        exchange="binance", market_type="futures", symbol=symbol, date=day,
        source_url=(
            "https://data.binance.vision/data/futures/um/daily/aggTrades/"
            f"{symbol}/{symbol}-aggTrades-{day}.zip"
        ),
        source_file=f"{symbol}-aggTrades-{day}.zip",
        source_checksum_sha256=sha256(f"{symbol}-{day}".encode()).hexdigest(),
        row_count=count,
        first_agg_trade_id=first_id,
        last_agg_trade_id=first_id + count - 1,
        first_trade_time_ms=int(rows[0]["trade_time_ms"]),
        last_trade_time_ms=int(rows[-1]["trade_time_ms"]),
    ))


def _archive(root: Path) -> ParquetRawAggTradeArchive:
    archive = ParquetRawAggTradeArchive(
        root, max_rows_per_file=3, max_scan_rows=10_000, max_physical_scan_rows=10_000,
    )
    _import_day(archive, DAYS[0], 1_000)
    _import_day(archive, DAYS[1], 1_007)
    return archive


@pytest.fixture
def archive(tmp_path):
    return _archive(tmp_path / "archive")


def _partition(archive, day: str, symbol: str = "BTCUSDT") -> Path:
    return archive.root / f"exchange=binance/market_type=futures/symbol={symbol}/date={day}"


def _restore_in_place(path: Path) -> None:
    """Flip one byte in place and set the old modification time back, as some restores do."""
    before = os.stat(path)
    content = bytearray(path.read_bytes())
    content[len(content) // 2] ^= 0x01
    while True:
        with open(path, "r+b") as handle:
            handle.write(bytes(content))
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        # Coarse file system clocks can repeat the old change time.
        if os.stat(path).st_ctime_ns != before.st_ctime_ns:
            break
        time.sleep(0.01)
    assert os.stat(path).st_mtime_ns == before.st_mtime_ns and os.stat(path).st_size == before.st_size


IN_PLACE = pytest.param(
    "restored", marks=pytest.mark.skipif(os.name == "nt", reason="st_ctime is the creation time on Windows"),
)


def _plan(archive):
    return archive.list_selection_windows(**IDENTITY, verify_parquet=False)


def _full(archive):
    return archive.list_selection_windows(**IDENTITY)


def _count_object_checks(archive, monkeypatch) -> list[tuple[str, bool]]:
    checks: list[tuple[str, bool]] = []
    validate = archive._validate_verified_receipt_objects

    def counted(partition, receipt, **kwargs):
        checks.append((partition.name, kwargs.get("verify_parquet", True)))
        return validate(partition, receipt, **kwargs)

    monkeypatch.setattr(archive, "_validate_verified_receipt_objects", counted)
    return checks


def test_planning_reuses_a_day_until_one_of_its_files_changes(archive, monkeypatch):
    checks = _count_object_checks(archive, monkeypatch)
    full = _full(archive)
    assert [(item.start_time_ms, item.partition_count) for item in full] == [(_day_ms(DAYS[0]), 2)]
    checks.clear()
    assert _plan(archive) == full
    assert sorted(checks) == [("date=2026-06-01", False), ("date=2026-06-02", False)]
    checks.clear()
    assert _plan(archive) == full
    assert checks == []

    # A sidecar written again with the same bytes is a new file.
    sidecar = next(_partition(archive, DAYS[1]).glob("*.manifest.json"))
    content = sidecar.read_bytes()
    sidecar.unlink()
    sidecar.write_bytes(content)
    assert _plan(archive) == full
    assert checks == [("date=2026-06-02", False)]


@pytest.mark.parametrize("change", ["body", "sidecar", IN_PLACE, "quarantine", "retire", "link", "receipt"])
def test_planning_drops_a_changed_day_it_had_reused(archive, tmp_path, change):
    assert _plan(archive) == _full(archive)
    partition = _partition(archive, DAYS[1])
    if change == "body":
        next(partition.glob("*.parquet")).unlink()
    elif change == "sidecar":
        sidecar = next(partition.glob("*.manifest.json"))
        sidecar.write_bytes(sidecar.read_bytes() + b" ")
    elif change == "restored":
        _restore_in_place(next(partition.glob("*.manifest.json")))
    elif change == "quarantine":
        (partition / "_verified_import_conflict.json").write_text("{}", encoding="utf-8")
    elif change == "retire":
        partition.rename(partition.with_name(f".retired-{partition.name}"))
    elif change == "link":
        # The same files behind a link outside the archive root.
        outside = tmp_path / "outside"
        shutil.move(partition, outside)
        partition.symlink_to(outside, target_is_directory=True)
    else:
        (partition / "_verified_import.json").write_text("{", encoding="utf-8")
    windows = _plan(archive)
    assert windows == _full(archive)
    assert [(item.start_time_ms, item.partition_count) for item in windows] == [(_day_ms(DAYS[0]), 1)]


def test_planning_follows_a_linked_sidecar_to_its_file(archive, tmp_path):
    sidecar = next(_partition(archive, DAYS[1]).glob("*.manifest.json"))
    target = tmp_path / "sidecar.json"
    target.write_bytes(sidecar.read_bytes())
    sidecar.unlink()
    sidecar.symlink_to(target)
    assert _plan(archive) == _full(archive)
    assert _plan(archive) == _full(archive)
    target.unlink()
    windows = _plan(archive)
    assert windows == _full(archive)
    assert [(item.start_time_ms, item.partition_count) for item in windows] == [(_day_ms(DAYS[0]), 1)]


def test_planning_keeps_no_failed_check(archive, monkeypatch):
    validate = archive._validate_verified_receipt_objects
    calls = []
    failures = [RuntimeError("transient read failure")]

    def fails_once(partition, receipt, **kwargs):
        calls.append(partition.name)
        if failures:
            raise failures.pop()
        return validate(partition, receipt, **kwargs)

    monkeypatch.setattr(archive, "_validate_verified_receipt_objects", fails_once)
    assert [(item.start_time_ms, item.partition_count) for item in _plan(archive)] == [
        (_day_ms(DAYS[1]), 1),
    ]
    calls.clear()
    assert [(item.start_time_ms, item.partition_count) for item in _plan(archive)] == [
        (_day_ms(DAYS[0]), 2),
    ]
    assert calls == ["date=2026-06-01"]


def test_day_check_without_bodies_leaves_the_hash_to_the_freeze(archive):
    body = next(_partition(archive, DAYS[1]).glob("*.parquet"))
    content = bytearray(body.read_bytes())
    content[len(content) // 2] ^= 0xFF
    body.write_bytes(bytes(content))
    assert archive.has_verified_day(**IDENTITY, day=DAYS[1], verify_parquet=False)
    with pytest.raises(RuntimeError, match="checksum"):
        archive.has_verified_day(**IDENTITY, day=DAYS[1])
    assert archive.has_verified_day(**IDENTITY, day=DAYS[1], allow_repair=True) is False
    with pytest.raises(RuntimeError, match="checksum"):
        archive.freeze_dataset(
            **IDENTITY, start_time_ms=_day_ms(DAYS[1]), end_time_ms=_day_ms(DAYS[1]) + 86_399_999,
        )
    # Quarantine and retirement are checked before any reuse.
    (_partition(archive, DAYS[0]) / "_verified_import_conflict.json").write_text("{}", encoding="utf-8")
    with pytest.raises(RuntimeError, match="quarantined"):
        archive.has_verified_day(**IDENTITY, day=DAYS[0], verify_parquet=False)


def test_identity_listing_reads_one_good_receipt_per_directory(archive, monkeypatch):
    _import_day(archive, DAYS[0], 5_000, symbol="ETHUSDT")
    _import_day(archive, DAYS[1], 5_007, symbol="ETHUSDT")
    # A broken first day does not hide the identity of the days after it.
    (_partition(archive, DAYS[0], "ETHUSDT") / "_verified_import.json").write_text("{", encoding="utf-8")
    reads = []
    read = ParquetRawAggTradeArchive._read_verified_receipt

    def counted(path):
        reads.append(path.parent.name)
        return read(path)

    monkeypatch.setattr(ParquetRawAggTradeArchive, "_read_verified_receipt", staticmethod(counted))
    # Directory listing order differs between file systems; fix it here.
    listed = raw._child_directories
    monkeypatch.setattr(raw, "_child_directories",
                        lambda parent, prefix, *, ordered=True: listed(parent, prefix, ordered=True))
    expected = [dict(IDENTITY), {**IDENTITY, "symbol": "ETHUSDT"}]
    assert archive.list_selection_candidates() == expected
    # BTC stops at its first day; ETH reads its broken day and the next one.
    assert reads == ["date=2026-06-01", "date=2026-06-01", "date=2026-06-02"]
    assert archive.list_verified_identities() == expected
    assert archive.has_verified_identity()


def test_directory_listing_selects_what_the_receipt_glob_selected(tmp_path):
    root = tmp_path / "symbol=BTCUSDT"
    for name in ("date=2026-06-02", "date=2026-06-01", "other", ".retired-date=2026-05-31"):
        (root / name).mkdir(parents=True)
    (root / "date=2026-06-03").write_text("not a directory", encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "date=2026-06-04").symlink_to(outside, target_is_directory=True)
    (root / "date=2026-06-05").symlink_to(tmp_path / "missing", target_is_directory=True)
    for day in ("2026-06-01", "2026-06-02", "2026-06-04"):
        (root / f"date={day}" / "_verified_import.json").write_text("{}", encoding="utf-8")
    globbed = [path.parent.name for path in sorted(root.glob("date=*/_verified_import.json"))]
    assert globbed == ["date=2026-06-01", "date=2026-06-02", "date=2026-06-04"]
    assert raw._child_directories(root, "date=") == ["date=2026-06-01", "date=2026-06-02", "date=2026-06-04"]
    assert raw._child_directories(tmp_path / "missing", "date=") == []


def test_name_match_is_the_python_312_glob_match():
    import pathlib
    compile_pattern = getattr(pathlib, "_compile_pattern", None)
    if compile_pattern is None:
        pytest.skip("compares with Python 3.12's pathlib internals")
    sensitive = os.path.normcase("Aa") == "Aa"
    names = ("date=2026-06-01", "DATE=2026-06-01", "date=", "xdate=1", "date=\n", "_verified_import.json",
             "_VERIFIED_IMPORT.JSON", "_verified_import.jsonx", "x_verified_import.json")
    for pattern in ("exchange=*", "date=*", "_verified_import.json"):
        for name in names:
            assert bool(raw._glob_part(pattern)(name)) == bool(compile_pattern(pattern, sensitive)(name))


def test_identity_discovery_stops_before_checking_later_entries(archive, monkeypatch):
    # The receipt glob checked each entry's type as it reached it, so the
    # first usable day ends the availability check without touching the rest.
    for day in ("2026-06-03", "2026-06-04"):
        _import_day(archive, day, 1_000 + 7 * int(day[-1]))
    symbol = _partition(archive, DAYS[0]).parent
    order = sorted(entry.name for entry in os.scandir(symbol))
    checked = []
    real_scandir = os.scandir

    class Entry:
        def __init__(self, entry):
            self._entry, self.name = entry, entry.name

        def is_dir(self):
            checked.append(self.name)
            return self._entry.is_dir()

    class Listing:
        def __init__(self, path):
            self._listing = real_scandir(path)
            self._listed = path

        def __enter__(self):
            entries = list(self._listing)
            if os.fspath(self._listed) == str(symbol):
                entries.sort(key=lambda entry: order.index(entry.name))
            return iter(Entry(entry) for entry in entries)

        def __exit__(self, *exc):
            self._listing.close()

    monkeypatch.setattr(raw.os, "scandir", Listing)
    assert archive.has_verified_identity()
    assert [name for name in checked if name.startswith("date=")] == ["date=2026-06-01"]


def test_planning_stamps_the_parent_directories_once_per_walk(archive, tmp_path, monkeypatch):
    _import_day(archive, "2026-06-03", 1_014)
    assert _plan(archive) == _full(archive)
    stamps = []
    parents = raw._planning_parent_stamps

    def counted(identity_root):
        stamps.append(identity_root.name)
        return parents(identity_root)

    monkeypatch.setattr(raw, "_planning_parent_stamps", counted)
    checks = _count_object_checks(archive, monkeypatch)
    planned = _plan(archive)
    # Once before the first receipt and once after the walk, not once per day.
    assert stamps == ["symbol=BTCUSDT"] * 2 and checks == []
    assert planned == _full(archive)
    # The walk still stamps them: a parent swapped for a link rechecks every day.
    symbol = _partition(archive, DAYS[0]).parent
    moved = tmp_path / "moved"
    shutil.move(symbol, moved)
    symbol.symlink_to(moved, target_is_directory=True)
    checks.clear()
    windows = _plan(archive)
    assert sorted(checks) == [("date=2026-06-01", False), ("date=2026-06-02", False), ("date=2026-06-03", False)]
    assert windows == _full(archive)


def test_planning_walks_again_when_a_parent_moves_during_the_walk(archive, tmp_path, monkeypatch):
    _import_day(archive, "2026-06-03", 1_014)
    assert _plan(archive) == _full(archive)
    symbol = _partition(archive, DAYS[0]).parent
    planned = archive._planned_receipt
    moved = []

    def move_during_walk(partition, *args, **kwargs):
        if partition.name == "date=2026-06-02" and not moved:
            # The same days behind a link: every later file stamp is unchanged.
            shutil.move(symbol, tmp_path / "moved")
            symbol.symlink_to(tmp_path / "moved", target_is_directory=True)
            moved.append(partition.name)
        return planned(partition, *args, **kwargs)

    monkeypatch.setattr(archive, "_planned_receipt", move_during_walk)
    checks = _count_object_checks(archive, monkeypatch)
    windows = _plan(archive)
    # The walk ran again with per-day stamps, so no day kept the old parents.
    assert moved and sorted(checks) == [
        ("date=2026-06-01", False), ("date=2026-06-02", False), ("date=2026-06-03", False),
    ]
    # Days behind a link out of the archive root fail, as in the full check,
    # including the day compared before the move.
    assert windows == _full(archive) == ()
    assert archive._planned_receipts[str(symbol)] == {}


def test_a_day_checked_during_a_walk_keeps_the_parents_it_was_read_through(archive, tmp_path, monkeypatch):
    # The symbol directory starts as a link out of the archive root, so its days fail.
    symbol = _partition(archive, DAYS[0]).parent
    outside = tmp_path / "outside"
    shutil.move(symbol, outside)
    symbol.symlink_to(outside, target_is_directory=True)
    assert _plan(archive) == ()
    planned = archive._planned_receipt
    swapped = []

    def swap_during_walk(partition, *args, **kwargs):
        if partition.name == f"date={DAYS[1]}" and not swapped:
            # A restore moves the link aside and the real directory in for
            # this day's check...
            aside = symbol.with_name("symbol=aside")
            symbol.rename(aside)
            outside.rename(symbol)
            try:
                return planned(partition, *args, **kwargs)
            finally:
                # ...and the same link (same inode) back before the walk ends.
                symbol.rename(outside)
                aside.rename(symbol)
                swapped.append(partition.name)
        return planned(partition, *args, **kwargs)

    monkeypatch.setattr(archive, "_planned_receipt", swap_during_walk)
    _plan(archive)
    assert swapped
    monkeypatch.undo()
    # The day checked through the real directory was stamped with it, so the
    # link makes the next walk check it again, and it fails as before.
    assert _plan(archive) == _full(archive) == ()


def test_planning_lists_a_receipt_only_under_the_name_the_glob_matched(archive):
    receipt = _partition(archive, DAYS[1]) / "_verified_import.json"
    renamed = receipt.with_name("_VERIFIED_IMPORT.JSON")
    receipt.rename(renamed)
    # Python 3.12's glob matched the name in the day's listing, ignoring case
    # only where the platform's paths do, whatever the volume does.
    days = 1 if os.path.normcase("Aa") == "Aa" else 2
    windows = _plan(archive)
    assert windows == _full(archive)
    assert sum(item.partition_count for item in windows) == days
    assert [item["symbol"] for item in archive.list_selection_candidates()] == ["BTCUSDT"]


def test_planning_still_raises_when_the_quarantine_check_fails(archive, monkeypatch):
    conflict = str(_partition(archive, DAYS[1]) / "_verified_import_conflict.json")
    stat = os.stat

    def denied(path, *args, **kwargs):
        if os.fspath(path) == conflict:
            raise PermissionError(13, "denied", conflict)
        return stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", denied)
    with pytest.raises(PermissionError):
        _plan(archive)


@pytest.mark.parametrize("level", ["archive", "symbol"])
def test_planning_still_raises_when_the_walk_root_cannot_be_checked(archive, monkeypatch, level):
    root = archive.root if level == "archive" else _partition(archive, DAYS[0]).parent
    stat = os.stat

    def denied(path, *args, **kwargs):
        if os.fspath(path) == str(root):
            raise PermissionError(13, "denied", str(root))
        return stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", denied)
    # Python 3.12's receipt glob raised here too, rather than reporting no history.
    with pytest.raises(PermissionError):
        if level == "archive":
            archive.list_selection_candidates()
        else:
            _plan(archive)


@pytest.mark.parametrize("value", [
    "2026-06-01", "2024-02-29", "0001-01-01", "9999-12-31", "2026-02-30", "2025-02-29", "0000-01-01",
    "2026-6-01", "2026-06-1", "20260601", "2026-W22-1", "2026-06-01 ", " 2026-06-01", "2026-13-01",
    "２０２６-06-01", "2026-06-01T00:00", "",
])
def test_date_fast_path_keeps_every_verdict(value):
    def before(text):
        try:
            parsed = datetime.strptime(text, "%Y-%m-%d").date()
        except ValueError:
            return "must use YYYY-MM-DD"
        return None if parsed.isoformat() == text else "must use canonical YYYY-MM-DD"

    expected = before(value)
    if expected is None:
        raw._validate_utc_date(value)
        assert raw._utc_day_start_ms(value) == int(
            datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp() * 1_000)
    else:
        with pytest.raises(ValueError, match=f"^archive date {expected}$"):
            raw._validate_utc_date(value)


def test_object_paths_follow_a_moved_root_link(tmp_path):
    real = tmp_path / "real"
    _archive(real)
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)
    archive = ParquetRawAggTradeArchive(link, max_scan_rows=10_000, max_physical_scan_rows=10_000)
    ref = archive.freeze_dataset(
        **IDENTITY, start_time_ms=_day_ms(DAYS[0]), end_time_ms=_day_ms(DAYS[1]) + 86_399_999,
    )
    copy = tmp_path / "copy"
    shutil.copytree(real, copy, symlinks=True)
    link.unlink()
    link.symlink_to(copy, target_is_directory=True)
    archive.validate_dataset(ref)
    assert archive._resolve_object_path(ref.objects[0].object_id).is_relative_to(copy.resolve())
    with pytest.raises(RuntimeError, match="escaped archive root"):
        archive._resolve_object_path(f"../real/{ref.objects[0].object_id}")


def _old_freeze_paging(monkeypatch):
    # Every page at the plain size and the archive's batch size.
    monkeypatch.setattr(raw, "_freeze_page_rows", lambda *_args: None)


@pytest.mark.parametrize("page_rows", [1, 2, 3, 4, 50_000])
@pytest.mark.parametrize("start_minute,end_minute", [(0, 2 * 1_440 - 1), (1, 1_440 + 4), (2, 5)])
def test_freeze_reference_does_not_depend_on_scan_paging(archive, monkeypatch, page_rows, start_minute, end_minute):
    request = dict(
        **IDENTITY,
        start_time_ms=_day_ms(DAYS[0]) + start_minute * INTERVAL_MS,
        end_time_ms=_day_ms(DAYS[0]) + end_minute * INTERVAL_MS + 59_999,
    )
    with monkeypatch.context() as old:
        _old_freeze_paging(old)
        expected = archive.freeze_dataset(**request, page_rows=page_rows)
    pages = []
    scan = archive.scan_page

    def observed(**kwargs):
        page = scan(**kwargs)
        pages.append(page.count if isinstance(page, raw._ReplayColumnPage) else len(page.rows))
        return page

    monkeypatch.setattr(archive, "scan_page", observed)
    assert archive.freeze_dataset(**request, page_rows=page_rows) == expected
    assert sum(pages) == expected.row_count


def _uneven_archive(root: Path) -> ParquetRawAggTradeArchive:
    # Objects of 9, 8, 1 and 10 rows over three days.
    first_id = 1_000
    for day, count, per_file in (("2026-06-01", 17, 9), ("2026-06-02", 1, 1), ("2026-06-03", 10, 10)):
        _import_day(ParquetRawAggTradeArchive(root, max_rows_per_file=per_file), day, first_id, count=count)
        first_id += count
    return ParquetRawAggTradeArchive(root, max_scan_rows=10_000, max_physical_scan_rows=10_000)


@pytest.mark.parametrize("layout", ["even", "uneven"])
def test_longer_freeze_pages_never_fail_where_plain_pages_fit(archive, tmp_path, monkeypatch, layout):
    if layout == "uneven":
        archive = _uneven_archive(tmp_path / "uneven")
        last_day, rows = "2026-06-03", 28
    else:
        last_day, rows = DAYS[1], 14

    def freeze(request, page_rows, old):
        rejections = archive.diagnostics()["scan_limit_rejections"]
        with monkeypatch.context() as patch:
            if old:
                _old_freeze_paging(patch)
            try:
                outcome = archive.freeze_dataset(**request, page_rows=page_rows)
            except raw.RawAggTradeScanLimitError:
                outcome = "limit"
        return outcome, archive.diagnostics()["scan_limit_rejections"] - rejections

    checked = 0
    # A window that starts late in an object decodes that object's prefix on
    # its first page, and later pages start inside objects.
    for start_minute in (0, 1, 2, 8):
        request = dict(
            **IDENTITY,
            start_time_ms=_day_ms(DAYS[0]) + start_minute * INTERVAL_MS,
            end_time_ms=_day_ms(last_day) + 86_399_999,
        )
        for page_rows in (1, 2, 3, 5):
            fits = False
            # Any budget above the archive's rows fits every page.
            for budget in range(1, rows + 2):
                monkeypatch.setattr(archive, "max_physical_scan_rows", budget)
                expected = freeze(request, page_rows, old=True)
                if expected[0] == "limit":
                    assert not fits, (start_minute, page_rows, budget)
                    continue
                fits = True
                # Where the plain pages fit, the freeze succeeds without a rejection.
                assert freeze(request, page_rows, old=False) == expected, (start_minute, page_rows, budget)
                checked += 1
    assert checked


def test_freeze_and_pin_hash_each_body_once(archive, monkeypatch):
    hashed = []
    file_sha256 = raw._file_sha256

    def counted(path):
        hashed.append(path.name)
        return file_sha256(path)

    monkeypatch.setattr(raw, "_file_sha256", counted)
    ref = archive.freeze_dataset(
        **IDENTITY, start_time_ms=_day_ms(DAYS[0]), end_time_ms=_day_ms(DAYS[1]) + 86_399_999,
    )
    names = [item.object_id.rsplit("/", 1)[-1] for item in ref.objects]
    assert len(names) == 6
    # Discovery hashes under the leases; the final freeze check does not repeat
    # it. Sidecars are hashed from their parsed bytes.
    assert sorted(hashed) == sorted(names)
    hashed.clear()
    archive.release_dataset(archive.pin_dataset(ref))
    assert sorted(hashed) == sorted(names)


def test_freeze_still_checks_sidecars_and_quarantine_after_the_scan(archive, monkeypatch):
    request = dict(**IDENTITY, start_time_ms=_day_ms(DAYS[0]), end_time_ms=_day_ms(DAYS[0]) + 86_399_999)
    partition = _partition(archive, DAYS[0])
    scan = archive.scan_page
    for change, message in (("sidecar", "manifest checksum changed"), ("quarantine", "quarantined")):
        sidecar = next(partition.glob("*.manifest.json"))
        original = sidecar.read_bytes()

        def changed(**kwargs):
            page = scan(**kwargs)
            if change == "sidecar":
                sidecar.write_bytes(original + b" ")
            else:
                (partition / "_verified_import_conflict.json").write_text("{}", encoding="utf-8")
            return page

        monkeypatch.setattr(archive, "scan_page", changed)
        with pytest.raises(RuntimeError, match=message):
            archive.freeze_dataset(**request)
        sidecar.write_bytes(original)


def test_reader_trusts_only_a_live_pin_of_its_reference(archive, monkeypatch):
    whole = archive.freeze_dataset(
        **IDENTITY, start_time_ms=_day_ms(DAYS[0]), end_time_ms=_day_ms(DAYS[1]) + 86_399_999,
    )
    first_day = archive.freeze_dataset(
        **IDENTITY, start_time_ms=_day_ms(DAYS[0]), end_time_ms=_day_ms(DAYS[0]) + 86_399_999,
    )
    validated, hashed = [], []
    validate = archive.validate_dataset
    file_sha256 = raw._file_sha256

    def counted(dataset_ref):
        validated.append(dataset_ref)
        return validate(dataset_ref)

    def counted_hash(path):
        hashed.append(path.name)
        return file_sha256(path)

    monkeypatch.setattr(archive, "validate_dataset", counted)
    monkeypatch.setattr(raw, "_file_sha256", counted_hash)
    token = archive.pin_dataset(whole)
    assert validated == [whole]
    assert archive.validate_pinned_dataset(token, first_day) is False
    validated.clear()
    hashed.clear()
    pinned = PagedReplayTradeReader(archive, whole, page_rows=4, pin_token=token)
    # The pin hashed the bodies; the reader checks the rest without them.
    assert validated == []
    assert not [name for name in hashed if name.endswith(".parquet")]
    assert [trade.agg_trade_id for trade in pinned.read_page(None).trades] == [1_000, 1_001, 1_002, 1_003]
    PagedReplayTradeReader(archive, first_day, page_rows=4, pin_token=token)
    PagedReplayTradeReader(archive, whole, page_rows=4)
    PagedReplayTradeReader(archive, whole, page_rows=4, pin_token="unknown")
    assert validated == [first_day, whole, whole]
    validated.clear()
    archive.release_dataset(token)
    assert archive.validate_pinned_dataset(token, whole) is False
    PagedReplayTradeReader(archive, whole, page_rows=4, pin_token=token)
    assert validated == [whole]


@pytest.mark.parametrize("change", ["quarantine", "sidecar", "missing body", "replaced body", IN_PLACE])
def test_reader_on_a_live_pin_still_checks_quarantine_and_files(archive, monkeypatch, change):
    ref = archive.freeze_dataset(
        **IDENTITY, start_time_ms=_day_ms(DAYS[0]), end_time_ms=_day_ms(DAYS[1]) + 86_399_999,
    )
    token = archive.pin_dataset(ref)
    partition = _partition(archive, DAYS[1])
    body = next(partition.glob("*.parquet"))
    if change == "quarantine":
        # A conflicting import quarantines a day while a replay holds its pin.
        (partition / "_verified_import_conflict.json").write_text("{}", encoding="utf-8")
    elif change == "sidecar":
        sidecar = next(partition.glob("*.manifest.json"))
        sidecar.write_bytes(sidecar.read_bytes() + b" ")
    elif change == "missing body":
        body.unlink()
    elif change == "restored":
        _restore_in_place(body)
    else:
        # A sync or restore outside the app replaces a body under the pin.
        content = bytearray(body.read_bytes())
        content[len(content) // 2] ^= 0xFF
        replacement = body.with_name("replacement.tmp")
        replacement.write_bytes(bytes(content))
        os.replace(replacement, body)
    validated = []
    validate = archive.validate_dataset
    monkeypatch.setattr(archive, "validate_dataset", lambda item: (validated.append(item), validate(item)))
    with pytest.raises(ReplayDomainError) as caught:
        PagedReplayTradeReader(archive, ref, page_rows=4, pin_token=token)
    assert caught.value.code is ReplayErrorCode.DATASET_MISMATCH
    # Changed or missing bodies send the reader to the full check.
    assert validated == ([ref] if change.endswith("body") or change == "restored" else [])
    archive.release_dataset(token)


def test_reader_validates_an_archive_without_pins():
    rows = [make_trade_row(index) for index in range(3)]
    archive = FakeRawAggTradeArchive(rows)
    validated = []
    archive.validate_dataset = validated.append  # type: ignore[method-assign]
    ref = make_trade_dataset(len(rows))
    PagedReplayTradeReader(archive, ref, page_rows=2, pin_token="token")  # type: ignore[arg-type]
    assert validated == [ref]


def _remote(tmp_path):
    origin_root = tmp_path / "origin"
    verified_trade_archive(origin_root)
    publish_remote_agg_trade_index(origin_root)
    remote = RemoteRawAggTradeArchive(tmp_path / "cache", origin_root)
    request = dict(
        **IDENTITY, start_time_ms=TRADE_REPLAY_START_MS,
        end_time_ms=TRADE_REPLAY_START_MS + 4 * INTERVAL_MS - 1,
    )
    return remote, request


def test_cached_official_freeze_hashes_bodies_only_inside_the_freeze(tmp_path, monkeypatch):
    remote, request = _remote(tmp_path)
    frozen = remote.freeze_dataset(**request)
    checks = []
    has_day = remote.cache.has_verified_day

    def counted(**kwargs):
        checks.append(kwargs.get("verify_parquet", True))
        return has_day(**kwargs)

    monkeypatch.setattr(remote.cache, "has_verified_day", counted)
    hits = remote.diagnostics()["official_cache_hits"]
    assert remote.freeze_dataset(**request) == frozen
    assert checks == [False]
    assert remote.diagnostics()["official_cache_hits"] == hits + 1


def test_cached_official_freeze_failure_without_damage_is_raised_as_is(tmp_path, monkeypatch):
    remote, request = _remote(tmp_path)
    remote.freeze_dataset(**request)
    failure = raw.RawAggTradeScanLimitError("scan budget")

    def refuse(**_kwargs):
        raise failure

    def unexpected(*_args, **_kwargs):
        pytest.fail("an intact day needs no repair")

    monkeypatch.setattr(remote.cache, "freeze_dataset", refuse)
    monkeypatch.setattr(remote, "_materialize_missing_days", unexpected)
    with pytest.raises(raw.RawAggTradeScanLimitError) as caught:
        remote.freeze_dataset(**request)
    assert caught.value is failure


def test_replay_import_warmup_runs_once_and_logs_failures(monkeypatch, caplog):
    from types import SimpleNamespace

    from app.replay import import_warmup

    imported = []
    finished = threading.Event()

    def fake_import(name):
        imported.append(name)
        if name == "missing.module":
            raise ImportError("not installed")
        if name == "json":
            finished.set()

    modules = (*import_warmup._MODULES, "missing.module", "json")
    monkeypatch.setattr(import_warmup, "_started", False)
    monkeypatch.setattr(import_warmup, "_MODULES", modules)
    monkeypatch.setattr(import_warmup, "importlib", SimpleNamespace(import_module=fake_import))
    with caplog.at_level(logging.WARNING, logger=import_warmup.__name__):
        import_warmup.warm_replay_imports()
        import_warmup.warm_replay_imports()
        assert finished.wait(5)
        for thread in threading.enumerate():
            if thread.name == "replay-import-warmup":
                thread.join(5)
    assert imported == list(modules)
    assert [record.getMessage() for record in caplog.records] == [
        "Replay could not import missing.module in the background",
    ]


@pytest.mark.parametrize("case", ["browser", "no thread"])
def test_replay_import_warmup_never_fails_the_catalog_request(monkeypatch, caplog, case):
    from types import SimpleNamespace

    from app.replay import import_warmup

    started = []

    class Refused:
        def __init__(self, **_kwargs):
            pass

        def start(self):
            started.append(True)
            raise RuntimeError("can't start new thread")

    monkeypatch.setattr(import_warmup, "_started", False)
    monkeypatch.setattr(import_warmup, "threading", SimpleNamespace(Thread=Refused))
    if case == "browser":
        # Pyodide serves the replay routes without threads.
        monkeypatch.setattr(import_warmup, "_THREADS", False)
    with caplog.at_level(logging.WARNING, logger=import_warmup.__name__):
        import_warmup.warm_replay_imports()
        import_warmup.warm_replay_imports()
    if case == "browser":
        assert started == [] and not import_warmup._started and caplog.records == []
    else:
        assert started == [True]
        assert [record.getMessage() for record in caplog.records] == [
            "Replay could not start the import warm-up thread",
        ]
