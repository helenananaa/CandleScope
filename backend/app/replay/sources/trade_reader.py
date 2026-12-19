"""Bounded exact aggregate-trade reader over immutable archive generations."""

from __future__ import annotations

import math
import time
from collections import deque
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, fields, replace
from operator import attrgetter
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from itertools import repeat
from threading import Event, Lock
from typing import Any
from weakref import ref

from app.data_engine.storage.raw_trade_archive import (
    ParquetRawAggTradeArchive,
    RawAggTradeArchive,
    _ReplayColumnPage,
    RawAggTradeCursor,
    RawAggTradeDatasetRef,
)

from ..errors import ReplayDomainError, ReplayErrorCode
from ..local_trade_repository import LocalReplayTradeRepository, LocalTradeDatasetRef, TradeDatasetRef


@dataclass(frozen=True, slots=True)
class ReplayTrade:
    exchange: str
    market_type: str
    symbol: str
    agg_trade_id: int
    first_trade_id: int
    last_trade_id: int
    price: str
    quantity: str
    quote_quantity: str
    trade_time_ms: int
    is_buyer_maker: bool
    source: str = "binance_public"

    def __post_init__(self) -> None:
        for field_name in ("exchange", "market_type", "symbol", "source"):
            value = getattr(self, field_name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{field_name} cannot be blank")
        object.__setattr__(self, "exchange", self.exchange.strip().lower())
        object.__setattr__(self, "market_type", self.market_type.strip().lower())
        object.__setattr__(self, "symbol", self.symbol.strip().upper())
        object.__setattr__(self, "source", self.source.strip().lower())
        for field_name in (
            "agg_trade_id",
            "first_trade_id",
            "last_trade_id",
            "trade_time_ms",
        ):
            value = getattr(self, field_name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"{field_name} must be a non-negative integer")
        if self.first_trade_id > self.last_trade_id:
            raise ValueError("first_trade_id cannot exceed last_trade_id")
        for field_name in ("price", "quantity", "quote_quantity"):
            object.__setattr__(
                self,
                field_name,
                _canonical_decimal(getattr(self, field_name), field_name),
            )
        if not isinstance(self.is_buyer_maker, bool):
            raise ValueError("is_buyer_maker must be a boolean")

    @property
    def event_time_ms(self) -> int:
        return self.trade_time_ms

    @property
    def cursor(self) -> RawAggTradeCursor:
        return RawAggTradeCursor(self.trade_time_ms, self.agg_trade_id)

    @property
    def raw_trade_count(self) -> int:
        return self.last_trade_id - self.first_trade_id + 1

    def with_time_offset(self, offset_ms: int) -> "ReplayTrade":
        if isinstance(offset_ms, bool) or not isinstance(offset_ms, int):
            raise TypeError("offset_ms must be an integer")
        value = self.trade_time_ms + offset_ms
        if value < 0:
            raise ValueError("mapped replay trade time cannot be negative")
        if offset_ms == 0:
            return self
        return replace(self, trade_time_ms=value)

    def with_public_identity(
        self,
        *,
        agg_trade_id: int,
        first_trade_id: int,
        last_trade_id: int,
    ) -> "ReplayTrade":
        """Return a value with deterministic session-public trade identifiers."""

        return replace(
            self,
            agg_trade_id=agg_trade_id,
            first_trade_id=first_trade_id,
            last_trade_id=last_trade_id,
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "exchange": self.exchange,
            "market_type": self.market_type,
            "symbol": self.symbol,
            "agg_trade_id": self.agg_trade_id,
            "first_trade_id": self.first_trade_id,
            "last_trade_id": self.last_trade_id,
            "price": self.price,
            "quantity": self.quantity,
            "quote_quantity": self.quote_quantity,
            "trade_time_ms": self.trade_time_ms,
            "is_buyer_maker": self.is_buyer_maker,
            "source": self.source,
        }

    @classmethod
    def from_archive_row(cls, payload: Mapping[str, Any]) -> "ReplayTrade":
        try:
            return cls(
                exchange=payload["exchange"],
                market_type=payload["market_type"],
                symbol=payload["symbol"],
                agg_trade_id=payload["agg_trade_id"],
                first_trade_id=payload["first_trade_id"],
                last_trade_id=payload["last_trade_id"],
                price=str(payload["price"]),
                quantity=str(payload["quantity"]),
                quote_quantity=str(payload["quote_quantity"]),
                trade_time_ms=payload["trade_time_ms"],
                is_buyer_maker=payload["is_buyer_maker"],
                source=payload["source"],
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise ReplayDomainError(
                ReplayErrorCode.DATASET_MISMATCH,
                "raw aggTrade archive row violates replay schema",
            ) from exc


@dataclass(frozen=True, slots=True)
class ReplayTradePage:
    trades: tuple[ReplayTrade, ...]
    next_cursor: RawAggTradeCursor | None
    exhausted: bool
    data_epoch: str


@dataclass(frozen=True, slots=True)
class ReplayTradeSequencePage:
    trades: tuple[ReplayTrade, ...]
    after_sequence: int
    next_sequence: int
    revealed_sequence: int
    has_more: bool
    data_epoch: str


_TRADE_FIELDS = tuple(field.name for field in fields(ReplayTrade))
_TRADE_VALUES = attrgetter(*_TRADE_FIELDS)


@dataclass(frozen=True, slots=True, weakref_slot=True)
class _ResidentTrades:
    """Private, validated scalar rows shared by cursor forks.

    CPython can untrack tuples of primitives during young collections. Keeping
    a dataclass for every row in a 50k page would require tracing all of them
    on each full collection, even if the cursor used just one row.
    """

    rows: tuple[tuple, ...]

    def __len__(self):
        return len(self.rows)

    def __getitem__(self, index: int | slice) -> ReplayTrade | _ResidentTrades:
        if isinstance(index, slice):
            return _ResidentTrades(self.rows[index])
        values = self.rows[index]
        # The packed decoder has validated each scalar. Only materialize
        # trades requested by the cursor, without repeating decimal parsing.
        trade = object.__new__(ReplayTrade)
        for name, value in zip(_TRADE_FIELDS, values, strict=True):
            object.__setattr__(trade, name, value)
        return trade


@dataclass(frozen=True, slots=True)
class _ResidentPage:
    trades: _ResidentTrades
    next_cursor: RawAggTradeCursor | None
    exhausted: bool
    data_epoch: str


class ResidentTradePages:
    """Lend immutable rows to charts while the execution cursor owns them.

    There is no cursor or account state here. The weak references keep neither
    speculative pages nor retired 50k-row windows alive.
    """

    def __init__(self):
        self._lock = Lock()
        self._recent = deque(maxlen=32)

    def record(self, archive, dataset, trades: _ResidentTrades) -> None:
        with self._lock:
            self._recent.append((archive, dataset, ref(trades)))

    def lookup(self, archive, dataset, first_id: int, count: int) -> tuple[ReplayTrade, ...] | None:
        with self._lock:
            recent = tuple(self._recent)
        for source, reference, weak_page in reversed(recent):
            if source is not archive or reference.data_epoch != dataset.data_epoch:
                continue
            page = weak_page()
            if page is None or reference != dataset:
                continue
            start = first_id - page.rows[0][3]
            if 0 <= start and start + count <= len(page):
                return tuple(page[start:start + count])
        return None


def _supports_replay_columns(archive):
    # Official data delegates its reads to the same local Parquet cache.
    # A custom scanner or adapter may not accept private page options.
    if type(archive) is not ParquetRawAggTradeArchive:
        from ..remote_trade_archive import RemoteRawAggTradeArchive

        if (not isinstance(archive, RemoteRawAggTradeArchive)
                or getattr(archive.scan_page, "__func__", None) is not RemoteRawAggTradeArchive.scan_page):
            return False
        archive = archive.cache
    return (type(archive) is ParquetRawAggTradeArchive
            and getattr(archive.scan_page, "__func__", None) is ParquetRawAggTradeArchive.scan_page)


class PagedReplayTradeReader:
    """Validate every bounded archive page against one exact data epoch."""

    def __init__(
        self,
        archive: RawAggTradeArchive | LocalReplayTradeRepository,
        dataset_ref: TradeDatasetRef,
        *,
        page_rows: int = 50_000,
        validate_generation: bool = True,
        publish_pages: ResidentTradePages | None = None,
        display_pages: ResidentTradePages | None = None,
        pin_token: str | None = None,
    ) -> None:
        if not isinstance(dataset_ref, (RawAggTradeDatasetRef, LocalTradeDatasetRef)):
            raise TypeError("dataset_ref must identify an immutable replay trade source")
        if not archive.enabled:
            raise ReplayDomainError(
                ReplayErrorCode.ARCHIVE_DISABLED,
                "aggregate-trade archive is disabled",
            )
        if isinstance(page_rows, bool) or not isinstance(page_rows, int):
            raise TypeError("page_rows must be an integer")
        if page_rows < 1 or page_rows > 50_000:
            raise ValueError("page_rows must be between 1 and 50000")
        # A live pin already hashed these bodies and still holds their retention
        # leases. The archive then checks everything else without hashing them.
        validate_pinned = (
            getattr(archive, "validate_pinned_dataset", None) if pin_token is not None else None
        )
        if validate_generation:
            try:
                if validate_pinned is None or validate_pinned(pin_token, dataset_ref) is not True:
                    archive.validate_dataset(dataset_ref)
            except Exception as exc:
                raise ReplayDomainError(
                    ReplayErrorCode.DATASET_MISMATCH,
                    "aggregate-trade dataset generation failed checksum validation",
                ) from exc
        self.archive = archive
        self.dataset_ref = dataset_ref
        self.page_rows = page_rows
        self._publish_pages = publish_pages if validate_generation else None
        self._display_pages = display_pages if validate_generation else None

    @property
    def data_epoch(self) -> str:
        return self.dataset_ref.data_epoch

    def read_page(
        self,
        after: RawAggTradeCursor | None = None,
        *,
        limit: int | None = None,
        read_ahead: bool = False,
        decode_ready: Event | None = None,
        _pack_threshold: int | None = None,
    ) -> ReplayTradePage | _ResidentPage:
        if after is not None and not isinstance(after, RawAggTradeCursor):
            raise TypeError("after must be RawAggTradeCursor or None")
        page_limit = self.page_rows if limit is None else limit
        if isinstance(page_limit, bool) or not isinstance(page_limit, int):
            raise TypeError("limit must be an integer or None")
        if page_limit < 1 or page_limit > self.page_rows:
            raise ValueError(f"limit must be between 1 and {self.page_rows}")
        if after is not None:
            if after.agg_trade_id < self.dataset_ref.expected_first_agg_trade_id - 1:
                raise ReplayDomainError(
                    ReplayErrorCode.DATASET_MISMATCH,
                    "aggregate-trade cursor precedes the frozen dataset",
                )
            if after.agg_trade_id > self.dataset_ref.expected_last_agg_trade_id:
                raise ReplayDomainError(
                    ReplayErrorCode.DATASET_MISMATCH,
                    "aggregate-trade cursor exceeds the frozen dataset",
                )
            if after.agg_trade_id == self.dataset_ref.expected_last_agg_trade_id:
                return ReplayTradePage((), after, True, self.data_epoch)
        columns = (_pack_threshold is not None and page_limit >= _pack_threshold
                   and _supports_replay_columns(self.archive))
        try:
            page = self.archive.scan_page(
                **({"_replay_columns": True} if columns else {}),
                exchange=self.dataset_ref.exchange,
                market_type=self.dataset_ref.market_type,
                symbol=self.dataset_ref.symbol,
                start_time_ms=self.dataset_ref.start_time_ms,
                end_time_ms=self.dataset_ref.end_time_ms,
                start_agg_trade_id=self.dataset_ref.expected_first_agg_trade_id,
                end_agg_trade_id=self.dataset_ref.expected_last_agg_trade_id,
                after=after,
                limit=page_limit,
                dataset_ref=self.dataset_ref,
            )
        except ReplayDomainError:
            raise
        except Exception as exc:
            raise ReplayDomainError(
                ReplayErrorCode.ARCHIVE_DEGRADED,
                "aggregate-trade archive page read failed",
            ) from exc
        if page.data_epoch != self.data_epoch:
            raise ReplayDomainError(
                ReplayErrorCode.DATASET_MISMATCH,
                "aggregate-trade page data epoch changed",
            )
        expected_id = (
            self.dataset_ref.expected_first_agg_trade_id
            if after is None
            else after.agg_trade_id + 1
        )
        previous_time = after.trade_time_ms if after is not None else None
        identity = (self.dataset_ref.exchange, self.dataset_ref.market_type, self.dataset_ref.symbol)
        column_page = type(page) is _ReplayColumnPage
        count = page.count if column_page else len(page.rows)
        packed = _pack_threshold is not None and count >= _pack_threshold
        if (packed and column_page and count <= page_limit
                and _matches_column_window(page, identity, expected_id, previous_time, self.dataset_ref)):
            trades = _decode_column_page(page, read_ahead=read_ahead, decode_ready=decode_ready)
            expected_id += len(trades)
            previous_time = trades[-1][9]
        else:
            trades = _decode_page_rows(page.rows, read_ahead=read_ahead, decode_ready=decode_ready, packed=packed)
            if len(trades) > page_limit:
                raise ReplayDomainError(
                    ReplayErrorCode.SCAN_LIMIT_EXCEEDED,
                    "aggregate-trade archive exceeded the page budget",
                )
            for trade in trades:
                if packed:
                    row_identity, trade_id, timestamp = trade[:3], trade[3], trade[9]
                else:
                    row_identity = (trade.exchange, trade.market_type, trade.symbol)
                    trade_id, timestamp = trade.agg_trade_id, trade.trade_time_ms
                if row_identity != identity:
                    raise ReplayDomainError(
                        ReplayErrorCode.DATASET_MISMATCH,
                        "aggregate-trade row identity changed",
                    )
                if trade_id != expected_id:
                    raise ReplayDomainError(
                        ReplayErrorCode.DATA_GAP,
                        "aggregate-trade page contains an ID gap or duplicate",
                        details={"expected_agg_trade_id": expected_id},
                    )
                # Contiguous IDs above already establish strict order for ties.
                if previous_time is not None and timestamp < previous_time:
                    raise ReplayDomainError(
                        ReplayErrorCode.DATASET_MISMATCH,
                        "aggregate-trade cursor moved backward or repeated",
                    )
                if not (
                    self.dataset_ref.start_time_ms
                    <= timestamp
                    <= self.dataset_ref.end_time_ms
                ):
                    raise ReplayDomainError(
                        ReplayErrorCode.DATASET_MISMATCH,
                        "aggregate-trade timestamp escaped the frozen dataset",
                    )
                previous_time = timestamp
                expected_id += 1
        expected_cursor = RawAggTradeCursor(previous_time, expected_id - 1) if trades else after
        if page.next_cursor != expected_cursor:
            raise ReplayDomainError(
                ReplayErrorCode.DATASET_MISMATCH,
                "aggregate-trade page next cursor is inconsistent",
            )
        if not trades and not page.exhausted:
            raise ReplayDomainError(
                ReplayErrorCode.DATASET_MISMATCH,
                "aggregate-trade page made no progress",
            )
        last_id = None if not trades else expected_id - 1
        if page.exhausted and last_id != self.dataset_ref.expected_last_agg_trade_id:
            raise ReplayDomainError(
                ReplayErrorCode.DATA_GAP,
                "aggregate-trade archive ended before the expected last ID",
            )
        if (
            not page.exhausted
            and last_id == self.dataset_ref.expected_last_agg_trade_id
        ):
            raise ReplayDomainError(
                ReplayErrorCode.DATASET_MISMATCH,
                "aggregate-trade archive continued past the frozen last ID",
            )
        if packed:
            rows = _ResidentTrades(trades)
            if self._publish_pages is not None and columns and trades:
                self._publish_pages.record(self.archive, self.dataset_ref, rows)
            return _ResidentPage(rows, page.next_cursor, page.exhausted, page.data_epoch)
        return ReplayTradePage(
            trades=trades,
            next_cursor=page.next_cursor,
            exhausted=page.exhausted,
            data_epoch=self.data_epoch,
        )

    def iter_pages(self) -> Iterator[ReplayTradePage]:
        cursor: RawAggTradeCursor | None = None
        while True:
            page = self.read_page(cursor)
            yield page
            if page.exhausted:
                return
            if page.next_cursor is None or page.next_cursor == cursor:
                raise ReplayDomainError(
                    ReplayErrorCode.DATASET_MISMATCH,
                    "aggregate-trade page cursor did not advance",
                )
            cursor = page.next_cursor

    def iter_trades(self) -> Iterator[ReplayTrade]:
        for page in self.iter_pages():
            yield from page.trades

    def read_sequence_page(
        self,
        *,
        after_sequence: int,
        revealed_sequence: int,
        limit: int,
    ) -> ReplayTradeSequencePage:
        """Read one exact bounded slice from the already revealed prefix."""

        row_count = self.dataset_ref.row_count
        for field_name, value in (
            ("after_sequence", after_sequence),
            ("revealed_sequence", revealed_sequence),
            ("limit", limit),
        ):
            if isinstance(value, bool) or not isinstance(value, int):
                raise TypeError(f"{field_name} must be an integer")
        if not 0 <= after_sequence <= revealed_sequence <= row_count:
            raise ReplayDomainError(
                ReplayErrorCode.DATASET_MISMATCH,
                "aggregate-trade revealed sequence bounds are invalid",
            )
        if limit < 1 or limit > self.page_rows:
            raise ValueError(f"limit must be between 1 and {self.page_rows}")
        if after_sequence == revealed_sequence:
            return ReplayTradeSequencePage(
                trades=(),
                after_sequence=after_sequence,
                next_sequence=after_sequence,
                revealed_sequence=revealed_sequence,
                has_more=False,
                data_epoch=self.data_epoch,
            )
        first_id = self.dataset_ref.expected_first_agg_trade_id + after_sequence
        expected_rows = min(limit, revealed_sequence - after_sequence)
        # Do not resolve manifests beyond this contiguous ID slice.
        last_id = first_id + expected_rows - 1
        # A prefetched page may extend past the revealed boundary. Only
        # return the already checked intersection, and use the normal read
        # whenever that exact slice is no longer resident.
        if self._display_pages is not None and self.archive.enabled:
            trades = self._display_pages.lookup(self.archive, self.dataset_ref, first_id, expected_rows)
            if trades is not None:
                next_sequence = after_sequence + expected_rows
                return ReplayTradeSequencePage(
                    trades, after_sequence, next_sequence, revealed_sequence,
                    next_sequence < revealed_sequence, self.data_epoch,
                )
        columns = expected_rows >= 512 and _supports_replay_columns(self.archive)
        try:
            page = self.archive.scan_page(
                **({"_replay_columns": True} if columns else {}),
                exchange=self.dataset_ref.exchange,
                market_type=self.dataset_ref.market_type,
                symbol=self.dataset_ref.symbol,
                start_time_ms=self.dataset_ref.start_time_ms,
                end_time_ms=self.dataset_ref.end_time_ms,
                start_agg_trade_id=first_id,
                end_agg_trade_id=last_id,
                after=None,
                limit=expected_rows,
                dataset_ref=self.dataset_ref,
            )
        except ReplayDomainError:
            raise
        except Exception as exc:
            raise ReplayDomainError(
                ReplayErrorCode.ARCHIVE_DEGRADED,
                "aggregate-trade revealed page read failed",
            ) from exc
        if page.data_epoch != self.data_epoch:
            raise ReplayDomainError(
                ReplayErrorCode.DATASET_MISMATCH,
                "aggregate-trade revealed page data epoch changed",
            )
        identity = (self.dataset_ref.exchange, self.dataset_ref.market_type, self.dataset_ref.symbol)
        if (type(page) is _ReplayColumnPage and page.count == expected_rows
                and _matches_column_window(page, identity, first_id, None, self.dataset_ref)):
            packed = _decode_column_page(page, read_ahead=False, decode_ready=None)
            trades = tuple(_ResidentTrades(packed))
        else:
            trades = tuple(ReplayTrade.from_archive_row(row) for row in page.rows)
        if len(trades) != expected_rows:
            raise ReplayDomainError(
                ReplayErrorCode.DATA_GAP,
                "aggregate-trade revealed page is incomplete",
                details={"expected_rows": expected_rows, "actual_rows": len(trades)},
            )
        for index, trade in enumerate(trades):
            expected_id = first_id + index
            if (
                trade.agg_trade_id != expected_id
                or trade.exchange != self.dataset_ref.exchange
                or trade.market_type != self.dataset_ref.market_type
                or trade.symbol != self.dataset_ref.symbol
            ):
                raise ReplayDomainError(
                    ReplayErrorCode.DATA_GAP,
                    "aggregate-trade revealed page lost stable continuity",
                    details={"expected_agg_trade_id": expected_id},
                )
        next_sequence = after_sequence + len(trades)
        return ReplayTradeSequencePage(
            trades=trades,
            after_sequence=after_sequence,
            next_sequence=next_sequence,
            revealed_sequence=revealed_sequence,
            has_more=next_sequence < revealed_sequence,
            data_epoch=self.data_epoch,
        )


@lru_cache(maxsize=128)
def _archive_identity(exchange, market, symbol, source):
    values = exchange.strip().lower(), market.strip().lower(), symbol.strip().upper(), source.strip().lower()
    if not all(values):
        raise ValueError("empty trade identity")
    return values


@lru_cache(maxsize=4096)
def _archive_number(value: float, field: str) -> str:
    # Preserve the scalar reader's decimal contract, including exponent forms.
    text = str(value)
    if type(value) is float and 0 < value < math.inf and "e" not in text:
        # repr() of such a float is already the shortest plain decimal: no
        # sign, exponent or superfluous zero except a final ".0", which the
        # canonical spelling drops. Skip the Decimal round trip.
        return text[:-2] if text.endswith(".0") else text
    return _canonical_decimal(text, field)


def _matches_column_window(page, identity, expected_id, previous_time, dataset):
    # The archive already proved contiguous IDs and monotone times both
    # within and across parts. Only the frozen window and track remain.
    first_time, first_id = page.parts[0].key(0)
    last_time, last_id = page.parts[-1].key(-1)
    return (first_id == expected_id and last_id == first_id + page.count - 1
            and (previous_time is None or first_time >= previous_time)
            and dataset.start_time_ms <= first_time <= last_time <= dataset.end_time_ms
            and all(part.identity[:3] == identity for part in page.parts))


def _decode_column_page(page, *, read_ahead, decode_ready):
    """Build only the owned replay tuples from exact native archive arrays."""
    result = []
    for part in page.parts:
        exchange, market, symbol, source = part.identity
        arrays = part.arrays
        for start in range(0, len(part), 1024):
            if read_ahead:
                if result:
                    time.sleep(0.0001)
                if decode_ready is not None and not decode_ready.is_set():
                    decode_ready.wait()
            stop = min(start + 1024, len(part))
            n = stop - start
            # Convert per column using the same Python float-to-text contract
            # as the scalar reader, including exponent and precision handling.
            result.extend(zip(
                repeat(exchange, n), repeat(market, n), repeat(symbol, n),
                arrays["agg_trade_id"][start:stop].tolist(),
                arrays["first_trade_id"][start:stop].tolist(),
                arrays["last_trade_id"][start:stop].tolist(),
                map(_archive_number, arrays["price"][start:stop].tolist(), repeat("price")),
                map(_archive_number, arrays["quantity"][start:stop].tolist(), repeat("quantity")),
                map(_archive_number, arrays["quote_quantity"][start:stop].tolist(), repeat("quote_quantity")),
                arrays["trade_time_ms"][start:stop].tolist(),
                arrays["is_buyer_maker"][start:stop].tolist(), repeat(source, n),
                strict=True,
            ))
    if read_ahead and decode_ready is not None and not decode_ready.is_set():
        decode_ready.wait()
    return tuple(result)


def _packed_row(row):
    """Decode native archive scalars directly into ReplayTrade field order.

    Other schemas and anomalous rows use the same validator and domain errors
    as public reads. Never retain the archive's mutable mapping.
    """
    if type(row) is dict:
        try:
            exchange, market, symbol, source = row["exchange"], row["market_type"], row["symbol"], row["source"]
            agg, first, last = row["agg_trade_id"], row["first_trade_id"], row["last_trade_id"]
            at, maker = row["trade_time_ms"], row["is_buyer_maker"]
            price, qty, quote = row["price"], row["quantity"], row["quote_quantity"]
            if (type(agg) is int and agg >= 0 and type(first) is int and type(last) is int
                    and 0 <= first <= last and type(at) is int and at >= 0 and type(maker) is bool
                    and type(price) is float and type(qty) is float and type(quote) is float
                    and type(exchange) is str and type(market) is str and type(symbol) is str and type(source) is str
                    and len(exchange) + len(market) + len(symbol) + len(source) <= 256):
                exchange, market, symbol, source = _archive_identity(exchange, market, symbol, source)
                return (exchange, market, symbol, agg, first, last,
                        _archive_number(price, "price"), _archive_number(qty, "quantity"),
                        _archive_number(quote, "quote_quantity"), at, maker, source)
        except (KeyError, ValueError):
            pass  # Reproduce the scalar reader's first schema error below.
    return _TRADE_VALUES(ReplayTrade.from_archive_row(row))


def _decode_page_rows(rows, *, read_ahead: bool, decode_ready: Event | None = None, packed=False):
    decode = _packed_row if packed else ReplayTrade.from_archive_row
    # Only the speculative worker competes with the current batch. A zero
    # duration yield can immediately reacquire the GIL on Windows. Give
    # runnable actors a short turn, without delaying on-demand reads.
    if not read_ahead or len(rows) <= 512:
        return tuple(map(decode, rows))
    result = []
    for start in range(0, len(rows), 512):
        if start:
            time.sleep(0.0001)
        # Releasing the GIL for SQLite would otherwise let the decoder take
        # another full chunk between each pair of risk queries.
        if decode_ready is not None and not decode_ready.is_set():
            decode_ready.wait()
        result.extend(map(decode, rows[start:start + 512]))
    if decode_ready is not None and not decode_ready.is_set():
        decode_ready.wait()
    return tuple(result)


def _canonical_decimal(value: object, field_name: str) -> str:
    # Adjacent prints often repeat a price or lot size. Cache only ordinary
    # short literals, never exponent expansions or arbitrary archive objects.
    if type(value) is str and len(value) <= 64 and "e" not in value and "E" not in value:
        return _cached_decimal(value, field_name)
    return _parse_decimal(value, field_name)


@lru_cache(maxsize=4096)
def _cached_decimal(value: str, field_name: str) -> str:
    return _parse_decimal(value, field_name)


def _parse_decimal(value: object, field_name: str) -> str:
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"{field_name} must be a finite Decimal") from exc
    if not parsed.is_finite() or parsed <= 0:
        raise ValueError(f"{field_name} must be positive and finite")
    normalized = format(parsed, "f")
    if "." in normalized:
        normalized = normalized.rstrip("0").rstrip(".")
    return normalized


__all__ = [
    "PagedReplayTradeReader",
    "ReplayTrade",
    "ReplayTradePage",
    "ReplayTradeSequencePage",
]
