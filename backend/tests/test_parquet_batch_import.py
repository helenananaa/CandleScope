"""ADR-DATA-002 D2j: a long Parquet table imports one dataset per symbol."""
from __future__ import annotations

import json
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path
from threading import Event
from zoneinfo import ZoneInfo

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.v1 import local_data
from app.data_engine.history.exchange_date_calendar import CN_A_SHARE_DAILY_CALENDAR_ID, build_cn_a_share_calendar
from app.local_data.parquet_batch import (
    ParquetBatchOptions,
    ParquetBatchStore,
    check_parquet_batch,
    import_parquet_batch,
    scan_parquet_files,
)
from app.local_data.service import LocalDatasetError, LocalDatasetService
from tests.asgi_peer import PeerASGIApp
from tests.test_local_data_api import _TRUSTED_HEADERS

DAY_MS = 86_400_000
COLUMNS = {"symbol": "symbol", "time": "date", "open": "open", "high": "high", "low": "low", "close": "close",
           "volume": "volume_shares", "quote_volume": "amount_cny"}


def _sessions(start: str, end: str) -> list[date]:
    calendar = build_cn_a_share_calendar()
    first = date.fromisoformat(start).toordinal() - date(1970, 1, 1).toordinal()
    last = date.fromisoformat(end).toordinal() - date(1970, 1, 1).toordinal()
    return [date.fromordinal(date(1970, 1, 1).toordinal() + opened // DAY_MS)
            for opened in calendar.expected_opens(first * DAY_MS, last * DAY_MS + 1, "1d")]


def _table(rows: dict[str, list[date]], *, dictionary: bool = False, bump: float = 0.0) -> pa.Table:
    symbols, dates, prices = [], [], []
    for symbol, days in rows.items():
        for index, day in enumerate(days):
            symbols.append(symbol)
            dates.append(day)
            prices.append(10.0 + index * 0.01 + bump)
    symbol_array = pa.array(symbols)
    if dictionary:
        symbol_array = symbol_array.dictionary_encode()
    return pa.table({
        "symbol": symbol_array, "date": pa.array(dates, pa.date32()),
        "open": prices, "high": [price + 0.5 for price in prices], "low": [price - 0.5 for price in prices],
        "close": [price + 0.1 for price in prices], "volume_shares": pa.array([1_000_000] * len(prices), pa.int64()),
        "amount_cny": [price * 1_000_000 for price in prices], "quality_flags": pa.array([0] * len(prices), pa.uint16()),
    })


def _write_years(root: Path, symbols: tuple[str, ...], **kwargs) -> tuple[list[str], list[Path]]:
    names, paths = [], []
    for year in ("2024", "2025"):
        days = _sessions(f"{year}-01-01", f"{year}-03-31")
        path = root / f"year={year}" / "part-000.parquet"
        path.parent.mkdir(parents=True, exist_ok=True)
        pq.write_table(_table({symbol: days for symbol in symbols}, **kwargs), path)
        names.append(f"year={year}/part-000.parquet")
        paths.append(path)
    return names, paths


def _options(**overrides) -> ParquetBatchOptions:
    values = dict(columns=COLUMNS, calendar_id=CN_A_SHARE_DAILY_CALENDAR_ID, quote_asset="CNY")
    return ParquetBatchOptions(**{**values, **overrides})


def test_a_scan_lists_symbols_and_suggests_the_columns(tmp_path: Path) -> None:
    names, paths = _write_years(tmp_path, ("sh600519", "sz000858"))
    scan = scan_parquet_files(names, paths)
    assert scan["mapping"] == COLUMNS
    assert scan["files"] == 2 and scan["rows_without_symbol"] == 0
    days = _sessions("2024-01-01", "2024-03-31") + _sessions("2025-01-01", "2025-03-31")
    assert scan["symbols"] == [
        {"symbol": symbol, "rows": len(days), "first": days[0].isoformat(), "last": days[-1].isoformat()}
        for symbol in ("SH600519", "SZ000858")
    ]
    assert scan["rows"] == 2 * len(days)


def test_each_symbol_becomes_a_dataset_and_a_rerun_revises_only_changes(tmp_path: Path) -> None:
    service = LocalDatasetService(tmp_path / "local")
    names, paths = _write_years(tmp_path / "files", ("sh600519", "sz000858"))
    first = import_parquet_batch(service, names, paths, _options())
    assert (first["created"], first["failed"], first["processed"]) == (2, 0, 2)
    manifests = {item["symbol"]: item for item in service.list_datasets()}
    assert set(manifests) == {"SH600519", "SZ000858"}
    moutai = manifests["SH600519"]
    assert moutai["calendar_id"] == CN_A_SHARE_DAILY_CALENDAR_ID
    assert moutai["instrument"] == {"base_asset": "SH600519", "quote_asset": "CNY", "volume_unit": "base_asset"}
    assert moutai["rows"] == first["rows"] // 2
    assert import_parquet_batch(service, names, paths, _options())["unchanged"] == 2
    # New prices for every symbol in a fresh table revise both datasets in place.
    names, paths = _write_years(tmp_path / "files2", ("sh600519", "sz000858"), bump=1.0)
    again = import_parquet_batch(service, names, paths, _options(symbols=("sh600519",)))
    assert (again["revised"], again["symbols"]) == (1, 1)
    after = {item["symbol"]: item for item in service.list_datasets()}
    assert len(after) == 2 and after["SH600519"]["dataset_id"] == moutai["dataset_id"]
    assert after["SH600519"]["data_epoch"] != moutai["data_epoch"]


def test_a_date_range_and_a_dictionary_symbol_column(tmp_path: Path) -> None:
    service = LocalDatasetService(tmp_path / "local")
    names, paths = _write_years(tmp_path / "files", ("sh600519", "sz000858"), dictionary=True)
    summary = import_parquet_batch(service, names, paths, _options(
        symbols=("sz000858",), start_date=date(2025, 1, 1), end_date=date(2025, 2, 28)))
    assert summary["created"] == 1
    manifest = service.list_datasets()[0]
    days = _sessions("2025-01-01", "2025-02-28")
    assert manifest["rows"] == len(days)
    assert manifest["first_open_ms"] == (days[0].toordinal() - date(1970, 1, 1).toordinal()) * DAY_MS


def test_a_symbol_that_fails_does_not_stop_the_others(tmp_path: Path) -> None:
    service = LocalDatasetService(tmp_path / "local")
    days = _sessions("2024-01-01", "2024-03-31")
    path = tmp_path / "bars.parquet"
    # sz000001 has a row on Saturday 2024-01-06, which the A-share calendar does not open.
    pq.write_table(_table({"sh600519": days, "sz000001": sorted([*days, date(2024, 1, 6)])}), path)
    summary = import_parquet_batch(service, ["bars.parquet"], [path], _options())
    assert (summary["created"], summary["failed"]) == (1, 1)
    failure = summary["failures"][0]
    assert failure["symbol"] == "SZ000001" and failure["code"] == "calendar_session_mismatch"
    assert "2024-01-06" in failure["message"] and not failure["message"].startswith("Row")


def test_files_of_another_table_and_unknown_symbols_are_refused(tmp_path: Path) -> None:
    names, paths = _write_years(tmp_path, ("sh600519",))
    other = tmp_path / "securities.parquet"
    pq.write_table(pa.table({"symbol": ["sh600519"], "board": ["main"]}), other)
    with pytest.raises(LocalDatasetError) as mismatch:
        check_parquet_batch([*names, "securities.parquet"], [*paths, other], _options())
    assert mismatch.value.code == "parquet_schema_mismatch" and "securities.parquet" in str(mismatch.value)
    with pytest.raises(LocalDatasetError) as unknown:
        check_parquet_batch(names, paths, _options(symbols=("sh600000",)))
    assert unknown.value.code == "parquet_symbols_unknown" and "SH600000" in str(unknown.value)
    with pytest.raises(LocalDatasetError, match="start date"):
        check_parquet_batch(names, paths, _options(start_date=date(2025, 2, 1), end_date=date(2025, 1, 1)))


def test_cancelling_keeps_the_symbols_already_imported(tmp_path: Path) -> None:
    service = LocalDatasetService(tmp_path / "local")
    names, paths = _write_years(tmp_path / "files", ("sh600519", "sz000858", "sh688981"))
    published: list[int] = []
    summary = import_parquet_batch(service, names, paths, _options(),
                                   report=lambda current: published.append(current["created"]),
                                   cancelled=lambda: bool(published) and published[-1] >= 1)
    assert summary["cancelled"] and (summary["processed"], summary["created"]) == (1, 1)
    assert [item["symbol"] for item in service.list_datasets()] == ["SH600519"]


def test_a_cancel_inside_a_symbol_stops_before_it_publishes(tmp_path: Path) -> None:
    service = LocalDatasetService(tmp_path / "local")
    names, paths = _write_years(tmp_path / "files", ("sh600519", "sz000858"))
    checks: list[int] = []

    def cancelled() -> bool:
        # The batch checks once before the symbol; every later check comes from inside its import.
        checks.append(1)
        return len(checks) > 1

    summary = import_parquet_batch(service, names, paths, _options(), cancelled=cancelled)
    assert summary["cancelled"] and (summary["processed"], summary["created"]) == (0, 0)
    assert service.list_datasets() == []


def test_rows_without_a_time_and_attached_contract_history_fail_their_symbol(tmp_path: Path) -> None:
    service = LocalDatasetService(tmp_path / "local")
    days = _sessions("2024-01-01", "2024-01-31")
    table = _table({"sh600519": days, "sz000858": days})
    times = table.column("date").to_pylist()
    times[0] = None
    path = tmp_path / "gaps.parquet"
    pq.write_table(table.set_column(1, "date", pa.array(times, pa.date32())), path)
    summary = import_parquet_batch(service, ["gaps.parquet"], [path], _options())
    assert (summary["created"], summary["failed"]) == (1, 1)
    assert summary["failures"][0] == {"symbol": "SH600519", "code": "parquet_time_missing",
                                      "message": "1 rows have no value in date"}
    assert summary["processed"] == 2
    # A date range does not hide the row without a time.
    ranged = import_parquet_batch(service, ["gaps.parquet"], [path], _options(
        symbols=("sh600519",), start_date=days[3], end_date=days[-1]))
    assert ranged["failures"][0]["code"] == "parquet_time_missing"
    manifest = service.list_datasets()[0]
    manifest_path = service.root / manifest["dataset_id"] / manifest["data_epoch"].removeprefix("sha256:") / "manifest.json"
    attached = {**json.loads(manifest_path.read_text()), "contract_history": {"bundle_hash": "x"}}
    manifest_path.write_text(json.dumps(attached))
    again = import_parquet_batch(service, ["gaps.parquet"], [path], _options(symbols=("sz000858",)))
    assert again["failures"][0]["code"] == "dataset_has_contract_history"


def test_timestamps_with_a_timezone_import_without_a_calendar(tmp_path: Path) -> None:
    service = LocalDatasetService(tmp_path / "local")
    start = 1_704_067_200_000
    stamps = [start + index * 3_600_000 for index in range(5)] * 2
    path = tmp_path / "hours.parquet"
    pq.write_table(pa.table({
        "ticker": ["BTCUSDT"] * 5 + ["ETHUSDT"] * 5,
        "timestamp": pa.array(stamps, pa.timestamp("ms", tz="UTC")),
        "open": [1.0] * 10, "high": [2.0] * 10, "low": [0.5] * 10, "close": [1.5] * 10,
    }), path)
    scan = scan_parquet_files(["hours.parquet"], [path])
    assert scan["mapping"]["symbol"] == "ticker" and scan["mapping"]["time"] == "timestamp"
    columns = {role: column for role, column in scan["mapping"].items() if column}
    summary = import_parquet_batch(service, ["hours.parquet"], [path],
                                   ParquetBatchOptions(columns=columns, interval="1h"))
    assert summary["created"] == 2
    manifest = next(item for item in service.list_datasets() if item["symbol"] == "ETHUSDT")
    assert (manifest["first_open_ms"], manifest["rows"], manifest.get("instrument")) == (start, 5, None)


def test_batches_expire_and_reject_non_parquet_files(tmp_path: Path) -> None:
    store = ParquetBatchStore(LocalDatasetService(tmp_path / "local"))
    batch_id = store.create()["batch_id"]
    path = store.reserve_file(batch_id)
    path.write_text("time,open\n")
    with pytest.raises(LocalDatasetError) as invalid:
        store.add_file(batch_id, "bars.csv", path)
    assert invalid.value.code == "parquet_invalid" and not path.exists()
    store._batches[batch_id].touched -= 7_200
    store.create()
    assert batch_id not in store._batches
    # An idle batch is refused on access even before another batch is created or its timer fires.
    idle = store.create()["batch_id"]
    store._batches[idle].touched -= 7_200
    with pytest.raises(LocalDatasetError) as expired:
        store.scan(idle)
    assert expired.value.code == "batch_not_found"
    # Its timer removes it without any other request.
    timed = store.create()["batch_id"]
    store._batches[timed].touched -= 7_200
    store._expire(timed)
    assert timed not in store._batches


def test_the_file_limit_holds_when_uploads_arrive_together(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.local_data import parquet_batch

    monkeypatch.setattr(parquet_batch, "MAX_BATCH_FILES", 1)
    store = ParquetBatchStore(LocalDatasetService(tmp_path / "local"))
    batch_id = store.create()["batch_id"]
    first, second = store.reserve_file(batch_id), store.reserve_file(batch_id)
    for path in (first, second):
        pq.write_table(_table({"sh600519": _sessions("2024-01-01", "2024-01-31")}), path)
    store.add_file(batch_id, "a.parquet", first)
    with pytest.raises(LocalDatasetError) as limit:
        store.add_file(batch_id, "b.parquet", second)
    assert limit.value.code == "batch_limit" and not second.exists()


def test_spellings_of_one_symbol_import_as_one_dataset(tmp_path: Path) -> None:
    service = LocalDatasetService(tmp_path / "local")
    days_2024 = _sessions("2024-01-01", "2024-03-31")
    days_2025 = _sessions("2025-01-01", "2025-03-31")
    early, late = tmp_path / "2024.parquet", tmp_path / "2025.parquet"
    pq.write_table(_table({"sh600519": days_2024}), early)
    pq.write_table(_table({" SH600519": days_2025}), late)
    names, paths = ["2024.parquet", "2025.parquet"], [early, late]
    scan = scan_parquet_files(names, paths)
    assert [(item["symbol"], item["rows"]) for item in scan["symbols"]] == [("SH600519", len(days_2024) + len(days_2025))]
    summary = import_parquet_batch(service, names, paths, _options(symbols=("sh600519",)))
    assert (summary["created"], summary["failed"]) == (1, 0)
    (manifest,) = service.list_datasets()
    assert manifest["rows"] == len(days_2024) + len(days_2025)


def test_reads_stay_within_the_row_budget(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.local_data import parquet_batch

    index = {"A": ({"a"}, 60), "B": ({"b"}, 50), "C": ({"c"}, 200), "D": ({"d"}, 10)}
    monkeypatch.setattr(parquet_batch, "MAX_ROWS_PER_READ", 100)
    assert parquet_batch._read_chunks(["A", "B", "C", "D"], index) == [["A"], ["B"], ["C"], ["D"]]
    monkeypatch.setattr(parquet_batch, "MAX_ROWS_PER_READ", 120)
    assert parquet_batch._read_chunks(["A", "B", "C", "D"], index) == [["A", "B"], ["C"], ["D"]]
    monkeypatch.setattr(parquet_batch, "SYMBOLS_PER_READ", 1)
    assert parquet_batch._read_chunks(["A", "D"], index) == [["A"], ["D"]]


def test_a_scan_survives_empty_files_and_a_bad_guess(tmp_path: Path) -> None:
    names, paths = _write_years(tmp_path, ("sh600519",))
    empty = tmp_path / "empty.parquet"
    pq.write_table(_table({"sh600519": _sessions("2024-01-01", "2024-01-31")}).slice(0, 0), empty)
    blank = tmp_path / "blank.parquet"
    table = _table({"x": _sessions("2024-01-01", "2024-01-05")})
    pq.write_table(table.set_column(0, "symbol", pa.array([None] * table.num_rows, pa.string())), blank)
    scan = scan_parquet_files([*names, "empty.parquet", "blank.parquet"], [*paths, empty, blank])
    assert [item["symbol"] for item in scan["symbols"]] == ["SH600519"]
    assert scan["rows_without_symbol"] == table.num_rows
    # A guessed symbol column of numbers leaves the choice open instead of failing the scan.
    coded = tmp_path / "coded.parquet"
    pq.write_table(pa.table({"code": [600519, 600519], "stock_id": ["sh600519"] * 2,
                             "date": pa.array([date(2024, 1, 2), date(2024, 1, 3)], pa.date32()),
                             "open": [1.0, 1.0], "high": [1.0, 1.0], "low": [1.0, 1.0], "close": [1.0, 1.0]}), coded)
    guessed = scan_parquet_files(["coded.parquet"], [coded])
    assert guessed["mapping"]["symbol"] is None and guessed["symbols"] is None
    assert "must hold text" in guessed["mapping_error"]
    chosen = scan_parquet_files(["coded.parquet"], [coded], {"symbol": "stock_id", "time": "date"})
    assert [item["symbol"] for item in chosen["symbols"]] == ["SH600519"]
    with pytest.raises(LocalDatasetError):
        scan_parquet_files(["coded.parquet"], [coded], {"symbol": "code", "time": "date"})


def test_text_times_sort_by_instant_and_zoned_previews_read_in_utc(tmp_path: Path) -> None:
    service = LocalDatasetService(tmp_path / "local")
    path = tmp_path / "text.parquet"
    # 00:00-05:00 is 05:00 UTC, an hour after 04:00Z, though its text sorts first.
    pq.write_table(pa.table({
        "symbol": ["BTCUSDT"] * 3,
        "time": ["2024-01-01T00:00:00-05:00", "2024-01-01T04:00:00Z", "2024-01-01T03:00:00Z"],
        "open": [1.0] * 3, "high": [2.0] * 3, "low": [0.5] * 3, "close": [1.5] * 3,
    }), path)
    summary = import_parquet_batch(service, ["text.parquet"], [path], ParquetBatchOptions(
        columns={"symbol": "symbol", "time": "time", "open": "open", "high": "high", "low": "low", "close": "close"},
        interval="1h", timestamp_unit="iso"))
    assert (summary["created"], summary["failed"]) == (1, 0), summary["failures"]
    assert service.list_datasets()[0]["first_open_ms"] == 1_704_078_000_000
    zoned = tmp_path / "zoned.parquet"
    pq.write_table(pa.table({
        "symbol": ["BTCUSDT"], "time": pa.array([1_704_124_800_000], pa.timestamp("ms", tz="Asia/Shanghai")),
        "open": [1.0], "high": [1.0], "low": [1.0], "close": [1.0],
    }), zoned)
    (item,) = scan_parquet_files(["zoned.parquet"], [zoned])["symbols"]
    assert item["first"] == "2024-01-01T16:00:00+00:00"
    # Text times show their first and last instants, or none when they do not parse one way.
    (text,) = scan_parquet_files(["text.parquet"], [path])["symbols"]
    assert (text["first"], text["last"]) == ("2024-01-01T03:00:00+00:00", "2024-01-01T05:00:00+00:00")
    mixed = tmp_path / "mixed.parquet"
    pq.write_table(pa.table({"symbol": ["BTCUSDT"] * 2, "time": ["2024-01-01T04:00:00", "2024-01-01T00:00:00-05:00"],
                             "open": [1.0] * 2, "high": [1.0] * 2, "low": [1.0] * 2, "close": [1.0] * 2}), mixed)
    (unordered,) = scan_parquet_files(["mixed.parquet"], [mixed])["symbols"]
    assert (unordered["first"], unordered["last"], unordered["rows"]) == (None, None, 2)


def _client(tmp_path: Path) -> TestClient:
    app = FastAPI()
    app.include_router(local_data.router, prefix="/api/v1")
    service = LocalDatasetService(tmp_path / "local-data")
    service.start()
    app.state.local_data_service = service
    return TestClient(PeerASGIApp(app, "127.0.0.1"), headers=_TRUSTED_HEADERS)


def test_the_api_uploads_scans_and_imports_a_batch(tmp_path: Path) -> None:
    client = _client(tmp_path)
    names, paths = _write_years(tmp_path / "files", ("sh600519", "sz000858"))
    assert "parquet-batch" in client.get("/api/v1/local/capabilities").json()["import_formats"]
    batch_id = client.post("/api/v1/local/imports/parquet-batches").json()["batch_id"]
    for name, path in zip(names, paths):
        added = client.post(f"/api/v1/local/imports/parquet-batches/{batch_id}/files",
                            params={"name": name}, content=path.read_bytes())
        assert added.status_code == 201, added.text
    scan = client.post(f"/api/v1/local/imports/parquet-batches/{batch_id}/scan", json={}).json()
    assert [item["symbol"] for item in scan["symbols"]] == ["SH600519", "SZ000858"]
    refused = client.post(f"/api/v1/local/imports/parquet-batches/{batch_id}/jobs",
                          json={"columns": {**scan["mapping"], "close": None}})
    assert refused.status_code == 422 and refused.json()["detail"]["code"] == "parquet_columns"
    started = client.post(f"/api/v1/local/imports/parquet-batches/{batch_id}/jobs", json={
        "columns": scan["mapping"], "symbols": ["sz000858"],
        "calendar_id": CN_A_SHARE_DAILY_CALENDAR_ID, "quote_asset": "CNY"})
    assert started.status_code == 202, started.text
    job = started.json()
    deadline = time.monotonic() + 30
    while job["status"] in {"queued", "running"} and time.monotonic() < deadline:
        time.sleep(0.05)
        job = client.get(f"/api/v1/local/imports/jobs/{job['job_id']}").json()
    assert job["status"] == "completed", job
    assert (job["kind"], job["batch"]["created"]) == ("parquet_batch_import", 1)
    # The batch stays staged for more symbols until it is discarded.
    assert client.post(f"/api/v1/local/imports/parquet-batches/{batch_id}/scan", json={}).status_code == 200
    assert client.delete(f"/api/v1/local/imports/parquet-batches/{batch_id}").status_code == 200
    assert client.post(f"/api/v1/local/imports/parquet-batches/{batch_id}/scan", json={}).status_code == 404


def test_symbols_normalize_one_way_and_reads_match_their_symbol(tmp_path: Path) -> None:
    service = LocalDatasetService(tmp_path / "local")
    days = _sessions("2024-01-01", "2024-01-31")
    path = tmp_path / "unicode.parquet"
    # Arrow and Python upper-case "ß" and "ﬃ" differently; symbols follow the importer's (Python's) rule, so
    # "ﬃ" and "FFI" are one dataset, and each symbol keeps its own rows.
    pq.write_table(_table({"ß": days[:5], "漢": days, "ﬃ": days[:3], "FFI": days[3:6]}), path)
    scan = scan_parquet_files(["unicode.parquet"], [path])
    names = {item["symbol"]: item["rows"] for item in scan["symbols"]}
    assert names == {"SS": 5, "漢": len(days), "FFI": 6}
    # Without a quote asset, so the symbols need not be ASCII asset codes.
    summary = import_parquet_batch(service, ["unicode.parquet"], [path],
                                   ParquetBatchOptions(columns=COLUMNS, interval="1d", symbols=tuple(names)))
    assert (summary["created"], summary["failed"], summary["empty"]) == (3, 0, 0), summary["failures"]
    assert {item["symbol"]: item["rows"] for item in service.list_datasets()} == names


def test_naive_and_offset_text_times_follow_the_importer(tmp_path: Path) -> None:
    service = LocalDatasetService(tmp_path / "local")
    path = tmp_path / "mixed.parquet"
    # In UTC the naive 04:00 comes before 00:00-05:00 (05:00 UTC), though its text sorts after.
    pq.write_table(pa.table({
        "symbol": ["BTCUSDT"] * 2, "time": ["2024-01-01T04:00:00", "2024-01-01T00:00:00-05:00"],
        "open": [1.0] * 2, "high": [2.0] * 2, "low": [0.5] * 2, "close": [1.5] * 2,
    }), path)
    summary = import_parquet_batch(service, ["mixed.parquet"], [path], ParquetBatchOptions(
        columns={"symbol": "symbol", "time": "time", "open": "open", "high": "high", "low": "low", "close": "close"},
        interval="1h", timestamp_unit="iso"))
    assert (summary["created"], summary["failed"]) == (1, 0), summary["failures"]
    assert service.list_datasets()[0]["first_open_ms"] == 1_704_081_600_000


def test_a_time_beyond_any_date_fails_only_its_symbol(tmp_path: Path) -> None:
    service = LocalDatasetService(tmp_path / "local")
    day_ms = [(day.toordinal() - date(1970, 1, 1).toordinal()) * DAY_MS for day in _sessions("2024-01-01", "2024-01-31")]
    path = tmp_path / "ints.parquet"
    pq.write_table(pa.table({
        "symbol": ["sh600000"] * len(day_ms) + ["sh600519"] * 2,
        "time": pa.array([*day_ms, day_ms[0], 1_000_000_000_000_000], pa.int64()),
        "open": [1.0] * (len(day_ms) + 2), "high": [1.0] * (len(day_ms) + 2),
        "low": [1.0] * (len(day_ms) + 2), "close": [1.0] * (len(day_ms) + 2),
    }), path)
    summary = import_parquet_batch(service, ["ints.parquet"], [path], _options(
        columns={"symbol": "symbol", "time": "time", "open": "open", "high": "high", "low": "low", "close": "close"},
        timestamp_unit="ms"))
    assert (summary["created"], summary["failed"]) == (1, 1)
    assert summary["failures"][0]["symbol"] == "SH600519"
    assert summary["failures"][0]["code"] == "calendar_range_unavailable"


@pytest.mark.parametrize("pause_at", ["import_csv", "_publish"])
def test_trash_after_batch_selected_a_revision_never_recreates_its_id(tmp_path, monkeypatch, pause_at):
    root = tmp_path / "local"
    service = LocalDatasetService(root)
    names, paths = _write_years(tmp_path / "files", ("sh600519",))
    import_parquet_batch(service, names, paths, _options())
    original, = service.list_datasets()
    dataset_id = original["dataset_id"]
    before = service.query(dataset_id, interval="1d", limit=500)
    names, paths = _write_years(tmp_path / "next", ("sh600519",), bump=1.0)
    reached, resume = Event(), Event()
    operation = getattr(service, pause_at)

    def pause(*args, **kwargs):
        reached.set()
        assert resume.wait(10)
        return operation(*args, **kwargs)

    monkeypatch.setattr(service, pause_at, pause)
    with ThreadPoolExecutor(max_workers=1) as worker:
        job = worker.submit(import_parquet_batch, service, names, paths, _options())
        try:
            assert reached.wait(10)
            entry = service.trash_dataset(dataset_id)
        finally:
            resume.set()
        summary = job.result(timeout=10)

    reopened = LocalDatasetService(root)
    assert reopened.list_datasets() == []
    assert summary["failed"] == 1 and summary["revised"] == 0
    assert summary["failures"][0]["code"] == "dataset_not_found"
    assert reopened.restore_trash(entry["trash_id"])["data_epoch"] == original["data_epoch"]
    assert LocalDatasetService(root).query(dataset_id, interval="1d", limit=500) == before


def _fail_library_write(service, monkeypatch, symbol):
    write = service._write_json

    def fail_library(path, payload, **kwargs):
        if path.name == "library.json" and payload["name"] == symbol:
            raise OSError("simulated library write failure")
        write(path, payload, **kwargs)

    monkeypatch.setattr(service, "_write_json", fail_library)


def test_library_write_failure_does_not_publish_failed_symbol(tmp_path, monkeypatch):
    root = tmp_path / "local"
    service = LocalDatasetService(root)
    names, paths = _write_years(tmp_path / "files", ("sh600519", "sz000858"))
    _fail_library_write(service, monkeypatch, "SH600519")
    summary = import_parquet_batch(service, names, paths, _options())
    assert (summary["created"], summary["failed"]) == (1, 1)
    assert summary["failures"][0]["symbol"] == "SH600519"
    reopened = LocalDatasetService(root)
    assert [item["symbol"] for item in reopened.list_datasets()] == ["SZ000858"]
    assert len(list(root.glob("local-*"))) == 1
    retry = import_parquet_batch(reopened, names, paths, _options())
    assert (retry["created"], retry["unchanged"], retry["failed"]) == (1, 1, 0)
    assert len(LocalDatasetService(root).list_datasets()) == 2


def test_missing_library_write_failure_preserves_existing_revision(tmp_path, monkeypatch):
    root = tmp_path / "local"
    service = LocalDatasetService(root)
    names, paths = _write_years(tmp_path / "files", ("sh600519",))
    import_parquet_batch(service, names, paths, _options())
    original, = service.list_datasets()
    dataset_id = original["dataset_id"]
    library = root / dataset_id / "library.json"
    library.unlink()  # Older datasets can use the manifest defaults.
    _fail_library_write(service, monkeypatch, "SH600519")
    names, paths = _write_years(tmp_path / "next", ("sh600519",), bump=1.0)
    summary = import_parquet_batch(service, names, paths, _options())
    assert (summary["failed"], summary["revised"]) == (1, 0)
    reopened = LocalDatasetService(root)
    assert reopened.get_manifest(dataset_id)["data_epoch"] == original["data_epoch"]
    assert len(reopened.list_revisions(dataset_id)) == 1
    assert import_parquet_batch(reopened, names, paths, _options())["revised"] == 1


def test_a_dataset_trashed_during_a_batch_stays_restorable(tmp_path: Path) -> None:
    service = LocalDatasetService(tmp_path / "local")
    names, paths = _write_years(tmp_path / "files", ("sh600519", "sz000858"))
    import_parquet_batch(service, names, paths, _options())
    later = next(item for item in service.list_datasets() if item["symbol"] == "SZ000858")
    trashed: list[str] = []

    def report(summary: dict) -> None:
        if summary["processed"] == 1 and not trashed:
            trashed.append(service.trash_dataset(later["dataset_id"])["trash_id"])

    names, paths = _write_years(tmp_path / "files2", ("sh600519", "sz000858"), bump=1.0)
    summary = import_parquet_batch(service, names, paths, _options(), report=report)
    assert (summary["revised"], summary["created"]) == (1, 1)
    fresh = next(item for item in service.list_datasets() if item["symbol"] == "SZ000858")
    assert fresh["dataset_id"] != later["dataset_id"]
    assert service.restore_trash(trashed[0])["dataset_id"] == later["dataset_id"]


def test_the_runtime_removes_batches_left_by_an_earlier_process(tmp_path: Path) -> None:
    from app.local_data.runtime import LocalDataRuntime

    runtime = LocalDataRuntime(tmp_path / "local")
    leftover = tmp_path / "local" / ".uploads" / "batch-0123"
    leftover.mkdir(parents=True)
    (leftover / "a.parquet").write_bytes(b"x")
    upload = tmp_path / "local" / ".uploads" / "keep.csv"
    upload.write_text("time\n")
    runtime.start()
    assert not leftover.exists() and upload.exists()
    runtime.shutdown()


def test_auto_integer_times_in_seconds_and_milliseconds_sort_as_read(tmp_path: Path) -> None:
    service = LocalDatasetService(tmp_path / "local")
    early, late = tmp_path / "s.parquet", tmp_path / "ms.parquet"
    frame = {"symbol": ["BTCUSDT"], "open": [1.0], "high": [1.0], "low": [1.0], "close": [1.0]}
    # 1704070800 s is an hour after 1704067200000 ms, though it is the smaller integer.
    pq.write_table(pa.table({**frame, "time": pa.array([1_704_070_800], pa.int64())}), early)
    pq.write_table(pa.table({**frame, "time": pa.array([1_704_067_200_000], pa.int64())}), late)
    summary = import_parquet_batch(service, ["s.parquet", "ms.parquet"], [early, late], ParquetBatchOptions(
        columns={"symbol": "symbol", "time": "time", "open": "open", "high": "high", "low": "low", "close": "close"},
        interval="1h"))
    assert (summary["created"], summary["failed"]) == (1, 0), summary["failures"]
    (manifest,) = service.list_datasets()
    assert (manifest["first_open_ms"], manifest["rows"]) == (1_704_067_200_000, 2)


def test_discarding_a_batch_stops_its_timer(tmp_path: Path) -> None:
    store = ParquetBatchStore(LocalDatasetService(tmp_path / "local"))
    batch_id = store.create()["batch_id"]
    timer = store._batches[batch_id].timer
    assert timer is not None and timer.is_alive()
    store.discard(batch_id)
    timer.join(1)
    assert not timer.is_alive()


def test_a_symbol_over_the_row_limit_fails_unless_a_date_range_shortens_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.local_data import parquet_batch

    service = LocalDatasetService(tmp_path / "local")
    days = _sessions("2024-01-01", "2024-03-31")
    path = tmp_path / "bars.parquet"
    pq.write_table(_table({"sh600519": days, "sz000858": days[:5]}), path)
    monkeypatch.setattr(parquet_batch, "MAX_ROWS_PER_READ", 20)
    summary = import_parquet_batch(service, ["bars.parquet"], [path], _options())
    assert (summary["created"], summary["failed"], summary["processed"]) == (1, 1, 2)
    assert summary["failures"][0]["code"] == "parquet_symbol_too_large"
    ranged = import_parquet_batch(service, ["bars.parquet"], [path], _options(
        symbols=("sh600519",), start_date=days[0], end_date=days[9]))
    assert (ranged["created"], ranged["failed"]) == (1, 0)


def test_a_scan_survives_times_no_date_can_hold_and_mixed_epoch_units(tmp_path: Path) -> None:
    far = tmp_path / "far.parquet"
    pq.write_table(pa.table({
        "symbol": ["GOOD", "FAR"], "time": pa.array([1_704_067_200_000, 400_000_000_000_000], pa.timestamp("ms", tz="UTC")),
        "open": [1.0] * 2, "high": [1.0] * 2, "low": [1.0] * 2, "close": [1.0] * 2,
    }), far)
    symbols = {item["symbol"]: item for item in scan_parquet_files(["far.parquet"], [far])["symbols"]}
    assert symbols["GOOD"]["first"] == "2024-01-01T00:00:00+00:00"
    assert (symbols["FAR"]["first"], symbols["FAR"]["rows"]) == (None, 1)
    mixed = tmp_path / "mixed-units.parquet"
    pq.write_table(pa.table({
        "symbol": ["BTCUSDT"] * 2, "time": pa.array([1_704_070_800, 1_704_067_200_000], pa.int64()),
        "open": [1.0] * 2, "high": [1.0] * 2, "low": [1.0] * 2, "close": [1.0] * 2,
    }), mixed)
    (item,) = scan_parquet_files(["mixed-units.parquet"], [mixed])["symbols"]
    assert (item["first"], item["last"], item["rows"]) == (None, None, 2)


@pytest.mark.parametrize("zone", [None, "UTC"])
def test_times_finer_than_a_millisecond_fail_their_symbol(tmp_path: Path, zone: str | None) -> None:
    service = LocalDatasetService(tmp_path / "local")
    path = tmp_path / "fine.parquet"
    pq.write_table(pa.table({
        "symbol": ["EXACT", "FINE"], "time": pa.array([1_704_067_200_000_000, 1_704_067_200_000_001], pa.timestamp("us", tz=zone)),
        "open": [1.0] * 2, "high": [1.0] * 2, "low": [1.0] * 2, "close": [1.0] * 2,
    }), path)
    summary = import_parquet_batch(service, ["fine.parquet"], [path], ParquetBatchOptions(
        columns={"symbol": "symbol", "time": "time", "open": "open", "high": "high", "low": "low", "close": "close"},
        interval="1h"))
    assert (summary["created"], summary["failed"]) == (1, 1), summary["failures"]
    assert (summary["failures"][0]["symbol"], summary["failures"][0]["code"]) == ("FINE", "parquet_time_precision")


def test_a_cancel_before_a_read_stops_the_batch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.local_data import parquet_batch

    service = LocalDatasetService(tmp_path / "local")
    path = tmp_path / "bars.parquet"
    pq.write_table(_table({"sh600519": _sessions("2024-01-01", "2024-03-31")}), path)
    # An oversized symbol is never read, so only the check before its chunk sees the cancel.
    monkeypatch.setattr(parquet_batch, "MAX_ROWS_PER_READ", 5)
    summary = import_parquet_batch(service, ["bars.parquet"], [path], _options(), cancelled=lambda: True)
    assert summary["cancelled"] and (summary["processed"], summary["failed"]) == (0, 0)


def test_dates_beyond_the_time_column_are_refused_or_open_ended(tmp_path: Path) -> None:
    path = tmp_path / "ns.parquet"
    pq.write_table(pa.table({
        "symbol": ["BTCUSDT"], "time": pa.array([1_704_067_200_000_000_000], pa.timestamp("ns", tz="UTC")),
        "open": [1.0], "high": [1.0], "low": [1.0], "close": [1.0],
    }), path)
    columns = {"symbol": "symbol", "time": "time", "open": "open", "high": "high", "low": "low", "close": "close"}
    with pytest.raises(LocalDatasetError) as outside:
        check_parquet_batch(["ns.parquet"], [path], ParquetBatchOptions(columns=columns, interval="1h", end_date=date(2500, 1, 1)))
    assert outside.value.code == "parquet_range"
    service = LocalDatasetService(tmp_path / "local")
    summary = import_parquet_batch(service, ["ns.parquet"], [path], ParquetBatchOptions(
        columns=columns, interval="1h", end_date=date.max))
    assert (summary["created"], summary["failed"]) == (1, 0), summary["failures"]


def test_exact_milliseconds_survive_a_column_without_a_zone(tmp_path: Path) -> None:
    service = LocalDatasetService(tmp_path / "local")
    # A float timestamp of this instant is one millisecond short.
    assert service._parse_time("2004-01-15T00:00:00.001", "iso", ZoneInfo("UTC"), 2) == 1_074_124_800_001
    assert service._parse_time("1969-12-31T23:59:59.999", "iso", ZoneInfo("UTC"), 2) == -1
    with pytest.raises(LocalDatasetError):
        service._parse_time("2024-01-02T00:00:00.000500Z", "iso", ZoneInfo("UTC"), 2)


def test_a_blank_text_time_fails_its_symbol(tmp_path: Path) -> None:
    service = LocalDatasetService(tmp_path / "local")
    path = tmp_path / "text.parquet"
    pq.write_table(pa.table({
        "symbol": ["GOOD", "BLANK", "BLANK"], "time": ["2024-01-01", "2024-01-01", "  "],
        "open": [1.0, 1.0, None], "high": [1.0, 1.0, None], "low": [1.0, 1.0, None], "close": [1.0, 1.0, None],
    }), path)
    summary = import_parquet_batch(service, ["text.parquet"], [path], ParquetBatchOptions(
        columns={"symbol": "symbol", "time": "time", "open": "open", "high": "high", "low": "low", "close": "close"},
        interval="1d"))
    assert (summary["created"], summary["failed"]) == (1, 1), summary["failures"]
    assert (summary["failures"][0]["symbol"], summary["failures"][0]["code"]) == ("BLANK", "parquet_time_missing")


@pytest.mark.parametrize("change", [
    {"timezone_name": "Asia/Shanghia"}, {"calendar_id": "NO_SUCH"}, {"interval": "1h"}, {"quote_asset": "C N Y"},
])
def test_shared_options_are_checked_before_the_batch_runs(tmp_path: Path, change: dict[str, str]) -> None:
    path = tmp_path / "bars.parquet"
    pq.write_table(_table({"sh600519": _sessions("2024-01-01", "2024-01-31")}), path)
    with pytest.raises(LocalDatasetError):
        check_parquet_batch(["bars.parquet"], [path], _options(**change))


def test_a_file_cannot_join_while_an_import_is_checked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.local_data import parquet_batch

    store = ParquetBatchStore(LocalDatasetService(tmp_path / "local"))
    batch_id = store.create()["batch_id"]
    path = store.reserve_file(batch_id)
    pq.write_table(_table({"sh600519": _sessions("2024-01-01", "2024-01-31")}), path)
    store.add_file(batch_id, "bars.parquet", path)

    def refuse(*_args: object) -> list[str]:
        with pytest.raises(LocalDatasetError) as busy:
            store.reserve_file(batch_id)
        assert busy.value.code == "batch_in_use"
        raise LocalDatasetError("no", code="parquet_range")

    monkeypatch.setattr(parquet_batch, "check_parquet_batch", refuse)
    with pytest.raises(LocalDatasetError) as refused:
        store.begin_import(batch_id, _options())
    assert refused.value.code == "parquet_range"
    # A refused import gives the batch back.
    store.reserve_file(batch_id)


def test_open_chart_keeps_its_epoch_when_batch_revises_symbol(tmp_path: Path) -> None:
    service = LocalDatasetService(tmp_path / "local")
    names, paths = _write_years(tmp_path / "first", ("sh600519",))
    assert import_parquet_batch(service, names, paths, _options())["created"] == 1
    original, = service.list_datasets()
    app = FastAPI()
    app.state.local_data_service = service
    app.include_router(local_data.router, prefix="/api/v1")
    client = TestClient(PeerASGIApp(app, "127.0.0.1"), headers=_TRUSTED_HEADERS)
    base = f"/api/v1/local/datasets/{original['dataset_id']}/klines/"
    params = {"interval": "1d", "data_epoch": original["data_epoch"]}
    first = client.get(base + "history", params={**params, "count_back": 3}).json()["data"]
    names, paths = _write_years(tmp_path / "next", ("sh600519",), bump=10)
    assert import_parquet_batch(service, names, paths, _options())["revised"] == 1
    for route, query, expected in [
        ("history/before", {"before": first[-1]["time"], "bars": 2}, first[:2]),
        ("range", {"start": first[0]["time"], "end": first[1]["time"]}, first[:2]),
        ("latest", {"limit": 3}, first),
        ("history", {"count_back": 3}, first),
    ]:
        page = client.get(base + route, params={**params, **query}).json()
        assert page["data_epoch"] == original["data_epoch"]
        assert page["data"] == expected
    latest = client.get(base + "history", params={"interval": "1d", "count_back": 3}).json()
    assert latest["data_epoch"] != original["data_epoch"]
    assert latest["data"][0]["open"] == first[0]["open"] + 10
    missing = client.get(base + "history", params={**params, "data_epoch": "sha256:" + "f"*64})
    assert missing.status_code == 404
