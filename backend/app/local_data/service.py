"""Import, validate, publish, and query immutable local K-line datasets."""

from __future__ import annotations

import csv
import errno
import hashlib
import json
from itertools import groupby
import os
import re
import shutil
import sqlite3
import uuid
import zipfile
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from threading import Lock
from typing import TYPE_CHECKING, Any, Callable, Iterable, Mapping
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from app.data_engine.bar_basis import BarBasis
from app.data_engine.history.exchange_date_calendar import (
    CN_A_SHARE_DAILY_CALENDAR_ID,
    ExchangeDateCalendar,
)
from app.data_engine.history.expected_bars import (
    bucket_end_ms,
    calendar_by_id,
    follows,
    session_calendar,
)

from app.data_engine.interval_policy import (
    IntervalAlignment,
    IntervalSpec,
    parse_interval_spec,
)
from app.local_data.resampling import (
    LocalResamplePlan,
    LocalResamplingError,
    resolve_calendar_resample_plan,
    resolve_local_resample_plan,
)
from app.market_dataset.adapters.contract_aux import (
    load_contract_history,
    write_contract_history,
)
from app.market_dataset.snapshot import MarketDatasetError, canonical_json


if TYPE_CHECKING:
    from app.data_engine.series_identity import KlineSeriesIdentity

    from .user_market_trades import UserMarketTradeOptions


DATASET_ID_RE = re.compile(r"^local-[0-9a-f]{32}$")
EPOCH_RE = re.compile(r"^[0-9a-f]{64}$")
SCHEMA_VERSION = 2
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
PROJECT_PACKAGE_SCHEMA_VERSION = 1
MAX_PROJECT_PACKAGE_ENTRIES = 2_000
MAX_PROJECT_PACKAGE_UNCOMPRESSED_BYTES = 2 * 1024 * 1024 * 1024
MAX_PROJECT_CLIENT_STATE_BYTES = 32 * 1024 * 1024
MAX_PROJECT_MANIFEST_BYTES = 4 * 1024 * 1024
MAX_PINNED_SOURCE_ROWS = 200_000

# ADR-DATA-002 D2e: trading calendars an imported CSV may declare. Each one
# labels daily bars at 00:00 UTC on the trading date.
IMPORT_CALENDARS: Mapping[str, Mapping[str, Any]] = {
    CN_A_SHARE_DAILY_CALENDAR_ID: {"intervals": ("1d",), "market": "CN_A_SHARE"},
}

# Event times resolved per request; each request checks the revision's payload hash once.
MAX_EVENT_TIME_BATCH = 50_000
ProgressCallback = Callable[[str, int, int | None], None]
CancellationCheck = Callable[[], bool]


def _midnight_ms(value: str) -> int:
    day = date.fromisoformat(value)
    return int(datetime(day.year, day.month, day.day, tzinfo=timezone.utc).timestamp() * 1000)


class LocalDatasetError(ValueError):
    def __init__(self, message: str, *, code: str = "invalid_dataset") -> None:
        super().__init__(message)
        self.code = code


COLUMN_ALIASES = {
    "time": ("time", "timestamp", "datetime", "date", "open_time", "open time", "t"),
    "open": ("open", "o", "Open"),
    "high": ("high", "h", "High"),
    "low": ("low", "l", "Low"),
    "close": ("close", "c", "Close"),
    "volume": ("volume", "vol", "Volume", "qty"),
}


@dataclass(frozen=True, slots=True)
class LocalImportOptions:
    name: str
    symbol: str
    interval: str
    timezone_name: str = "UTC"
    timestamp_unit: str = "auto"
    time_column: str = "time"
    open_column: str = "open"
    high_column: str = "high"
    low_column: str = "low"
    close_column: str = "close"
    volume_column: str = "volume"
    volume_required: bool = False
    quote_volume_column: str | None = None
    trades_column: str | None = None
    taker_buy_base_column: str | None = None
    taker_buy_quote_column: str | None = None
    last_bar_closed: bool = True
    dataset_id: str | None = None
    base_asset: str | None = None
    quote_asset: str | None = None
    calendar_id: str | None = None


@dataclass(frozen=True, slots=True)
class _NormalizedBar:
    open_time_ms: int
    close_time_ms: int
    open: str
    high: str
    low: str
    close: str
    volume: str | None
    quote_volume: str | None
    trades: int | None
    taker_buy_base: str | None
    taker_buy_quote: str | None
    is_closed: bool
    source_row: int


class PinnedBarWindow:
    """Owned read transaction over one validated immutable base revision.

    The local store owns revision validation. This reader neither follows
    current.json nor hashes/materializes the complete input for each batch.
    Decimal strings stay intact until the financial input adapter consumes them.
    """

    def __init__(self, connection: sqlite3.Connection, *, from_ms: int,
                 through_ms: int, step_ms: int) -> None:
        self._connection = connection
        self.from_ms = from_ms
        self.through_ms = through_ms
        self.step_ms = step_ms
        self.closed = False

    def read_window(self, *, start_ms: int, limit: int = 1000) -> list[dict[str, Any]]:
        if self.closed:
            raise LocalDatasetError("Pinned input reader is closed", code="dataset_reader_closed")
        if (type(start_ms) is not int or start_ms < self.from_ms
                or (start_ms - self.from_ms) % self.step_ms
                or type(limit) is not int or not 1 <= limit <= 1000):
            raise LocalDatasetError("Invalid bounded input window", code="invalid_dataset_window")
        if start_ms > self.through_ms:
            return []
        last_close = min(self.through_ms, start_ms + limit * self.step_ms - 1)
        try:
            rows = self._connection.execute(
                "SELECT * FROM bars WHERE open_time_ms >= ? AND open_time_ms <= ? "
                "ORDER BY open_time_ms ASC LIMIT ?", (start_ms, last_close, limit),
            ).fetchall()
            excluded = self._connection.execute(
                "SELECT 1 FROM excluded_ranges WHERE start_ms <= ? AND end_ms > ? LIMIT 1",
                (last_close, start_ms),
            ).fetchone()
        except sqlite3.DatabaseError as exc:
            raise LocalDatasetError("Pinned input is unreadable", code="dataset_corrupt") from exc
        expected_count = (last_close + 1 - start_ms) // self.step_ms
        if excluded is not None or len(rows) != expected_count:
            raise LocalDatasetError("Pinned input has a source gap", code="dataset_source_gap")
        for index, row in enumerate(rows):
            opened = start_ms + index * self.step_ms
            if (row["open_time_ms"] != opened or row["close_time_ms"] != opened + self.step_ms - 1
                    or not row["is_closed"] or row["volume"] is None):
                raise LocalDatasetError("Pinned input is not complete closed OHLCV", code="dataset_source_gap")
        return [dict(row) for row in rows]

    def close(self) -> None:
        if not self.closed:
            self.closed = True
            self._connection.close()

    def __enter__(self) -> PinnedBarWindow:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


# Serialize only the final filesystem handoff with moves to Trash. Imports
# can parse and stage concurrently, including through other service instances.
_PUBLICATION_LOCK = Lock()


class LocalDatasetService:
    def __init__(self, root: Path) -> None:
        self.root = Path(root).resolve()

    def start(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / ".staging").mkdir(exist_ok=True)
        (self.root / ".uploads").mkdir(exist_ok=True)
        (self.root / ".exports").mkdir(exist_ok=True)
        (self.root / ".trash").mkdir(exist_ok=True)
        (self.root / ".cache").mkdir(exist_ok=True)

    def new_upload_path(self) -> Path:
        self.start()
        return self.root / ".uploads" / f"{uuid.uuid4().hex}.csv"

    def _dataset_id_reserved(self, dataset_id: str) -> bool:
        # Explicit IDs may be new, but a queued import can start parsing
        # after its target has already moved to Trash.
        return (self.root / dataset_id).exists() or any(
            (entry / dataset_id).is_dir() for entry in (self.root / ".trash").iterdir()
        )

    def import_csv(
        self,
        csv_path: Path,
        options: LocalImportOptions,
        *,
        progress: ProgressCallback | None = None,
        cancelled: CancellationCheck | None = None,
        require_existing: bool = False,
    ) -> dict[str, Any]:
        self.start()
        self._raise_if_cancelled(cancelled)
        self._report_progress(progress, "validating", 0, None)
        interval = parse_interval_spec(options.interval)
        if interval is None:
            raise LocalDatasetError(f"Unsupported interval: {options.interval}")
        dataset_id = options.dataset_id or f"local-{uuid.uuid4().hex}"
        if DATASET_ID_RE.fullmatch(dataset_id) is None:
            raise LocalDatasetError("dataset_id must match local-<32 lowercase hex>")
        name = options.name.strip()
        symbol = options.symbol.strip().upper()
        if not name:
            raise LocalDatasetError("Dataset name is required")
        if not symbol:
            raise LocalDatasetError("Symbol is required")
        instrument = self._import_instrument(options)
        calendar_id = (options.calendar_id or "").strip() or None
        revising = require_existing or (options.dataset_id is not None and self._dataset_id_reserved(dataset_id))
        if revising:
            current = self.get_manifest(dataset_id)
            if current.get("market_trade_input") is not None:
                raise LocalDatasetError("Use the market-trade importer to revise this dataset", code="dataset_identity_mismatch")
            if instrument is None:
                # Omitted optional fields retain this dataset's established
                # units, including imports through older CSV clients.
                instrument = current.get("instrument")
            if calendar_id is None:
                calendar_id = current.get("calendar_id")
            if current.get("calendar_id") != calendar_id:
                raise LocalDatasetError(
                    "A revision must keep its trading calendar; import a new dataset to change it",
                    code="dataset_identity_mismatch",
                )
            if current["symbol"] != symbol or current["interval"] != interval.canonical:
                raise LocalDatasetError(
                    "A new revision must keep the dataset symbol and interval",
                    code="dataset_identity_mismatch",
                )
            if current.get("instrument") != instrument:
                raise LocalDatasetError(
                    "A revision must keep its declared quantity and price assets; import a new dataset to change units",
                    code="dataset_identity_mismatch",
                )

        calendar = self._import_calendar(calendar_id, interval)

        staging = self.root / ".staging" / f"{dataset_id}-{uuid.uuid4().hex}"
        staging.mkdir(parents=True)
        try:
            bars, excluded_ranges, resolved_columns = self._parse_csv(
                csv_path,
                options,
                interval,
                calendar=calendar,
                progress=progress,
                cancelled=cancelled,
            )
            self._raise_if_cancelled(cancelled)
            self._report_progress(progress, "building_revision", len(bars), len(bars))
            calendar_tail = None if calendar is None else self._calendar_tail(calendar, bars[-1].open_time_ms)
            epoch_hex = self._content_epoch(
                symbol, interval, bars, excluded_ranges, instrument=instrument, calendar_id=calendar_id,
                calendar_tail=calendar_tail,
            )
            metadata: dict[str, Any] = {} if instrument is None else {"instrument": instrument}
            if calendar_id is not None:
                metadata["calendar_id"] = calendar_id
            if calendar_tail is not None:
                # D2i: whether the last week or month is final rests on this, kept with the revision.
                metadata["calendar_tail"] = calendar_tail
            manifest = self._write_staging_dataset(
                staging,
                dataset_id=dataset_id,
                epoch_hex=epoch_hex,
                name=name,
                symbol=symbol,
                interval=interval,
                options=options,
                bars=bars,
                excluded_ranges=excluded_ranges,
                resolved_columns=resolved_columns,
                manifest_metadata=metadata,
            )
            self._raise_if_cancelled(cancelled)
            published = self._publish(staging, dataset_id, epoch_hex, manifest, require_existing=revising)
            staging = None
            self._report_progress(progress, "completed", len(bars), len(bars))
            return published
        finally:
            if staging is not None and staging.exists():
                shutil.rmtree(staging)

    def import_user_market_trades(self, csv_path: Path, options: UserMarketTradeOptions) -> dict[str, Any]:
        from app.simulation.trade_bar_builder import TradeBarBuilder

        from .user_market_trades import USER_TRADE_SOURCE, read_market_trade_csv

        self.start()
        declaration = options.declaration()
        name = options.name.strip()
        symbol = options.symbol.strip().upper()
        dataset_id = options.dataset_id or f"local-{uuid.uuid4().hex}"
        if not name or not symbol or DATASET_ID_RE.fullmatch(dataset_id) is None:
            raise LocalDatasetError("A name, symbol, and valid dataset identity are required")
        bar_options = LocalImportOptions(name=name, symbol=symbol, interval="1m", volume_required=True,
                                         timestamp_unit=options.timestamp_unit,
                                         base_asset=options.base_asset, quote_asset=options.quote_asset)
        instrument = self._import_instrument(bar_options)
        if instrument is None or instrument["base_asset"] == instrument["quote_asset"]:
            raise LocalDatasetError("Declare distinct quantity and price assets", code="trade_units_required")
        if options.dataset_id is not None:
            current = self.get_manifest(dataset_id)
            if (current.get("source") != USER_TRADE_SOURCE or current["symbol"] != symbol
                    or current.get("instrument") != instrument
                    or current.get("market_trade_input", {}).get("kind") != options.trade_kind):
                raise LocalDatasetError("A revision must retain the trade kind, symbol and units", code="dataset_identity_mismatch")

        rows = read_market_trade_csv(csv_path, options)
        interval = parse_interval_spec("1m")
        assert interval is not None
        builder = TradeBarBuilder(interval.canonical)
        completed = []
        for ordinal, row in enumerate(rows, start=1):
            completed.extend(builder.push(row.event(ordinal)))
        # The local file explicitly declares its exclusive coverage boundary.
        # This final projection is for the library chart. The strategy still
        # derives bars only as the execution clock reveals the original trades.
        completed.extend(builder.close_before(options.coverage_end_ms))
        bars = [
            _NormalizedBar(
                open_time_ms=event.payload["open_time_ms"], close_time_ms=event.payload["close_time_ms"],
                open=event.payload["open"], high=event.payload["high"], low=event.payload["low"],
                close=event.payload["close"], volume=event.payload["volume"], quote_volume=None, trades=None,
                taker_buy_base=None, taker_buy_quote=None, is_closed=True, source_row=event.sequence,
            )
            for event in completed
        ]
        digest = hashlib.sha256(canonical_json({
            "source": USER_TRADE_SOURCE, "symbol": symbol, "instrument": instrument, **declaration,
        }).encode("utf-8"))
        for row in rows:
            digest.update(b"\n")
            digest.update(canonical_json(row.storage_row()).encode("utf-8"))
        epoch_hex = digest.hexdigest()
        staging = self.root / ".staging" / f"{dataset_id}-{uuid.uuid4().hex}"
        staging.mkdir()
        try:
            manifest = self._write_staging_dataset(
                staging, dataset_id=dataset_id, epoch_hex=epoch_hex, name=name, symbol=symbol,
                interval=interval, options=bar_options, bars=bars, excluded_ranges=[],
                resolved_columns={"time": "time", "volume": "quantity"},
                source=USER_TRADE_SOURCE, importer="candlescope.local.market-trades.v1",
                manifest_metadata={
                    "instrument": instrument, "exchange": "local", "market_type": "spot",
                    "market_trade_input": {**declaration, "row_count": len(rows),
                                           "first_sequence": rows[0].sequence, "last_sequence": rows[-1].sequence},
                },
                market_trades=(row.storage_row() for row in rows),
            )
            return self._publish(staging, dataset_id, epoch_hex, manifest, require_existing=options.dataset_id is not None)
        finally:
            if staging.exists():
                shutil.rmtree(staging)

    def open_user_market_trade_revision(self, dataset_id: str, data_epoch: str) -> tuple[dict[str, Any], Path]:
        from .user_market_trades import USER_TRADE_SOURCE

        manifest, revision = self._validated_pinned_revision_dir(dataset_id, data_epoch)
        if manifest.get("source") != USER_TRADE_SOURCE or not isinstance(manifest.get("market_trade_input"), dict):
            raise LocalDatasetError("Dataset is not a user market-trade source", code="FIDELITY_UNSUPPORTED")
        return manifest, revision / "bars.sqlite"

    def read_user_market_trades(
        self, dataset_id: str, data_epoch: str, *, start_ms: int, end_ms: int, max_rows: int,
        include_rows: bool,
    ) -> tuple[dict[str, Any], int, list[tuple[int, int, str, str, int]]]:
        manifest, database = self.open_user_market_trade_revision(dataset_id, data_epoch)
        declaration = manifest["market_trade_input"]
        if not declaration.get("coverage_start_ms", end_ms + 1) <= start_ms <= end_ms < declaration.get("coverage_end_ms_exclusive", 0):
            raise LocalDatasetError("Selected window is outside the declared trade coverage", code="DATA_COVERAGE_INCOMPLETE")
        try:
            connection = sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)
            try:
                parameters = (start_ms, end_ms)
                count, first, last = connection.execute(
                    "SELECT COUNT(*), MIN(source_sequence), MAX(source_sequence) FROM market_trades WHERE time_ms BETWEEN ? AND ?",
                    parameters,
                ).fetchone()
                if count < 1 or last - first + 1 != count:
                    raise LocalDatasetError("Trade window has missing or invalid source sequence", code="DATA_GAP_REJECTED")
                if count > max_rows:
                    raise LocalDatasetError("Trade window exceeds the event limit", code="BUDGET_EXCEEDED")
                rows = connection.execute(
                    "SELECT time_ms, source_sequence, price, quantity, buyer_maker FROM market_trades "
                    "WHERE time_ms BETWEEN ? AND ? ORDER BY time_ms, source_sequence", parameters,
                ).fetchall() if include_rows else []
            finally:
                connection.close()
        except sqlite3.DatabaseError as exc:
            raise LocalDatasetError("Market trade payload is unreadable", code="DATA_SNAPSHOT_MISMATCH") from exc
        return manifest, count, rows

    def freeze_host_bars(
        self,
        rows: Iterable[Mapping[str, Any] | object],
        *,
        dataset_id: str,
        name: str,
        exchange: str,
        market_type: str,
        symbol: str,
        interval: str,
        chart_context_hash: str,
        series_identity: KlineSeriesIdentity | None = None,
        calendar: Any | None = None,
    ) -> dict[str, Any]:
        """Publish closed Host K-lines through the canonical immutable store.

        This is deliberately a LocalDatasetService operation rather than a
        chart-context cache. The caller must obtain rows from the Host data
        facade; this method only validates, hashes, and publishes them.

        ``calendar`` is the series' trading calendar (ADR-DATA-002 D2). A
        session calendar decides which bars must follow each other, so a closed
        market is not a gap, and the manifest records its ``calendar_id``.
        """
        calendar = session_calendar(calendar)

        self.start()
        interval_spec = parse_interval_spec(interval)
        if interval_spec is None:
            raise LocalDatasetError(
                "The requested interval cannot be frozen exactly",
                code="interval_not_available",
            )
        normalized_exchange = str(exchange or "").strip().lower()
        normalized_market_type = str(market_type or "").strip().lower()
        normalized_symbol = str(symbol or "").strip().upper()
        if not normalized_exchange or not normalized_market_type or not normalized_symbol:
            raise LocalDatasetError(
                "Host market identity is incomplete",
                code="dataset_identity_mismatch",
            )
        if DATASET_ID_RE.fullmatch(dataset_id) is None:
            raise LocalDatasetError("dataset_id must match local-<32 lowercase hex>")
        revising = self._dataset_id_reserved(dataset_id)
        if revising:
            current = self.get_manifest(dataset_id)
            identity = (
                str(current.get("exchange") or "").lower(),
                str(current.get("market_type") or "").lower(),
                str(current.get("symbol") or "").upper(),
                str(current.get("interval") or ""),
                current.get("identity"),
            )
            expected = (
                normalized_exchange,
                normalized_market_type,
                normalized_symbol,
                interval_spec.canonical,
                series_identity.to_dict() if series_identity is not None else None,
            )
            if identity != expected:
                raise LocalDatasetError(
                    "A new revision must keep the Host market identity",
                    code="dataset_identity_mismatch",
                )

        bars: list[_NormalizedBar] = []
        previous_open: int | None = None
        for source_row, raw in enumerate(rows, start=1):
            open_time_value = self._host_value(raw, "open_time_ms")
            if open_time_value is None:
                time_seconds = self._host_value(raw, "time")
                if time_seconds is None:
                    raise LocalDatasetError(
                        "Host K-line is missing its open time",
                        code="host_data_invalid",
                    )
                open_ms = int(time_seconds) * 1000
            else:
                open_ms = int(open_time_value)
            aligned = (
                interval_spec.floor_ms(open_ms) == open_ms
                if calendar is None
                else calendar.first_expected_open(open_ms, open_ms, interval_spec.canonical) == open_ms
            )
            if not aligned:
                raise LocalDatasetError(
                    "Host K-line is not aligned to the requested interval",
                    code="interval_alignment_incompatible",
                )
            if previous_open is not None:
                if open_ms <= previous_open:
                    raise LocalDatasetError(
                        "Host K-lines are duplicated or out of order",
                        code="host_data_invalid",
                    )
                successor = (
                    interval_spec.next_ms(previous_open) == open_ms
                    if calendar is None
                    else follows(calendar, interval_spec.canonical, previous_open, open_ms)
                )
                if not successor:
                    raise LocalDatasetError(
                        "Host K-line coverage is incomplete",
                        code="host_coverage_incomplete",
                    )
            if not bool(self._host_value(raw, "is_closed", True)):
                raise LocalDatasetError(
                    "A forming Host K-line cannot enter an immutable snapshot",
                    code="host_data_not_final",
                )

            values = {
                key: self._host_decimal(raw, key, source_row)
                for key in ("open", "high", "low", "close")
            }
            if values["high"] < max(values["open"], values["close"]):
                raise LocalDatasetError("Host K-line high is invalid", code="host_data_invalid")
            if values["low"] > min(values["open"], values["close"]):
                raise LocalDatasetError("Host K-line low is invalid", code="host_data_invalid")
            volume_value = self._host_value(raw, "volume", 0)
            volume = self._host_decimal_value(volume_value, "volume", source_row)
            if volume < 0:
                raise LocalDatasetError(
                    "Host K-line volume is invalid", code="host_data_invalid"
                )
            optional_decimals = {
                key: self._host_optional_decimal(raw, key, source_row)
                for key in ("quote_volume", "taker_buy_base", "taker_buy_quote")
            }
            trades_value = self._host_value(raw, "trades")
            trades = None if trades_value is None else int(trades_value)
            if trades is not None and trades < 0:
                raise LocalDatasetError(
                    "Host K-line trades is invalid", code="host_data_invalid"
                )
            bars.append(
                _NormalizedBar(
                    open_time_ms=open_ms,
                    close_time_ms=(
                        interval_spec.next_ms(open_ms)
                        if calendar is None
                        else bucket_end_ms(calendar, open_ms, interval_spec.canonical)
                    ) - 1,
                    open=self._decimal_text(values["open"]),
                    high=self._decimal_text(values["high"]),
                    low=self._decimal_text(values["low"]),
                    close=self._decimal_text(values["close"]),
                    volume=self._decimal_text(volume),
                    quote_volume=self._optional_decimal_text(
                        optional_decimals["quote_volume"]
                    ),
                    trades=trades,
                    taker_buy_base=self._optional_decimal_text(
                        optional_decimals["taker_buy_base"]
                    ),
                    taker_buy_quote=self._optional_decimal_text(
                        optional_decimals["taker_buy_quote"]
                    ),
                    is_closed=True,
                    source_row=source_row,
                )
            )
            previous_open = open_ms
        if not bars:
            raise LocalDatasetError(
                "Host K-line query returned no closed rows",
                code="host_coverage_incomplete",
            )

        # ADR-DATA-002 D1: a snapshot of a non-default series records which one.
        # The exchange's own series adds nothing, so its epochs stay as they were.
        identity_metadata = (
            {"identity": series_identity.to_dict()} if series_identity is not None else {}
        )
        # ADR-DATA-002 D2: a session-calendar snapshot names its calendar, which
        # readers resolve to tell closures from gaps. Always-open series add nothing.
        if calendar is not None:
            identity_metadata["calendar_id"] = calendar.calendar_id
        base_epoch = self._content_epoch(normalized_symbol, interval_spec, bars, [])
        epoch_hex = hashlib.sha256(
            canonical_json(
                {
                    "content_epoch": base_epoch,
                    "exchange": normalized_exchange,
                    "market_type": normalized_market_type,
                    "chart_context_hash": chart_context_hash,
                    **identity_metadata,
                }
            ).encode("utf-8")
        ).hexdigest()
        options = LocalImportOptions(
            name=name.strip() or f"{normalized_symbol} chart snapshot",
            symbol=normalized_symbol,
            interval=interval_spec.canonical,
            dataset_id=dataset_id,
        )
        staging: Path | None = (
            self.root / ".staging" / f"{dataset_id}-{uuid.uuid4().hex}"
        )
        staging.mkdir(parents=True)
        try:
            manifest = self._write_staging_dataset(
                staging,
                dataset_id=dataset_id,
                epoch_hex=epoch_hex,
                name=options.name,
                symbol=normalized_symbol,
                interval=interval_spec,
                options=options,
                bars=bars,
                excluded_ranges=[],
                resolved_columns={
                    "time": "host.open_time_ms",
                    "open": "host.open",
                    "high": "host.high",
                    "low": "host.low",
                    "close": "host.close",
                    "volume": "host.volume",
                    "quote_volume": "host.quote_volume",
                    "trades": "host.trades",
                    "taker_buy_base": "host.taker_buy_base",
                    "taker_buy_quote": "host.taker_buy_quote",
                },
                source="host_chart_snapshot",
                importer="candlescope.host-chart-context.v1",
                manifest_metadata={
                    "exchange": normalized_exchange,
                    "market_type": normalized_market_type,
                    "chart_context_hash": chart_context_hash,
                    **identity_metadata,
                },
            )
            published = self._publish(staging, dataset_id, epoch_hex, manifest, require_existing=revising)
            staging = None
            return published
        finally:
            if staging is not None and staging.exists():
                shutil.rmtree(staging)

    @staticmethod
    def _host_value(raw: Mapping[str, Any] | object, key: str, default: Any = None) -> Any:
        if isinstance(raw, Mapping):
            return raw.get(key, default)
        return getattr(raw, key, default)

    @classmethod
    def _host_decimal(
        cls, raw: Mapping[str, Any] | object, key: str, source_row: int
    ) -> Decimal:
        return cls._host_decimal_value(cls._host_value(raw, key), key, source_row)

    @staticmethod
    def _host_decimal_value(value: Any, key: str, source_row: int) -> Decimal:
        try:
            parsed = Decimal(str(value))
        except (InvalidOperation, TypeError, ValueError) as exc:
            raise LocalDatasetError(
                f"Host row {source_row} has invalid {key}", code="host_data_invalid"
            ) from exc
        if not parsed.is_finite():
            raise LocalDatasetError(
                f"Host row {source_row} has invalid {key}", code="host_data_invalid"
            )
        return parsed

    @classmethod
    def _host_optional_decimal(
        cls, raw: Mapping[str, Any] | object, key: str, source_row: int
    ) -> Decimal | None:
        value = cls._host_value(raw, key)
        if value is None:
            return None
        parsed = cls._host_decimal_value(value, key, source_row)
        if parsed < 0:
            raise LocalDatasetError(
                f"Host row {source_row} has invalid {key}", code="host_data_invalid"
            )
        return parsed

    def import_parquet(
        self,
        parquet_path: Path,
        options: LocalImportOptions,
        *,
        progress: ProgressCallback | None = None,
        cancelled: CancellationCheck | None = None,
    ) -> dict[str, Any]:
        """Stream a local Parquet/Arrow table into the immutable CSV importer."""
        self.start()
        try:
            import pyarrow.parquet as pq
        except ImportError as exc:
            raise LocalDatasetError(
                "Parquet/Arrow import requires a local pyarrow install",
                code="FIDELITY_UNSUPPORTED",
            ) from exc
        self._raise_if_cancelled(cancelled)
        staging_csv = self.root / ".uploads" / f"{uuid.uuid4().hex}.csv"
        try:
            table_file = pq.ParquetFile(parquet_path)
            wrote_header = False
            with staging_csv.open("w", encoding="utf-8", newline="") as handle:
                writer: csv.DictWriter[str] | None = None
                for batch in table_file.iter_batches(batch_size=8_192):
                    self._raise_if_cancelled(cancelled)
                    frame = batch.to_pydict()
                    if not frame:
                        continue
                    length = len(next(iter(frame.values())))
                    if writer is None:
                        writer = csv.DictWriter(handle, fieldnames=list(frame))
                        writer.writeheader()
                        wrote_header = True
                    for index in range(length):
                        writer.writerow(
                            {key: "" if values[index] is None else values[index] for key, values in frame.items()}
                        )
            if not wrote_header:
                raise LocalDatasetError("Parquet table contains no rows")
            return self.import_csv(
                staging_csv, options, progress=progress, cancelled=cancelled
            )
        finally:
            staging_csv.unlink(missing_ok=True)

    def catalog_entry(self, dataset_id: str) -> dict[str, Any]:
        manifest = self.get_manifest(dataset_id)
        quality_path = self._revision_dir(dataset_id) / "quality-report.json"
        quality = {}
        if quality_path.is_file():
            try:
                quality = json.loads(quality_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                quality = {}
        return {
            "dataset_id": manifest["dataset_id"],
            "source": manifest.get("source") or "local_dataset",
            "checksum": manifest.get("sqlite_sha256") or manifest["data_epoch"],
            "coverage": {
                "rows": manifest.get("rows"),
                "first_open_ms": manifest.get("first_open_ms"),
                "last_open_ms": manifest.get("last_open_ms"),
                "interval": manifest.get("interval"),
                "timezone": manifest.get("timezone"),
            },
            "gap": {
                "excluded_range_count": manifest.get("excluded_range_count", 0),
                "status": quality.get("status") or "unknown",
            },
            "revision": manifest["data_epoch"],
            "symbol": manifest.get("symbol"),
            "name": manifest.get("name"),
        }

    def import_contract_history(
        self,
        bundle_path: Path,
        *,
        dataset_id: str,
        data_epoch: str,
    ) -> dict[str, Any]:
        """Attach verified contract history as a new immutable dataset revision."""
        self.start()
        current, source_revision = self._validated_revision_dir(dataset_id, data_epoch)
        try:
            descriptor = load_contract_history(Path(bundle_path))
        except MarketDatasetError as exc:
            raise LocalDatasetError(str(exc), code=exc.code) from exc
        if descriptor.identity["symbol"] != current["symbol"]:
            raise LocalDatasetError(
                "Contract history symbol does not match the dataset",
                code="dataset_identity_mismatch",
            )
        epoch_hex = hashlib.sha256(
            canonical_json(
                {
                    "schema_version": "candlescope.local.contract-revision.v1",
                    "parent_data_epoch": data_epoch,
                    "contract_bundle_hash": descriptor.bundle_hash,
                }
            ).encode("utf-8")
        ).hexdigest()
        staging: Path | None = (
            self.root / ".staging" / f"{dataset_id}-contract-{uuid.uuid4().hex}"
        )
        try:
            shutil.copytree(source_revision, staging)
            for name in ("contract-history.json", "contract-history.manifest.json"):
                (staging / name).unlink(missing_ok=True)
            temporary_bundle = staging / ".contract-history"
            write_contract_history(descriptor, temporary_bundle)
            for name in ("contract-history.json", "contract-history.manifest.json"):
                os.replace(temporary_bundle / name, staging / name)
            temporary_bundle.rmdir()
            manifest = json.loads(
                (staging / "manifest.json").read_text(encoding="utf-8")
            )
            manifest.update(
                {
                    "data_epoch": f"sha256:{epoch_hex}",
                    "parent_data_epoch": data_epoch,
                    "contract_history": {
                        "schema_version": descriptor.manifest["schema_version"],
                        "bundle_hash": descriptor.bundle_hash,
                        "role_hashes": dict(descriptor.role_hashes),
                        "roles": list(descriptor.role_hashes),
                    },
                    "imported_at": datetime.now(timezone.utc).isoformat(),
                }
            )
            self._write_json(staging / "manifest.json", manifest)
            quality = json.loads(
                (staging / "quality-report.json").read_text(encoding="utf-8")
            )
            quality["contract_history"] = descriptor.manifest
            self._write_json(staging / "quality-report.json", quality)
            receipt = json.loads(
                (staging / "import-receipt.json").read_text(encoding="utf-8")
            )
            receipt["contract_history"] = {
                "importer": "candlescope.contract-history.v1",
                "source_path": str(Path(bundle_path).resolve()),
                "bundle_hash": descriptor.bundle_hash,
            }
            self._write_json(staging / "import-receipt.json", receipt)
            published = self._publish(staging, dataset_id, epoch_hex, manifest, require_existing=True)
            staging = None
            return published
        except MarketDatasetError as exc:
            raise LocalDatasetError(str(exc), code=exc.code) from exc
        finally:
            if staging is not None and staging.exists():
                shutil.rmtree(staging)

    def _parse_csv(
        self,
        csv_path: Path,
        options: LocalImportOptions,
        interval: IntervalSpec,
        *,
        calendar: ExchangeDateCalendar | None = None,
        progress: ProgressCallback | None = None,
        cancelled: CancellationCheck | None = None,
    ) -> tuple[
        list[_NormalizedBar],
        list[dict[str, Any]],
        dict[str, str | None],
    ]:
        required = {
            "time": options.time_column,
            "open": options.open_column,
            "high": options.high_column,
            "low": options.low_column,
            "close": options.close_column,
        }
        optional = {
            "quote_volume": options.quote_volume_column,
            "trades": options.trades_column,
            "taker_buy_base": options.taker_buy_base_column,
            "taker_buy_quote": options.taker_buy_quote_column,
        }
        bars: list[_NormalizedBar] = []
        gaps: list[dict[str, Any]] = []
        try:
            timezone_info = ZoneInfo(options.timezone_name)
        except ZoneInfoNotFoundError as exc:
            raise LocalDatasetError(
                f"Unknown timezone: {options.timezone_name}"
            ) from exc

        with Path(csv_path).open("r", encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle)
            if reader.fieldnames is None:
                raise LocalDatasetError("CSV must contain a header row")
            resolved_columns = self._resolve_columns(
                reader.fieldnames,
                {
                    **required,
                    "volume": options.volume_column,
                    **{key: column for key, column in optional.items() if column},
                },
                optional_missing=set() if options.volume_required else {"volume"},
            )
            required = {key: resolved_columns[key] for key in required}
            optional = {key: resolved_columns.get(key) for key in optional}

            previous_open: int | None = None
            fixed_alignment_offset_ms: int | None = None
            for source_row, row in enumerate(reader, start=2):
                if source_row % 1_000 == 0:
                    self._raise_if_cancelled(cancelled)
                    self._report_progress(progress, "parsing", source_row - 2, None)
                if not any((value or "").strip() for value in row.values()):
                    continue
                open_ms = self._parse_time(
                    row.get(required["time"], ""),
                    options.timestamp_unit,
                    timezone_info,
                    source_row,
                )
                if calendar is not None:
                    self._require_calendar_session(calendar, open_ms, source_row)
                elif interval.alignment is IntervalAlignment.FIXED_EPOCH:
                    row_offset_ms = open_ms % interval.nominal_ms
                    if fixed_alignment_offset_ms is None:
                        fixed_alignment_offset_ms = row_offset_ms
                    elif row_offset_ms != fixed_alignment_offset_ms:
                        raise LocalDatasetError(
                            f"Row {source_row}: timestamp phase does not match "
                            f"the first {interval.canonical} bar"
                        )
                elif interval.floor_ms(open_ms) != open_ms:
                    raise LocalDatasetError(
                        f"Row {source_row}: timestamp is not aligned to {interval.canonical}"
                    )
                if previous_open is not None and open_ms <= previous_open:
                    relation = (
                        "duplicate" if open_ms == previous_open else "out of order"
                    )
                    raise LocalDatasetError(f"Row {source_row}: {relation} timestamp")

                values = {
                    key: self._parse_decimal(row.get(column, ""), key, source_row)
                    for key, column in required.items()
                    if key != "time"
                }
                volume_column = resolved_columns["volume"]
                volume = (
                    self._parse_decimal(
                        row.get(volume_column, ""), "volume", source_row
                    )
                    if volume_column is not None
                    else None
                )
                if values["high"] < max(values["open"], values["close"]):
                    raise LocalDatasetError(
                        f"Row {source_row}: high is below open or close"
                    )
                if values["low"] > min(values["open"], values["close"]):
                    raise LocalDatasetError(
                        f"Row {source_row}: low is above open or close"
                    )
                if values["low"] > values["high"]:
                    raise LocalDatasetError(f"Row {source_row}: low exceeds high")
                if volume is not None and volume < 0:
                    raise LocalDatasetError(
                        f"Row {source_row}: volume must be non-negative"
                    )

                parsed_optional: dict[str, Any] = {}
                for key, column in optional.items():
                    raw = (row.get(column, "") if column else "").strip()
                    if not raw:
                        parsed_optional[key] = None
                    elif key == "trades":
                        try:
                            parsed_optional[key] = int(raw)
                        except ValueError as exc:
                            raise LocalDatasetError(
                                f"Row {source_row}: trades must be an integer"
                            ) from exc
                        if parsed_optional[key] < 0:
                            raise LocalDatasetError(
                                f"Row {source_row}: trades must be non-negative"
                            )
                    else:
                        parsed_optional[key] = self._parse_decimal(raw, key, source_row)
                        if parsed_optional[key] < 0:
                            raise LocalDatasetError(
                                f"Row {source_row}: {key} must be non-negative"
                            )

                if previous_open is not None:
                    expected = (
                        interval.next_ms(previous_open)
                        if calendar is None
                        # A closure between two sessions is not a gap; a
                        # missing session (a suspension) is.
                        else calendar.next_expected_open(previous_open, interval.canonical)
                    )
                    if open_ms != expected:
                        gaps.append(
                            {
                                "start_ms": expected,
                                "end_ms": open_ms,
                                "reason": "source_gap",
                                "missing_bars": (
                                    self._count_missing(interval, expected, open_ms)
                                    if calendar is None
                                    else calendar.count_expected(expected, open_ms - 1, interval.canonical)
                                ),
                            }
                        )
                bars.append(
                    _NormalizedBar(
                        open_time_ms=open_ms,
                        close_time_ms=interval.next_ms(open_ms) - 1,
                        open=self._decimal_text(values["open"]),
                        high=self._decimal_text(values["high"]),
                        low=self._decimal_text(values["low"]),
                        close=self._decimal_text(values["close"]),
                        volume=(
                            self._decimal_text(volume) if volume is not None else None
                        ),
                        quote_volume=self._optional_decimal_text(
                            parsed_optional["quote_volume"]
                        ),
                        trades=parsed_optional["trades"],
                        taker_buy_base=self._optional_decimal_text(
                            parsed_optional["taker_buy_base"]
                        ),
                        taker_buy_quote=self._optional_decimal_text(
                            parsed_optional["taker_buy_quote"]
                        ),
                        is_closed=True,
                        source_row=source_row,
                    )
                )
                previous_open = open_ms

        if not bars:
            raise LocalDatasetError("CSV contains no data rows")
        if not options.last_bar_closed:
            last = bars[-1]
            bars[-1] = _NormalizedBar(**{**asdict(last), "is_closed": False})
        return bars, gaps, resolved_columns

    @staticmethod
    def _report_progress(
        callback: ProgressCallback | None,
        stage: str,
        processed: int,
        total: int | None,
    ) -> None:
        if callback is not None:
            callback(stage, processed, total)

    @staticmethod
    def _raise_if_cancelled(cancelled: CancellationCheck | None) -> None:
        if cancelled is not None and cancelled():
            raise LocalDatasetError("Import cancelled", code="job_cancelled")

    @staticmethod
    def _resolve_columns(
        fieldnames: list[str],
        configured: dict[str, str],
        *,
        optional_missing: set[str] | None = None,
    ) -> dict[str, str | None]:
        optional_missing = optional_missing or set()
        folded: dict[str, list[str]] = {}
        for fieldname in fieldnames:
            folded.setdefault(fieldname.strip().casefold(), []).append(fieldname)

        resolved: dict[str, str | None] = {}
        missing: list[str] = []
        for logical_name, requested in configured.items():
            if requested in fieldnames:
                resolved[logical_name] = requested
                continue
            matches = folded.get(requested.strip().casefold(), [])
            if len(matches) == 1:
                resolved[logical_name] = matches[0]
            elif len(matches) > 1:
                raise LocalDatasetError(
                    f"CSV column is ambiguous ignoring case: {requested}"
                )
            elif logical_name in optional_missing:
                resolved[logical_name] = None
            else:
                alias_hit: str | None = None
                for alias in COLUMN_ALIASES.get(logical_name, ()):
                    matches = folded.get(alias.casefold(), [])
                    if len(matches) == 1:
                        alias_hit = matches[0]
                        break
                    if len(matches) > 1:
                        raise LocalDatasetError(
                            f"CSV column is ambiguous ignoring case: {alias}"
                        )
                if alias_hit is not None:
                    resolved[logical_name] = alias_hit
                else:
                    missing.append(requested)

        if missing:
            raise LocalDatasetError(
                f"CSV columns not found: {', '.join(sorted(set(missing)))}"
            )
        return resolved

    @staticmethod
    def _parse_decimal(raw: str | None, field: str, row: int) -> Decimal:
        try:
            value = Decimal((raw or "").strip())
        except (InvalidOperation, ValueError) as exc:
            raise LocalDatasetError(f"Row {row}: {field} is not a number") from exc
        if not value.is_finite():
            raise LocalDatasetError(f"Row {row}: {field} must be finite")
        return value

    @staticmethod
    def _decimal_text(value: Decimal) -> str:
        normalized = value.normalize()
        text = format(normalized, "f")
        return "0" if text in {"-0", ""} else text

    @classmethod
    def _optional_decimal_text(cls, value: Decimal | None) -> str | None:
        return None if value is None else cls._decimal_text(value)

    @staticmethod
    def _parse_time(raw: str, unit: str, timezone_info: ZoneInfo, row: int) -> int:
        value = raw.strip()
        normalized_unit = unit.strip().lower()
        if normalized_unit not in {"auto", "s", "ms", "iso"}:
            raise LocalDatasetError("timestamp_unit must be auto, s, ms, or iso")
        try:
            if normalized_unit == "iso" or (
                normalized_unit == "auto"
                and not re.fullmatch(r"[+-]?\d+(?:\.\d+)?", value)
            ):
                parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
                if parsed.tzinfo is None:
                    local = parsed.replace(tzinfo=timezone_info)
                    # ZoneInfo attaches an offset even inside a spring-forward gap.
                    parsed_utc = local.astimezone(timezone.utc)
                    if parsed_utc.astimezone(timezone_info).replace(tzinfo=None) != parsed:
                        raise ValueError
                    parsed = parsed_utc
                # Whole-number arithmetic: a float timestamp can land just below an exact millisecond. A finer
                # time is refused, as a finer number is below, rather than cut to a different time.
                milliseconds, finer = divmod(parsed - _EPOCH, timedelta(milliseconds=1))
                if finer:
                    raise ValueError
                return milliseconds
            number = Decimal(value)
            if not number.is_finite():
                raise ValueError
            if normalized_unit == "auto":
                normalized_unit = (
                    "ms" if abs(number) >= Decimal("100000000000") else "s"
                )
            multiplier = 1000 if normalized_unit == "s" else 1
            milliseconds = number * multiplier
            if milliseconds != milliseconds.to_integral_value():
                raise ValueError
            return int(milliseconds)
        except (ValueError, InvalidOperation, OverflowError) as exc:
            raise LocalDatasetError(f"Row {row}: invalid timestamp {value!r}") from exc

    @staticmethod
    def _count_missing(interval: IntervalSpec, expected: int, current: int) -> int:
        if current <= expected:
            return 0
        if interval.alignment.value != "calendar_month":
            return max(0, (current - expected) // interval.nominal_ms)
        count = 0
        cursor = expected
        while cursor < current:
            count += 1
            cursor = interval.next_ms(cursor)
        return count

    @staticmethod
    def _import_calendar(
        calendar_id: str | None, interval: IntervalSpec
    ) -> ExchangeDateCalendar | None:
        if calendar_id is None:
            return None
        declared = IMPORT_CALENDARS.get(calendar_id)
        if declared is None:
            raise LocalDatasetError(
                f"Unknown trading calendar: {calendar_id}", code="calendar_unknown"
            )
        if interval.canonical not in declared["intervals"]:
            allowed = ", ".join(declared["intervals"])
            raise LocalDatasetError(
                f"The {calendar_id} calendar supports {allowed} bars only, not {interval.canonical}",
                code="calendar_interval_unsupported",
            )
        calendar = calendar_by_id(calendar_id)
        if not isinstance(calendar, ExchangeDateCalendar):  # pragma: no cover - registry wiring
            raise LocalDatasetError(
                f"Trading calendar is unavailable: {calendar_id}", code="calendar_unknown"
            )
        return calendar

    @staticmethod
    def _require_calendar_session(
        calendar: ExchangeDateCalendar, open_ms: int, source_row: int
    ) -> None:
        try:
            label = datetime.fromtimestamp(open_ms / 1000, timezone.utc).isoformat().replace("+00:00", "Z")
        except (OverflowError, OSError, ValueError):
            # Far outside what a date can hold; the range check below still names the row.
            label = f"{open_ms} ms"
        if open_ms >= calendar.known_end_ms:
            raise LocalDatasetError(
                f"Row {source_row}: {label} is after {calendar.known_through.isoformat()}, "
                f"the last date the {calendar.calendar_id} calendar knows",
                code="calendar_range_unavailable",
            )
        if not calendar.is_session_open(open_ms):
            raise LocalDatasetError(
                f"Row {source_row}: {label} is not a trading day on the {calendar.calendar_id} calendar. "
                "Daily bars on a trading calendar open at 00:00 UTC on their trading date",
                code="calendar_session_mismatch",
            )

    @staticmethod
    def _import_instrument(options: LocalImportOptions) -> dict[str, str] | None:
        base = (options.base_asset or "").strip().upper()
        quote = (options.quote_asset or "").strip().upper()
        if not base and not quote:
            return None
        if any(re.fullmatch(r"[A-Z0-9][A-Z0-9._-]{0,31}", asset) is None for asset in (base, quote)):
            raise LocalDatasetError("Declare both quantity asset and price quote asset (1-32 ASCII asset characters)")
        return {"base_asset": base, "quote_asset": quote, "volume_unit": "base_asset"}

    @staticmethod
    def _calendar_tail(calendar: ExchangeDateCalendar, last_open_ms: int) -> dict[str, str | None]:
        """The first session after the data, or the end of the known schedule when there is none."""
        try:
            following = calendar.next_expected_open(int(last_open_ms), "1d")
        except ValueError:  # no session left in the known schedule
            return {"session_after_data": None, "known_through": calendar.known_through.isoformat()}
        return {"session_after_data": datetime.fromtimestamp(following / 1000, timezone.utc).date().isoformat()}

    @staticmethod
    def _content_epoch(
        symbol: str,
        interval: IntervalSpec,
        bars: Iterable[_NormalizedBar],
        gaps: list[dict[str, Any]],
        *,
        instrument: Mapping[str, str] | None = None,
        calendar_id: str | None = None,
        calendar_tail: Mapping[str, str | None] | None = None,
    ) -> str:
        digest = hashlib.sha256()
        identity = {
            "schema_version": SCHEMA_VERSION,
            "symbol": symbol,
            "interval": interval.canonical,
            "alignment": interval.alignment.value,
        }
        if instrument is not None:
            identity["instrument"] = dict(instrument)
        # Datasets without a calendar keep the epochs they always had.
        if calendar_id is not None:
            identity["calendar_id"] = calendar_id
        # D2i: whether the last week or month is final; a newer calendar that settles it
        # makes a new revision instead of keeping the old answer.
        if calendar_tail is not None:
            identity["calendar_tail"] = dict(calendar_tail)
        digest.update(
            json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()
        )
        for bar in bars:
            digest.update(b"\n")
            digest.update(
                json.dumps(asdict(bar), sort_keys=True, separators=(",", ":")).encode()
            )
        digest.update(b"\n")
        digest.update(json.dumps(gaps, sort_keys=True, separators=(",", ":")).encode())
        return digest.hexdigest()

    def _write_staging_dataset(
        self,
        staging: Path,
        *,
        dataset_id: str,
        epoch_hex: str,
        name: str,
        symbol: str,
        interval: IntervalSpec,
        options: LocalImportOptions,
        bars: list[_NormalizedBar],
        excluded_ranges: list[dict[str, Any]],
        resolved_columns: dict[str, str | None],
        source: str = "local_dataset",
        importer: str = "candlescope.local.csv.v1",
        manifest_metadata: Mapping[str, Any] | None = None,
        market_trades: Iterable[tuple[int, int, str, str, bool]] | None = None,
    ) -> dict[str, Any]:
        db_path = staging / "bars.sqlite"
        connection = sqlite3.connect(db_path)
        try:
            connection.executescript(
                """
                PRAGMA journal_mode=DELETE;
                PRAGMA synchronous=FULL;
                CREATE TABLE bars (
                    open_time_ms INTEGER PRIMARY KEY,
                    close_time_ms INTEGER NOT NULL,
                    open TEXT NOT NULL,
                    high TEXT NOT NULL,
                    low TEXT NOT NULL,
                    close TEXT NOT NULL,
                    volume TEXT,
                    quote_volume TEXT,
                    trades INTEGER,
                    taker_buy_base TEXT,
                    taker_buy_quote TEXT,
                    is_closed INTEGER NOT NULL,
                    source_row INTEGER NOT NULL
                );
                CREATE TABLE excluded_ranges (
                    start_ms INTEGER NOT NULL,
                    end_ms INTEGER NOT NULL,
                    reason TEXT NOT NULL,
                    missing_bars INTEGER NOT NULL
                );
                """
            )
            connection.executemany(
                """
                INSERT INTO bars VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        bar.open_time_ms,
                        bar.close_time_ms,
                        bar.open,
                        bar.high,
                        bar.low,
                        bar.close,
                        bar.volume,
                        bar.quote_volume,
                        bar.trades,
                        bar.taker_buy_base,
                        bar.taker_buy_quote,
                        int(bar.is_closed),
                        bar.source_row,
                    )
                    for bar in bars
                ],
            )
            connection.executemany(
                "INSERT INTO excluded_ranges VALUES (?, ?, ?, ?)",
                [
                    (gap["start_ms"], gap["end_ms"], gap["reason"], gap["missing_bars"])
                    for gap in excluded_ranges
                ],
            )
            if market_trades is not None:
                connection.execute(
                    "CREATE TABLE market_trades (time_ms INTEGER NOT NULL, source_sequence INTEGER NOT NULL, "
                    "price TEXT NOT NULL, quantity TEXT NOT NULL, buyer_maker INTEGER NOT NULL, "
                    "PRIMARY KEY(time_ms, source_sequence)) WITHOUT ROWID",
                )
                connection.executemany("INSERT INTO market_trades VALUES (?, ?, ?, ?, ?)", market_trades)
            check = connection.execute("PRAGMA quick_check").fetchone()
            if not check or check[0] != "ok":
                raise LocalDatasetError("SQLite integrity validation failed")
            connection.commit()
        finally:
            connection.close()

        sqlite_sha256 = self._file_sha256(db_path)
        now = datetime.now(timezone.utc).isoformat()
        manifest = {
            "schema_version": SCHEMA_VERSION,
            "dataset_id": dataset_id,
            "data_epoch": f"sha256:{epoch_hex}",
            "name": name,
            "source": source,
            "symbol": symbol,
            "interval": interval.canonical,
            "bar_basis": BarBasis(interval).to_dict(),
            "volume_available": resolved_columns["volume"] is not None,
            "alignment": interval.alignment.value,
            "alignment_offset_ms": (
                bars[0].open_time_ms % interval.nominal_ms
                if interval.alignment is IntervalAlignment.FIXED_EPOCH
                else 0
            ),
            "timezone": options.timezone_name,
            "timestamp_semantics": "bar_open",
            "rows": len(bars),
            "first_open_ms": bars[0].open_time_ms,
            "last_open_ms": bars[-1].open_time_ms,
            "all_rows_final": all(bar.is_closed for bar in bars),
            "excluded_range_count": len(excluded_ranges),
            "sqlite_sha256": sqlite_sha256,
            "imported_at": now,
            **dict(manifest_metadata or {}),
        }
        quality = {
            "status": "accepted_with_gaps" if excluded_ranges else "accepted",
            "rows": len(bars),
            "excluded_ranges": excluded_ranges,
            "duplicates": 0,
            "out_of_order": 0,
            "invalid_rows": 0,
            "volume_available": resolved_columns["volume"] is not None,
            "missing_volume_rows": (
                0 if resolved_columns["volume"] is not None else len(bars)
            ),
        }
        receipt = {
            "importer": importer,
            "imported_at": now,
            "columns": {
                f"{key}_column": value
                for key, value in resolved_columns.items()
                if value
            },
            "timestamp_unit": options.timestamp_unit,
            "timezone": options.timezone_name,
            "volume_required": options.volume_required,
        }
        calendar_id = (manifest_metadata or {}).get("calendar_id")
        if calendar_id is not None:
            calendar = calendar_by_id(str(calendar_id))
            receipt["calendar"] = {
                "calendar_id": calendar_id,
                "source": getattr(calendar, "source", None),
                "known_through": (
                    calendar.known_through.isoformat()
                    if isinstance(calendar, ExchangeDateCalendar)
                    else None
                ),
            }
        self._write_json(staging / "manifest.json", manifest)
        self._write_json(staging / "quality-report.json", quality)
        self._write_json(staging / "import-receipt.json", receipt)
        return manifest

    def _publish(
        self,
        staging: Path,
        dataset_id: str,
        epoch_hex: str,
        manifest: dict[str, Any],
        *,
        require_existing: bool = False,
    ) -> dict[str, Any]:
        dataset_root = self.root / dataset_id
        with _PUBLICATION_LOCK:
            if dataset_root.is_dir():
                self._install_revision(dataset_root, staging, epoch_hex, manifest)
            elif require_existing:
                raise LocalDatasetError("Dataset moved to Trash during import", code="dataset_not_found")
            else:
                # A first publication becomes visible only as a complete dataset.
                with TemporaryDirectory(dir=self.root / ".staging") as directory:
                    self._install_revision(Path(directory), staging, epoch_hex, manifest)
                    os.rename(directory, dataset_root)
            return self.get_manifest(dataset_id)

    def _install_revision(
        self,
        dataset_root: Path,
        staging: Path,
        epoch_hex: str,
        manifest: dict[str, Any],
    ) -> None:
        metadata_path = dataset_root / "library.json"
        if not metadata_path.exists():
            self._write_json(
                metadata_path,
                {
                    "name": manifest["name"],
                    "archived": False,
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                },
            )
        target = dataset_root / epoch_hex
        try:
            os.rename(staging, target)
        except OSError as exc:
            if exc.errno not in {errno.EEXIST, errno.ENOTEMPTY} or not target.is_dir():
                raise
            # Concurrent publication of the same content epoch already won.
            shutil.rmtree(staging)
        self._write_json(
            dataset_root / "current.json",
            {"data_epoch": manifest["data_epoch"], "revision": epoch_hex},
        )

    @staticmethod
    def _write_json(path: Path, payload: dict[str, Any], *, compact: bool = False) -> None:
        # Revision hashes already make project and cache paths long on Windows.
        temporary = path.with_name(f".{uuid.uuid4().hex}.tmp")
        with temporary.open("w", encoding="utf-8", newline="\n") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=None if compact else 2,
                      separators=(",", ":") if compact else None, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)

    @staticmethod
    def _file_sha256(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()

    def read_analysis_cache(
        self,
        dataset_id: str,
        *,
        data_epoch: str,
        cache_key: str,
    ) -> dict[str, Any] | None:
        self._validated_revision_dir(dataset_id, data_epoch)
        if re.fullmatch(r"[0-9a-f]{64}", cache_key) is None:
            raise ValueError("cache_key must be a SHA-256 hex digest")
        path = (
            self.root
            / ".cache"
            / dataset_id
            / data_epoch.removeprefix("sha256:")
            / f"{cache_key}.json"
        )
        try:
            # Cache corruption is a miss; immutable source validation above is
            # still mandatory even when a result file exists.
            if path.stat().st_size > 64 * 1024 * 1024:
                return None
            envelope = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(envelope, dict) or envelope.get("schema") != "local-analysis-cache/2":
                return None
            payload = envelope.get("payload")
            encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
            if envelope.get("sha256") != hashlib.sha256(encoded).hexdigest():
                return None
            return payload if isinstance(payload, dict) else None
        except (OSError, ValueError, TypeError):
            return None

    def write_analysis_cache(
        self,
        dataset_id: str,
        *,
        data_epoch: str,
        cache_key: str,
        payload: dict[str, Any],
    ) -> None:
        self._validated_revision_dir(dataset_id, data_epoch)
        if re.fullmatch(r"[0-9a-f]{64}", cache_key) is None:
            raise ValueError("cache_key must be a SHA-256 hex digest")
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
        if len(encoded) > 32 * 1024 * 1024:
            return
        directory = (
            self.root / ".cache" / dataset_id / data_epoch.removeprefix("sha256:")
        )
        directory.mkdir(parents=True, exist_ok=True)
        self._write_json(directory / f"{cache_key}.json", {
            "schema": "local-analysis-cache/2",
            "sha256": hashlib.sha256(encoded).hexdigest(), "payload": payload,
        }, compact=True)

    def list_datasets(self, *, include_archived: bool = False) -> list[dict[str, Any]]:
        if not self.root.exists():
            return []
        manifests = []
        for candidate in sorted(self.root.iterdir()):
            if candidate.is_dir() and DATASET_ID_RE.fullmatch(candidate.name):
                try:
                    manifest = self.get_manifest(candidate.name)
                    if include_archived or not manifest["archived"]:
                        manifests.append(manifest)
                except LocalDatasetError:
                    continue
        return sorted(manifests, key=lambda item: item["imported_at"], reverse=True)

    def _revision_dir(self, dataset_id: str) -> Path:
        if DATASET_ID_RE.fullmatch(dataset_id) is None:
            raise LocalDatasetError("Invalid dataset id", code="dataset_not_found")
        current_path = self.root / dataset_id / "current.json"
        try:
            current = json.loads(current_path.read_text(encoding="utf-8"))
            revision = current["revision"]
            data_epoch = current["data_epoch"]
        except (OSError, KeyError, json.JSONDecodeError) as exc:
            raise LocalDatasetError(
                "Dataset not found", code="dataset_not_found"
            ) from exc
        if (
            not isinstance(revision, str)
            or EPOCH_RE.fullmatch(revision) is None
            or data_epoch != f"sha256:{revision}"
        ):
            raise LocalDatasetError("Invalid dataset revision", code="dataset_corrupt")
        path = self.root / dataset_id / revision
        if not path.is_dir():
            raise LocalDatasetError(
                "Dataset revision not found", code="dataset_corrupt"
            )
        return path

    def _active_revision(self, dataset_id: str) -> tuple[dict[str, Any], Path]:
        """Resolve the active manifest and its immutable directory exactly once."""
        return self._read_revision(dataset_id, self._revision_dir(dataset_id))

    def _read_revision(self, dataset_id: str, revision_dir: Path) -> tuple[dict[str, Any], Path]:
        try:
            manifest = json.loads(
                (revision_dir / "manifest.json").read_text(
                    encoding="utf-8"
                )
            )
        except (OSError, json.JSONDecodeError) as exc:
            raise LocalDatasetError(
                "Dataset manifest is unreadable", code="dataset_corrupt"
            ) from exc
        if (
            not isinstance(manifest, dict)
            or manifest.get("dataset_id") != dataset_id
            or manifest.get("data_epoch") != f"sha256:{revision_dir.name}"
        ):
            raise LocalDatasetError(
                "Dataset manifest identity is invalid", code="dataset_corrupt"
            )
        manifest.setdefault("volume_available", True)
        self._validate_bar_basis(manifest)
        return manifest, revision_dir

    @staticmethod
    def _validate_bar_basis(manifest: dict[str, Any]) -> None:
        definition = manifest.get("bar_basis")
        if definition is None:  # Old frozen datasets retain their original contract.
            if "~c" in str(manifest.get("interval", "")):
                raise LocalDatasetError("Calendar dataset is missing its boundary definition", code="dataset_corrupt")
            return
        try:
            basis = BarBasis.restore(definition)
            if basis.spec.canonical != manifest["interval"]:
                raise ValueError("interval mismatch")
        except (ValueError, KeyError, TypeError) as exc:
            raise LocalDatasetError("Dataset boundary definition is unavailable or inconsistent", code="dataset_corrupt") from exc

    def get_manifest(self, dataset_id: str) -> dict[str, Any]:
        manifest, _revision_dir = self._active_revision(dataset_id)
        metadata = self._read_library_metadata(dataset_id, manifest)
        manifest["name"] = metadata["name"]
        manifest["archived"] = metadata["archived"]
        manifest["revision_count"] = len(self.list_revisions(dataset_id))
        return manifest

    def _read_library_metadata(
        self,
        dataset_id: str,
        manifest: dict[str, Any],
    ) -> dict[str, Any]:
        path = self.root / dataset_id / "library.json"
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {"name": manifest["name"], "archived": False}
        except (OSError, json.JSONDecodeError) as exc:
            raise LocalDatasetError(
                "Dataset library metadata is unreadable", code="dataset_corrupt"
            ) from exc
        name = payload.get("name")
        archived = payload.get("archived", False)
        if (
            not isinstance(name, str)
            or not name.strip()
            or not isinstance(archived, bool)
        ):
            raise LocalDatasetError(
                "Dataset library metadata is invalid", code="dataset_corrupt"
            )
        return {"name": name.strip(), "archived": archived}

    def update_library_metadata(
        self,
        dataset_id: str,
        *,
        name: str | None = None,
        archived: bool | None = None,
    ) -> dict[str, Any]:
        manifest = self.get_manifest(dataset_id)
        current = self._read_library_metadata(dataset_id, manifest)
        if name is not None:
            name = name.strip()
            if not name:
                raise LocalDatasetError("Dataset name is required")
            current["name"] = name
        if archived is not None:
            current["archived"] = bool(archived)
        current["updated_at"] = datetime.now(timezone.utc).isoformat()
        self._write_json(self.root / dataset_id / "library.json", current)
        return self.get_manifest(dataset_id)

    def trash_dataset(self, dataset_id: str) -> dict[str, Any]:
        with _PUBLICATION_LOCK:
            return self._trash_dataset(dataset_id)

    def _trash_dataset(self, dataset_id: str) -> dict[str, Any]:
        manifest = self.get_manifest(dataset_id)
        trash_id = f"trash-{uuid.uuid4().hex}"
        trash_root = self.root / ".trash" / trash_id
        trash_root.mkdir(parents=True)
        self._write_json(
            trash_root / "entry.json",
            {
                "trash_id": trash_id,
                "dataset_id": dataset_id,
                "name": manifest["name"],
                "deleted_at": datetime.now(timezone.utc).isoformat(),
            },
        )
        os.replace(self.root / dataset_id, trash_root / dataset_id)
        return json.loads((trash_root / "entry.json").read_text(encoding="utf-8"))

    def list_trash(self) -> list[dict[str, Any]]:
        self.start()
        entries: list[dict[str, Any]] = []
        for candidate in (self.root / ".trash").iterdir():
            try:
                payload = json.loads(
                    (candidate / "entry.json").read_text(encoding="utf-8")
                )
            except (OSError, json.JSONDecodeError):
                continue
            if isinstance(payload, dict):
                entries.append(payload)
        return sorted(
            entries, key=lambda item: str(item.get("deleted_at", "")), reverse=True
        )

    def restore_trash(self, trash_id: str) -> dict[str, Any]:
        if re.fullmatch(r"trash-[0-9a-f]{32}", trash_id) is None:
            raise LocalDatasetError("Trash entry not found", code="dataset_not_found")
        trash_root = self.root / ".trash" / trash_id
        try:
            entry = json.loads((trash_root / "entry.json").read_text(encoding="utf-8"))
            dataset_id = entry["dataset_id"]
        except (OSError, KeyError, json.JSONDecodeError) as exc:
            raise LocalDatasetError(
                "Trash entry not found", code="dataset_not_found"
            ) from exc
        target = self.root / dataset_id
        if target.exists():
            raise LocalDatasetError(
                "A dataset with this identity already exists",
                code="dataset_identity_conflict",
            )
        os.replace(trash_root / dataset_id, target)
        shutil.rmtree(trash_root)
        return self.get_manifest(dataset_id)

    def _specific_revision_dir(self, dataset_id: str, data_epoch: str) -> Path:
        if DATASET_ID_RE.fullmatch(dataset_id) is None:
            raise LocalDatasetError("Dataset not found", code="dataset_not_found")
        revision = data_epoch.removeprefix("sha256:")
        if EPOCH_RE.fullmatch(revision) is None:
            raise LocalDatasetError(
                "Dataset revision not found", code="dataset_not_found"
            )
        path = self.root / dataset_id / revision
        if not path.is_dir():
            raise LocalDatasetError(
                "Dataset revision not found", code="dataset_not_found"
            )
        return path

    def list_revisions(self, dataset_id: str) -> list[dict[str, Any]]:
        dataset_root = self.root / dataset_id
        if not dataset_root.is_dir() or DATASET_ID_RE.fullmatch(dataset_id) is None:
            raise LocalDatasetError("Dataset not found", code="dataset_not_found")
        current_dir = self._revision_dir(dataset_id).name
        revisions: list[dict[str, Any]] = []
        for candidate in dataset_root.iterdir():
            if not candidate.is_dir() or EPOCH_RE.fullmatch(candidate.name) is None:
                continue
            try:
                manifest = json.loads(
                    (candidate / "manifest.json").read_text(encoding="utf-8")
                )
                quality = json.loads(
                    (candidate / "quality-report.json").read_text(encoding="utf-8")
                )
            except (OSError, json.JSONDecodeError):
                continue
            revisions.append(
                {
                    **manifest,
                    "current": candidate.name == current_dir,
                    "quality_status": quality.get("status", "unknown"),
                }
            )
        return sorted(revisions, key=lambda item: item["imported_at"], reverse=True)

    def revision_details(self, dataset_id: str, data_epoch: str) -> dict[str, Any]:
        revision_dir = self._specific_revision_dir(dataset_id, data_epoch)
        try:
            manifest = json.loads(
                (revision_dir / "manifest.json").read_text(encoding="utf-8")
            )
            quality = json.loads(
                (revision_dir / "quality-report.json").read_text(encoding="utf-8")
            )
            receipt = json.loads(
                (revision_dir / "import-receipt.json").read_text(encoding="utf-8")
            )
        except (OSError, json.JSONDecodeError) as exc:
            raise LocalDatasetError(
                "Dataset revision is unreadable", code="dataset_corrupt"
            ) from exc
        return {"manifest": manifest, "quality": quality, "receipt": receipt}

    def activate_revision(
        self,
        dataset_id: str,
        *,
        data_epoch: str,
        expected_current_epoch: str,
    ) -> dict[str, Any]:
        current = self.get_manifest(dataset_id)
        if current["data_epoch"] != expected_current_epoch:
            raise LocalDatasetError(
                "Dataset revision changed; reload it before continuing",
                code="dataset_revision_changed",
            )
        revision_dir = self._specific_revision_dir(dataset_id, data_epoch)
        self._write_json(
            self.root / dataset_id / "current.json",
            {"data_epoch": data_epoch, "revision": revision_dir.name},
        )
        return self.get_manifest(dataset_id)

    def compare_revisions(
        self,
        dataset_id: str,
        *,
        left_epoch: str,
        right_epoch: str,
    ) -> dict[str, Any]:
        left = self._specific_revision_dir(dataset_id, left_epoch) / "bars.sqlite"
        right = self._specific_revision_dir(dataset_id, right_epoch) / "bars.sqlite"
        connection = sqlite3.connect(f"file:{left.as_posix()}?mode=ro", uri=True)
        try:
            connection.execute("ATTACH DATABASE ? AS right_revision", (str(right),))
            added = connection.execute(
                "SELECT COUNT(*) FROM right_revision.bars r LEFT JOIN bars l USING(open_time_ms) WHERE l.open_time_ms IS NULL"
            ).fetchone()[0]
            removed = connection.execute(
                "SELECT COUNT(*) FROM bars l LEFT JOIN right_revision.bars r USING(open_time_ms) WHERE r.open_time_ms IS NULL"
            ).fetchone()[0]
            fields = "open,high,low,close,volume,quote_volume,trades,taker_buy_base,taker_buy_quote,is_closed"
            changed_predicate = " OR ".join(
                f"l.{field} IS NOT r.{field}" for field in fields.split(",")
            )
            changed_row = connection.execute(
                f"SELECT COUNT(*), MIN(l.open_time_ms), MAX(l.open_time_ms) FROM bars l JOIN right_revision.bars r USING(open_time_ms) WHERE {changed_predicate}"
            ).fetchone()
            common = connection.execute(
                "SELECT COUNT(*) FROM bars l JOIN right_revision.bars r USING(open_time_ms)"
            ).fetchone()[0]
        except sqlite3.DatabaseError as exc:
            raise LocalDatasetError(
                "Dataset revisions are unreadable", code="dataset_corrupt"
            ) from exc
        finally:
            connection.close()
        changed = int(changed_row[0])
        return {
            "dataset_id": dataset_id,
            "left_epoch": left_epoch,
            "right_epoch": right_epoch,
            "added": int(added),
            "removed": int(removed),
            "changed": changed,
            "unchanged": int(common) - changed,
            "first_changed_ms": changed_row[1],
            "last_changed_ms": changed_row[2],
        }

    def _validated_revision_dir(
        self,
        dataset_id: str,
        data_epoch: str,
    ) -> tuple[dict[str, Any], Path]:
        """Resolve one caller-pinned immutable revision without a second current lookup."""
        manifest, revision_dir = self._selected_revision_dir(dataset_id, data_epoch)
        return self._validated_revision_payload(manifest, revision_dir)

    def _selected_revision_dir(self, dataset_id: str, data_epoch: str) -> tuple[dict[str, Any], Path]:
        """Check the active identity; checksum verification may run outside the publication lock."""
        manifest = self.get_manifest(dataset_id)
        if manifest["data_epoch"] != data_epoch:
            raise LocalDatasetError(
                "Dataset revision changed; reload it before continuing",
                code="dataset_revision_changed",
            )
        revision = data_epoch.removeprefix("sha256:")
        if EPOCH_RE.fullmatch(revision) is None:
            raise LocalDatasetError(
                "Dataset revision changed; reload it before continuing",
                code="dataset_revision_changed",
            )
        revision_dir = self.root / dataset_id / revision
        if not revision_dir.is_dir():
            raise LocalDatasetError(
                "Dataset revision not found", code="dataset_corrupt"
            )
        return manifest, revision_dir

    def _validated_pinned_revision_dir(self, dataset_id: str, data_epoch: str) -> tuple[dict[str, Any], Path]:
        revision_dir = self._specific_revision_dir(dataset_id, data_epoch)
        try:
            manifest = json.loads((revision_dir / "manifest.json").read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise LocalDatasetError("Dataset manifest is unreadable", code="dataset_corrupt") from exc
        if (not isinstance(manifest, dict) or manifest.get("dataset_id") != dataset_id
                or manifest.get("data_epoch") != data_epoch):
            raise LocalDatasetError("Pinned dataset manifest identity is invalid", code="DATA_SNAPSHOT_MISMATCH")
        manifest.setdefault("volume_available", True)
        return self._validated_revision_payload(manifest, revision_dir)

    def _validated_revision_payload(self, manifest: dict[str, Any], revision_dir: Path) -> tuple[dict[str, Any], Path]:
        bars_path = revision_dir / "bars.sqlite"
        try:
            actual_sqlite_hash = self._file_sha256(bars_path)
        except OSError as exc:
            raise LocalDatasetError(
                "Dataset revision payload is unreadable",
                code="DATA_SNAPSHOT_MISMATCH",
            ) from exc
        if actual_sqlite_hash != manifest.get("sqlite_sha256"):
            raise LocalDatasetError(
                "Dataset revision payload hash changed",
                code="DATA_SNAPSHOT_MISMATCH",
            )
        return manifest, revision_dir

    def open_pinned_bar_window(
        self, dataset_id: str, *, data_epoch: str, interval: str,
        from_ms: int, through_ms: int,
    ) -> PinnedBarWindow:
        """Validate once and hold a bounded, closed, fixed-grid input revision.

        Caller owns close and supplies the committed initialization boundary.
        Resampling and calendar clocks require their own qualified input path.
        The long read transaction belongs only to the immutable local copy,
        never the mutable canonical market database or its writer fence.
        """
        manifest, revision_dir = self._validated_pinned_revision_dir(dataset_id, data_epoch)
        spec = parse_interval_spec(interval)
        if (spec is None or spec.canonical != manifest["interval"]
                or spec.alignment is not IntervalAlignment.FIXED_EPOCH):
            raise LocalDatasetError("Pinned reader requires its fixed base interval", code="interval_not_available")
        step = spec.nominal_ms
        if (type(from_ms) is not int or type(through_ms) is not int or through_ms < from_ms
                or (from_ms - manifest["first_open_ms"]) % step
                or (through_ms + 1 - from_ms) % step
                or from_ms < manifest["first_open_ms"]
                or through_ms >= manifest["last_open_ms"] + step):
            raise LocalDatasetError("Invalid pinned initialization boundary", code="invalid_dataset_window")
        if not manifest["all_rows_final"] or not manifest["volume_available"]:
            raise LocalDatasetError("Pinned initialization requires closed OHLCV", code="dataset_source_gap")
        connection = sqlite3.connect((revision_dir / "bars.sqlite").as_uri() + "?mode=ro", uri=True)
        try:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA query_only=ON")
            connection.execute("BEGIN")
            # Establish the immutable read snapshot before returning its owner.
            connection.execute("SELECT open_time_ms FROM bars LIMIT 1").fetchone()
            return PinnedBarWindow(connection, from_ms=from_ms, through_ms=through_ms, step_ms=step)
        except sqlite3.DatabaseError as exc:
            connection.close()
            raise LocalDatasetError("Pinned input is unreadable", code="dataset_corrupt") from exc

    def load_revision_bars(
        self,
        dataset_id: str,
        *,
        data_epoch: str,
        max_rows: int,
        interval: str | None = None,
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """Load all rows from exactly one immutable revision for static analysis."""
        if max_rows < 1:
            raise ValueError("max_rows must be positive")
        manifest, revision_dir = self._validated_revision_dir(
            dataset_id,
            data_epoch,
        )
        plan = self.resolve_interval(manifest, interval or manifest["interval"])
        if plan.derived:
            selected = self._read_derived_rows(
                revision_dir,
                plan=plan,
                fetch_limit=max_rows + 1,
            )
            if len(selected) > max_rows:
                raise LocalDatasetError(
                    f"Static indicators currently support at most {max_rows} bars",
                    code="indicator_dataset_too_large",
                )
            selected.reverse()
            return manifest, [self._wire_bar(row) for row in selected]
        db_path = revision_dir / "bars.sqlite"
        uri = f"file:{db_path.as_posix()}?mode=ro"
        connection = sqlite3.connect(uri, uri=True)
        try:
            connection.row_factory = sqlite3.Row
            selected = connection.execute(
                "SELECT * FROM bars ORDER BY open_time_ms ASC LIMIT ?",
                (max_rows + 1,),
            ).fetchall()
        except sqlite3.DatabaseError as exc:
            raise LocalDatasetError(
                "Dataset bars are unreadable", code="dataset_corrupt"
            ) from exc
        finally:
            connection.close()
        if len(selected) > max_rows:
            raise LocalDatasetError(
                f"Static indicators currently support at most {max_rows} bars",
                code="indicator_dataset_too_large",
            )
        return manifest, [self._wire_bar(row) for row in selected]

    def load_canonical_bars(
        self,
        dataset_id: str,
        *,
        data_epoch: str,
        interval: str | None = None,
        max_rows: int = 200_000,
        pinned_revision: bool = False,
    ) -> tuple[dict[str, Any], list[dict[str, str | int | None]]]:
        """Load only closed bars as Decimal-safe strings for immutable snapshots."""
        if max_rows < 1:
            raise ValueError("max_rows must be positive")
        resolver = self._validated_pinned_revision_dir if pinned_revision else self._validated_revision_dir
        manifest, revision_dir = resolver(
            dataset_id,
            data_epoch,
        )
        plan = self.resolve_interval(manifest, interval or manifest["interval"])
        if plan.derived:
            selected = self._read_derived_rows(
                revision_dir,
                plan=plan,
                # The newest bucket may include the unconfirmed last source
                # row. Keep one extra to detect a real closed-row budget excess.
                fetch_limit=max_rows + (1 if manifest["all_rows_final"] else 2),
            )
            selected = [row for row in reversed(selected) if row["is_closed"]]
        else:
            db_path = revision_dir / "bars.sqlite"
            uri = f"file:{db_path.as_posix()}?mode=ro"
            connection = sqlite3.connect(uri, uri=True)
            try:
                connection.row_factory = sqlite3.Row
                selected = connection.execute(
                    "SELECT * FROM bars WHERE is_closed = 1 ORDER BY open_time_ms ASC LIMIT ?",
                    (max_rows + 1,),
                ).fetchall()
            except sqlite3.DatabaseError as exc:
                raise LocalDatasetError(
                    "Dataset bars are unreadable", code="dataset_corrupt"
                ) from exc
            finally:
                connection.close()
        if len(selected) > max_rows:
            raise LocalDatasetError(
                f"Snapshot currently supports at most {max_rows} bars",
                code="BUDGET_EXCEEDED",
            )
        canonical: list[dict[str, str | int | None]] = []
        for row in selected:
            canonical.append(
                {
                    "open_time_ms": int(row["open_time_ms"]),
                    "close_time_ms": int(row["close_time_ms"]),
                    "open": str(row["open"]),
                    "high": str(row["high"]),
                    "low": str(row["low"]),
                    "close": str(row["close"]),
                    "volume": None if row["volume"] is None else str(row["volume"]),
                }
            )
        return manifest, canonical

    def load_pinned_closed_bars(
        self,
        dataset_id: str,
        *,
        data_epoch: str,
        interval: str,
        through_ms: int | None,
        limit: int,
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """Read a bounded chart tail from a pinned imported candle revision."""
        return self._load_pinned_closed_bars(dataset_id, data_epoch=data_epoch, interval=interval,
            through_ms=through_ms, limit=limit, display_sources=False)

    def load_pinned_display_bars(
        self, dataset_id: str, *, data_epoch: str, interval: str,
        from_ms: int, through_ms: int, limit: int,
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """Display-only candles from imported, captured or trade-derived revisions."""
        return self._load_pinned_closed_bars(dataset_id, data_epoch=data_epoch, interval=interval,
            from_ms=from_ms, through_ms=through_ms, limit=limit, display_sources=True)

    def _load_pinned_closed_bars(
        self, dataset_id: str, *, data_epoch: str, interval: str,
        through_ms: int | None, limit: int, display_sources: bool, from_ms: int | None = None,
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        from .user_market_trades import USER_TRADE_SOURCE
        manifest, revision_dir = self._validated_pinned_revision_dir(dataset_id, data_epoch)
        allowed = {"local_dataset", "host_chart_snapshot", USER_TRADE_SOURCE} if display_sources else {"local_dataset"}
        if manifest.get("source") not in allowed:
            raise LocalDatasetError("Comparison requires imported candles", code="FIDELITY_UNSUPPORTED")
        plan = self.resolve_interval(manifest, interval)
        if through_ms is None:
            return manifest, []
        if plan.derived:
            # Use the first target bucket whose close is later than the
            # replay boundary. An unfinished bucket cannot supply OHLC.
            before = plan.target.floor_ms(through_ms + 1)
            if from_ms is None:
                if plan.factor * limit > MAX_PINNED_SOURCE_ROWS:
                    raise LocalDatasetError("Comparison exceeds the source bar budget", code="BUDGET_EXCEEDED")
                start = before
                for _ in range(limit):
                    start = plan.target.previous_ms(start)
            else:
                start = plan.target.floor_ms(from_ms)
                if start < from_ms:
                    start = plan.target.next_ms(start)
            rows = self._read_derived_rows(revision_dir, plan=plan, fetch_limit=limit,
                before_ms=before, start_ms=start,
                source_budget=MAX_PINNED_SOURCE_ROWS if from_ms is not None else None)
            return manifest, [row for row in reversed(rows) if row["is_closed"]]
        try:
            connection = sqlite3.connect((revision_dir / "bars.sqlite").as_uri() + "?mode=ro", uri=True)
            try:
                connection.row_factory = sqlite3.Row
                lower_bound = "open_time_ms >= ? AND " if from_ms is not None else ""
                params = (from_ms, through_ms, through_ms, limit) if from_ms is not None else (through_ms, through_ms, limit)
                rows = connection.execute(
                    f"""SELECT * FROM bars WHERE {lower_bound}open_time_ms <= ? AND close_time_ms <= ?
                       AND is_closed = 1 ORDER BY open_time_ms DESC LIMIT ?""",
                    params,
                ).fetchall()
            finally:
                connection.close()
        except sqlite3.DatabaseError as exc:
            raise LocalDatasetError("Dataset bars are unreadable", code="dataset_corrupt") from exc
        return manifest, [dict(row) for row in reversed(rows)]

    @staticmethod
    def resolve_interval(
        manifest: dict[str, Any],
        interval: str,
    ) -> LocalResamplePlan:
        alignment_offset = manifest.get("alignment_offset_ms")
        if alignment_offset is None:
            source = parse_interval_spec(str(manifest.get("interval", "")))
            first_open_ms = manifest.get("first_open_ms")
            alignment_offset = (
                int(first_open_ms) % source.nominal_ms
                if source is not None and first_open_ms is not None
                else -1
            )
        calendar_id = manifest.get("calendar_id")
        try:
            if calendar_id in IMPORT_CALENDARS:
                return resolve_calendar_resample_plan(
                    str(manifest["interval"]), interval,
                    calendar_id=calendar_id, alignment_offset_ms=int(alignment_offset),
                )
            return resolve_local_resample_plan(
                str(manifest["interval"]),
                interval,
                alignment_offset_ms=int(alignment_offset),
            )
        except LocalResamplingError as exc:
            raise LocalDatasetError(str(exc), code=exc.code) from exc

    @staticmethod
    def _read_derived_rows(
        revision_dir: Path,
        *,
        plan: LocalResamplePlan,
        fetch_limit: int,
        before_ms: int | None = None,
        start_ms: int | None = None,
        end_ms: int | None = None,
        source_budget: int | None = None,
    ) -> list[dict[str, Any]]:
        """Aggregate only complete target buckets from one immutable revision.

        On a fixed grid a bucket needs every source bar. Weeks and months on a
        trading calendar (ADR-DATA-002 D2i) take the sessions they have: a
        missing session is a suspension, as it is for the daily bars.
        """
        if not plan.derived:
            raise ValueError("A derived resample plan is required")
        source_ms = plan.source.nominal_ms
        calendar_buckets = plan.calendar_id is not None
        db_path = revision_dir / "bars.sqlite"
        uri = f"file:{db_path.as_posix()}?mode=ro"
        connection = sqlite3.connect(uri, uri=True)
        derived: list[dict[str, Any]] = []
        try:
            connection.row_factory = sqlite3.Row
            # Read newest buckets first, stopping after the requested page.
            # A yearly bucket can contain hundreds of thousands of minutes;
            # keep only its running totals, not a list of source rows.
            clauses, params = [], []
            if before_ms is not None:
                clauses.append("open_time_ms < ?")
                # A week or month of trading days is read whole: cut short, its later days
                # would pass as suspensions.
                params.append(plan.target.next_ms(plan.target.floor_ms(int(before_ms) - 1))
                              if calendar_buckets else int(before_ms))
            if start_ms is not None:
                clauses.append("open_time_ms >= ?")
                params.append(plan.target.floor_ms(int(start_ms)))
            if end_ms is not None:
                clauses.append("open_time_ms < ?")
                params.append(plan.target.next_ms(plan.target.floor_ms(int(end_ms))))
            where = " WHERE " + " AND ".join(clauses) if clauses else ""
            open_tail = (LocalDatasetService._open_calendar_tail(connection, plan, revision_dir)
                         if calendar_buckets else None)
            cursor = connection.execute("SELECT * FROM bars" + where + " ORDER BY open_time_ms DESC", params)

            def bounded_rows():
                for index, row in enumerate(cursor):
                    if index == source_budget:
                        raise LocalDatasetError("Comparison exceeds the source bar budget", code="BUDGET_EXCEEDED")
                    yield row

            rows = cursor if source_budget is None else bounded_rows()
            for bucket, members in groupby(rows, lambda row: plan.target.floor_ms(int(row["open_time_ms"]))):
                if (before_ms is not None and bucket >= int(before_ms)
                    or start_ms is not None and bucket < int(start_ms)
                    or end_ms is not None and bucket > int(end_ms)
                    or bucket == open_tail):
                    continue
                end = plan.target.next_ms(bucket)
                expected = end - source_ms
                total: dict[str, Any] | None = None
                valid = (end - bucket) % source_ms == 0
                sum_fields = ("volume", "quote_volume", "trades", "taker_buy_base", "taker_buy_quote")
                for row in members:
                    at = int(row["open_time_ms"])
                    valid = (valid and (calendar_buckets or at == expected)
                             and int(row["close_time_ms"]) == at + source_ms - 1)
                    expected = at - source_ms
                    if total is None:
                        total = dict(row)
                        for field in ("high", "low", *sum_fields):
                            total[field] = Decimal(str(row[field])) if row[field] is not None else None
                    else:
                        total["high"] = max(total["high"], Decimal(str(row["high"])))
                        total["low"] = min(total["low"], Decimal(str(row["low"])))
                        for field in sum_fields:
                            total[field] = total[field] + Decimal(str(row[field])) if total[field] is not None and row[field] is not None else None
                        total["is_closed"] = min(int(total["is_closed"]), int(row["is_closed"]))
                    total["open"] = row["open"]
                if total is None or not valid or not calendar_buckets and expected != bucket - source_ms:
                    continue
                total["open_time_ms"], total["close_time_ms"] = bucket, end - 1
                for field in ("high", "low", *sum_fields):
                    value = total[field]
                    total[field] = (int(value) if field == "trades" else _decimal_text(value)) if value is not None else None
                derived.append(total)
                if len(derived) >= max(1, int(fetch_limit)):
                    break
        except sqlite3.DatabaseError as exc:
            raise LocalDatasetError("Dataset bars are unreadable", code="dataset_corrupt") from exc
        finally:
            connection.close()
        return derived

    @staticmethod
    def _open_calendar_tail(connection: sqlite3.Connection, plan: LocalResamplePlan,
                            revision_dir: Path) -> int | None:
        """The last week or month when the data stops before its last session.

        Sessions after the last row may only be missing from the file, so that
        bucket is not final yet; it is left out like an unfinished fixed bucket.
        A bucket past the schedule the revision was imported with stays open, so
        a later calendar does not change an immutable revision's bars.
        """
        last = connection.execute(
            "SELECT open_time_ms, is_closed FROM bars ORDER BY open_time_ms DESC LIMIT 1").fetchone()
        if last is None:
            return None
        last_open = int(last["open_time_ms"])
        bucket = plan.target.floor_ms(last_open)
        if not last["is_closed"]:  # an unconfirmed last day leaves its bucket unfinished
            return bucket
        bucket_end = plan.target.next_ms(bucket)
        try:
            manifest = json.loads((revision_dir / "manifest.json").read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise LocalDatasetError("Dataset manifest is unreadable", code="dataset_corrupt") from exc
        tail = manifest.get("calendar_tail")
        if tail is None:  # revisions imported before D2i
            return LocalDatasetService._legacy_open_tail(revision_dir, plan, bucket, bucket_end, last_open)
        if tail["session_after_data"] is not None:
            return None if _midnight_ms(tail["session_after_data"]) >= bucket_end else bucket
        return None if bucket_end <= _midnight_ms(tail["known_through"]) + 86_400_000 else bucket

    @staticmethod
    def _legacy_open_tail(revision_dir: Path, plan: LocalResamplePlan, bucket: int, bucket_end: int,
                          last_open: int) -> int | None:
        """The installed calendar decides, within the schedule the import receipt recorded."""
        calendar = calendar_by_id(plan.calendar_id)
        horizon_end = calendar.known_end_ms
        try:
            recorded = json.loads((revision_dir / "import-receipt.json").read_text(encoding="utf-8"))
            horizon_end = min(horizon_end, _midnight_ms(recorded["calendar"]["known_through"]) + 86_400_000)
        except (OSError, ValueError, KeyError, TypeError):
            pass
        if bucket_end > horizon_end:
            return bucket
        last_session = calendar.last_expected_open(bucket, bucket_end - 1, "1d")
        return None if last_session is not None and last_session <= last_open else bucket

    def query(
        self,
        dataset_id: str,
        *,
        interval: str,
        limit: int,
        before_ms: int | None = None,
        start_ms: int | None = None,
        end_ms: int | None = None,
        data_epoch: str | None = None,
    ) -> dict[str, Any]:
        if data_epoch is None:
            manifest, revision_dir = self._active_revision(dataset_id)
        else:
            manifest, revision_dir = self._read_revision(
                dataset_id, self._specific_revision_dir(dataset_id, data_epoch)
            )
        plan = self.resolve_interval(manifest, interval)
        limit = max(1, min(int(limit), 5_000))
        if plan.derived:
            return self._query_derived(
                dataset_id,
                manifest=manifest,
                revision_dir=revision_dir,
                plan=plan,
                limit=limit,
                before_ms=before_ms,
                start_ms=start_ms,
                end_ms=end_ms,
            )
        clauses: list[str] = []
        parameters: list[int] = []
        if before_ms is not None:
            clauses.append("open_time_ms < ?")
            parameters.append(int(before_ms))
        if start_ms is not None:
            clauses.append("open_time_ms >= ?")
            parameters.append(int(start_ms))
        if end_ms is not None:
            clauses.append("open_time_ms <= ?")
            parameters.append(int(end_ms))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        db_path = revision_dir / "bars.sqlite"
        uri = f"file:{db_path.as_posix()}?mode=ro"
        connection = sqlite3.connect(uri, uri=True)
        try:
            connection.row_factory = sqlite3.Row
            selected = connection.execute(
                f"SELECT * FROM bars {where} ORDER BY open_time_ms DESC LIMIT ?",
                [*parameters, limit + 1],
            ).fetchall()
            gaps = connection.execute(
                "SELECT * FROM excluded_ranges ORDER BY start_ms ASC"
            ).fetchall()
        finally:
            connection.close()
        has_more = len(selected) > limit
        selected = selected[:limit]
        selected.reverse()
        rows = [self._wire_bar(row) for row in selected]
        earliest_selected = selected[0]["open_time_ms"] if selected else None
        return {
            "source": "local_dataset",
            "dataset_id": dataset_id,
            "data_epoch": manifest["data_epoch"],
            "symbol": manifest["symbol"],
            "interval": plan.target.canonical,
            "source_interval": manifest["interval"],
            "derived": False,
            "aggregation_factor": 1,
            "volume_available": manifest["volume_available"],
            "data": rows,
            "count": len(rows),
            "all_rows_final": all(row["is_closed"] for row in rows),
            "complete": True,
            "retryable": False,
            "renderable": bool(rows),
            "has_more": has_more,
            "truncated": has_more,
            "next_end_ms": earliest_selected - 1
            if has_more and earliest_selected is not None
            else None,
            "next_before_ms": earliest_selected if has_more else None,
            "history_state": "ready" if has_more else "exhausted",
            "terminal_reason": None if has_more else "dataset_boundary",
            "earliest_available_ms": manifest["first_open_ms"],
            "availability_revision": manifest["data_epoch"],
            "verified_contiguous": not gaps,
            "excluded_ranges": [dict(gap) for gap in gaps],
            "missing_ranges": [],
        }

    def _query_derived(
        self,
        dataset_id: str,
        *,
        manifest: dict[str, Any],
        revision_dir: Path,
        plan: LocalResamplePlan,
        limit: int,
        before_ms: int | None,
        start_ms: int | None,
        end_ms: int | None,
    ) -> dict[str, Any]:
        selected = self._read_derived_rows(
            revision_dir,
            plan=plan,
            fetch_limit=limit + 1,
            before_ms=before_ms,
            start_ms=start_ms,
            end_ms=end_ms,
        )
        has_more = len(selected) > limit
        selected = selected[:limit]
        selected.reverse()
        rows = [self._wire_bar(row) for row in selected]
        earliest_selected = selected[0]["open_time_ms"] if selected else None
        db_path = revision_dir / "bars.sqlite"
        uri = f"file:{db_path.as_posix()}?mode=ro"
        connection = sqlite3.connect(uri, uri=True)
        try:
            connection.row_factory = sqlite3.Row
            gaps = connection.execute(
                "SELECT * FROM excluded_ranges ORDER BY start_ms ASC"
            ).fetchall()
        finally:
            connection.close()
        return {
            "source": "local_dataset",
            "dataset_id": dataset_id,
            "data_epoch": manifest["data_epoch"],
            "symbol": manifest["symbol"],
            "interval": plan.target.canonical,
            "source_interval": plan.source.canonical,
            "derived": True,
            "aggregation_factor": plan.factor,
            "volume_available": manifest["volume_available"],
            "data": rows,
            "count": len(rows),
            "all_rows_final": all(row["is_closed"] for row in rows),
            "complete": True,
            "retryable": False,
            "renderable": bool(rows),
            "has_more": has_more,
            "truncated": has_more,
            "next_end_ms": earliest_selected - 1
            if has_more and earliest_selected is not None
            else None,
            "next_before_ms": earliest_selected if has_more else None,
            "history_state": "ready" if has_more else "exhausted",
            "terminal_reason": None if has_more else "dataset_boundary",
            "earliest_available_ms": (
                earliest_selected
                if not has_more and earliest_selected is not None
                else plan.target.floor_ms(manifest["first_open_ms"])
            ),
            "availability_revision": manifest["data_epoch"],
            "verified_contiguous": not gaps,
            "excluded_ranges": [dict(gap) for gap in gaps],
            "missing_ranges": [],
            "resampling": {
                "policy": "complete_buckets_only",
                "incomplete_buckets_omitted": True,
            },
        }

    def resolve_event_times(
        self,
        dataset_id: str,
        *,
        data_epoch: str,
        times_ms: list[int],
        mode: str,
    ) -> dict[str, Any]:
        """Resolve user event timestamps against one immutable dataset revision."""
        manifest, revision_dir = self._validated_revision_dir(dataset_id, data_epoch)
        if mode not in {"exact", "containing"}:
            raise LocalDatasetError("Event time mode must be exact or containing")
        if not times_ms or len(times_ms) > MAX_EVENT_TIME_BATCH:
            raise LocalDatasetError(f"Event time batch must contain 1 to {MAX_EVENT_TIME_BATCH} rows")
        if any(
            not isinstance(value, int) or isinstance(value, bool) or value <= 0
            for value in times_ms
        ):
            raise LocalDatasetError(
                "Event timestamps must be positive integer milliseconds"
            )

        # Open the revision that was validated above, rather than resolving
        # current.json a second time and risking a cross-revision race.
        db_path = revision_dir / "bars.sqlite"
        uri = f"file:{db_path.as_posix()}?mode=ro"
        connection = sqlite3.connect(uri, uri=True)
        try:
            connection.row_factory = sqlite3.Row
            if mode == "exact":
                statement = (
                    "SELECT open_time_ms, close_time_ms FROM bars "
                    "WHERE open_time_ms = ?"
                )
            else:
                # The last candle opening at or before the time, then its close: one index
                # step per event, where a close condition in SQL would scan back through a gap.
                statement = (
                    "SELECT open_time_ms, close_time_ms FROM bars "
                    "WHERE open_time_ms <= ? "
                    "ORDER BY open_time_ms DESC LIMIT 1"
                )
            results: list[dict[str, Any]] = []
            matched = 0
            for index, input_time_ms in enumerate(times_ms):
                row = connection.execute(statement, (input_time_ms,)).fetchone()
                if row is not None and int(row["close_time_ms"]) < input_time_ms:
                    row = None
                if row is None:
                    results.append(
                        {
                            "input_index": index,
                            "input_time_ms": input_time_ms,
                            "matched": False,
                        }
                    )
                    continue
                open_time_ms = int(row["open_time_ms"])
                matched += 1
                results.append(
                    {
                        "input_index": index,
                        "input_time_ms": input_time_ms,
                        "matched": True,
                        "bar_open_ms": open_time_ms,
                        "bar_close_ms": int(row["close_time_ms"]),
                        "delta_ms": input_time_ms - open_time_ms,
                    }
                )
        finally:
            connection.close()
        return {
            "dataset_id": dataset_id,
            "data_epoch": manifest["data_epoch"],
            "mode": mode,
            "matched": matched,
            "rejected": len(times_ms) - matched,
            "results": results,
        }

    def export_project_package(
        self,
        dataset_id: str,
        *,
        data_epoch: str,
        client_state: dict[str, Any],
    ) -> Path:
        """Create a portable package pinned to the caller's current revision."""
        dataset_root = self.root / dataset_id
        # Capture the mutable pointers and the set of immutable revisions
        # before streaming. Do not block imports for the duration of the ZIP.
        with _PUBLICATION_LOCK:
            manifest, revision_dir = self._selected_revision_dir(dataset_id, data_epoch)
            metadata = {
                "dataset/current.json": json.dumps(
                    {"data_epoch": data_epoch, "revision": revision_dir.name}
                ).encode("utf-8"),
            }
            library = dataset_root / "library.json"
            if library.is_file():
                metadata["dataset/library.json"] = library.read_bytes()
            revisions = [path for path in dataset_root.iterdir() if EPOCH_RE.fullmatch(path.name) and path.is_dir()]
        self._validated_revision_payload(manifest, revision_dir)
        package_path = (
            self.root / ".exports" / f"{dataset_id}-{uuid.uuid4().hex}.csproject"
        )
        files = {name: hashlib.sha256(data).hexdigest() for name, data in metadata.items()}
        client_bytes = json.dumps(
            client_state,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        if len(client_bytes) > MAX_PROJECT_CLIENT_STATE_BYTES:
            raise LocalDatasetError("Project client state exceeds the safe limit")
        files["client-state.json"] = hashlib.sha256(client_bytes).hexdigest()
        package = {
            "schema_version": PROJECT_PACKAGE_SCHEMA_VERSION,
            "kind": "candlescope.local.project",
            "created_at": datetime.now(timezone.utc).isoformat(),
            "dataset_id": dataset_id,
            "data_epoch": data_epoch,
            "name": manifest["name"],
            "files": files,
        }
        try:
            with zipfile.ZipFile(
                package_path,
                "w",
                compression=zipfile.ZIP_DEFLATED,
                compresslevel=6,
            ) as archive:
                archive.writestr("client-state.json", client_bytes)
                for name, data in metadata.items():
                    archive.writestr(name, data)
                for revision in revisions:
                    for path in revision.rglob("*"):
                        if not path.is_file() or "indicator-cache" in path.parts:
                            continue
                        name = f"dataset/{path.relative_to(dataset_root).as_posix()}"
                        digest = hashlib.sha256()
                        with path.open("rb") as source, archive.open(name, "w", force_zip64=True) as target:
                            for chunk in iter(lambda: source.read(1024 * 1024), b""):
                                digest.update(chunk)
                                target.write(chunk)
                        files[name] = digest.hexdigest()
                    if f"dataset/{revision.name}/manifest.json" not in files:
                        raise LocalDatasetError("Dataset revision disappeared during export", code="dataset_not_found")
                archive.writestr(
                    "package.json",
                    json.dumps(package, ensure_ascii=False, indent=2, sort_keys=True)
                    + "\n",
                )
        except (OSError, LocalDatasetError) as exc:
            package_path.unlink(missing_ok=True)
            if isinstance(exc, FileNotFoundError):
                raise LocalDatasetError("Dataset moved during export", code="dataset_not_found") from exc
            raise
        return package_path

    def import_project_package(self, package_path: Path) -> dict[str, Any]:
        """Validate and atomically install a portable project package."""
        self.start()
        staging = self.root / ".staging" / f"project-{uuid.uuid4().hex}"
        staging.mkdir(parents=True)
        try:
            with zipfile.ZipFile(package_path) as archive:
                entries = archive.infolist()
                if len(entries) > MAX_PROJECT_PACKAGE_ENTRIES:
                    raise LocalDatasetError("Project package contains too many files")
                total_size = sum(entry.file_size for entry in entries)
                if total_size > MAX_PROJECT_PACKAGE_UNCOMPRESSED_BYTES:
                    raise LocalDatasetError(
                        "Project package expands beyond the safe limit"
                    )
                names = {entry.filename for entry in entries}
                if len(names) != len(entries):
                    raise LocalDatasetError("Project package contains duplicate paths")
                if "package.json" not in names or "client-state.json" not in names:
                    raise LocalDatasetError("Project package is missing its manifest")
                entries_by_name = {entry.filename: entry for entry in entries}
                if (
                    entries_by_name["package.json"].file_size
                    > MAX_PROJECT_MANIFEST_BYTES
                ):
                    raise LocalDatasetError(
                        "Project package manifest exceeds the safe limit"
                    )
                client_entry = entries_by_name["client-state.json"]
                if client_entry.file_size > MAX_PROJECT_CLIENT_STATE_BYTES:
                    raise LocalDatasetError(
                        "Project client state exceeds the safe limit"
                    )
                for entry in entries:
                    if entry.is_dir() or not self._safe_archive_name(entry.filename):
                        raise LocalDatasetError(
                            "Project package contains an unsafe path"
                        )
                    if (
                        entry.filename != "package.json"
                        and entry.filename != "client-state.json"
                        and not entry.filename.startswith("dataset/")
                    ):
                        raise LocalDatasetError(
                            "Project package contains an unsupported file"
                        )
                package = json.loads(archive.read("package.json"))
                if (
                    package.get("kind") != "candlescope.local.project"
                    or package.get("schema_version") != PROJECT_PACKAGE_SCHEMA_VERSION
                    or not isinstance(package.get("files"), dict)
                ):
                    raise LocalDatasetError("Unsupported project package")
                declared_files: dict[str, str] = package["files"]
                if set(declared_files) != names - {"package.json"}:
                    raise LocalDatasetError(
                        "Project package file inventory does not match"
                    )
                for name, expected_hash in declared_files.items():
                    destination = staging / PurePosixPath(name)
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    digest = hashlib.sha256()
                    with (
                        archive.open(entries_by_name[name]) as source,
                        destination.open("xb") as target,
                    ):
                        for chunk in iter(lambda: source.read(1024 * 1024), b""):
                            digest.update(chunk)
                            target.write(chunk)
                    if digest.hexdigest() != expected_hash:
                        raise LocalDatasetError("Project package checksum mismatch")

            old_dataset_id = package.get("dataset_id")
            old_epoch = package.get("data_epoch")
            if (
                not isinstance(old_dataset_id, str)
                or DATASET_ID_RE.fullmatch(old_dataset_id) is None
            ):
                raise LocalDatasetError("Project package dataset identity is invalid")
            if not isinstance(old_epoch, str):
                raise LocalDatasetError("Project package revision identity is invalid")
            source_root = staging / "dataset"
            current = json.loads(
                (source_root / "current.json").read_text(encoding="utf-8")
            )
            if current.get("data_epoch") != old_epoch:
                raise LocalDatasetError(
                    "Project package current revision does not match"
                )
            # Trashing keeps the browser's notes, indicators and drawings
            # under the original dataset ID and epoch until it is restored.
            reserved = self._dataset_id_reserved(old_dataset_id)
            new_dataset_id = f"local-{uuid.uuid4().hex}" if reserved else old_dataset_id
            revision_count = 0
            for revision_dir in source_root.iterdir():
                if (
                    not revision_dir.is_dir()
                    or EPOCH_RE.fullmatch(revision_dir.name) is None
                ):
                    continue
                self._validate_packaged_revision(revision_dir, old_dataset_id)
                manifest_path = revision_dir / "manifest.json"
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                manifest["dataset_id"] = new_dataset_id
                self._write_json(manifest_path, manifest)
                revision_count += 1
            if revision_count < 1:
                raise LocalDatasetError("Project package contains no dataset revisions")
            client_state = json.loads(
                (staging / "client-state.json").read_text(encoding="utf-8")
            )
            if not isinstance(client_state, dict):
                raise LocalDatasetError("Project package client state is invalid")
            os.replace(source_root, self.root / new_dataset_id)
            return {
                "dataset": self.get_manifest(new_dataset_id),
                "source_dataset_id": old_dataset_id,
                "dataset_id": new_dataset_id,
                "identity_changed": old_dataset_id != new_dataset_id,
                "revision_count": revision_count,
                "client_state": client_state,
            }
        except (
            zipfile.BadZipFile,
            UnicodeDecodeError,
            json.JSONDecodeError,
            OSError,
        ) as exc:
            if isinstance(exc, LocalDatasetError):
                raise
            raise LocalDatasetError("Project package is unreadable") from exc
        finally:
            if staging.exists():
                shutil.rmtree(staging)

    def _validate_packaged_revision(self, revision_dir: Path, dataset_id: str) -> None:
        try:
            manifest = json.loads(
                (revision_dir / "manifest.json").read_text(encoding="utf-8")
            )
            self._validate_bar_basis(manifest)
            if manifest["dataset_id"] != dataset_id:
                raise LocalDatasetError("Project package mixes dataset identities")
            if manifest["data_epoch"] != f"sha256:{revision_dir.name}":
                raise LocalDatasetError("Project package revision path does not match")
            db_path = revision_dir / "bars.sqlite"
            if self._file_sha256(db_path) != manifest["sqlite_sha256"]:
                raise LocalDatasetError("Project package dataset checksum mismatch")
            contract_history = manifest.get("contract_history")
            if contract_history is not None:
                if not isinstance(contract_history, dict):
                    raise LocalDatasetError(
                        "Project package contract history manifest is invalid"
                    )
                try:
                    descriptor = load_contract_history(
                        revision_dir / "contract-history.json"
                    )
                except MarketDatasetError as exc:
                    raise LocalDatasetError(
                        "Project package contract history validation failed"
                    ) from exc
                if descriptor.bundle_hash != contract_history.get("bundle_hash"):
                    raise LocalDatasetError(
                        "Project package contract history checksum mismatch"
                    )
            connection = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
            try:
                check = connection.execute("PRAGMA quick_check").fetchone()
            finally:
                connection.close()
            if not check or check[0] != "ok":
                raise LocalDatasetError("Project package SQLite integrity check failed")
        except (OSError, KeyError, json.JSONDecodeError, sqlite3.DatabaseError) as exc:
            if isinstance(exc, LocalDatasetError):
                raise
            raise LocalDatasetError("Project package revision is unreadable") from exc

    @staticmethod
    def _safe_archive_name(name: str) -> bool:
        if not name or "\\" in name:
            return False
        path = PurePosixPath(name)
        return not path.is_absolute() and ".." not in path.parts

    @staticmethod
    def _wire_bar(row: sqlite3.Row | Mapping[str, Any]) -> dict[str, Any]:
        result = {
            "time": row["open_time_ms"] // 1000,
            "open": float(row["open"]),
            "high": float(row["high"]),
            "low": float(row["low"]),
            "close": float(row["close"]),
            "volume": None if row["volume"] is None else float(row["volume"]),
            "is_closed": bool(row["is_closed"]),
        }
        for key in ("quote_volume", "taker_buy_base", "taker_buy_quote"):
            result[key] = None if row[key] is None else float(row[key])
        result["trades"] = row["trades"]
        return result

    def diagnostics(self) -> dict[str, Any]:
        return {
            "status": "ready",
            "root": str(self.root),
            "datasets": len(self.list_datasets()),
            "immutable_revisions": True,
        }


def _decimal_text(value: Decimal) -> str:
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _sum_optional_decimals(values: Iterable[object]) -> str | None:
    total = Decimal("0")
    for value in values:
        if value is None:
            return None
        total += Decimal(str(value))
    return _decimal_text(total)


def _sum_optional_ints(values: Iterable[object]) -> int | None:
    total = 0
    for value in values:
        if value is None:
            return None
        total += int(value)
    return total
