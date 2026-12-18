"""Batch import of a long Parquet table, one dataset per symbol (ADR-DATA-002 D2j).

A table such as a market's daily bars, split into yearly files, holds many
symbols in one symbol column. The files are uploaded into a staging batch,
scanned for their symbols, and each chosen symbol is imported through the CSV
importer as its own dataset, or as a new revision of the one dataset that
already holds that symbol with the same interval, calendar and units.
"""

from __future__ import annotations

import logging
import re
import shutil
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .service import (
    CancellationCheck,
    LocalDatasetError,
    LocalDatasetService,
    LocalImportOptions,
)

logger = logging.getLogger(__name__)

MAX_BATCH_FILES = 2_000
MAX_BATCH_BYTES = 16 * 1024**3
MAX_OPEN_BATCHES = 4
BATCH_IDLE_SECONDS = 3_600
SYMBOLS_PER_READ = 256
# Rows decoded at once, and so the most one symbol may bring in.
MAX_ROWS_PER_READ = 2_000_000
# Rows a scan decodes at once.
SCAN_BATCH_ROWS = 1_000_000
# The CSV importer's own line between seconds and milliseconds for auto-detected times.
AUTO_MILLISECONDS_FROM = 100_000_000_000
MAX_REPORTED_FAILURES = 200
BATCH_PREFIX = "batch-"
_ROW_PREFIX = re.compile(r"^Row \d+: ")

COLUMN_ALIASES: Mapping[str, tuple[str, ...]] = {
    "symbol": ("symbol", "ts_code", "code", "ticker", "instrument", "代码", "股票代码", "证券代码"),
    "time": ("date", "trade_date", "time", "datetime", "timestamp", "日期", "交易日期", "时间"),
    "open": ("open", "开盘", "开盘价"),
    "high": ("high", "最高", "最高价"),
    "low": ("low", "最低", "最低价"),
    "close": ("close", "收盘", "收盘价"),
    "volume": ("volume", "volume_shares", "vol", "成交量"),
    "quote_volume": ("amount", "amount_cny", "quote_volume", "turnover", "成交额"),
}
REQUIRED_COLUMNS = ("symbol", "time", "open", "high", "low", "close")
OPTIONAL_COLUMNS = ("volume", "quote_volume")

# One batch job at a time, so two jobs cannot both create a dataset for a symbol.
_IMPORT_LOCK = threading.Lock()


def _pyarrow() -> tuple[Any, Any, Any, Any, Any]:
    try:
        import pyarrow as pa
        import pyarrow.compute as pc
        import pyarrow.csv as pcsv
        import pyarrow.dataset as ds
        import pyarrow.parquet as pq
    except ImportError as exc:
        raise LocalDatasetError(
            "Parquet import requires a local pyarrow install", code="FIDELITY_UNSUPPORTED"
        ) from exc
    return pa, pc, pcsv, ds, pq


@dataclass(frozen=True, slots=True)
class ParquetBatchOptions:
    columns: Mapping[str, str | None]
    symbols: tuple[str, ...] | None = None
    start_date: date | None = None
    end_date: date | None = None
    interval: str = "1d"
    timezone_name: str = "UTC"
    timestamp_unit: str = "auto"
    calendar_id: str | None = None
    quote_asset: str | None = None


@dataclass(slots=True)
class _Batch:
    batch_id: str
    directory: Path
    names: list[str]
    paths: list[Path]
    bytes: int
    touched: float
    in_use: bool = False
    timer: threading.Timer | None = None


class ParquetBatchStore:
    """Staged Parquet files waiting to be scanned and imported."""

    def __init__(self, service: LocalDatasetService) -> None:
        self.service = service
        self._lock = threading.Lock()
        self._batches: dict[str, _Batch] = {}
        self._swept = False

    def _uploads(self) -> Path:
        self.service.start()
        return self.service.root / ".uploads"

    def _expire_later(self, batch_id: str, delay: float) -> None:
        # Each batch has a timer, so an idle one goes even when nothing else touches the store.
        timer = threading.Timer(delay, self._expire, args=(batch_id,))
        timer.daemon = True
        self._batches[batch_id].timer = timer
        timer.start()

    def _expire(self, batch_id: str) -> None:
        with self._lock:
            batch = self._batches.get(batch_id)
            if batch is None:
                return
            idle = time.monotonic() - batch.touched
            if batch.in_use or idle <= BATCH_IDLE_SECONDS:
                self._expire_later(batch_id, max(1.0, BATCH_IDLE_SECONDS - idle + 1.0))
                return
            self._discard_locked(batch_id)

    def _sweep_locked(self) -> None:
        # Batches live in memory, so a folder from an earlier process has no owner.
        if not self._swept:
            self._swept = True
            for stale in self._uploads().glob(f"{BATCH_PREFIX}*"):
                if stale.name.removeprefix(BATCH_PREFIX) not in self._batches:
                    shutil.rmtree(stale, ignore_errors=True)
        now = time.monotonic()
        for batch in list(self._batches.values()):
            if not batch.in_use and now - batch.touched > BATCH_IDLE_SECONDS:
                self._discard_locked(batch.batch_id)

    def create(self) -> dict[str, Any]:
        _pyarrow()
        with self._lock:
            self._sweep_locked()
            if len(self._batches) >= MAX_OPEN_BATCHES:
                raise LocalDatasetError(
                    "Too many Parquet batches are open; import or discard one first", code="batch_limit"
                )
            batch_id = uuid.uuid4().hex
            directory = self._uploads() / f"{BATCH_PREFIX}{batch_id}"
            directory.mkdir()
            self._batches[batch_id] = _Batch(batch_id, directory, [], [], 0, time.monotonic())
            self._expire_later(batch_id, BATCH_IDLE_SECONDS + 1.0)
            return {"batch_id": batch_id, "files": 0, "bytes": 0}

    def _get_locked(self, batch_id: str) -> _Batch:
        # An idle batch past its hour is gone, even if its timer has not fired yet.
        self._sweep_locked()
        batch = self._batches.get(batch_id)
        if batch is None:
            raise LocalDatasetError("Parquet batch not found", code="batch_not_found")
        if batch.in_use:
            raise LocalDatasetError("This Parquet batch is being imported", code="batch_in_use")
        batch.touched = time.monotonic()
        return batch

    def reserve_file(self, batch_id: str) -> Path:
        """A path for the next uploaded file; ``add_file`` records it once it has arrived."""
        with self._lock:
            batch = self._get_locked(batch_id)
            if len(batch.paths) >= MAX_BATCH_FILES:
                raise LocalDatasetError(f"A batch holds at most {MAX_BATCH_FILES} files", code="batch_limit")
            return batch.directory / f"{uuid.uuid4().hex}.parquet"

    def add_file(self, batch_id: str, name: str, path: Path) -> dict[str, Any]:
        _, _, _, _, pq = _pyarrow()
        try:
            pq.read_schema(path)
        except Exception as exc:
            path.unlink(missing_ok=True)
            raise LocalDatasetError(f"{name} is not a Parquet file", code="parquet_invalid") from exc
        size = path.stat().st_size
        with self._lock:
            batch = self._get_locked(batch_id)
            if len(batch.paths) >= MAX_BATCH_FILES:
                path.unlink(missing_ok=True)
                raise LocalDatasetError(f"A batch holds at most {MAX_BATCH_FILES} files", code="batch_limit")
            if batch.bytes + size > MAX_BATCH_BYTES:
                path.unlink(missing_ok=True)
                raise LocalDatasetError("The batch's files exceed 16 GiB", code="batch_limit")
            batch.names.append(name)
            batch.paths.append(path)
            batch.bytes += size
            return {"batch_id": batch_id, "files": len(batch.paths), "bytes": batch.bytes}

    def holds(self, batch_id: str, path: Path) -> bool:
        with self._lock:
            batch = self._batches.get(batch_id)
            return batch is not None and path in batch.paths

    def discard(self, batch_id: str) -> None:
        with self._lock:
            if batch_id in self._batches and self._batches[batch_id].in_use:
                raise LocalDatasetError("This Parquet batch is being imported", code="batch_in_use")
            self._discard_locked(batch_id)

    def _discard_locked(self, batch_id: str) -> None:
        batch = self._batches.pop(batch_id, None)
        if batch is not None:
            if batch.timer is not None:
                batch.timer.cancel()
            shutil.rmtree(batch.directory, ignore_errors=True)

    def _files_locked(self, batch_id: str) -> tuple[list[str], list[Path]]:
        batch = self._get_locked(batch_id)
        if not batch.paths:
            raise LocalDatasetError("Upload at least one Parquet file first", code="batch_empty")
        return list(batch.names), list(batch.paths)

    def scan(self, batch_id: str, columns: Mapping[str, str] | None = None) -> dict[str, Any]:
        with self._lock:
            names, paths = self._files_locked(batch_id)
        return scan_parquet_files(names, paths, columns)

    def begin_import(
        self, batch_id: str, options: ParquetBatchOptions
    ) -> tuple[list[str], list[Path], Callable[[], None]]:
        """Check the options, then lend the batch's files to an import job until ``finish`` runs.

        The batch stays staged afterwards, so more symbols can be imported without uploading again.
        """
        with self._lock:
            names, paths = self._files_locked(batch_id)
            # Lent before the check, so a file that arrives meanwhile is refused instead of left out.
            self._batches[batch_id].in_use = True

        def finish() -> None:
            with self._lock:
                current = self._batches.get(batch_id)
                if current is not None:
                    current.in_use = False
                    current.touched = time.monotonic()

        try:
            check_parquet_batch(names, paths, options)
        except BaseException:
            finish()
            raise
        return names, paths, finish


def remove_staged_batches(root: Path) -> None:
    """Delete every staged batch folder; batches live in memory, so none outlives its process."""
    for stale in (root / ".uploads").glob(f"{BATCH_PREFIX}*"):
        shutil.rmtree(stale, ignore_errors=True)


def _suggest(names: list[str]) -> dict[str, str | None]:
    by_lower = {name.lower(): name for name in names}
    return {
        role: next((by_lower[alias.lower()] for alias in aliases if alias.lower() in by_lower), None)
        for role, aliases in COLUMN_ALIASES.items()
    }


def _type_label(field_type: Any) -> str:
    return str(field_type)


def _checked_columns(
    names: list[str], schemas: list[Any], columns: Mapping[str, str | None],
    required: tuple[str, ...] = REQUIRED_COLUMNS,
) -> dict[str, Any]:
    """The mapped columns' types, which every file must share."""
    pa, *_ = _pyarrow()
    unknown = sorted(set(columns) - set(REQUIRED_COLUMNS) - set(OPTIONAL_COLUMNS))
    if unknown:
        raise LocalDatasetError(f"Unknown column roles: {', '.join(unknown)}", code="parquet_columns")
    missing_roles = [role for role in required if not columns.get(role)]
    if missing_roles:
        raise LocalDatasetError(f"Choose the {', '.join(missing_roles)} columns", code="parquet_columns")
    mapped = {role: column for role, column in columns.items() if column}
    if len(set(mapped.values())) != len(mapped):
        raise LocalDatasetError("Each column can fill one role only", code="parquet_columns")
    types: dict[str, Any] = {}
    for role, column in mapped.items():
        seen: dict[str, list[str]] = {}
        for name, schema in zip(names, schemas):
            index = schema.get_field_index(column)
            label = "missing" if index < 0 else _type_label(schema.field(index).type)
            seen.setdefault(label, []).append(name)
        if len(seen) != 1 or "missing" in seen:
            detail = "; ".join(f"{label}: {', '.join(files[:3])}" for label, files in seen.items())
            raise LocalDatasetError(
                f"Column {column} must exist with one type in every file ({detail}). "
                "Choose only the files of one table, for example its daily/ folder",
                code="parquet_schema_mismatch",
            )
        field_type = schemas[0].field(column).type
        if role == "symbol" and not (
            pa.types.is_string(field_type) or pa.types.is_large_string(field_type)
            or (pa.types.is_dictionary(field_type) and pa.types.is_string(field_type.value_type))
        ):
            raise LocalDatasetError(f"Symbol column {column} must hold text", code="parquet_columns")
        if role in {"open", "high", "low", "close", "volume", "quote_volume"} and not (
            pa.types.is_integer(field_type) or pa.types.is_floating(field_type) or pa.types.is_decimal(field_type)
        ):
            raise LocalDatasetError(f"Column {column} must hold numbers", code="parquet_columns")
        if role == "time" and not (
            pa.types.is_date(field_type) or pa.types.is_timestamp(field_type)
            or pa.types.is_integer(field_type) or pa.types.is_string(field_type)
            or pa.types.is_large_string(field_type)
        ):
            raise LocalDatasetError(
                f"Time column {column} must hold dates, timestamps, numbers or text", code="parquet_columns"
            )
        types[role] = field_type
    return types


def _time_text(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        # Zoned times show in UTC, the basis the date range filter uses.
        return (value.astimezone(timezone.utc) if value.tzinfo is not None else value).isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return str(value)


def scan_parquet_files(
    names: list[str], paths: list[Path], columns: Mapping[str, str] | None = None
) -> dict[str, Any]:
    """The batch's columns, a suggested mapping, and its symbols with their rows and first and last times."""
    pa, pc, _, _, pq = _pyarrow()
    schemas = [pq.read_schema(path) for path in paths]
    common = [field.name for field in schemas[0] if all(schema.get_field_index(field.name) >= 0 for schema in schemas)]
    suggested = _suggest(common)
    chosen = {role: (columns or {}).get(role) or suggested.get(role) for role in COLUMN_ALIASES}
    result: dict[str, Any] = {
        "files": len(paths),
        "bytes": sum(path.stat().st_size for path in paths),
        "columns": [{"name": field.name, "type": _type_label(field.type)} for field in schemas[0] if field.name in common],
        "suggested": suggested,
        "mapping": chosen,
        "symbols": None,
        "rows": None,
        "rows_without_symbol": None,
        "mapping_error": None,
    }
    if not chosen["symbol"] or not chosen["time"]:
        return result
    symbol_column, time_column = chosen["symbol"], chosen["time"]
    try:
        _checked_columns(names, schemas, {"symbol": symbol_column, "time": time_column}, required=("symbol", "time"))
    except LocalDatasetError as exc:
        explicit = {role for role in ("symbol", "time") if (columns or {}).get(role)}
        if explicit:
            raise
        # A guessed column that does not fit leaves the choice to the user; the upload stays.
        result["mapping"] = {**chosen, "symbol": None, "time": None}
        result["mapping_error"] = str(exc)
        return result
    totals: dict[str, list[Any]] = {}
    rows = 0
    without_symbol = 0
    # Text times give first and last dates only when every value parses one way; otherwise their text order
    # need not be their time order, and the bounds are left out.
    bound_types: set[str] = set()
    unreadable: set[str] = set()
    ordered = True
    for path in paths:
        for batch in pq.ParquetFile(path).iter_batches(batch_size=SCAN_BATCH_ROWS, columns=[symbol_column, time_column]):
            rows += batch.num_rows
            symbols = batch.column(symbol_column)
            if pa.types.is_dictionary(symbols.type):
                symbols = pc.cast(symbols, pa.string())
            times, kind = _bound_times(pa, pc, batch.column(time_column))
            if kind is None:
                ordered = False
            elif kind != "empty":
                bound_types.add(kind)
            table = pa.table({"symbol": symbols, "time": times})
            without_symbol += table.column("symbol").null_count
            table = table.filter(pc.is_valid(table.column("symbol")))
            grouped = table.group_by("symbol").aggregate([("time", "min"), ("time", "max"), ([], "count_all")])
            for raw, first, last, count in zip(
                grouped.column("symbol").to_pylist(), grouped.column("time_min"),
                grouped.column("time_max"), grouped.column("count_all").to_pylist(),
            ):
                symbol = _symbol_name(raw)
                if not symbol:
                    without_symbol += count
                    continue
                try:
                    first, last = first.as_py(), last.as_py()
                except (OverflowError, ValueError):
                    # A time no date can hold: the symbol shows no bounds, and its import reports the row.
                    first = last = None
                    unreadable.add(symbol)
                _merge_total(totals, symbol, first, last, count)
    for symbol, total in totals.items():
        if not ordered or len(bound_types) > 1 or symbol in unreadable:
            total[1] = total[2] = None
    result["rows"] = rows
    result["rows_without_symbol"] = without_symbol
    result["symbols"] = [
        {"symbol": symbol, "rows": count, "first": _time_text(first), "last": _time_text(last)}
        for symbol, (count, first, last) in sorted(totals.items())
    ]
    return result


def _bound_times(pa: Any, pc: Any, column: Any) -> tuple[Any, str | None]:
    """Times whose minimum and maximum are the earliest and latest, with their kind; None when unknown."""
    if pa.types.is_integer(column.type):
        return _integer_bound_times(pc, column)
    if not (pa.types.is_string(column.type) or pa.types.is_large_string(column.type)):
        return column, str(column.type)
    for target in (pa.int64(), pa.timestamp("us", tz="UTC"), pa.timestamp("us")):
        try:
            parsed = pc.cast(column, target)
        except (pa.ArrowInvalid, pa.ArrowNotImplementedError):
            continue
        return _integer_bound_times(pc, parsed) if pa.types.is_integer(target) else (parsed, str(target))
    return column, None


def _integer_bound_times(pc: Any, column: Any) -> tuple[Any, str | None]:
    """Integer times as one kind, seconds or milliseconds; None when a column holds both."""
    limits = pc.min_max(column).as_py()
    if limits["min"] is None:
        return column, "empty"
    kinds = {"milliseconds" if abs(value) >= AUTO_MILLISECONDS_FROM else "seconds" for value in limits.values()}
    return column, kinds.pop() if len(kinds) == 1 else None


def _merge_total(totals: dict[str, list[Any]], symbol: str, first: Any, last: Any, count: int) -> None:
    current = totals.get(symbol)
    if current is None:
        totals[symbol] = [count, first, last]
        return
    current[0] += count
    try:
        if first is not None and (current[1] is None or first < current[1]):
            current[1] = first
        if last is not None and (current[2] is None or last > current[2]):
            current[2] = last
    except TypeError:
        # Files whose time column parsed differently; their bounds are not comparable.
        current[1] = current[2] = None


def _symbol_name(raw: str) -> str:
    """The dataset symbol for a value of the symbol column, by the rule the CSV importer applies to symbols.

    Every step that names a symbol uses this, so the scan, the requested list, the rows read and the published
    dataset agree; Arrow's own upper-casing differs from Python's for some Unicode letters.
    """
    return raw.strip().upper()


def _named_symbols(pa: Any, pc: Any, column: Any, spellings: list[str]) -> Any:
    """The symbol column with each spelling replaced by its dataset symbol."""
    if pa.types.is_dictionary(column.type):
        column = pc.cast(column, pa.string())
    positions = pc.index_in(column, value_set=pa.array(spellings, pa.string()))
    return pc.take(pa.array([_symbol_name(raw) for raw in spellings], pa.string()), positions)


def _symbol_index(paths: list[Path], symbol_column: str) -> dict[str, tuple[set[str], int]]:
    """Each dataset symbol with the spellings it has in the files and its row count.

    Spellings that differ only in case or surrounding spaces (sh600519 and SH600519) are one symbol, because
    they would publish to one dataset.
    """
    pa, pc, _, _, pq = _pyarrow()
    index: dict[str, tuple[set[str], int]] = {}
    for path in paths:
        for batch in pq.ParquetFile(path).iter_batches(batch_size=SCAN_BATCH_ROWS, columns=[symbol_column]):
            column = batch.column(symbol_column)
            if pa.types.is_dictionary(column.type):
                column = pc.cast(column, pa.string())
            counted = pc.value_counts(column)
            for raw, count in zip(counted.field("values").to_pylist(), counted.field("counts").to_pylist()):
                name = _symbol_name(raw) if raw is not None else ""
                if not name:
                    continue
                spellings, rows = index.get(name, (set(), 0))
                spellings.add(raw)
                index[name] = (spellings, rows + int(count))
    return index


def _sorted_by_text_time(pa: Any, part: Any, column: str, options: ParquetBatchOptions) -> Any:
    """One symbol's rows in the order the CSV importer reads their text times.

    Text such as 2024-01-01T00:00:00-05:00 does not sort as its instant does, so each row is parsed with the
    importer's own rules. A value it cannot parse leaves the order as it is, and the importer reports that row.
    """
    try:
        zone = ZoneInfo(options.timezone_name)
    except (ZoneInfoNotFoundError, ValueError):
        return part
    keys: list[int] = []
    for row, raw in enumerate(part.column(column).to_pylist(), start=1):
        if raw is None:
            return part
        try:
            keys.append(LocalDatasetService._parse_time(raw, options.timestamp_unit, zone, row))
        except LocalDatasetError:
            return part
    return part.take(pa.array(sorted(range(len(keys)), key=keys.__getitem__), pa.int64()))


def _sorted_by_auto_integer_time(pa: Any, pc: Any, part: Any, column: str) -> Any:
    """One symbol's rows ordered as auto-detected integer times read: seconds below 10^11, milliseconds above."""
    values = part.column(column)
    milliseconds = pc.if_else(pc.greater_equal(pc.abs(values), AUTO_MILLISECONDS_FROM), values,
                              pc.multiply(values, 1000))
    return part.take(pc.sort_indices(milliseconds))


def _read_chunks(selected: list[str], index: dict[str, tuple[set[str], int]]) -> list[list[str]]:
    """Symbols grouped so that each read decodes at most MAX_ROWS_PER_READ rows or SYMBOLS_PER_READ symbols."""
    chunks: list[list[str]] = []
    current: list[str] = []
    rows = 0
    for symbol in selected:
        count = index[symbol][1]
        if current and (len(current) >= SYMBOLS_PER_READ or rows + count > MAX_ROWS_PER_READ):
            chunks.append(current)
            current, rows = [], 0
        current.append(symbol)
        rows += count
    if current:
        chunks.append(current)
    return chunks


def _range_filter(ds: Any, pa: Any, time_column: str, time_type: Any, options: ParquetBatchOptions) -> Any | None:
    """Rows from start_date through end_date, for date and timestamp time columns."""
    if options.start_date is None and options.end_date is None:
        return None
    if not (pa.types.is_date(time_type) or pa.types.is_timestamp(time_type)):
        raise LocalDatasetError(
            "A date range needs a time column of dates or timestamps", code="parquet_columns"
        )

    def bound(day: date) -> Any:
        # Timestamps with a timezone compare against UTC midnight; naive ones against the wall-clock date.
        if pa.types.is_date(time_type):
            return pa.scalar(day, type=time_type)
        moment = datetime(day.year, day.month, day.day, tzinfo=timezone.utc if time_type.tz else None)
        try:
            return pa.scalar(moment, type=pa.timestamp("us", tz=time_type.tz)).cast(time_type)
        except pa.ArrowInvalid as exc:
            raise LocalDatasetError(
                f"{day.isoformat()} is outside the dates the time column can hold", code="parquet_range"
            ) from exc

    field = ds.field(time_column)
    condition = None
    if options.start_date is not None:
        condition = field >= bound(options.start_date)
    if options.end_date is not None:
        if pa.types.is_date(time_type):
            upper = field <= bound(options.end_date)
        elif options.end_date == date.max:
            upper = field.is_valid()
        else:
            upper = field < bound(date.fromordinal(options.end_date.toordinal() + 1))
        condition = upper if condition is None else condition & upper
    return condition


def _csv_time(pa: Any, pc: Any, column: Any, time_type: Any, options: ParquetBatchOptions) -> tuple[Any, str, str]:
    """The time column as the CSV importer reads it, with its timestamp unit and timezone."""
    if pa.types.is_date(time_type):
        return pc.cast(column, pa.string()), "iso", options.timezone_name
    if pa.types.is_timestamp(time_type):
        finer = {"s": 1, "ms": 1, "us": 1_000, "ns": 1_000_000}[time_type.unit]
        if finer > 1:
            instants = pc.cast(column, pa.int64())
            if pc.any(pc.not_equal(pc.multiply(pc.divide(instants, finer), finer), instants)).as_py():
                # Bars are kept to the millisecond; cutting the rest off would import a different time.
                raise LocalDatasetError("Times are finer than a millisecond", code="parquet_time_precision")
        if time_type.tz is None:
            return pc.strftime(column, format="%Y-%m-%dT%H:%M:%S"), "iso", options.timezone_name
        ticks = pc.cast(column, pa.int64())
        scale = {"s": None, "ms": 1, "us": 1_000, "ns": 1_000_000}[time_type.unit]
        ms = pc.multiply(ticks, 1_000) if scale is None else pc.divide(ticks, scale)
        return ms, "ms", "UTC"
    return column, options.timestamp_unit, options.timezone_name


def _existing_datasets(service: LocalDatasetService) -> dict[tuple[Any, ...], list[dict[str, Any]]]:
    """Active imported bar datasets by symbol, interval, calendar and units."""
    found: dict[tuple[Any, ...], list[dict[str, Any]]] = {}
    for manifest in service.list_datasets():
        if manifest.get("exchange") or manifest.get("market_trade_input") is not None:
            continue
        instrument = manifest.get("instrument") or {}
        key = (manifest["symbol"], manifest["interval"], manifest.get("calendar_id"),
               instrument.get("base_asset"), instrument.get("quote_asset"))
        found.setdefault(key, []).append(manifest)
    return found


def _selected_symbols(index: dict[str, tuple[set[str], int]], options: ParquetBatchOptions) -> list[str]:
    available = set(index)
    if options.symbols is None:
        selected = sorted(available)
    else:
        requested = {_symbol_name(symbol) for symbol in options.symbols if _symbol_name(symbol)}
        unknown = sorted(requested - available)
        if unknown:
            raise LocalDatasetError(
                f"Not in the files: {', '.join(unknown[:10])}{' …' if len(unknown) > 10 else ''}",
                code="parquet_symbols_unknown",
            )
        selected = sorted(requested)
    if not selected:
        raise LocalDatasetError("Choose at least one symbol", code="parquet_symbols_unknown")
    return selected


def check_parquet_batch(names: list[str], paths: list[Path], options: ParquetBatchOptions) -> list[str]:
    """The symbols an import would take, after checking its columns, interval and date range."""
    from app.data_engine.interval_policy import parse_interval_spec

    pa, _, _, ds, pq = _pyarrow()
    schemas = [pq.read_schema(path) for path in paths]
    columns = {role: column for role, column in options.columns.items() if column}
    types = _checked_columns(names, schemas, columns)
    interval = parse_interval_spec(options.interval)
    if interval is None:
        raise LocalDatasetError(f"Unsupported interval: {options.interval}")
    # What every symbol shares is checked once here; otherwise a typo would fail each symbol in turn.
    try:
        ZoneInfo(options.timezone_name)
    except (ZoneInfoNotFoundError, ValueError, OSError) as exc:
        raise LocalDatasetError(f"Unknown timezone: {options.timezone_name}", code="parquet_timezone") from exc
    LocalDatasetService._import_calendar(options.calendar_id, interval)
    if quote := (options.quote_asset or "").strip():
        LocalDatasetService._import_instrument(LocalImportOptions(
            name="A", symbol="A", interval=interval.canonical, base_asset="A", quote_asset=quote))
    if options.start_date and options.end_date and options.start_date > options.end_date:
        raise LocalDatasetError("The start date is after the end date", code="parquet_range")
    _range_filter(ds, pa, columns["time"], types["time"], options)
    return _selected_symbols(_symbol_index(paths, columns["symbol"]), options)


def import_parquet_batch(
    service: LocalDatasetService,
    names: list[str],
    paths: list[Path],
    options: ParquetBatchOptions,
    *,
    report: Callable[[dict[str, Any]], None] | None = None,
    cancelled: CancellationCheck | None = None,
) -> dict[str, Any]:
    """Import each chosen symbol as its own dataset; a symbol that fails does not stop the others."""
    from app.data_engine.interval_policy import parse_interval_spec

    pa, pc, pcsv, ds, pq = _pyarrow()
    schemas = [pq.read_schema(path) for path in paths]
    columns = {role: column for role, column in options.columns.items() if column}
    types = _checked_columns(names, schemas, columns)
    symbol_column, time_column = columns["symbol"], columns["time"]
    interval = parse_interval_spec(options.interval)
    if interval is None:
        raise LocalDatasetError(f"Unsupported interval: {options.interval}")
    quote = (options.quote_asset or "").strip().upper() or None
    index = _symbol_index(paths, symbol_column)
    selected = _selected_symbols(index, options)
    range_condition = _range_filter(ds, pa, time_column, types["time"], options)
    dataset = ds.dataset([str(path) for path in paths], format="parquet",
                         schema=pa.schema([schemas[0].field(column) for column in columns.values()]))
    existing = _existing_datasets(service)
    staging = service.root / ".staging" / f"parquet-{uuid.uuid4().hex}"
    staging.mkdir(parents=True)
    summary: dict[str, Any] = {
        "symbols": len(selected), "processed": 0, "rows": 0, "created": 0, "revised": 0, "unchanged": 0,
        "empty": 0, "failed": 0, "failures": [], "cancelled": False,
    }

    def fail(symbol: str, code: str, message: str) -> None:
        summary["failed"] += 1
        if len(summary["failures"]) < MAX_REPORTED_FAILURES:
            # Row numbers count lines of the per-symbol CSV written here, not of the Parquet files.
            summary["failures"].append({"symbol": symbol, "code": code, "message": _ROW_PREFIX.sub("", message)})

    def publish() -> None:
        if report is not None:
            report({**summary, "failures": list(summary["failures"])})

    publish()
    try:
        for chunk in _read_chunks(selected, index):
            if cancelled is not None and cancelled():
                summary["cancelled"] = True
                return summary
            spellings = sorted(set().union(*(index[symbol][0] for symbol in chunk)))
            condition = ds.field(symbol_column).isin(spellings)
            if range_condition is not None:
                # Rows without a time stay in, so their symbol fails instead of quietly losing them.
                condition = condition & (range_condition | ds.field(time_column).is_null())
            if index[chunk[0]][1] > MAX_ROWS_PER_READ:
                # An oversized symbol has a chunk of its own, and a date range may bring it within the limit.
                found = dataset.count_rows(filter=condition)
                if found > MAX_ROWS_PER_READ:
                    summary["processed"] += 1
                    fail(chunk[0], "parquet_symbol_too_large",
                         f"{found:,} rows; a batch import takes at most {MAX_ROWS_PER_READ:,} rows per symbol. "
                         "Choose a shorter date range")
                    publish()
                    continue
            table = dataset.to_table(columns=list(columns.values()), filter=condition)
            table = table.set_column(table.schema.get_field_index(symbol_column), symbol_column,
                                     _named_symbols(pa, pc, table.column(symbol_column), spellings))
            text_time = pa.types.is_string(types["time"]) or pa.types.is_large_string(types["time"])
            # Text times are put in order per symbol below, by the instants the importer reads.
            table = table.sort_by([(symbol_column, "ascending")] if text_time
                                  else [(symbol_column, "ascending"), (time_column, "ascending")])
            counts = {item["values"]: item["counts"] for item in pc.value_counts(table.column(symbol_column)).to_pylist()}
            offset = 0
            for symbol in chunk:
                if cancelled is not None and cancelled():
                    summary["cancelled"] = True
                    return summary
                rows = counts.get(symbol, 0)
                part = table.slice(offset, rows)
                offset += rows
                if rows and {part.column(symbol_column)[0].as_py(), part.column(symbol_column)[-1].as_py()} != {symbol}:
                    raise LocalDatasetError(f"Rows read for {symbol} belong to another symbol", code="import_internal_error")
                summary["processed"] += 1
                missing_times = part.column(time_column).null_count
                if text_time:
                    trimmed = pc.utf8_trim_whitespace(part.column(time_column))
                    missing_times += pc.sum(pc.equal(trimmed, "")).as_py() or 0
                if missing_times:
                    # The CSV importer skips a blank record, so a row without a time would vanish silently.
                    fail(symbol, "parquet_time_missing", f"{missing_times} rows have no value in {time_column}")
                    publish()
                    continue
                if rows == 0:
                    summary["empty"] += 1
                    publish()
                    continue
                name = symbol
                key = (name, interval.canonical, options.calendar_id, name if quote else None, quote)
                matches = existing.get(key, [])
                if len(matches) > 1:
                    fail(symbol, "dataset_identity_conflict",
                         f"{len(matches)} datasets already hold {name}; archive the extra ones and import again")
                    publish()
                    continue
                previous = matches[0] if matches else None
                if previous is not None and not (service.root / previous["dataset_id"]).is_dir():
                    # Moved to Trash during this batch: importing at its id would block restoring it.
                    existing.pop(key, None)
                    previous = None
                if previous is not None and previous.get("contract_history") is not None:
                    fail(symbol, "dataset_has_contract_history",
                         f"{name} has contract history attached, which a batch revision would drop; revise it on its own")
                    publish()
                    continue
                csv_path = staging / f"{uuid.uuid4().hex}.csv"
                try:
                    if text_time:
                        part = _sorted_by_text_time(pa, part, time_column, options)
                    elif pa.types.is_integer(types["time"]) and options.timestamp_unit == "auto":
                        part = _sorted_by_auto_integer_time(pa, pc, part, time_column)
                    times, unit, zone = _csv_time(pa, pc, part.column(time_column), types["time"], options)
                    csv_columns = {"time": times, **{role: part.column(columns[role]) for role in
                                                     ("open", "high", "low", "close", "volume", "quote_volume")
                                                     if role in columns}}
                    pcsv.write_csv(pa.table(csv_columns), csv_path)
                    manifest = service.import_csv(csv_path, LocalImportOptions(
                        name=name, symbol=name, interval=interval.canonical, timezone_name=zone,
                        timestamp_unit=unit, volume_column="volume",
                        quote_volume_column="quote_volume" if "quote_volume" in columns else None,
                        dataset_id=previous["dataset_id"] if previous else None,
                        base_asset=name if quote else None, quote_asset=quote,
                        calendar_id=options.calendar_id,
                    ), cancelled=cancelled, require_existing=previous is not None)
                except LocalDatasetError as exc:
                    if exc.code == "job_cancelled":
                        # Stopped inside this symbol; the ones already published stay.
                        summary["processed"] -= 1
                        summary["cancelled"] = True
                        return summary
                    fail(symbol, exc.code, str(exc))
                except Exception:
                    # One symbol's unexpected failure must not stop the others (ADR-DATA-002 D2j).
                    logger.exception("Batch Parquet import of %s failed", symbol)
                    fail(symbol, "import_internal_error", "Import failed unexpectedly")
                else:
                    summary["rows"] += int(manifest["rows"])
                    if previous is None:
                        summary["created"] += 1
                        existing[key] = [manifest]
                    elif previous["data_epoch"] == manifest["data_epoch"]:
                        summary["unchanged"] += 1
                    else:
                        summary["revised"] += 1
                finally:
                    csv_path.unlink(missing_ok=True)
                publish()
        return summary
    finally:
        shutil.rmtree(staging, ignore_errors=True)
