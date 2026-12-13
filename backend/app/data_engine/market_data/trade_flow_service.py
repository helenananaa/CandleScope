"""Lifecycle, repair, persistence, and fanout for aggregate-trade flow.

The service owns one physical ``aggTrade`` feed per market identity and keeps
exchange callbacks deliberately small: callbacks only append commands to a
bounded FIFO.  One worker is the sole writer to :class:`TradeFlowEngine`, so
live events and REST gap repairs share deterministic ingestion semantics.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import time
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from itertools import groupby
from pathlib import Path
from typing import Any, Protocol

from app.core.bounded_executor import ExecutorBusyError
from app.core.executors import run_archive, run_storage
from app.data_engine.ingestion.models import (
    DataSource,
    MarketEvent,
    StreamDescriptor,
    StreamType,
)
from app.data_engine.storage.raw_trade_archive import (
    DisabledRawAggTradeArchive,
    ParquetRawAggTradeArchive,
    RawAggTradeArchive,
    RawAggTradeArchiveWriter,
    RawAggTradeCoverage,
    RawAggTradePage,
)
from app.data_engine.storage.trade_flow_store import (
    SQLiteTradeFlowRollupStore,
    TradeFlowRollupStore,
)
from app.data_engine.storage.trade_flow_writer import TradeFlowRollupWriter
from app.exchanges.roles import BINANCE_USDM_AGG_TRADES_ARCHIVE, TRADES_HISTORY_ARCHIVE, venue_role_contract
from .append_hub import AppendBatchHub, AppendBatchSubscription
from .continuity import ingestion_options
from .trade_continuity import TradeContinuitySubscription
from app.data_engine.continuity_policy import ContinuityPolicy
from .lifecycle import KeyedAsyncLockPool, drain_cancellation_safe_cleanup
from .models import DeliveryClass, MarketChannel, MarketStreamKey, TransportMode
from .trade_flow import (
    BUCKET_INTERVAL_MS,
    MAX_TRADE_HISTORY_PROOF_MINUTES,
    NormalizedAggTrade,
    StreamIdentity,
    TradeFlowBucket,
    TradeFlowEngine,
    TradeFlowGap,
    TradeHistoryRead,
    TradeFlowIngestResult,
)


logger = logging.getLogger("data_engine.market_data.trade_flow")

_UTC_DAY_MS = 86_400_000
_MAX_ARCHIVE_HISTORY_TRADES_PER_DAY = 50_000
_VERIFIED_REPAIR_WAIT_SECONDS = 0.75
_VERIFIED_REPAIR_POLL_SECONDS = 0.05


class _IngestionFactory(Protocol):
    async def start_market(
        self,
        descriptor: StreamDescriptor,
        callback: Any,
        *,
        on_gap: Any | None = None,
    ) -> Any: ...

    async def fetch_market(
        self,
        descriptor: StreamDescriptor,
        *,
        limit: int = 1,
        start_ms: int | None = None,
        end_ms: int | None = None,
        from_id: int | None = None,
        history: bool = False,
    ) -> list[MarketEvent]: ...


@dataclass(frozen=True, slots=True)
class TradeFlowAttachment:
    """One multiplexed raw subscription and its gap-free handoff snapshots."""

    subscription: AppendBatchSubscription[NormalizedAggTrade] | TradeContinuitySubscription
    recent: dict[StreamIdentity, tuple[NormalizedAggTrade, ...]]


@dataclass(slots=True)
class _PhysicalLease:
    handle: Any
    consumers: set[str] = field(default_factory=set)
    idle_stop_task: asyncio.Task[None] | None = None
    stop_task: asyncio.Task[Any] | None = None
    stop_state: str = "active"
    reconcile_stop_on_completion: bool = False


@dataclass(slots=True)
class _IngestCommand:
    identity: StreamIdentity
    event: MarketEvent | NormalizedAggTrade
    gap_fill: bool = False
    acknowledgement: asyncio.Future[TradeFlowIngestResult] | None = None
    archive_prefix: tuple[NormalizedAggTrade, ...] | None = None


@dataclass(frozen=True, slots=True)
class _RepairRequest:
    identity: StreamIdentity
    gap: TradeFlowGap
    attempt: int = 1


@dataclass(frozen=True, slots=True)
class _BootstrapRequest:
    anchor: NormalizedAggTrade


class _RepairError(RuntimeError):
    pass


class _RepairBudgetExceeded(_RepairError):
    pass


class TradeFlowService:
    """Coordinate append-only aggTrade ingestion independently of K-lines."""

    def __init__(
        self,
        ingestion_factory: _IngestionFactory,
        *,
        engine: TradeFlowEngine | None = None,
        hub: AppendBatchHub[NormalizedAggTrade] | None = None,
        rollup_store: TradeFlowRollupStore | None = None,
        rollup_writer: TradeFlowRollupWriter | None = None,
        raw_archive: RawAggTradeArchive | None = None,
        verified_archive_root: Path | None = None,
        archive_writer: RawAggTradeArchiveWriter | None = None,
        command_queue_size: int = 8192,
        repair_queue_size: int = 64,
        repair_page_size: int = 1000,
        max_repair_trades_per_gap: int = 10_000,
        max_repair_attempts: int = 3,
        repair_retry_backoff_seconds: float = 0.05,
        flush_interval_seconds: float = 0.05,
        archive_forward_queue_size: int = 8192,
        archive_forward_batch_size: int = 1000,
        max_query_limit: int = 5001,
        max_attach_recent: int = 2000,
        max_streams: int | None = None,
        # The shared ingestion session already gives the underlying WebSocket
        # close operation up to two seconds.  The service-level deadline must
        # leave reconciliation overhead beyond that inner boundary; using the
        # same value turns a successful close into a false timeout/late-success.
        physical_stop_timeout_seconds: float = 3.0,
        physical_idle_grace_seconds: float = 30.0,
    ) -> None:
        self._factory = ingestion_factory
        self._verified_archive_root = verified_archive_root
        self.engine = engine or TradeFlowEngine()
        self.hub = hub or AppendBatchHub[NormalizedAggTrade]()

        if rollup_writer is not None:
            if rollup_store is not None and rollup_writer.store is not rollup_store:
                raise ValueError("rollup writer and store must use the same backend")
            self.rollup_writer = rollup_writer
            self.rollup_store = rollup_writer.store
        else:
            self.rollup_store = rollup_store or SQLiteTradeFlowRollupStore()
            self.rollup_writer = TradeFlowRollupWriter(self.rollup_store)

        if archive_writer is not None:
            if raw_archive is not None and archive_writer.archive is not raw_archive:
                raise ValueError("archive writer and archive must use the same backend")
            self.archive_writer = archive_writer
            self.raw_archive = archive_writer.archive
        else:
            self.raw_archive = raw_archive or DisabledRawAggTradeArchive()
            self.archive_writer = RawAggTradeArchiveWriter(self.raw_archive)

        self._command_queue: asyncio.Queue[_IngestCommand | None] = asyncio.Queue(
            maxsize=max(1, int(command_queue_size)),
        )
        self._repair_queue: asyncio.Queue[
            _RepairRequest | _BootstrapRequest | None
        ] = asyncio.Queue(maxsize=max(1, int(repair_queue_size)))
        self._archive_queue: asyncio.Queue[NormalizedAggTrade | None] = asyncio.Queue(
            maxsize=max(1, int(archive_forward_queue_size)),
        )
        self._repair_page_size = max(1, min(int(repair_page_size), 1000))
        self._continuity_changed = asyncio.Event()
        self._max_repair_trades_per_gap = max(
            1,
            int(max_repair_trades_per_gap),
        )
        self._max_repair_attempts = max(1, int(max_repair_attempts))
        self._repair_retry_backoff_seconds = max(
            0.001,
            float(repair_retry_backoff_seconds),
        )
        self._flush_interval_seconds = max(
            0.02,
            min(float(flush_interval_seconds), 0.1),
        )
        writer_batch_limit = int(
            getattr(self.archive_writer, "_max_rows_per_batch", archive_forward_batch_size),
        )
        self._archive_forward_batch_size = max(
            1,
            min(int(archive_forward_batch_size), writer_batch_limit),
        )
        self._max_query_limit = max(1, min(int(max_query_limit), 5001))
        self._max_attach_recent = max(1, min(int(max_attach_recent), 20_000))
        self._physical_stop_timeout_seconds = max(
            0.01,
            min(float(physical_stop_timeout_seconds), 30.0),
        )
        self._physical_idle_grace_seconds = max(
            0.0,
            min(float(physical_idle_grace_seconds), 300.0),
        )
        engine_max_streams = max(1, int(self.engine.diagnostics()["max_streams"]))
        requested_max_streams = (
            engine_max_streams
            if max_streams is None
            else max(1, int(max_streams))
        )
        # A service must never retain more physical feeds than its engine can
        # retain stream state for.  Otherwise the engine's LRU would silently
        # destroy continuity for still-active feeds.
        self._max_streams = min(requested_max_streams, engine_max_streams)

        self._physical: dict[StreamIdentity, _PhysicalLease] = {}
        self._lifecycle_lock = asyncio.Lock()
        self._identity_locks = KeyedAsyncLockPool[StreamIdentity]()
        self._ingest_task: asyncio.Task[None] | None = None
        self._repair_task: asyncio.Task[None] | None = None
        self._flush_task: asyncio.Task[None] | None = None
        self._archive_task: asyncio.Task[None] | None = None
        self._flush_stop = asyncio.Event()
        self._shutdown_complete = asyncio.Event()
        self._shutdown_task: asyncio.Task[None] | None = None
        self._pending_idle_stop_tasks: set[asyncio.Task[None]] = set()
        self._pending_physical_stop_tasks: set[asyncio.Task[Any]] = set()
        self._pending_stop_finalizers: set[asyncio.Task[None]] = set()
        self._pending_repair_tasks: set[asyncio.Task[None]] = set()
        self._stop_slow_repairs = asyncio.Event()
        self._repair_in_flight = 0
        self._degraded_identities: set[StreamIdentity] = set()
        self._shutdown_degraded = False
        self._accepting_events = True
        self._closing = False
        self._closed = False
        self._metrics: dict[str, Any] = {
            "live_commands_enqueued": 0,
            "commands_processed": 0,
            "command_errors": 0,
            "command_queue_high_water": 0,
            "events_after_stop": 0,
            "identity_mismatches": 0,
            "l5_gaps_observed": 0,
            "l5_missing_events_observed": 0,
            "repair_gaps_enqueued": 0,
            "repair_queue_rejected": 0,
            "repairs_started": 0,
            "repairs_succeeded": 0,
            "repairs_failed": 0,
            "repairs_skipped": 0,
            "repair_retries": 0,
            "repairs_exhausted": 0,
            "repair_degraded": 0,
            "repair_budget_exceeded": 0,
            "repair_pages_fetched": 0,
            "repair_rows_fetched": 0,
            "repair_rows_reused_from_archive": 0,
            "repair_rows_reused_from_verified_archive": 0,
            "repair_verified_acquisition_waits": 0,
            "repair_verified_acquisition_wait_expired": 0,
            "repair_archive_id_conflicts": 0,
            "repair_archive_reads_rejected": 0,
            "archive_bootstraps_queued": 0,
            "archive_bootstraps_queue_full": 0,
            "archive_bootstraps_applied": 0,
            "repair_trades_filled": 0,
            "rollup_offer_rejected": 0,
            "rollup_write_failures": 0,
            "archive_forwarded": 0,
            "archive_write_failures": 0,
            "hub_append_rejected": 0,
            "physical_stops_attempted": 0,
            "physical_stops_succeeded": 0,
            "physical_stop_timeouts": 0,
            "physical_stop_failures": 0,
            "physical_stop_tasks_cancelled": 0,
            "physical_stop_wait_cancellations": 0,
            "physical_stop_tasks_reused": 0,
            "physical_stops_late_succeeded": 0,
            "physical_idle_stops_scheduled": 0,
            "physical_idle_stops_cancelled": 0,
            "physical_idle_stops_expired": 0,
            "last_physical_stop_error": None,
            "last_repair_error": None,
        }

    async def ensure_stream(
        self,
        key: MarketStreamKey | StreamIdentity,
        *,
        consumer_id: str,
    ) -> bool:
        """Acquire an independent logical lease on one physical aggTrade feed."""

        identity = self._validate_identity(key)
        consumer = _consumer_id(consumer_id)
        cleanup_attempted = False
        while True:
            stop_wait: tuple[_PhysicalLease, asyncio.Task[Any]] | None = None
            reservation: _PhysicalLease | None = None
            async with self._identity_locks.hold(identity):
                async with self._lifecycle_lock:
                    self._ensure_open()
                    existing = self._physical.get(identity)
                    if existing is not None:
                        if (
                            existing.stop_task is not None
                            and existing.stop_task.done()
                            and self._reconcile_completed_stop_locked(identity, existing)
                        ):
                            existing = None
                    if existing is not None:
                        if existing.stop_task is not None:
                            stop_wait = (existing, existing.stop_task)
                            cleanup_attempted = True
                        elif existing.stop_state != "active":
                            if cleanup_attempted:
                                raise RuntimeError(
                                    "trade-flow physical stream is unavailable after "
                                    "a failed stop",
                                )
                            stop_wait = (
                                existing,
                                self._start_physical_stop_locked(identity, existing),
                            )
                            cleanup_attempted = True
                        else:
                            self._cancel_idle_stop_locked(existing)
                            if consumer in existing.consumers:
                                return False
                            existing.consumers.add(consumer)
                            return True

                    if existing is None:
                        if len(self._physical) >= self._max_streams:
                            raise RuntimeError(
                                "trade-flow physical stream limit reached "
                                f"({self._max_streams})",
                            )
                        if not self.engine.activate_stream(identity):
                            raise RuntimeError(
                                "trade-flow engine identity is active without a physical lease",
                            )
                        reservation = _PhysicalLease(
                            handle=None,
                            stop_state="starting",
                        )
                        self._physical[identity] = reservation
                        self._start_workers()

                if stop_wait is None:
                    assert reservation is not None

                    async def _on_event(event: MarketEvent) -> None:
                        await self._enqueue_live(identity, event)

                    async def _on_l5_gap(marker: Any) -> None:
                        # L5 detection is diagnostic only.  The engine's exact
                        # agg_trade_id gap is the sole trigger for REST repair.
                        self._metrics["l5_gaps_observed"] += 1
                        self._metrics["l5_missing_events_observed"] += max(
                            0,
                            int(getattr(marker, "expected_count", 0) or 0),
                        )

                    try:
                        handle = await self._factory.start_market(
                            _descriptor(identity),
                            _on_event,
                            on_gap=_on_l5_gap,
                            **ingestion_options(self._factory, gap_repair_owner="trade_flow"),
                        )
                    except BaseException:
                        await drain_cancellation_safe_cleanup(
                            self._cleanup_start_reservation(identity, reservation),
                            name=(
                                f"trade-flow-start-cleanup-{identity[0]}-"
                                f"{identity[1]}-{identity[2]}"
                            ),
                        )
                        raise

                    try:
                        # Publish the transport into the reservation before the
                        # next await.  Cancellation while acquiring the
                        # lifecycle lock can then stop the real handle instead
                        # of leaving a handle=None ghost lease.
                        reservation.handle = handle
                        async with self._lifecycle_lock:
                            if (
                                not self._closing
                                and not self._closed
                                and self._physical.get(identity) is reservation
                            ):
                                reservation.stop_state = "active"
                                reservation.consumers.add(consumer)
                                return True
                    except BaseException:
                        await drain_cancellation_safe_cleanup(
                            self._cleanup_start_reservation(identity, reservation),
                            name=(
                                f"trade-flow-start-cleanup-{identity[0]}-"
                                f"{identity[1]}-{identity[2]}"
                            ),
                        )
                        raise

                    caller_cancelled = await drain_cancellation_safe_cleanup(
                        self._cleanup_start_reservation(identity, reservation),
                        name=(
                            f"trade-flow-start-cleanup-{identity[0]}-"
                            f"{identity[1]}-{identity[2]}"
                        ),
                    )
                    if caller_cancelled:
                        raise asyncio.CancelledError
                    raise RuntimeError(
                        "trade-flow service closed while stream was starting",
                    )

            # Do not serialize every waiter behind the keyed lock while the
            # shared physical stop performs network I/O.  All callers for this
            # identity can observe and await the same cleanup owner; the keyed
            # lock still protects transitions and same-identity start
            # single-flight above.
            assert stop_wait is not None
            entry, stop_task = stop_wait
            stopped = await self._wait_for_physical_stop(
                identity,
                entry,
                stop_task,
            )
            if stopped:
                continue
            if not stop_task.done():
                raise RuntimeError(
                    "trade-flow physical stream cleanup did not finish "
                    "before the deadline",
                )

    async def release_stream(
        self,
        key: MarketStreamKey | StreamIdentity,
        *,
        consumer_id: str,
    ) -> bool:
        identity = _normalize_identity(key)
        consumer = _consumer_id(consumer_id)
        async with self._identity_locks.hold(identity):
            async with self._lifecycle_lock:
                entry = self._physical.get(identity)
                if entry is None or consumer not in entry.consumers:
                    return False
                entry.consumers.remove(consumer)
                if entry.consumers:
                    return True
                if not self._closing and self._physical_idle_grace_seconds > 0:
                    self._schedule_idle_stop_locked(identity, entry)
                    return True
                stop_task = self._start_physical_stop_locked(identity, entry)

        return await self._wait_for_physical_stop(identity, entry, stop_task)

    def recent(
        self,
        key: MarketStreamKey | StreamIdentity,
        *,
        limit: int = 500,
    ) -> list[NormalizedAggTrade]:
        """Return the bounded raw aggTrade ring used by recent/cursor APIs."""

        self._ensure_readable()
        identity = self._validate_identity(key)
        bounded = _bounded_limit(limit, self._max_attach_recent)
        return list(self.engine.raw_tail(identity, bounded))

    async def recent_rollups(
        self,
        key: MarketStreamKey | StreamIdentity,
        *,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        """Return the newest 1m rollup tail, including unflushed live rows."""

        self._ensure_readable()
        identity = self._validate_identity(key)
        bounded = _bounded_limit(limit, self._max_query_limit)
        exchange, market_type, symbol = identity
        persisted = await self.rollup_store.query_recent_rollups(
            exchange=exchange,
            market_type=market_type,
            symbol=symbol,
            limit=bounded,
        )
        live = [
            _rollup_row(bucket, source="live")
            for bucket in self.engine.bucket_snapshot(identity)
        ]
        return [
            _public_rollup_row(row)
            for row in _merge_rollups(persisted, live)[-bounded:]
        ]

    async def history(
        self,
        key: MarketStreamKey | StreamIdentity,
        *,
        start_ms: int | None = None,
        end_ms: int | None = None,
        limit: int = 1000,
    ) -> list[dict[str, Any]]:
        """Return an ascending bounded 1m rollup range."""
        result = await self.read_history(key, start_ms=start_ms, end_ms=end_ms, limit=limit)
        return result.rows

    async def read_history(
        self, key: MarketStreamKey | StreamIdentity, *, start_ms: int | None = None,
        end_ms: int | None = None, limit: int = 1000,
    ) -> TradeHistoryRead:
        """Return rows and separate evidence for checksum-verified quiet minutes."""
        self._ensure_readable()
        identity = self._validate_identity(key)
        start = _optional_non_negative_int(start_ms, "start_ms")
        end = _optional_non_negative_int(end_ms, "end_ms")
        if start is not None and end is not None and start > end:
            raise ValueError("start_ms cannot exceed end_ms")
        bounded = _bounded_limit(limit, self._max_query_limit)
        local = await self._history_rows(identity, start, end, bounded)
        verified_empty: frozenset[int] = frozenset()
        root = self._verified_archive_root
        if root is not None and start is not None and end is not None:
            first = (start + BUCKET_INTERVAL_MS - 1) // BUCKET_INTERVAL_MS * BUCKET_INTERVAL_MS
            last_closed = (int(time.time() * 1000) // BUCKET_INTERVAL_MS - 1) * BUCKET_INTERVAL_MS
            last = min(end, last_closed)
            if len(local) >= bounded:
                last = min(last, local[bounded - 1]["bucket_open_ms"])
            if first <= last and (last - first) // BUCKET_INTERVAL_MS < MAX_TRADE_HISTORY_PROOF_MINUTES:
                complete = {row["bucket_open_ms"] for row in local if _is_complete_rollup(row)}
                missing = [
                    minute for minute in range(first, last + 1, BUCKET_INTERVAL_MS)
                    if minute not in complete
                ]
                if missing:
                    try:
                        archive = await run_archive(_read_verified_archive_rollups, root, identity, missing)
                    except ExecutorBusyError:
                        archive = TradeHistoryRead([])
                    if archive.rows or archive.verified_empty_opens:
                        # Another task may have committed or received better local
                        # evidence during the archive read. Prefer that evidence.
                        local = await self._history_rows(identity, start, end, bounded)
                        complete = {row["bucket_open_ms"] for row in local if _is_complete_rollup(row)}
                        local = _merge_rollups(local, (
                            row for row in archive.rows if row["bucket_open_ms"] not in complete
                        ))
                        # A retained observation disagrees with an empty
                        # archive minute. Preserve it without an absence proof.
                        verified_empty = archive.verified_empty_opens.difference(
                            row["bucket_open_ms"] for row in local
                        )
        return TradeHistoryRead([_public_rollup_row(row) for row in local[:bounded]], verified_empty)

    async def _history_rows(
        self, identity: StreamIdentity, start: int | None, end: int | None, limit: int,
    ) -> list[dict[str, Any]]:
        exchange, market_type, symbol = identity
        persisted = await self.rollup_store.query_rollups(
            exchange=exchange,
            market_type=market_type,
            symbol=symbol,
            start_ms=start,
            end_ms=end,
            limit=limit,
        )
        live = [
            _rollup_row(bucket, source="live")
            for bucket in self.engine.bucket_snapshot(identity)
            if (start is None or bucket.bucket_start_ms >= start)
            and (end is None or bucket.bucket_start_ms <= end)
        ]
        return _merge_rollups(persisted, live)

    def attach(
        self,
        keys: (
            MarketStreamKey
            | StreamIdentity
            | Iterable[MarketStreamKey | StreamIdentity]
        ),
        *,
        recent_limit: int = 500,
        max_pending_records: int | None = None,
        continuity=None,
    ) -> TradeFlowAttachment:
        """Atomically attach one multiplexed subscriber and recent snapshots.

        Pending pre-attachment records are flushed before subscription.  The
        synchronous subscribe-then-snapshot section has no await point, so a
        caller can deduplicate the handoff by ``agg_trade_id`` without gaps.
        """

        if isinstance(keys, MarketStreamKey) or _looks_like_identity(keys):
            return self.attach_many(
                [keys],  # type: ignore[list-item]
                recent_limit=recent_limit,
                max_pending_records=max_pending_records,
                continuity=continuity,
            )
        return self.attach_many(
            keys,
            recent_limit=recent_limit,
            max_pending_records=max_pending_records,
            continuity=continuity,
        )

    def attach_many(
        self,
        keys: Iterable[MarketStreamKey | StreamIdentity],
        *,
        recent_limit: int = 500,
        max_pending_records: int | None = None,
        continuity=None,
    ) -> TradeFlowAttachment:
        self._ensure_readable()
        policy = ContinuityPolicy.resolve(continuity) if continuity is not None else None
        identities = tuple(dict.fromkeys(self._validate_identity(key) for key in keys))
        if not identities:
            raise ValueError("trade-flow attachment requires at least one identity")
        unavailable = [
            identity
            for identity in identities
            if (
                (entry := self._physical.get(identity)) is None
                or entry.stop_state != "active"
                or entry.stop_task is not None
                or not entry.consumers
            )
        ]
        if unavailable:
            raise RuntimeError(
                "trade-flow attachment requires active leased physical streams; "
                f"unavailable for {unavailable}",
            )
        bounded_recent = max(0, min(int(recent_limit), self._max_attach_recent))
        degraded = [
            identity
            for identity in identities
            if self.engine.continuity_degraded(identity)
        ]
        # A repaired/recovered feed can have an old unresolved gap outside the
        # bounded raw tail.  That gap must continue to keep affected rollups and
        # archive coverage incomplete, but it must not permanently brick a new
        # live tape subscription once the exact handoff snapshot is contiguous.
        #
        # This probe and the subscribe-then-snapshot section below are all
        # synchronous, so the ingestion worker cannot advance between them.
        unrecoverable = [
            identity
            for identity in degraded
            if not _is_contiguous_tail(
                self.engine.raw_tail(identity, bounded_recent),
            )
        ]
        if unrecoverable and (policy is None or policy.mode == "strict"):
            raise RuntimeError(
                "trade-flow attachment requires contiguous retained history; "
                f"unresolved or collapsed gap for {unrecoverable}",
            )
        identity_set = frozenset(identities)

        # AppendBatchHub assigns existing pending records at flush time, not
        # append time.  Flush before subscribing to avoid snapshot/batch overlap.
        self.hub.flush_all()
        subscription = self.hub.subscribe(
            max_pending_records=max_pending_records,
            predicate=lambda trade: trade.stream_identity in identity_set,
        )
        recent = {
            identity: (
                self.engine.raw_tail(identity, bounded_recent)
                if bounded_recent
                else ()
            )
            for identity in identities
        }
        if policy is not None:
            subscription = TradeContinuitySubscription(subscription, self, identities, policy)
        return TradeFlowAttachment(subscription=subscription, recent=recent)

    async def archive_coverage(
        self,
        key: MarketStreamKey | StreamIdentity,
        *,
        start_time_ms: int | None = None,
        end_time_ms: int | None = None,
        expected_start_agg_trade_id: int | None = None,
        expected_end_agg_trade_id: int | None = None,
    ) -> RawAggTradeCoverage:
        self._ensure_readable()
        exchange, market_type, symbol = self._validate_identity(key)
        start_time = _optional_non_negative_int(start_time_ms, "start_time_ms")
        end_time = _optional_non_negative_int(end_time_ms, "end_time_ms")
        expected_start = _optional_non_negative_int(
            expected_start_agg_trade_id,
            "expected_start_agg_trade_id",
        )
        expected_end = _optional_non_negative_int(
            expected_end_agg_trade_id,
            "expected_end_agg_trade_id",
        )
        if start_time is not None and end_time is not None and start_time > end_time:
            raise ValueError("start_time_ms cannot exceed end_time_ms")
        if (
            expected_start is not None
            and expected_end is not None
            and expected_start > expected_end
        ):
            raise ValueError(
                "expected_start_agg_trade_id cannot exceed "
                "expected_end_agg_trade_id",
            )
        coverage = await run_storage(
            self.raw_archive.coverage,
            exchange=exchange,
            market_type=market_type,
            symbol=symbol,
            start_time_ms=start_time,
            end_time_ms=end_time,
            expected_start_agg_trade_id=expected_start,
            expected_end_agg_trade_id=expected_end,
        )
        writer_diagnostics = self.archive_writer.diagnostics()
        if writer_diagnostics.get("state") == "failed":
            writer_error = writer_diagnostics.get("last_error")
            errors = [
                item
                for item in (
                    f"archive writer failed: {writer_error}" if writer_error else None,
                    coverage.error,
                )
                if item
            ]
            coverage = replace(
                coverage,
                complete=False,
                status="degraded",
                error="; ".join(errors),
            )
        return coverage

    def diagnostics(self) -> dict[str, Any]:
        if self._closed:
            state = "closed"
        elif self._closing:
            state = "closing"
        elif self._ingest_task is not None:
            state = "running"
        else:
            state = "idle"
        return {
            "state": state,
            "physical_streams": len(self._physical),
            "logical_leases": sum(
                len(entry.consumers) for entry in self._physical.values()
            ),
            "max_streams": self._max_streams,
            "physical": [
                {
                    "exchange": identity[0],
                    "market_type": identity[1],
                    "symbol": identity[2],
                    "consumers": len(entry.consumers),
                    "idle_stop_pending": entry.idle_stop_task is not None,
                    "stop_state": entry.stop_state,
                }
                for identity, entry in sorted(self._physical.items())
            ],
            "command_queue": {
                "pending": self._command_queue.qsize(),
                "limit": self._command_queue.maxsize,
            },
            "repair_queue": {
                "pending": self._repair_queue.qsize(),
                "pending_enqueues": len(self._pending_repair_tasks),
                "in_flight": self._repair_in_flight,
                "limit": self._repair_queue.maxsize,
                "page_size": self._repair_page_size,
                "max_trades_per_gap": self._max_repair_trades_per_gap,
                "max_attempts": self._max_repair_attempts,
            },
            "degraded": bool(self._degraded_identities) or self._shutdown_degraded,
            "degraded_streams": [
                {
                    "exchange": identity[0],
                    "market_type": identity[1],
                    "symbol": identity[2],
                }
                for identity in sorted(self._degraded_identities)
            ],
            "archive_forward_queue": {
                "pending": self._archive_queue.qsize(),
                "limit": self._archive_queue.maxsize,
            },
            "pending_idle_stops": len(self._pending_idle_stop_tasks),
            "physical_idle_grace_seconds": self._physical_idle_grace_seconds,
            "shutdown": {
                "degraded": self._shutdown_degraded,
                "pending_idle_stops": len(self._pending_idle_stop_tasks),
                "pending_physical_stop_tasks": len(
                    self._pending_physical_stop_tasks
                ),
                "pending_stop_finalizers": len(self._pending_stop_finalizers),
                "physical_stop_timeout_seconds": (
                    self._physical_stop_timeout_seconds
                ),
                "last_physical_stop_error": self._metrics[
                    "last_physical_stop_error"
                ],
            },
            "engine": self.engine.diagnostics(),
            "hub": self.hub.diagnostics(),
            "rollup_writer": self.rollup_writer.diagnostics(),
            "archive_writer": self.archive_writer.diagnostics(),
            **self._metrics,
        }

    async def shutdown(self) -> None:
        """Stop feeds, drain repair/ingestion, flush sinks, and close fanout."""

        async with self._lifecycle_lock:
            if self._closed:
                return
            if self._shutdown_task is None:
                self._closing = True
                self._stop_slow_repairs.set()
                self._shutdown_task = asyncio.create_task(
                    self._shutdown_impl(),
                    name="trade-flow-shutdown",
                )
            task = self._shutdown_task
        # Caller cancellation/timeouts must not strand a half-closed service.
        # A subsequent shutdown call can await this same cleanup task.
        await asyncio.shield(task)

    async def _shutdown_impl(self) -> None:
        """Perform cleanup once; feed-stop degradation cannot block draining."""

        # Closing already rejects new leases. Keep the ingestion workers and
        # intake alive while physical stop flushes buffered Recovery events.
        await self._cancel_idle_stops()
        await self._drain_stop_finalizers()
        async with self._lifecycle_lock:
            identities = tuple(self._physical)
        if identities:
            await asyncio.gather(*(
                self._shutdown_identity(identity) for identity in identities
            ))
        # Stop waits are bounded. A failed or timed-out feed may still call us,
        # so seal intake before draining queues and terminating their workers.
        self._accepting_events = False
        await asyncio.sleep(0)
        await self._drain_stop_finalizers()
        async with self._lifecycle_lock:
            for identity, entry in tuple(self._physical.items()):
                self._retire_entry_locked(identity, entry)

        if self._ingest_task is not None:
            await self._command_queue.join()
            await self._drain_repairs()
            await self._command_queue.join()
            if self._archive_task is not None:
                await self._archive_queue.join()

            await self._repair_queue.put(None)
            await asyncio.shield(self._repair_task)
            await self._command_queue.put(None)
            await asyncio.shield(self._ingest_task)
            if self._archive_task is not None:
                await self._archive_queue.put(None)
                await asyncio.shield(self._archive_task)

            self._flush_stop.set()
            await asyncio.shield(self._flush_task)

        self.hub.flush_all()
        await self.hub.close(flush=False)
        await self.rollup_writer.close()
        await self.archive_writer.close()

        self._closed = True
        self._notify_continuity()
        self._shutdown_complete.set()

    def _schedule_idle_stop_locked(
        self,
        identity: StreamIdentity,
        entry: _PhysicalLease,
    ) -> None:
        """Arm one cancellable grace timer for an active zero-consumer lease."""

        existing = entry.idle_stop_task
        if existing is not None and not existing.done():
            return
        task = asyncio.create_task(
            self._stop_after_idle_grace(identity, entry),
            name=(
                f"trade-flow-idle-stop-{identity[0]}-"
                f"{identity[1]}-{identity[2]}"
            ),
        )
        entry.idle_stop_task = task
        self._pending_idle_stop_tasks.add(task)
        self._metrics["physical_idle_stops_scheduled"] += 1
        task.add_done_callback(self._pending_idle_stop_tasks.discard)
        task.add_done_callback(self._consume_task_exception)

    def _cancel_idle_stop_locked(
        self,
        entry: _PhysicalLease,
    ) -> asyncio.Task[None] | None:
        task = entry.idle_stop_task
        if task is None:
            return None
        entry.idle_stop_task = None
        self._pending_idle_stop_tasks.discard(task)
        if not task.done() and task.cancel():
            self._metrics["physical_idle_stops_cancelled"] += 1
        return task

    async def _cancel_idle_stops(self) -> None:
        tasks: list[asyncio.Task[None]] = []
        async with self._lifecycle_lock:
            for entry in self._physical.values():
                task = self._cancel_idle_stop_locked(entry)
                if task is not None:
                    tasks.append(task)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _stop_after_idle_grace(
        self,
        identity: StreamIdentity,
        entry: _PhysicalLease,
    ) -> None:
        current = asyncio.current_task()
        assert current is not None
        try:
            await asyncio.sleep(self._physical_idle_grace_seconds)
            async with self._identity_locks.hold(identity):
                async with self._lifecycle_lock:
                    if (
                        self._physical.get(identity) is not entry
                        or entry.idle_stop_task is not current
                    ):
                        return
                    entry.idle_stop_task = None
                    self._pending_idle_stop_tasks.discard(current)
                    if (
                        entry.consumers
                        or entry.stop_task is not None
                        or entry.stop_state != "active"
                    ):
                        return
                    self._metrics["physical_idle_stops_expired"] += 1
                    stop_task = self._start_physical_stop_locked(identity, entry)

            await self._wait_for_physical_stop(identity, entry, stop_task)
        except asyncio.CancelledError:
            return

    async def _shutdown_identity(self, identity: StreamIdentity) -> None:
        async with self._identity_locks.hold(identity):
            async with self._lifecycle_lock:
                entry = self._physical.get(identity)
                if entry is None:
                    return
                entry.consumers.clear()
            await self._stop_physical(identity, entry)

    async def _stop_physical(
        self,
        identity: StreamIdentity,
        entry: _PhysicalLease,
    ) -> bool:
        """Stop one feed without holding the global lifecycle lock while waiting."""

        async with self._lifecycle_lock:
            if self._physical.get(identity) is not entry:
                return True
            if (
                entry.stop_task is not None
                and entry.stop_task.done()
                and self._reconcile_completed_stop_locked(identity, entry)
            ):
                return True
            stop_task = self._start_physical_stop_locked(identity, entry)
        return await self._wait_for_physical_stop(identity, entry, stop_task)

    async def _cleanup_start_reservation(
        self,
        identity: StreamIdentity,
        entry: _PhysicalLease,
    ) -> None:
        if entry.handle is None:
            async with self._lifecycle_lock:
                self._retire_entry_locked(identity, entry)
            return
        stopped = await self._stop_physical(identity, entry)
        if stopped:
            async with self._lifecycle_lock:
                self._retire_entry_locked(identity, entry)

    def _start_physical_stop_locked(
        self,
        identity: StreamIdentity,
        entry: _PhysicalLease,
    ) -> asyncio.Task[Any]:
        """Create or reuse the sole cleanup owner while lifecycle state is locked."""

        stop_task = entry.stop_task
        if stop_task is None:
            self._metrics["physical_stops_attempted"] += 1
            stop_task = asyncio.create_task(
                entry.handle.stop(),
                name=(
                    f"trade-flow-stop-{identity[0]}-"
                    f"{identity[1]}-{identity[2]}"
                ),
            )
            entry.stop_task = stop_task
            entry.reconcile_stop_on_completion = False
            self._pending_physical_stop_tasks.add(stop_task)
            stop_task.add_done_callback(
                self._pending_physical_stop_tasks.discard,
            )
        else:
            self._metrics["physical_stop_tasks_reused"] += 1
        entry.stop_state = "stopping"
        return stop_task

    async def _wait_for_physical_stop(
        self,
        identity: StreamIdentity,
        entry: _PhysicalLease,
        stop_task: asyncio.Task[Any],
    ) -> bool:
        """Bound one caller's wait without cancelling the shared cleanup owner."""

        try:
            result = await asyncio.wait_for(
                asyncio.shield(stop_task),
                timeout=self._physical_stop_timeout_seconds,
            )
            if result is False:
                raise RuntimeError("physical stream reported stop failure")
        except TimeoutError:
            self._metrics["physical_stop_timeouts"] += 1
            self._arm_late_stop_reconciliation(identity, entry, stop_task)
            self._record_physical_stop_failure(
                identity,
                "timed out after "
                f"{self._physical_stop_timeout_seconds:.3f}s",
            )
            return False
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                self._metrics["physical_stop_wait_cancellations"] += 1
                self._arm_late_stop_reconciliation(identity, entry, stop_task)
                self._record_physical_stop_failure(
                    identity,
                    "caller cancelled while stop was in progress",
                )
                raise
            async with self._lifecycle_lock:
                if entry.stop_task is not stop_task:
                    return self._physical.get(identity) is not entry
                self._clear_stop_task(entry, stop_task, state="stop_cancelled")
                self._metrics["physical_stop_failures"] += 1
            self._record_physical_stop_failure(identity, "stop task was cancelled")
            return False
        except Exception as exc:
            async with self._lifecycle_lock:
                if entry.stop_task is not stop_task:
                    return self._physical.get(identity) is not entry
                self._clear_stop_task(entry, stop_task, state="stop_failed")
                self._metrics["physical_stop_failures"] += 1
            self._record_physical_stop_failure(identity, str(exc))
            return False
        else:
            async with self._lifecycle_lock:
                if entry.stop_task is not stop_task:
                    return self._physical.get(identity) is not entry
                self._clear_stop_task(entry, stop_task, state="stopped")
                if self._physical.get(identity) is entry:
                    self._physical.pop(identity, None)
                    self.engine.deactivate_stream(identity)
                self._metrics["physical_stops_succeeded"] += 1
                return True

    def _reconcile_completed_stop_locked(
        self,
        identity: StreamIdentity,
        entry: _PhysicalLease,
    ) -> bool:
        """Synchronously reconcile a done stop while lifecycle lock is held."""

        stop_task = entry.stop_task
        if stop_task is None or not stop_task.done():
            return False
        entry.reconcile_stop_on_completion = False
        if stop_task.cancelled():
            self._clear_stop_task(entry, stop_task, state="stop_cancelled")
            return False
        try:
            result = stop_task.result()
        except asyncio.CancelledError:
            self._clear_stop_task(entry, stop_task, state="stop_cancelled")
            return False
        except Exception as exc:
            self._clear_stop_task(entry, stop_task, state="stop_failed")
            self._metrics["physical_stop_failures"] += 1
            self._record_physical_stop_failure(identity, f"late failure: {exc}")
            return False
        if result is False:
            self._clear_stop_task(entry, stop_task, state="stop_failed")
            self._metrics["physical_stop_failures"] += 1
            self._record_physical_stop_failure(
                identity,
                "late physical stream reported stop failure",
            )
            return False

        self._clear_stop_task(entry, stop_task, state="stopped")
        if self._physical.get(identity) is entry:
            self._physical.pop(identity, None)
            self.engine.deactivate_stream(identity)
        self._metrics["physical_stops_late_succeeded"] += 1
        return True

    def _arm_late_stop_reconciliation(
        self,
        identity: StreamIdentity,
        entry: _PhysicalLease,
        stop_task: asyncio.Task[Any],
    ) -> None:
        if entry.reconcile_stop_on_completion:
            return
        entry.reconcile_stop_on_completion = True
        stop_task.add_done_callback(
            lambda completed: self._schedule_late_stop_reconciliation(
                identity,
                entry,
                completed,
            ),
        )

    def _schedule_late_stop_reconciliation(
        self,
        identity: StreamIdentity,
        entry: _PhysicalLease,
        stop_task: asyncio.Task[Any],
    ) -> None:
        finalizer = asyncio.create_task(
            self._reconcile_late_physical_stop(identity, entry, stop_task),
            name=(
                f"trade-flow-stop-finalize-{identity[0]}-"
                f"{identity[1]}-{identity[2]}"
            ),
        )
        self._pending_stop_finalizers.add(finalizer)
        finalizer.add_done_callback(self._pending_stop_finalizers.discard)
        finalizer.add_done_callback(self._consume_task_exception)

    async def _reconcile_late_physical_stop(
        self,
        identity: StreamIdentity,
        entry: _PhysicalLease,
        stop_task: asyncio.Task[Any],
    ) -> None:
        """Consume a detached stop result and repair lease truthfulness."""

        async with self._identity_locks.hold(identity):
            async with self._lifecycle_lock:
                if (
                    not entry.reconcile_stop_on_completion
                    or entry.stop_task is not stop_task
                ):
                    self._consume_task_exception(stop_task)
                    return
                entry.reconcile_stop_on_completion = False
                if stop_task.cancelled():
                    self._clear_stop_task(entry, stop_task, state="stop_cancelled")
                    return
                try:
                    result = stop_task.result()
                except asyncio.CancelledError:
                    self._clear_stop_task(entry, stop_task, state="stop_cancelled")
                    return
                except Exception as exc:
                    self._clear_stop_task(entry, stop_task, state="stop_failed")
                    self._metrics["physical_stop_failures"] += 1
                    self._record_physical_stop_failure(identity, f"late failure: {exc}")
                    return
                if result is False:
                    self._clear_stop_task(entry, stop_task, state="stop_failed")
                    self._metrics["physical_stop_failures"] += 1
                    self._record_physical_stop_failure(
                        identity,
                        "late physical stream reported stop failure",
                    )
                    return

                self._clear_stop_task(entry, stop_task, state="stopped")
                self._retire_entry_locked(identity, entry)
                self._metrics["physical_stops_late_succeeded"] += 1

    def _retire_entry_locked(
        self,
        identity: StreamIdentity,
        entry: _PhysicalLease,
    ) -> bool:
        if self._physical.get(identity) is not entry:
            return False
        self._physical.pop(identity, None)
        self.engine.deactivate_stream(identity)
        return True

    @staticmethod
    def _clear_stop_task(
        entry: _PhysicalLease,
        stop_task: asyncio.Task[Any],
        *,
        state: str,
    ) -> None:
        if entry.stop_task is stop_task:
            entry.stop_task = None
            entry.reconcile_stop_on_completion = False
        entry.stop_state = state

    @staticmethod
    def _consume_task_exception(task: asyncio.Task[Any]) -> None:
        if task.cancelled():
            return
        try:
            task.exception()
        except asyncio.CancelledError:
            return

    def _record_physical_stop_failure(
        self,
        identity: StreamIdentity,
        error: str,
    ) -> None:
        self._shutdown_degraded = True
        message = f"{identity}: {error}"
        self._metrics["last_physical_stop_error"] = message[:500]
        logger.warning("Trade-flow physical stop degraded: %s", message)

    async def _drain_repairs(self) -> None:
        while True:
            pending = tuple(self._pending_repair_tasks)
            if pending:
                await asyncio.gather(*pending)
            await self._repair_queue.join()
            await asyncio.sleep(0)
            if (
                not self._pending_repair_tasks
                and self._repair_queue.empty()
                and self._repair_in_flight == 0
            ):
                return

    async def _drain_stop_finalizers(self) -> None:
        while self._pending_stop_finalizers:
            pending = tuple(self._pending_stop_finalizers)
            await asyncio.gather(*pending)
            self._pending_stop_finalizers.difference_update(pending)

    def _start_workers(self) -> None:
        if self._ingest_task is not None and not self._ingest_task.done():
            return
        self.rollup_writer.start()
        self.archive_writer.start()
        self._ingest_task = asyncio.create_task(
            self._run_ingest(),
            name="trade-flow-ingest",
        )
        self._repair_task = asyncio.create_task(
            self._run_repairs(),
            name="trade-flow-repair",
        )
        self._flush_task = asyncio.create_task(
            self._run_flush(),
            name="trade-flow-batch-flush",
        )
        if self.raw_archive.enabled:
            self._archive_task = asyncio.create_task(
                self._run_archive_forwarding(),
                name="trade-flow-archive-forwarding",
            )

    async def _enqueue_live(
        self,
        identity: StreamIdentity,
        event: MarketEvent,
    ) -> None:
        if not self._accepting_events:
            self._metrics["events_after_stop"] += 1
            return
        await self._command_queue.put(_IngestCommand(identity=identity, event=event))
        self._metrics["live_commands_enqueued"] += 1
        self._metrics["command_queue_high_water"] = max(
            self._metrics["command_queue_high_water"],
            self._command_queue.qsize(),
        )

    async def _run_ingest(self) -> None:
        while True:
            command = await self._command_queue.get()
            if command is None:
                self._command_queue.task_done()
                return
            try:
                trade = (
                    command.event
                    if isinstance(command.event, NormalizedAggTrade)
                    else NormalizedAggTrade.from_market_event(command.event)
                )
                if trade.stream_identity != command.identity:
                    self._metrics["identity_mismatches"] += 1
                    raise ValueError(
                        "aggregate trade identity does not match physical stream",
                    )
                if command.archive_prefix is not None:
                    buckets = self.engine.adopt_initial_archive_prefix(trade, command.archive_prefix)
                    if buckets:
                        await self._persist_buckets(buckets, source=DataSource.ARCHIVE.value)
                        self._metrics["archive_bootstraps_applied"] += 1
                    continue
                resumed = not command.gap_fill and await self._resume_saved_minute(trade)
                result = self.engine.ingest_gap_fill(trade) if command.gap_fill else self.engine.ingest(trade)
                if result.accepted:
                    await self._forward_result(result, resumed=resumed)
                self._metrics["commands_processed"] += 1
            except Exception as exc:
                self._metrics["command_errors"] += 1
                if command.acknowledgement is not None:
                    if not command.acknowledgement.done():
                        command.acknowledgement.set_exception(exc)
                else:
                    logger.warning("Rejected aggregate-trade command: %s", exc)
            else:
                if command.acknowledgement is not None:
                    if not command.acknowledgement.done():
                        command.acknowledgement.set_result(result)
            finally:
                self._command_queue.task_done()

    async def _resume_saved_minute(self, trade: NormalizedAggTrade) -> bool:
        """Continue the minute an earlier process left unfinished."""
        if not self.engine.is_cold(trade.stream_identity):
            return False
        start = trade.trade_time_ms // BUCKET_INTERVAL_MS * BUCKET_INTERVAL_MS
        try:
            rows = await self.rollup_store.query_rollups(
                exchange=trade.exchange,
                market_type=trade.market_type,
                symbol=trade.symbol,
                start_ms=start,
                end_ms=start,
                limit=1,
            )
        except (sqlite3.Error, OSError, RuntimeError) as exc:
            logger.warning("Failed to read provisional rollup for %s at %d: %s", trade.stream_identity, start, exc)
            return False
        if not rows or rows[0]["is_final"]:
            return False
        self.engine.restore_provisional_rollup(trade.stream_identity, rows[0])
        return True

    async def _forward_result(self, result: TradeFlowIngestResult, *, resumed: bool = False) -> None:
        assert result.trade is not None
        if result.is_gap_fill or result.detected_gap is not None:
            identity = result.trade.stream_identity
            if result.is_gap_fill and not self.engine.continuity_degraded(identity):
                self._degraded_identities.discard(identity)
            self._notify_continuity()
        if not result.is_gap_fill:
            # Subscribers of this process never saw the trades before a restart.
            if result.detected_gap is not None and not resumed:
                self.hub.mark_discontinuity(
                    missing_records=result.detected_gap.missing_count, record=result.trade,
                )
            if not self.hub.append(result.trade):
                self._metrics["hub_append_rejected"] += 1

        if result.detected_gap is not None:
            request = _RepairRequest(
                identity=result.trade.stream_identity,
                gap=result.detected_gap,
            )
            if _range_is_open(result.unresolved_gaps, result.detected_gap):
                self._schedule_repair(request)
            else:
                self._mark_repair_degraded(request.identity)

        await self._persist_buckets(result.buckets, source=result.trade.source.value)
        if self.raw_archive.enabled and result.trade.source is not DataSource.ARCHIVE:
            if self.engine.is_initial_archive_anchor(result.trade):
                # Optional history work shares the existing bounded repair lane.
                # The serial ingest owner must never wait for its own consumer.
                try:
                    self._repair_queue.put_nowait(_BootstrapRequest(result.trade))
                except asyncio.QueueFull:
                    self._metrics["archive_bootstraps_queue_full"] += 1
                else:
                    self._metrics["archive_bootstraps_queued"] += 1
            await self._archive_queue.put(result.trade)

    async def _persist_buckets(self, buckets: tuple[TradeFlowBucket, ...], *, source: str) -> None:
        final_rows: list[dict[str, Any]] = []
        for bucket in buckets:
            row = _rollup_row(bucket, source=source)
            if bucket.is_final:
                final_rows.append(row)
            elif not self.rollup_writer.offer(row):
                self._metrics["rollup_offer_rejected"] += 1
        if final_rows:
            try:
                acknowledgement = await self.rollup_writer.enqueue(final_rows)
            except Exception:
                self._metrics["rollup_write_failures"] += 1
                logger.exception("Failed to enqueue final trade-flow rollup")
            else:
                if acknowledgement is not None:
                    acknowledgement.add_done_callback(self._on_rollup_write_done)

    def _on_rollup_write_done(self, acknowledgement: asyncio.Future[int]) -> None:
        if acknowledgement.cancelled():
            self._metrics["rollup_write_failures"] += 1
            logger.error("Final trade-flow rollup write was cancelled")
            return
        try:
            acknowledgement.result()
        except Exception:
            self._metrics["rollup_write_failures"] += 1
            logger.exception("Failed to persist final trade-flow rollup")

    def _schedule_repair(
        self,
        request: _RepairRequest,
        *,
        delay_seconds: float = 0.0,
    ) -> None:
        task = asyncio.create_task(
            self._put_repair(request, delay_seconds=delay_seconds),
            name=(
                "trade-flow-repair-enqueue-"
                f"{request.identity[2]}-{request.gap.start_id}-{request.attempt}"
            ),
        )
        self._pending_repair_tasks.add(task)
        task.add_done_callback(self._pending_repair_tasks.discard)

    async def _put_repair(
        self,
        request: _RepairRequest,
        *,
        delay_seconds: float,
    ) -> None:
        if request.attempt > self._max_repair_attempts:
            try:
                await asyncio.wait_for(self._stop_slow_repairs.wait(), delay_seconds)
                return
            except asyncio.TimeoutError:
                if self._closing or request.identity not in self._physical:
                    return
        elif delay_seconds > 0:
            await asyncio.sleep(delay_seconds)
        if not _range_is_open(
            self.engine.gap_snapshot(request.identity),
            request.gap,
        ):
            self._metrics["repairs_skipped"] += 1
            return
        # Awaiting capacity in a separate task is lossless without blocking the
        # sole ingestion worker that repair acknowledgements depend on.
        await self._repair_queue.put(request)
        self._metrics["repair_gaps_enqueued"] += 1

    def _mark_repair_degraded(self, identity: StreamIdentity) -> None:
        if identity in self._degraded_identities:
            return
        self._degraded_identities.add(identity)
        self._metrics["repair_degraded"] += 1
        self._notify_continuity()

    def _notify_continuity(self) -> None:
        self._continuity_changed.set()
        self._continuity_changed = asyncio.Event()

    async def _run_repairs(self) -> None:
        while True:
            request = await self._repair_queue.get()
            if request is None:
                self._repair_queue.task_done()
                return
            self._repair_in_flight += 1
            try:
                if isinstance(request, _BootstrapRequest):
                    await self._bootstrap_from_archive(request.anchor)
                else:
                    await self._repair_gap(request.identity, request.gap)
            except Exception as exc:
                if isinstance(request, _BootstrapRequest):
                    logger.warning("Failed to plan local aggTrade bootstrap: %s", exc)
                    continue
                self._metrics["repairs_failed"] += 1
                self._metrics["last_repair_error"] = str(exc)[:500]
                logger.warning(
                    "aggTrade repair attempt %s failed for %s %s-%s: %s",
                    request.attempt,
                    request.identity,
                    request.gap.start_id,
                    request.gap.end_id,
                    exc,
                )
                if not _range_is_open(self.engine.gap_snapshot(request.identity), request.gap):
                    continue
                over_budget = isinstance(exc, _RepairBudgetExceeded)
                if over_budget or request.attempt == self._max_repair_attempts:
                    self._metrics["repairs_exhausted"] += 1
                    self._mark_repair_degraded(request.identity)
                if over_budget:
                    continue
                if request.attempt < self._max_repair_attempts:
                    delay = self._repair_retry_backoff_seconds * 2 ** (request.attempt - 1)
                else:
                    # Keep a live, still-repairable gap eligible after the
                    # fast attempts. Never occupy the shared worker in backoff.
                    if self._closing or request.identity not in self._physical:
                        continue
                    delay = min(60.0, 2.0 ** min(6, request.attempt - self._max_repair_attempts))
                self._metrics["repair_retries"] += 1
                self._schedule_repair(replace(request, attempt=request.attempt + 1), delay_seconds=delay)
            finally:
                self._repair_in_flight -= 1
                self._repair_queue.task_done()

    async def _bootstrap_from_archive(self, anchor: NormalizedAggTrade) -> None:
        if not self.engine.is_initial_archive_anchor(anchor) or anchor.agg_trade_id == 0:
            return
        last = anchor.agg_trade_id - 1
        first = max(0, anchor.agg_trade_id - self._repair_page_size)
        local = await self._read_archive_id_page(anchor.stream_identity, first, last) or {}
        start = anchor.trade_time_ms // BUCKET_INTERVAL_MS * BUCKET_INTERVAL_MS
        suffix = []
        for trade_id in range(last, first - 1, -1):
            trade = local.get(trade_id)
            if trade is None:
                return
            suffix.append(trade)
            if trade.trade_time_ms < start:
                await self._command_queue.put(_IngestCommand(
                    identity=anchor.stream_identity, event=anchor,
                    archive_prefix=tuple(reversed(suffix)),
                ))
                return

    async def _repair_gap(
        self,
        identity: StreamIdentity,
        gap: TradeFlowGap,
    ) -> None:
        if not _range_is_open(self.engine.gap_snapshot(identity), gap):
            self._metrics["repairs_skipped"] += 1
            return
        self._metrics["repairs_started"] += 1
        if gap.missing_count > self._max_repair_trades_per_gap:
            self._metrics["repair_budget_exceeded"] += 1
            raise _RepairBudgetExceeded(
                "gap exceeds repair budget "
                f"({gap.missing_count} > {self._max_repair_trades_per_gap})",
            )

        open_ranges = _open_gap_intersections(
            self.engine.gap_snapshot(identity),
            gap,
        )
        time_bounds = (
            min(gap.left_trade_time_ms, gap.right_trade_time_ms),
            max(gap.left_trade_time_ms, gap.right_trade_time_ms),
        )
        clock = asyncio.get_running_loop().time
        archive_deadline = clock() + _VERIFIED_REPAIR_WAIT_SECONDS
        for start_id, end_id in open_ranges:
            for first in range(start_id, end_id + 1, self._repair_page_size):
                last = min(first + self._repair_page_size - 1, end_id)
                page_gap = replace(gap, start_id=first, end_id=last)
                observed = await self._read_archive_id_page(identity, first, last, time_bounds=time_bounds)
                local = observed or {}
                verified_ids = set()
                if observed is not None:
                    # Check already-published evidence for conflicts. A full
                    # local page does not depend on an in-flight publisher.
                    deadline = clock() if len(local) == last - first + 1 else archive_deadline
                    verified = await self._read_verified_archive_id_page(
                        identity, page_gap, time_bounds, deadline,
                    )
                    for trade_id, trade in verified.items():
                        prior = local.get(trade_id)
                        if prior is not None and replace(
                            trade, event_time_ms=prior.event_time_ms, received_at_ms=prior.received_at_ms,
                        ) != prior:
                            del local[trade_id]
                            self._metrics["repair_archive_id_conflicts"] += 1
                            continue
                        local[trade_id] = trade
                        verified_ids.add(trade_id)
                pending = _open_gap_intersections(
                    self.engine.gap_snapshot(identity), page_gap,
                )
                for pending_first, pending_last in pending:
                    for archived, run in groupby(range(pending_first, pending_last + 1), key=local.__contains__):
                        ids = list(run)
                        trades = (
                            [local[trade_id] for trade_id in ids]
                            if archived else await self._fetch_repair_run(identity, ids)
                        )
                        for trade in trades:
                            await self._adopt_repair_trade(identity, trade)
                        if archived:
                            self._metrics["repair_rows_reused_from_archive"] += len(trades)
                            self._metrics["repair_rows_reused_from_verified_archive"] += len(
                                verified_ids.intersection(ids),
                            )

        if _range_is_open(self.engine.gap_snapshot(identity), gap):
            raise _RepairError("engine still reports the repaired ID range incomplete")
        self._metrics["repairs_succeeded"] += 1

    async def _read_archive_id_page(
        self, identity: StreamIdentity, first: int, last: int, *,
        time_bounds: tuple[int, int] | None = None,
    ) -> dict[int, NormalizedAggTrade] | None:
        if not self.raw_archive.enabled:
            return {}
        try:
            page = await run_storage(
                self.raw_archive.scan_page,
                exchange=identity[0],
                market_type=identity[1],
                symbol=identity[2],
                # Search by ID before validating time so conflicting copies
                # in different date partitions cannot evade the check.
                start_agg_trade_id=first,
                end_agg_trade_id=last,
                limit=last - first + 1,
                reject_id_conflicts=True,
            )
            return _validated_repair_archive_page(page, identity, first, last, time_bounds)
        except (KeyError, OSError, RuntimeError, TypeError, ValueError) as exc:
            self._metrics["repair_archive_reads_rejected"] += 1
            logger.warning("Could not reuse local aggTrade archive for %s %s-%s: %s", identity, first, last, exc)
            return None

    async def _read_verified_archive_id_page(
        self, identity: StreamIdentity, gap: TradeFlowGap, time_bounds: tuple[int, int],
        deadline: float,
    ) -> dict[int, NormalizedAggTrade]:
        root = self._verified_archive_root
        if (root is None
                or venue_role_contract(identity[0], identity[1], TRADES_HISTORY_ARCHIVE)
                != BINANCE_USDM_AGG_TRADES_ARCHIVE
                or time_bounds[1] // _UTC_DAY_MS - time_bounds[0] // _UTC_DAY_MS > 1):
            return {}
        first, last = gap.start_id, gap.end_id
        try:
            clock = asyncio.get_running_loop().time
            waited = False
            while _range_is_open(self.engine.gap_snapshot(identity), gap):
                defer_if_busy = clock() < deadline
                page = await run_archive(
                    _read_verified_repair_page, root, identity, first, last, time_bounds,
                    defer_if_busy=defer_if_busy,
                )
                if page is not None:
                    if waited and not defer_if_busy:
                        self._metrics["repair_verified_acquisition_wait_expired"] += 1
                    return _validated_repair_archive_page(page, identity, first, last, time_bounds)
                if not waited:
                    self._metrics["repair_verified_acquisition_waits"] += 1
                    waited = True
                await asyncio.sleep(max(0, min(_VERIFIED_REPAIR_POLL_SECONDS, deadline - clock())))
            return {}
        except (KeyError, OSError, RuntimeError, TypeError, ValueError) as exc:
            self._metrics["repair_archive_reads_rejected"] += 1
            logger.warning("Could not reuse verified aggTrade archive for %s %s-%s: %s", identity, first, last, exc)
            return {}

    async def _fetch_repair_run(
        self, identity: StreamIdentity, ids: list[int],
    ) -> list[NormalizedAggTrade]:
        events = await self._factory.fetch_market(
            _descriptor(identity), from_id=ids[0], limit=len(ids), history=True,
        )
        self._metrics["repair_pages_fetched"] += 1
        self._metrics["repair_rows_fetched"] += len(events)
        trades = [NormalizedAggTrade.from_market_event(event) for event in events]
        actual_ids = [trade.agg_trade_id for trade in trades]
        if actual_ids != ids:
            raise _RepairError(
                "REST repair page is not the exact requested ID range "
                f"(expected {ids[0]}-{ids[-1]}, got {actual_ids})",
            )
        if any(trade.stream_identity != identity for trade in trades):
            raise _RepairError("REST repair page contains a foreign identity")
        return trades

    async def _adopt_repair_trade(self, identity: StreamIdentity, trade: NormalizedAggTrade) -> None:
        acknowledgement = asyncio.get_running_loop().create_future()
        await self._command_queue.put(_IngestCommand(
            identity=identity, event=trade, gap_fill=True, acknowledgement=acknowledgement,
        ))
        result = await asyncio.shield(acknowledgement)
        if not result.accepted:
            raise _RepairError(
                f"engine rejected validated gap-fill trade {trade.agg_trade_id}: {result.reason}",
            )
        self._metrics["repair_trades_filled"] += 1

    async def _run_flush(self) -> None:
        while not self._flush_stop.is_set():
            try:
                await asyncio.wait_for(
                    self._flush_stop.wait(),
                    timeout=self._flush_interval_seconds,
                )
            except asyncio.TimeoutError:
                pass
            self.hub.flush_all()
        self.hub.flush_all()

    async def _run_archive_forwarding(self) -> None:
        while True:
            first = await self._archive_queue.get()
            if first is None:
                self._archive_queue.task_done()
                return
            trades = [first]
            while len(trades) < self._archive_forward_batch_size:
                try:
                    candidate = self._archive_queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
                if candidate is None:
                    # Shutdown enqueues the sentinel only after join(), so this
                    # is defensive rather than an expected mixed batch.
                    self._archive_queue.task_done()
                    break
                trades.append(candidate)
            try:
                acknowledgement = await self.archive_writer.enqueue(
                    trade.to_dict() for trade in trades
                )
                if acknowledgement is not None:
                    acknowledgement.add_done_callback(
                        self._archive_acknowledged,
                    )
            except Exception:
                self._metrics["archive_write_failures"] += 1
                logger.exception("Failed to enqueue raw aggregate trades")
            finally:
                for _ in trades:
                    self._archive_queue.task_done()

    def _archive_acknowledged(self, acknowledgement: asyncio.Future[int]) -> None:
        if acknowledgement.cancelled():
            self._metrics["archive_write_failures"] += 1
            return
        try:
            accepted = acknowledgement.result()
        except Exception as exc:
            self._metrics["archive_write_failures"] += 1
            logger.error("Failed to archive raw aggregate trades: %s", exc)
        else:
            self._metrics["archive_forwarded"] += accepted

    def _validate_identity(
        self,
        key: MarketStreamKey | StreamIdentity,
    ) -> StreamIdentity:
        # Lazy import keeps ``app.exchanges.models -> market_data.models`` from
        # cycling if this service is re-exported by the market_data package.
        from app.exchanges import bootstrap_default_adapters, get_exchange_registry

        identity = _normalize_identity(key)
        bootstrap_default_adapters()
        try:
            capabilities = get_exchange_registry().get_plugin(identity[0]).capabilities()
        except KeyError as exc:
            raise ValueError(str(exc)) from exc
        if getattr(capabilities, "capability_schema_version", 1) < 2:
            raise ValueError("trade-flow requires an authoritative capability schema v2")
        capability = capabilities.channel_capability(
            MarketChannel.AGG_TRADE,
            identity[1],
        )
        supported = (
            capability is not None
            and capability.realtime
            and capability.history
            and capability.delivery is DeliveryClass.APPEND
            and capability.sequence == "monotonic_id"
            and capability.resync == "snapshot_replay"
            and any(
                capability.supports_transport(transport)
                for transport in (
                    TransportMode.WEBSOCKET,
                    TransportMode.PLUGIN_STREAM,
                )
            )
            and capability.supports_transport(
                TransportMode.REST_HISTORY,
                history=True,
            )
        )
        if not supported:
            raise ValueError(
                f"{identity[0]}:{identity[1]}:agg_trade does not support "
                "append realtime plus ID-based history repair",
            )
        return identity

    def _ensure_open(self) -> None:
        if self._closing or self._closed:
            raise RuntimeError("trade-flow service is closed")

    def _ensure_readable(self) -> None:
        if self._closed:
            raise RuntimeError("trade-flow service is closed")


def _normalize_identity(key: MarketStreamKey | StreamIdentity) -> StreamIdentity:
    if isinstance(key, MarketStreamKey):
        if key.channel is not MarketChannel.AGG_TRADE:
            raise ValueError("trade-flow service only accepts agg_trade keys")
        if key.params:
            raise ValueError("agg_trade keys do not accept params")
        values: tuple[object, object, object] = (
            key.exchange,
            key.market_type,
            key.symbol,
        )
    elif _looks_like_identity(key):
        values = key  # type: ignore[assignment]
    else:
        raise TypeError("trade-flow identity must be a key or three-string tuple")
    exchange, market_type, symbol = values
    return (
        _identity_part(exchange, "exchange", lower=True),
        _identity_part(market_type, "market_type", lower=True),
        _identity_part(symbol, "symbol", upper=True),
    )


def _looks_like_identity(value: object) -> bool:
    return (
        isinstance(value, tuple)
        and len(value) == 3
        and all(isinstance(item, str) for item in value)
    )


def _is_contiguous_tail(records: Iterable[NormalizedAggTrade]) -> bool:
    """Return whether a non-empty attachment tail provides an exact ID anchor."""

    iterator = iter(records)
    try:
        previous = next(iterator).agg_trade_id
    except StopIteration:
        return False
    for trade in iterator:
        if trade.agg_trade_id != previous + 1:
            return False
        previous = trade.agg_trade_id
    return True


def _identity_part(
    value: object,
    label: str,
    *,
    lower: bool = False,
    upper: bool = False,
) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"trade-flow {label} cannot be blank")
    normalized = value.strip()
    if lower:
        return normalized.lower()
    if upper:
        return normalized.upper()
    return normalized


def _consumer_id(value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("trade-flow consumer_id cannot be blank")
    return value.strip()


def _descriptor(identity: StreamIdentity) -> StreamDescriptor:
    exchange, market_type, symbol = identity
    return StreamDescriptor(
        symbol=symbol,
        stream_type=StreamType.AGG_TRADE,
        exchange=exchange,
        market_type=market_type,
    )


def _rollup_row(bucket: TradeFlowBucket, *, source: str) -> dict[str, Any]:
    """Adapt the engine vocabulary to the database-agnostic store contract."""

    return {
        "exchange": bucket.exchange,
        "market_type": bucket.market_type,
        "symbol": bucket.symbol,
        "bucket_open_ms": bucket.bucket_start_ms,
        "bucket_close_ms": bucket.bucket_end_ms,
        "buy_base_volume": bucket.taker_buy_base,
        "sell_base_volume": bucket.taker_sell_base,
        "buy_quote_volume": bucket.taker_buy_quote,
        "sell_quote_volume": bucket.taker_sell_quote,
        "base_volume_delta": bucket.volume_delta_base,
        "quote_volume_delta": bucket.volume_delta_quote,
        "agg_trade_count": bucket.agg_trade_count,
        "trade_count": bucket.trade_count,
        "buy_trade_count": bucket.buy_trade_count,
        "sell_trade_count": bucket.sell_trade_count,
        "max_agg_trade_quote": bucket.max_trade_notional,
        "first_agg_trade_id": bucket.first_agg_trade_id,
        "last_agg_trade_id": bucket.last_agg_trade_id,
        "is_final": bucket.is_final,
        "is_complete": bucket.is_complete,
        "revision": bucket.revision,
        "source": str(source).strip().lower() or "live",
        "received_at_ms": bucket.updated_at_ms,
    }


def _is_complete_rollup(row: dict[str, Any]) -> bool:
    return bool(row.get("is_final") and row.get("is_complete"))


def _read_verified_repair_page(
    root: Path, identity: StreamIdentity, first: int, last: int, time_bounds: tuple[int, int],
    *, defer_if_busy: bool,
) -> RawAggTradePage | None:
    if not root.is_dir():
        return RawAggTradePage((), None, True, None)
    archive = ParquetRawAggTradeArchive(root, read_only=True)
    if defer_if_busy and archive.verified_day_acquisition_pending(identity, time_bounds):
        return None
    try:
        return archive.read_verified_repair_page(
            exchange=identity[0], market_type=identity[1], symbol=identity[2],
            start_agg_trade_id=first, end_agg_trade_id=last, time_bounds=time_bounds,
        )
    except BlockingIOError:
        if defer_if_busy:
            return None
        raise


def _validated_repair_archive_page(
    page: RawAggTradePage, identity: StreamIdentity, first: int, last: int,
    time_bounds: tuple[int, int] | None,
) -> dict[int, NormalizedAggTrade]:
    if not page.exhausted:
        raise _RepairError("archive read did not finish the ID window")
    rows = {}
    for row in page.rows:
        trade = NormalizedAggTrade.from_archive_row(row)
        trade_id = trade.agg_trade_id
        if (
            trade.stream_identity != identity
            or not first <= trade_id <= last
            or (time_bounds is not None and not time_bounds[0] <= trade.trade_time_ms <= time_bounds[1])
            or trade_id in rows
        ):
            raise _RepairError("archive returned an invalid ID page")
        rows[trade_id] = trade
    return rows


def _read_verified_archive_rollups(
    root: Path, identity: StreamIdentity, missing: list[int],
) -> TradeHistoryRead:
    """Project verified daily objects without changing trade data or SQLite."""
    if not root.is_dir():
        return TradeHistoryRead([])
    try:
        archive = ParquetRawAggTradeArchive(root, read_only=True)
    except (OSError, RuntimeError, ValueError):
        return TradeHistoryRead([])

    exchange, market_type, symbol = identity
    scope = {"exchange": exchange, "market_type": market_type, "symbol": symbol}
    result = []
    quiet = set()
    for _, group in groupby(missing, key=lambda minute: minute // _UTC_DAY_MS):
        minutes = list(group)
        try:
            ref, rows = archive.read_verified_daily_slice(
                **scope,
                start_time_ms=minutes[0],
                end_time_ms=minutes[-1] + BUCKET_INTERVAL_MS - 1,
                limit=_MAX_ARCHIVE_HISTORY_TRADES_PER_DAY,
            )
            engine = TradeFlowEngine(
                raw_ring_size=1, max_buckets_per_stream=1440,
                max_streams=1, initial_bucket_complete=True,
            )
            for raw in rows:
                trade = NormalizedAggTrade.from_archive_row(raw)
                if trade.stream_identity != identity or not engine.ingest(trade).accepted:
                    raise ValueError("verified aggTrade archive row failed ordered admission")
        except (AssertionError, KeyError, OSError, RuntimeError, TypeError, ValueError) as exc:
            logger.debug("Verified local aggTrade history unavailable for %s at %s: %s", identity, minutes[0], exc)
            continue

        buckets = engine.bucket_snapshot(identity)
        wanted = set(minutes)
        quiet.update(wanted.difference(bucket.bucket_start_ms for bucket in buckets))
        if ref is None:
            continue
        # The replay reference binds the requested slice. A finalized minute
        # instead belongs to the immutable verified day, independent of how it
        # was paged or whether this temporary engine observed the next minute.
        day_epoch = f"sha256:{ref.objects[0].source_checksum_sha256}"
        result.extend({
            **_rollup_row(replace(bucket, is_final=True, revision=1), source="verified_archive"),
            "archive_data_epoch": day_epoch,
            "revision_domain": "archive_data_epoch",
        } for bucket in buckets if bucket.bucket_start_ms in wanted)
    return TradeHistoryRead(result, frozenset(quiet))


def _merge_rollups(
    persisted: Iterable[dict[str, Any]],
    live: Iterable[dict[str, Any]],
) -> list[dict[str, Any]]:
    by_start: dict[int, dict[str, Any]] = {}
    for row in persisted:
        by_start[int(row["bucket_open_ms"])] = dict(row)
    for row in live:
        key = int(row["bucket_open_ms"])
        current = by_start.get(key)
        if current is not None and current.get("is_final") and (
            not row.get("is_final") or (_is_complete_rollup(current) and not _is_complete_rollup(row))
        ):
            continue
        by_start[key] = dict(row)
    return [by_start[key] for key in sorted(by_start)]


def _public_rollup_row(row: dict[str, Any]) -> dict[str, Any]:
    """Expose engine vocabulary while retaining harmless storage aliases."""

    public = dict(row)
    public.update({
        "period": "1m",
        "bucket_start_ms": int(row["bucket_open_ms"]),
        "bucket_end_ms": int(row["bucket_close_ms"]),
        "taker_buy_base": float(row["buy_base_volume"]),
        "taker_sell_base": float(row["sell_base_volume"]),
        "taker_buy_quote": float(row["buy_quote_volume"]),
        "taker_sell_quote": float(row["sell_quote_volume"]),
        "volume_delta_base": float(row["base_volume_delta"]),
        "volume_delta_quote": float(row["quote_volume_delta"]),
        "max_trade_notional": float(row["max_agg_trade_quote"]),
        "is_final": bool(row.get("is_final", False)),
        "is_complete": bool(row.get("is_complete", False)),
    })
    return public


def _range_is_open(gaps: tuple[TradeFlowGap, ...], target: TradeFlowGap) -> bool:
    return any(
        gap.start_id <= target.end_id and gap.end_id >= target.start_id
        for gap in gaps
    )


def _open_gap_intersections(
    gaps: tuple[TradeFlowGap, ...],
    target: TradeFlowGap,
) -> list[tuple[int, int]]:
    return [
        (max(gap.start_id, target.start_id), min(gap.end_id, target.end_id))
        for gap in gaps
        if gap.start_id <= target.end_id and gap.end_id >= target.start_id
    ]


def _bounded_limit(value: int, maximum: int) -> int:
    if isinstance(value, bool):
        raise ValueError("limit must be a positive integer")
    try:
        bounded = int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("limit must be a positive integer") from exc
    if bounded <= 0:
        raise ValueError("limit must be a positive integer")
    return min(bounded, maximum)


def _optional_non_negative_int(value: int | None, label: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(f"{label} must be a non-negative integer")
    try:
        parsed = int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{label} must be a non-negative integer") from exc
    if parsed < 0:
        raise ValueError(f"{label} must be a non-negative integer")
    return parsed


__all__ = ["TradeFlowAttachment", "TradeFlowService"]
