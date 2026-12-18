"""
Historical Fetcher — retrieves missing data from the exchange REST API.

Responsibilities:
  * Execute ``BackfillTask`` objects from the Planner
  * Reuse ingestion's ``TransportLayer`` (L1) for HTTP requests
  * Reuse ingestion's ``NormalizeLayer`` (L4) for response parsing
  * Paginate automatically (1000 bars per page)
  * Concurrency control via asyncio.Semaphore
  * Rate limiting between requests
  * Retry on transient failures
  * Convert ``MarketEvent`` → ``FetchedBar``
  * Report progress via callbacks

Extension points:
  * ``on_fetch_progress(callback)``  — per-page progress
  * ``on_fetch_error(callback)``     — per-error callback
  * ``set_rate_limiter(fn)``         — custom rate-limit logic
  * ``set_transport(transport)``     — swap transport at runtime

Usage::

    fetcher = HistoricalFetcher(config, transport)
    results = await fetcher.fetch(plan.tasks)
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import time
from contextlib import AsyncExitStack, asynccontextmanager, nullcontext
from dataclasses import dataclass, replace
from typing import Callable, Awaitable, Any

from app.data_engine.market_data.kline_metrics import declared_enhanced_fields
from app.data_engine.series_identity import identity_from_metadata, resolve_kline_series_identity
from app.exchanges import (
    HistoricalRequest,
    RateLimitDeferred,
    RateLimitPolicy,
    RateLimitRule,
    bootstrap_default_adapters,
    get_shared_rate_limit_manager,
    get_shared_rate_limit_semaphore,
    get_exchange_registry,
)
from app.exchanges.rate_limits import RateLimitReservation
from app.data_engine.interval_policy import parse_interval_ms, parse_interval_spec

from ..ingestion.config import IngestionConfig
from ..ingestion.metrics import LayerMetrics
from ..ingestion.models import (
    StreamDescriptor,
    StreamType,
    TransportRequest,
    MarketEvent,
    DataSource,
)
from ..ingestion.transport import TransportLayer, TransportError
from ..ingestion.normalize import NormalizeLayer
from .config import BackfillConfig
from .models import (
    BackfillTask,
    BackfillStatus,
    FetchedBar,
    FetchResult,
    FetchReceipt,
)
from .fetch_stream import PageConsumer, PAGE_BYTES_PER_ROW, stream_grid, disjoint_source_spans
from .route_health import (
    URGENT_ARCHIVE_DEADLINE_SECONDS,
    ArchiveDeadlineExceeded,
    is_urgent_history_demand,
)
from .source_router import ArchiveRoutePlan, HistoricalSourceRouter

logger = logging.getLogger("backfill.Fetcher")

# Type aliases
ProgressCallback = Callable[
    [BackfillTask, int, int], Awaitable[None]
]  # task, fetched, total
ErrorCallback = Callable[[BackfillTask, str], Awaitable[None]]  # task, error_msg
RateLimiter = Callable[[], Awaitable[None]]  # async sleep / token-bucket


class _SiblingGate(asyncio.Semaphore):
    """Wake undecided placements even if a holder releases during cancellation."""

    def __init__(self, slots: int, *signals: asyncio.Event):
        super().__init__(slots)
        self._signals = signals

    def release(self) -> None:
        super().release()
        for signal in self._signals:
            signal.set()
            signal.clear()


class _SiblingGates(dict[str, asyncio.Semaphore]):
    def __init__(self):
        super().__init__()
        self.returned = asyncio.Event()
        self.route_returned = asyncio.Event()

    def gate(self, key: str, slots: int, *, endpoint: bool = False) -> asyncio.Semaphore:
        if key not in self:
            signals = (self.returned,) if endpoint else (self.returned, self.route_returned)
            self[key] = _SiblingGate(slots, *signals)
        return self[key]


# Per fetch() call: one gate per rate-limit bucket, sized to the endpoint's
# concurrency. A call's tasks and archive-routed REST pieces (tails, fallback
# ranges) share one deferrable chunk demand. Without the gate, a piece that met
# its own sibling on a one-slot endpoint deferred the whole chunk and discarded
# the sibling's rows, and every retry raced the same way (RC item 23, #446).
_SIBLING_GATES: contextvars.ContextVar[_SiblingGates | None] = (
    contextvars.ContextVar("backfill_fetch_sibling_gates", default=None)
)


class FetchBatchDeferred(RateLimitDeferred):
    """Quota control flow with completed siblings available to the caller."""

    def __init__(self, deferred: RateLimitDeferred, completed: list[FetchResult | FetchReceipt]) -> None:
        super().__init__(deferred.admission)
        self.completed = completed


class HistoricalFetcher:
    """Fetches historical bar data from the exchange REST API.

    Reuses the ingestion ``TransportLayer`` for HTTP I/O and
    ``NormalizeLayer`` for parsing raw responses into ``MarketEvent``.
    """

    def __init__(
        self,
        config: BackfillConfig,
        transport: TransportLayer,
        ingestion_config: IngestionConfig | None = None,
        *,
        source_router: HistoricalSourceRouter | None = None,
        import_proof_lookup=None,
    ) -> None:
        self._cfg = config
        self._transport = transport
        self._ingestion_cfg = ingestion_config or IngestionConfig()
        self._metrics = LayerMetrics("HistoricalFetcher")
        self._last_history_diagnostics: dict[str, Any] = {}

        # Concurrency control
        limit = self._global_fetch_concurrency()
        self._semaphore = asyncio.Semaphore(limit)
        # An extra bounded page may prepare and pace, never an extra HTTP attempt.
        self._preparations = asyncio.Semaphore(limit + 1)
        self._reserved_pages = 0
        self._page_released = asyncio.Event()
        self._overlap_write = asyncio.Lock()
        self._rate_limit_manager = get_shared_rate_limit_manager()
        self._source_router = source_router
        if (
            self._source_router is None
            and self._cfg.history_archive_enabled
            and isinstance(transport, TransportLayer)
        ):
            self._source_router = HistoricalSourceRouter(
                config,
                request_runner=transport.archive_http_request,
                import_proof_lookup=import_proof_lookup,
            )

        # Extension points
        self._progress_callbacks: list[ProgressCallback] = []
        self._error_callbacks: list[ErrorCallback] = []
        self._custom_rate_limiter: RateLimiter | None = None
        self.memory_budget = None

    # ── Public: Metrics / Snapshot ───────────────────────────

    @property
    def metrics(self) -> LayerMetrics:
        return self._metrics

    def snapshot(self) -> dict:
        from app.exchanges.public_admission import get_public_admission
        return {
            "component": "HistoricalFetcher",
            "public_admission": get_public_admission(self._rate_limit_manager).snapshot(),
            "concurrency": self._cfg.fetch_concurrency,
            "global_concurrency": self._global_fetch_concurrency(),
            "binance_spot_concurrency": getattr(
                self._cfg,
                "fetch_binance_spot_concurrency",
                None,
            ),
            "binance_futures_concurrency": self._cfg.fetch_binance_futures_kline_concurrency,
            "okx_concurrency": self._cfg.fetch_okx_concurrency,
            "batch_size": self._cfg.fetch_batch_size,
            "rate_limit_delay": self._cfg.fetch_rate_limit_delay,
            "binance_futures_rate_limit_delay": self._cfg.fetch_binance_futures_rate_limit_delay,
            "okx_rate_limit_delay": self._cfg.fetch_okx_rate_limit_delay,
            "exchange_rate_limits": self._rate_limit_manager.snapshot(),
            "history_archive": (
                self._source_router.snapshot()
                if self._source_router is not None
                else {
                    "enabled": False,
                    "reason": "transport_not_archive_capable",
                }
            ),
            "last_history_request": dict(self._last_history_diagnostics),
            "metrics": self._metrics.snapshot(),
        }

    async def probe_history_archives(self) -> dict[str, Any]:
        if self._source_router is None:
            return {"enabled": False, "reason": "archive_router_unavailable"}
        return await self._source_router.probe_enabled_capabilities()

    def request_archive_cleanup(self) -> None:
        if self._source_router is not None:
            self._source_router.request_cleanup()

    async def close(self) -> None:
        if self._source_router is not None:
            await self._source_router.close()

    def acknowledge_archive_imports(
        self,
        fetch_results: list[FetchResult],
    ) -> None:
        """Confirm archive receipts only after reconciliation succeeds."""
        if self._source_router is None:
            return
        object_keys: set[str] = set()
        for result in fetch_results:
            raw = result.metadata.get("archive_objects")
            if not isinstance(raw, list):
                continue
            for receipt in raw:
                if not isinstance(receipt, dict):
                    continue
                object_key = str(receipt.get("object_key") or "").strip()
                if object_key:
                    object_keys.add(object_key)
        if object_keys:
            self._source_router.acknowledge_imports(object_keys)

    # ── Public: Extension points ─────────────────────────────

    def on_fetch_progress(self, callback: ProgressCallback) -> None:
        """Register a progress callback, invoked after each successful page.

        Args:
            callback: ``async (task, bars_fetched_so_far, estimated_total) → None``
        """
        self._progress_callbacks.append(callback)

    def remove_progress_callback(self, callback: ProgressCallback) -> None:
        self._progress_callbacks = [
            cb for cb in self._progress_callbacks if cb is not callback
        ]

    def on_fetch_error(self, callback: ErrorCallback) -> None:
        """Register an error callback, invoked on each fetch failure.

        Args:
            callback: ``async (task, error_message) → None``
        """
        self._error_callbacks.append(callback)

    def remove_error_callback(self, callback: ErrorCallback) -> None:
        self._error_callbacks = [
            cb for cb in self._error_callbacks if cb is not callback
        ]

    def set_rate_limiter(self, limiter: RateLimiter) -> None:
        """Override the default rate limiter.

        The limiter is an async callable that should ``await`` for the
        appropriate delay before the next request is allowed.

        Example — token bucket::

            async def my_limiter():
                await token_bucket.acquire()
            fetcher.set_rate_limiter(my_limiter)
        """
        self._custom_rate_limiter = limiter

    def set_transport(self, transport: TransportLayer) -> None:
        """Swap the transport layer at runtime (e.g. for testing)."""
        self._transport = transport

    # ── Public: Fetch ────────────────────────────────────────

    async def fetch(
        self, tasks: list[BackfillTask], *,
        cold_batch=None,
        keep_completed: bool = False,
        on_deferred: Callable[[list[FetchResult]], Awaitable[None]] | None = None,
        on_native_page: Callable[[FetchResult], Awaitable[None]] | None = None,
        on_full_task: Callable[[BackfillTask], None] | None = None,
        on_write_windows: Callable[[list[PlannedWriteWindow]], Awaitable[None]] | None = None,
    ) -> list[FetchResult | FetchReceipt]:
        """Execute all fetch tasks, respecting concurrency limits.

        Args:
            tasks: Ordered list of ``BackfillTask`` from the Planner.
            on_deferred: Optionally commit admitted results before yielding to quota.
            keep_completed: Attach successful siblings to a quota deferral.
            on_native_page: Explicitly consume qualified REST pages with
                backpressure and receive FetchReceipt instead of payloads.
                Archive/unqualified/overridden routes retain FetchResult.
            on_full_task: Admit a fallback task before its payload is fetched.
            on_write_windows: Receive the windows the tasks will write, after
                routing and before any of their data is used.

        Returns:
            A list of ``FetchResult``, one per task, in the same order.
        """
        if not tasks:
            return []

        fetch_started = time.monotonic()
        self._metrics.inc("fetch_runs")
        self._metrics.mark("last_fetch_at")
        logger.info("Historical fetch started: %d tasks", len(tasks))

        route_plan = (
            await self._source_router.prepare(tasks)
            if self._source_router is not None
            else ArchiveRoutePlan({}, {}, {})
        )
        if on_write_windows is not None:
            windows = planned_write_windows(tasks, route_plan)
            if windows:
                await on_write_windows(windows)

        # REST requests keep the existing bounded semaphore. Archive downloads
        # use their own two-wide semaphore and are already running here, so
        # partial/current REST tails can progress in parallel.
        streaming = []
        builtin = (getattr(self._fetch_task, '__func__', None) is HistoricalFetcher._fetch_task
                   and getattr(self._fetch_rest_task, '__func__', None) is HistoricalFetcher._fetch_rest_task
                   and getattr(self._fetch_rest_task_inner, '__func__', None) is HistoricalFetcher._fetch_rest_task_inner)
        for task in tasks:
            stream = (on_native_page is not None and builtin and not route_plan.refs_for(task)
                      and stream_grid(task, self._cfg.fetch_batch_size) is not None)
            streaming.append(stream)
        # Archive object commits and overlapping raw results retain the batch
        # precedence/transaction contract for the complete plan.
        if on_native_page is not None and (not all(streaming) or not disjoint_source_spans(tasks)):
            streaming = [False] * len(tasks)
        if on_native_page is not None and on_full_task is not None:
            for task, stream in zip(tasks, streaming):
                if not stream:
                    on_full_task(task)
        turn = None
        if cold_batch and all(streaming):
            from .lookahead import current_turn
            turn = current_turn.get()
        connections = nullcontext()
        incoming_gates = None
        if turn is not None:
            from app.data_engine.storage.klines_repo import history_batch_connections
            incoming_gates = await turn.receive(*cold_batch)
            connections = history_batch_connections()
        # Only a validated, still-running preview joins the batch. Independent
        # callers get their own gates and still meet in public admission.
        gates = _SIBLING_GATES.set(incoming_gates if incoming_gates is not None else _SiblingGates())
        try:
            with connections:
                if turn is not None:
                    turn.offer(*cold_batch)
                coros = [self._fetch_rest_task(task, consume=on_native_page, turn=turn) if stream
                         else self._fetch_task(task, route_plan) for task, stream in zip(tasks, streaming)]
                raw_results = await asyncio.gather(*coros, return_exceptions=True)
        finally:
            _SIBLING_GATES.reset(gates)

        deferred = [
            result for result in raw_results if isinstance(result, RateLimitDeferred)
        ]
        if deferred:
            if on_deferred is not None:
                admitted = [result for result in raw_results if isinstance(result, FetchResult)
                            and result.status in {BackfillStatus.COMPLETED, BackfillStatus.PARTIAL}]
                if admitted:
                    await on_deferred(admitted)
            # One scheduler chunk may contain several physical gap tasks.  A
            # parent retry must wait for the latest shared-bucket deadline so
            # it does not immediately re-enter and churn the queue again.
            latest = max(deferred, key=lambda exc: int(exc.retry_at_ms or 0))
            if keep_completed:
                completed = [item for item in raw_results if isinstance(item, (FetchResult,FetchReceipt))
                             and item.status == BackfillStatus.COMPLETED and not item.errors]
                if completed:
                    raise FetchBatchDeferred(latest, completed)
            raise latest

        # Handle any unexpected exceptions returned by gather
        results: list[FetchResult] = []
        for i, r in enumerate(raw_results):
            if isinstance(r, BaseException):
                self._metrics.inc("fetch_errors")
                logger.error(
                    "Task %s raised unexpected exception: %s",
                    tasks[i].task_key,
                    r,
                    exc_info=r,
                )
                results.append(
                    FetchResult(
                        task=tasks[i],
                        status=BackfillStatus.FAILED,
                        errors=[str(r)],
                    )
                )
            else:
                results.append(r)

        total_bars = sum(r.bars_count for r in results)
        failed = sum(1 for r in results if r.status == BackfillStatus.FAILED)

        self._metrics.inc("total_bars_fetched", total_bars)
        self._metrics.set("last_fetch_total_bars", total_bars)
        logger.info(
            "Historical fetch completed: %d tasks, %d bars, %d failed",
            len(tasks),
            total_bars,
            failed,
        )
        if self._source_router is not None:
            # Cold parent archives are intentionally launched only after the
            # foreground REST pass has completed.  The task is not awaited:
            # later scheduler chunks join the same singleflight objects.
            self._source_router.start_deferred_prefetch(route_plan)
        fetch_elapsed_ms = int((time.monotonic() - fetch_started) * 1_000)
        self._metrics.inc("fetch_elapsed_ms_total", fetch_elapsed_ms)
        self._metrics.set("last_fetch_elapsed_ms", fetch_elapsed_ms)
        return list(results)

    # ── Internal: Single task execution ──────────────────────

    async def _fetch_task(
        self,
        task: BackfillTask,
        route_plan: ArchiveRoutePlan,
    ) -> FetchResult:
        """Fetch one task from archive-covered slices plus REST residuals."""
        refs = route_plan.refs_for(task)
        if refs:
            return await self._fetch_routed_task(task, refs, route_plan)
        return await self._fetch_rest_task(task)

    def _pipeline_page(self, task: BackfillTask) -> bool:
        return (self.memory_budget is not None and self._custom_rate_limiter is None
                and isinstance(self._transport, TransportLayer)
                and self._transport.supports_download_window(task.exchange))

    def _room_for_page(self, allowance: int) -> bool:
        budget = self.memory_budget.snapshot()
        return all(
            scope["reserved_bytes"] + scope.get("estimated_bytes", 0) + allowance <= scope["limit_bytes"]
            for scope in (budget, budget["owners"]["history-backfill"])
        )

    @asynccontextmanager
    async def _page_memory(self, allowance: int, pipeline: bool):
        if self.memory_budget is None:
            yield
            return
        # A small extra page may outlive an ordinary one, even during the
        # final write. Wait only for leases owned by this fetcher. Unrelated
        # pressure and oversized pages still follow normal budget admission.
        while pipeline and self._reserved_pages and not self._room_for_page(allowance):
            await self._page_released.wait()
        with self.memory_budget.reserve("history-backfill", allowance):
            self._reserved_pages += 1
            try:
                yield
            finally:
                self._reserved_pages -= 1
                self._page_released.set()
                self._page_released.clear()

    async def _fetch_rest_task(self, task: BackfillTask, *, consume=None, turn=None) -> FetchResult | FetchReceipt:
        """Fetch all REST pages for a single task."""
        staged = await turn.take(self, task) if turn is not None else None
        # Streaming providers that admit every physical request can overlap
        # page preparation. Other transports retain the original task gates.
        pipeline = consume is not None and self._pipeline_page(task)
        gate = nullcontext() if pipeline or self._route_before_gate(task) else self._sibling_gate(task)
        async with AsyncExitStack() as permits:
            await permits.enter_async_context(gate)
            if consume is None:
                await permits.enter_async_context(self._semaphore)
                return await self._fetch_rest_task_inner(task)
            page_size = self._cfg.fetch_batch_size
            _, slots = stream_grid(task, page_size)
            overlap = (task.exchange == "binance" and task.market_type == "futures"
                       and task.metadata.get("mixed_cold_candidates") and slots <= page_size)
            if overlap:
                # USD-M requests at most the number of remaining opens.
                page_size = slots
            allowance = page_size * PAGE_BYTES_PER_ROW + (slots+7)//8 + 32*1024
            await permits.enter_async_context(self._preparations if pipeline else self._semaphore)

            async def commit(page):
                # Only the last forward page can return the task permits
                # before its write. Keep the page's own memory lease and
                # await the actual write. At most one extra write may overlap.
                if (overlap and page.bars[-1].open_time == task.end_ms
                        and not self._overlap_write.locked()):
                    async with self._overlap_write:
                        await permits.aclose()
                        await consume(page)
                else:
                    await consume(page)

            async with self._page_memory(allowance, pipeline):
                return await self._fetch_rest_task_inner(task, collector=PageConsumer(
                    task, page_size, commit), staged=staged, pipeline=pipeline)

    @asynccontextmanager
    async def _page_route(self, task: BackfillTask, req: TransportRequest, pipeline: bool):
        """Re-evaluate an unbound placement once after queuing behind a sibling."""
        from app.exchanges.public_download import DownloadWindow

        balanced = self._route_before_gate(task)
        previous = None
        while True:
            reuse = await self._rate_limit_admission(task, req)
            gate = self._sibling_gate(task, req) if pipeline or balanced else nullcontext()
            local = nullcontext() if pipeline else gate
            tunnel = self._tunnel_gate(req)
            gates = _SIBLING_GATES.get()
            local_busy = isinstance(local, asyncio.Semaphore) and local.locked()
            if (balanced and gates is not None and previous is None and req.proxy_route is not None
                    and req.quota_reservation is None
                    and (local_busy or any(isinstance(s, asyncio.Semaphore) and s.locked() for s in (reuse, tunnel)))):
                # No await between checking the gates and registering the waiter.
                # Take no slots until the first sibling returns, then choose once
                # and queue normally so repeated arrivals cannot starve this page.
                # A streaming provider can still own the tunnel while writing
                # source records after its physical HTTP permit was returned.
                # Only a local endpoint waiter needs endpoint notifications.
                signal = gates.returned if local_busy else gates.route_returned
                await signal.wait()
                if not self._route_before_gate(task):
                    raise TransportError("Proxy policy changed while waiting for a history page")
                previous = req.proxy_route
                req.proxy_route = None
                self._metrics.inc("route_rechecks")
                continue
            async with (reuse or nullcontext()), local, tunnel:
                if previous is not None and req.proxy_route != previous:
                    self._metrics.inc("route_changes")
                siblings = gate if isinstance(gate, asyncio.Semaphore) else None
                yield DownloadWindow(self._semaphore, siblings, self._metrics) if pipeline else None
                return

    async def _request_page(self, task: BackfillTask, req: TransportRequest, *, pipeline=False):
        from app.exchanges.public_download import download_window

        # Check without consuming before the endpoint gate. The
        # consuming admission happens after the gate so a request
        # queued behind an in-flight 418 cannot slip through with
        # a stale reservation.
        physical = (callable(getattr(self._transport, "manages_physical_admission", None))
                    and self._transport.manages_physical_admission(req))
        async with self._page_route(task, req, pipeline) as window, AsyncExitStack() as admission:
            if not physical:
                await admission.enter_async_context(self._get_exchange_semaphore(task, req))
            quota_reservation: RateLimitReservation | None = None
            if self._custom_rate_limiter is None and not physical:
                quota_reservation = await self._rate_limit(task, req)
            req.quota_acquired = True
            req.defer_on_rate_limit = True
            req.quota_semaphore_held = True
            req.quota_reservation = quota_reservation
            try:
                with download_window(window):
                    raw_messages = await self._transport.http_fetch(req)
            except asyncio.CancelledError:
                if (
                    quota_reservation is not None
                    and not quota_reservation.settled
                ):
                    quota_reservation.record_response(
                        response_unknown=True,
                    )
                raise
            except TransportError as exc:
                if (
                    quota_reservation is not None
                    and not quota_reservation.settled
                ):
                    quota_reservation.record_response(
                        status_code=exc.status_code,
                        headers=exc.headers,
                        body_code=exc.body_code,
                        retry_after=exc.retry_after,
                        fallback_cooldown_seconds=(
                            quota_reservation.rule.cooldown_seconds
                        ),
                    )
                    exc.rate_limit_recorded = True
                await self._record_rate_limit_cooldown(task, exc, req)
                if self._is_rate_limited(exc):
                    raise await self._rate_limit_deferred(
                        task,
                        req,
                        reservation=quota_reservation,
                    ) from exc
                raise
            except Exception:
                if (
                    quota_reservation is not None
                    and not quota_reservation.settled
                ):
                    quota_reservation.record_response(
                        response_unknown=True,
                    )
                raise
            finally:
                if req.quota_reservation is quota_reservation:
                    req.quota_reservation = None
            if (
                quota_reservation is not None
                and not quota_reservation.settled
            ):
                if raw_messages:
                    message = raw_messages[0]
                    quota_reservation.record_response(
                        status_code=getattr(message, "http_status", None),
                        headers=getattr(message, "http_headers", None),
                        body_code=getattr(message, "http_body_code", None),
                    )
                else:
                    quota_reservation.record_response(status_code=200)
        self._metrics.inc("http_pages_fetched")
        return raw_messages

    async def _fetch_rest_task_inner(self, task: BackfillTask, *, collector=None, staged=None, pipeline=False) -> FetchResult | FetchReceipt:
        """Inner fetch logic with pagination and retry."""
        start_time = time.monotonic()
        all_bars: list[FetchedBar] = []
        errors: list[str] = []
        pages_fetched = 0
        source_complete = False
        empty_reason: str | None = None
        native_empty_ranges: list[list[int]] = []
        trade_empty_ranges: list[list[int]] = []

        interval_ms = parse_interval_ms(task.interval)
        if interval_ms is None:
            msg = f"Cannot parse interval '{task.interval}'"
            logger.error(msg)
            return FetchResult(
                task=task,
                status=BackfillStatus.FAILED,
                errors=[msg],
                elapsed_ms=self._elapsed_ms(start_time),
            )

        # Build a StreamDescriptor for this task
        descriptor = StreamDescriptor(
            symbol=task.symbol,
            stream_type=StreamType.KLINE,
            interval=task.interval,
            exchange=task.exchange,
            market_type=task.market_type,
            series_identity=identity_from_metadata(task.exchange, task.metadata),
        )

        # Create a normalizer for parsing raw REST responses
        normalizer = NormalizeLayer(self._ingestion_cfg, descriptor)

        # Estimate total bars for progress reporting
        now_ms = int(time.time() * 1000)
        total_span_ms = (task.end_ms or now_ms) - (task.start_ms or 0)
        estimated_total = max(1, total_span_ms // interval_ms) if interval_ms > 0 else 0

        # Pagination is exchange-owned because cursor semantics vary by API.
        pagination_policy = self._pagination_policy(task)
        current_request = pagination_policy.first_request(
            task,
            batch_size=self._cfg.fetch_batch_size,
            now_ms=now_ms,
        )
        batch_size = self._cfg.fetch_batch_size
        max_retries = self._cfg.fetch_max_retries
        max_total = self._cfg.fetch_max_total_bars

        while current_request is not None:
            # Safety: cap total bars
            if (collector.raw_count if collector is not None else len(all_bars)) >= max_total:
                logger.warning(
                    "Task %s hit max total bars (%d), stopping",
                    task.task_key,
                    max_total,
                )
                if collector is not None:
                    errors.append('fetch_work_budget_exhausted')
                break

            req = current_request
            if collector is not None:
                req = replace(req, limit=min(req.limit or batch_size, max_total-collector.raw_count))
            req.history_projection = True

            # Fetch with retry
            page_bars: list[FetchedBar] = []
            native_page = None
            trade_page = None
            retry_count = 0
            success = False
            max_attempts = max_retries + 1
            page_budget_deadline = None

            while retry_count < max_attempts:
                try:
                    raw_messages, staged = staged, None
                    if raw_messages is None:
                        raw_messages = await self._request_page(task, req, pipeline=pipeline)

                    for msg in raw_messages:
                        if isinstance(msg.payload, dict) and msg.payload.get("trade_candle_page") == f"{task.exchange}.{task.market_type}":
                            from app.exchanges.trade_candles import uses_trade_candles
                            if not uses_trade_candles(task.exchange, task.market_type, task.interval) or msg.payload.get("interval") != task.interval:
                                raise ValueError("Unexpected trade candle coverage marker")
                            trade_page = msg.payload
                            continue
                        if (
                            task.exchange == "upbit" and task.market_type == "spot" and task.interval == "1s"
                            and isinstance(msg.payload, dict)
                            and msg.payload.get("native_second_page") == "upbit.spot"
                        ):
                            native_page = msg.payload
                            continue
                        msg.source = DataSource.HTTP_BACKFILL
                        event = normalizer.parse_raw(msg)
                        if event is None:
                            continue
                        bar = self._event_to_bar(event, task)
                        if bar is not None:
                            page_bars.append(bar)

                    success = True
                    break

                except RateLimitDeferred as exc:
                    if task.exchange != "bybit" or not pages_fetched or exc.reason != "budget":
                        raise
                    # The next reverse page may follow a fast response before
                    # the bucket refills. Preserve its cursor for short pacing
                    # waits, while still yielding the worker for real cooldowns.
                    now = time.monotonic()
                    if page_budget_deadline is None:
                        page_budget_deadline = now + 0.05
                    if now + exc.retry_after_seconds > page_budget_deadline:
                        raise
                    await asyncio.sleep(exc.retry_after_seconds)

                except TransportError as exc:
                    retry_count += 1
                    error_msg = f"Page fetch error (attempt {retry_count}/{max_attempts}): {exc}"
                    logger.warning(error_msg)
                    if retry_count >= max_attempts:
                        errors.append(error_msg)
                        await self._fire_error(task, error_msg)

                except Exception as exc:
                    error_msg = f"Unexpected fetch error: {exc}"
                    errors.append(error_msg)
                    logger.error(error_msg, exc_info=True)
                    await self._fire_error(task, error_msg)
                    break

            if not success:
                break

            pages_fetched += 1

            if trade_page is not None:
                page_end = int(trade_page["end_ms"])
                if req.start_ms is not None and page_end < req.start_ms:
                    errors.append("Trade candle page did not advance")
                    break
                trade_empty_ranges.extend(trade_page["empty_ranges"])
                all_bars.extend(page_bars)
                current_request = (
                    TransportRequest(descriptor=req.descriptor, limit=batch_size,
                                     start_ms=page_end + interval_ms, end_ms=req.end_ms)
                    if req.end_ms is not None and page_end + interval_ms <= req.end_ms else None
                )
                await self._fire_progress(task, len(all_bars), estimated_total)
                continue

            if native_page is not None:
                native_empty_ranges.extend(native_page["empty_ranges"])
                all_bars.extend(page_bars)
                page_end = int(native_page["end_ms"])
                current_request = (
                    TransportRequest(descriptor=req.descriptor, limit=batch_size,
                                     start_ms=page_end + 1000, end_ms=req.end_ms)
                    if req.end_ms is not None and page_end < req.end_ms // 1000 * 1000
                    else None
                )
                await self._fire_progress(task, len(all_bars), estimated_total)
                continue

            if not page_bars and not raw_messages:
                # Preserve a successful empty-page signal separately from
                # failures.  The coordinator combines this with calendar,
                # pagination and local-bound evidence before learning a
                # durable history boundary.
                source_complete = True
                empty_reason = "source_empty"
                break  # No more data available
            if not page_bars:
                # A non-empty payload that normalizes to no closed bars may be
                # a forming candle, schema drift, or parse failure.  It is not
                # evidence that the provider's history is exhausted.
                errors.append("History page contained no usable closed bars")
                empty_reason = "unusable_page"
                break

            if collector is None:
                all_bars.extend(page_bars)
            else:
                try:
                    await collector.accept(page_bars)
                except RateLimitDeferred:
                    raise
                except Exception as exc:
                    errors.append(f'page_consumption_failed: {exc}')
                    break
                collector.absorb_errors(errors)
                errors = []
            await self._fire_progress(task, collector.raw_count if collector is not None else len(all_bars), estimated_total)

            current_request = pagination_policy.next_request(
                task,
                req,
                page_bars,
                batch_size=req.limit if collector is not None else batch_size,
            )
            if collector is not None:
                # No fetched page/result survives to the next physical read.
                page_bars = []
                raw_messages = []

        if collector is not None:
            receipt = collector.finish(errors=errors, pages=pages_fetched,
                elapsed_ms=self._elapsed_ms(start_time), source_complete=source_complete,
                empty_reason=empty_reason)
            self._last_history_diagnostics = dict(selected_sources=receipt.metadata['history_sources'],
                history_lane=receipt.metadata['history_lane'], rest_pages=pages_fetched,
                payload_kind='receipt', fetched_bars=receipt.bars_count,
                archive_object_count=0,archive_cache_hits=0,archive_download_bytes=0,
                archive_download_elapsed_ms=0,archive_verify_elapsed_ms=0,archive_parse_elapsed_ms=0,
                rest_tail_ranges=1,rest_fallback_ranges=0)
            return receipt

        # Deduplicate by open_time and sort ascending
        seen: set[int] = set()
        unique_bars: list[FetchedBar] = []
        for bar in sorted(all_bars, key=lambda b: b.open_time):
            if bar.open_time not in seen:
                seen.add(bar.open_time)
                unique_bars.append(bar)
        all_bars = unique_bars

        # Filter to task range
        if task.start_ms is not None:
            all_bars = [b for b in all_bars if b.open_time >= task.start_ms]
        if task.end_ms is not None:
            all_bars = [b for b in all_bars if b.open_time <= task.end_ms]

        # Determine status
        elapsed = self._elapsed_ms(start_time)
        if errors and not all_bars:
            status = BackfillStatus.FAILED
        elif errors:
            status = BackfillStatus.PARTIAL
        else:
            status = BackfillStatus.COMPLETED

        result = FetchResult(
            task=task,
            bars=all_bars,
            status=status,
            elapsed_ms=elapsed,
            pages_fetched=pages_fetched,
            errors=errors,
            source_complete=source_complete and not errors,
            exhausted_before_ms=(
                min((bar.open_time for bar in all_bars), default=None)
                if source_complete and not errors
                else None
            ),
            empty_reason=empty_reason if source_complete and not errors else None,
            retryable=bool(errors),
            metadata={
                "history_sources": sorted(
                    {bar.source for bar in all_bars} or {"backfill"}
                ),
                "history_lane": task.metadata.get("history_lane", "rest"),
                "rest_pages": pages_fetched,
                "native_empty_ranges": native_empty_ranges,
                "trade_empty_ranges": trade_empty_ranges,
            },
        )
        self._last_history_diagnostics = {
            "selected_sources": result.metadata["history_sources"],
            "archive_object_count": 0,
            "archive_cache_hits": 0,
            "archive_download_bytes": 0,
            "archive_download_elapsed_ms": 0,
            "archive_verify_elapsed_ms": 0,
            "archive_parse_elapsed_ms": 0,
            "rest_pages": pages_fetched,
            "rest_tail_ranges": 1,
            "rest_fallback_ranges": 0,
        }

        logger.info(
            "Task %s: %d bars in %dms (%d pages, status=%s)",
            task.task_key,
            len(all_bars),
            elapsed,
            pages_fetched,
            status.value,
        )
        return result

    def _await_archive(self, future, ref, deadline: float | None):
        if deadline is None or future.done():
            return future
        return self._await_archive_until(future, ref, deadline)

    async def _await_archive_until(self, future, ref, deadline: float):
        try:
            return await asyncio.wait_for(asyncio.shield(future), deadline)
        except TimeoutError:
            pass
        self._metrics.inc("archive_deadline_rest_fallbacks")
        router = self._source_router
        if router is not None:
            router.route_health.record_failure(ref.exchange, "archive object deadline")
        raise ArchiveDeadlineExceeded(
            f"archive object not ready within {deadline:g}s; using REST for this range"
        )

    async def _fetch_routed_task(
        self,
        task: BackfillTask,
        refs,
        route_plan: ArchiveRoutePlan,
    ) -> FetchResult:
        started = time.monotonic()
        interval_spec = parse_interval_spec(task.interval)
        if interval_spec is None:
            return await self._fetch_rest_task(task)

        coverage_refs, covered_ranges, uncovered = _routed_coverage(task, refs, interval_spec)
        rest_tail_tasks = [
            asyncio.create_task(
                self._fetch_rest_task(
                    _slice_task(task, start_ms, end_ms, lane="rest_tail")
                )
            )
            for start_ms, end_ms in uncovered
        ]

        # A chart waiting on screen gets REST for any object that is not ready
        # in time; the shielded download keeps filling the cache.
        deadline = None
        if is_urgent_history_demand(task.metadata):
            deadline = URGENT_ARCHIVE_DEADLINE_SECONDS
            if route_plan.started_at_monotonic is not None:
                # Spend one budget across route selection, write admission
                # and the archive wait. Leave a short turn for REST dispatch.
                elapsed = time.monotonic() - route_plan.started_at_monotonic
                handoff = min(0.1, deadline / 10)
                deadline = max(0.0, deadline - elapsed - handoff)
        try:
            archive_values = await asyncio.gather(
                *(self._await_archive(route_plan.future_for(ref), ref, deadline) for ref in refs),
                return_exceptions=True,
            )
        except BaseException:
            for pending in rest_tail_tasks:
                pending.cancel()
            await asyncio.gather(*rest_tail_tasks, return_exceptions=True)
            raise
        deferred_archives = [value for ref, value in zip(refs, archive_values)
                             if isinstance(value, (RateLimitDeferred, asyncio.CancelledError))
                             and ref in coverage_refs]
        if deferred_archives:
            # Admission is scheduler control flow, never evidence of a missing
            # object. Release speculative tails and return the chunk to its owner.
            for pending in rest_tail_tasks:
                pending.cancel()
            await asyncio.gather(*rest_tail_tasks, return_exceptions=True)
            raise max(deferred_archives, key=lambda exc: int(getattr(exc, "retry_at_ms", 0) or 0))
        archive_bars: list[FetchedBar] = []
        archive_receipts: list[dict[str, Any]] = []
        archive_errors: list[str] = []
        fallback_ranges: list[tuple[int, int]] = []
        sources: set[str] = set()

        for ref, value in zip(refs, archive_values):
            if isinstance(value, (RateLimitDeferred, asyncio.CancelledError)):
                continue  # Optional parent prefetch remains eligible later.
            covers_task = _ranges_intersect(
                task.start_ms,
                task.end_ms,
                ref.start_ms,
                ref.end_ms,
            )
            if not covers_task:
                if isinstance(value, BaseException):
                    archive_errors.append(f"{ref.object_key}: {value}")
                    self._metrics.inc("archive_prefill_errors")
                    continue
                if route_plan.owns_object(task, ref):
                    archive_bars.extend(value.bars)
                    archive_receipts.append(value.receipt())
                sources.update(bar.source for bar in value.bars)
                continue
            intersection = (
                max(task.start_ms, ref.start_ms),
                min(task.end_ms, ref.end_ms),
            )
            if isinstance(value, BaseException):
                archive_errors.append(f"{ref.object_key}: {value}")
                fallback_ranges.append(intersection)
                self._metrics.inc("archive_rest_fallbacks")
                logger.warning(
                    "rest_fallback object=%s task=%s error=%s",
                    ref.object_key,
                    task.task_key,
                    value,
                )
                continue
            selected = [
                bar
                for bar in value.bars
                if intersection[0] <= bar.open_time <= intersection[1]
            ]
            owns_object = route_plan.owns_object(task, ref)
            if owns_object:
                # Import the complete closed archive object once.  The object
                # was selected from the scheduler's parent range, so these
                # extra rows are bounded, intentional historical prefill.
                archive_bars.extend(value.bars)
                archive_receipts.append(value.receipt())
            sources.update(bar.source for bar in selected)
            missing = _missing_ranges(
                intersection[0],
                intersection[1],
                {bar.open_time for bar in selected},
                interval_spec,
            )
            if missing:
                fallback_ranges.extend(missing)
                self._metrics.inc("archive_hole_rest_fallbacks", len(missing))

        fallback_ranges = _merge_ranges(fallback_ranges, interval_spec)
        fallback_tasks = [
            asyncio.create_task(
                self._fetch_rest_task(
                    _slice_task(task, start_ms, end_ms, lane="rest_fallback")
                )
            )
            for start_ms, end_ms in fallback_ranges
        ]
        rest_results = await asyncio.gather(
            *rest_tail_tasks,
            *fallback_tasks,
            return_exceptions=True,
        )

        deferred = [
            value for value in rest_results if isinstance(value, RateLimitDeferred)
        ]
        if deferred:
            # Archive routing is an implementation detail of the same
            # scheduler chunk. Never downgrade quota control flow to a
            # partial FetchResult merely because archive rows were available.
            raise max(
                deferred,
                key=lambda exc: int(exc.retry_at_ms or 0),
            )

        errors: list[str] = []
        pages_fetched = 0
        rest_bars: list[FetchedBar] = []
        retryable = False
        rest_fetch_results: list[FetchResult] = []
        for value in rest_results:
            if isinstance(value, BaseException):
                errors.append(str(value))
                retryable = True
                continue
            rest_fetch_results.append(value)
            pages_fetched += value.pages_fetched
            rest_bars.extend(value.bars)
            if value.status in {BackfillStatus.FAILED, BackfillStatus.PARTIAL}:
                errors.extend(value.errors)
                retryable = retryable or value.retryable
            sources.update(bar.source for bar in value.bars)

        # REST is allowed to amend an archive row at equal authority, so add it
        # last when an overlap is produced by a defensive fallback.
        by_open_time = {bar.open_time: bar for bar in archive_bars}
        for bar in rest_bars:
            by_open_time[bar.open_time] = bar
        bars = sorted(by_open_time.values(), key=lambda item: item.open_time)
        if errors and not bars:
            status = BackfillStatus.FAILED
        elif errors:
            status = BackfillStatus.PARTIAL
        else:
            status = BackfillStatus.COMPLETED

        elapsed_ms = self._elapsed_ms(started)
        await self._fire_progress(task, len(bars), max(1, task.estimated_bars))
        owned_archive_values = [
            value
            for ref, value in zip(refs, archive_values)
            if route_plan.owns_object(task, ref)
            and not isinstance(value, BaseException)
        ]
        metadata = {
            "history_sources": sorted(sources),
            "archive_objects": archive_receipts,
            "archive_errors": archive_errors,
            "archive_object_count": len(owned_archive_values),
            "archive_coverage_object_count": len(coverage_refs),
            "archive_cache_hits": sum(
                1 for value in owned_archive_values if value.cache_hit
            ),
            "archive_download_bytes": sum(
                value.size_bytes
                for value in owned_archive_values
                if not value.cache_hit
            ),
            "archive_download_elapsed_ms": sum(
                value.download_elapsed_ms for value in owned_archive_values
            ),
            "archive_verify_elapsed_ms": sum(
                value.verify_elapsed_ms for value in owned_archive_values
            ),
            "archive_parse_elapsed_ms": sum(
                value.parse_elapsed_ms for value in owned_archive_values
            ),
            "archive_import_rows": len(archive_bars),
            "rest_tail_ranges": len(uncovered),
            "rest_fallback_ranges": len(fallback_ranges),
            # Keep batches inside their pre-fetch REST permissions.
            "rest_ranges": [
                [int(start), int(end)]
                for start, end in uncovered + (covered_ranges if fallback_ranges else [])
            ],
            "rest_pages": pages_fetched,
        }
        self._metrics.inc("archive_objects_selected", len(owned_archive_values))
        self._metrics.inc("archive_cache_hits", metadata["archive_cache_hits"])
        self._metrics.inc(
            "archive_download_bytes",
            metadata["archive_download_bytes"],
        )
        self._metrics.inc("rest_tail_ranges", len(uncovered))
        self._metrics.inc("rest_fallback_ranges", len(fallback_ranges))
        self._metrics.set("last_history_sources", sorted(sources))
        self._metrics.set("last_archive_object_count", len(owned_archive_values))
        self._metrics.set(
            "last_archive_download_elapsed_ms",
            metadata["archive_download_elapsed_ms"],
        )
        self._metrics.set(
            "last_archive_parse_elapsed_ms",
            metadata["archive_parse_elapsed_ms"],
        )
        self._metrics.set(
            "last_archive_verify_elapsed_ms",
            metadata["archive_verify_elapsed_ms"],
        )
        self._last_history_diagnostics = {
            "selected_sources": metadata["history_sources"],
            "archive_object_count": metadata["archive_object_count"],
            "archive_coverage_object_count": metadata["archive_coverage_object_count"],
            "archive_cache_hits": metadata["archive_cache_hits"],
            "archive_download_bytes": metadata["archive_download_bytes"],
            "archive_download_elapsed_ms": metadata["archive_download_elapsed_ms"],
            "archive_verify_elapsed_ms": metadata["archive_verify_elapsed_ms"],
            "archive_parse_elapsed_ms": metadata["archive_parse_elapsed_ms"],
            "archive_import_rows": metadata["archive_import_rows"],
            "rest_pages": metadata["rest_pages"],
            "rest_tail_ranges": metadata["rest_tail_ranges"],
            "rest_fallback_ranges": metadata["rest_fallback_ranges"],
        }
        logger.info(
            "Task %s: %d bars in %dms archive_objects=%d rest_pages=%d status=%s",
            task.task_key,
            len(bars),
            elapsed_ms,
            len(refs),
            pages_fetched,
            status.value,
        )
        rest_requested_ranges = uncovered + fallback_ranges
        rest_covers_task = (
            bool(rest_requested_ranges)
            and not _subtract_ranges(
                task.start_ms,
                task.end_ms,
                rest_requested_ranges,
                interval_spec,
            )
            and len(rest_fetch_results) == len(rest_results)
        )
        source_complete = bool(
            rest_covers_task
            and any(value.source_complete for value in rest_fetch_results)
        )
        exhausted_values = [
            value.exhausted_before_ms
            for value in rest_fetch_results
            if value.source_complete and value.exhausted_before_ms is not None
        ]
        return FetchResult(
            task=task,
            bars=bars,
            status=status,
            elapsed_ms=elapsed_ms,
            pages_fetched=pages_fetched,
            errors=errors,
            # Archive absence/404 is never boundary evidence. Only when REST
            # physically covered the complete routed task may its empty-page
            # evidence be propagated to the coordinator.
            source_complete=source_complete,
            exhausted_before_ms=(min(exhausted_values) if exhausted_values else None),
            empty_reason="source_empty" if source_complete else None,
            retryable=retryable,
            metadata=metadata,
        )

    # ── Internal: MarketEvent → FetchedBar ───────────────────

    @staticmethod
    def _event_to_bar(event: MarketEvent, task: BackfillTask) -> FetchedBar | None:
        """Convert a MarketEvent (kline) to a FetchedBar."""
        if event.event_type != StreamType.KLINE:
            return None

        data = event.data
        # Skip unclosed bars
        if not data.get("is_closed", True):
            return None
        task_identity = identity_from_metadata(task.exchange, task.metadata)
        event_identity = identity_from_metadata(task.exchange, data)
        if event_identity is not None and event_identity != resolve_kline_series_identity(task.exchange, task_identity):
            return None

        try:
            enhanced_fields = declared_enhanced_fields(
                task.exchange,
                task.market_type,
                data,
            )
            return FetchedBar(
                symbol=task.symbol,
                interval=task.interval,
                open_time=int(data["open_time"]),
                close_time=int(data["close_time"]),
                open=float(data["open"]),
                high=float(data["high"]),
                low=float(data["low"]),
                close=float(data["close"]),
                volume=float(data["volume"]),
                exchange=task.exchange,
                market_type=task.market_type,
                # Unknown venue fields are nullable in normalized events.
                # FetchedBar uses arithmetic placeholders internally; the
                # qualification mask preserves null in storage/publication.
                quote_volume=float(data["quote_volume"]) if data.get("quote_volume") is not None else 0.0,
                trades=int(data["trades"]) if data.get("trades") is not None else 0,
                taker_buy_base=float(data["taker_buy_base"]) if data.get("taker_buy_base") is not None else 0.0,
                taker_buy_quote=float(data["taker_buy_quote"]) if data.get("taker_buy_quote") is not None else 0.0,
                source="trade_history_verified" if data.get("trade_coverage_verified") is True else "backfill",
                source_ref=dict(data["source_ref"]) if data.get("source_ref") else None,
                enhanced_fields=enhanced_fields,
                series_identity=task_identity,
            )
        except (KeyError, ValueError, TypeError) as exc:
            logger.warning("Failed to convert event to bar: %s", exc)
            return None

    # ── Internal: Rate limiting ──────────────────────────────

    async def _rate_limit(
        self,
        task: BackfillTask | None = None,
        request: TransportRequest | None = None,
        penalty_seconds: float = 0.0,
    ) -> RateLimitReservation | None:
        """Apply rate limiting between requests."""
        if self._custom_rate_limiter is not None:
            await self._custom_rate_limiter()
            if penalty_seconds > 0:
                await asyncio.sleep(penalty_seconds)
            return None

        if task is None:
            base_delay = self._cfg.fetch_rate_limit_delay
            if base_delay > 0 or penalty_seconds > 0:
                await asyncio.sleep(base_delay + penalty_seconds)
            return None

        historical_request = self._historical_request(task, request)
        rule = self._rate_limit_rule(task, historical_request)
        if penalty_seconds > 0:
            self._rate_limit_manager.record_cooldown(rule, penalty_seconds)
        from app.exchanges.public_admission import get_public_admission, current_demand
        permit = await get_public_admission(self._rate_limit_manager).acquire(
            [rule], historical_request, demand=replace(current_demand(), defer=True),
        )
        permit.proxy_route = request.proxy_route if request is not None else None
        return permit

    async def _rate_limit_admission(
        self,
        task: BackfillTask,
        request: TransportRequest | None = None,
    ) -> asyncio.Semaphore | None:
        """Preflight quota and return this page's optional connection reuse gate."""

        if self._custom_rate_limiter is not None:
            await self._custom_rate_limiter()
            return None
        historical_request = self._historical_request(task, request)
        rule = self._rate_limit_rule(task, historical_request)
        config = getattr(self._transport, "config", None)
        preferred_groups = set()
        gates = _SIBLING_GATES.get()
        if (
            request is not None
            and getattr(config, "proxy_mode", None) == "pool"
            and not self._bypasses_proxy_pool(task)
        ):
            from app.core.proxy_pool import get_proxy_pool
            from app.exchanges.rate_limits import scope_rate_limit_rule
            request.proxy_route = await get_proxy_pool().select_rest(
                config, historical_request, rule, self._rate_limit_manager,
                spread_egress=self._route_before_gate(task),
                preferred_groups=preferred_groups,
                busy_connections={
                    key.removeprefix("reuse:") for key, gate in (gates or {}).items()
                    if key.startswith("reuse:") and gate.locked()
                },
            )
            historical_request.egress_group = request.proxy_route.egress_group
            rule = scope_rate_limit_rule(rule, historical_request.egress_group)
        admission = await self._rate_limit_manager.inspect(rule, historical_request)
        if not admission.allowed:
            raise RateLimitDeferred(admission)
        if gates is not None and len(preferred_groups) >= self._global_fetch_concurrency():
            # Keep this soft preference separate from the hard bucket limit:
            # a later sibling may find another exit cooling or persistently slow.
            return gates.gate("reuse:" + rule.bucket_key, 1)
        return None

    def _get_exchange_semaphore(
        self,
        task: BackfillTask,
        request: TransportRequest | None = None,
    ) -> asyncio.Semaphore:
        historical_request = self._historical_request(task, request)
        rule = self._rate_limit_rule(task, historical_request)
        limit = rule.max_concurrency or self._rate_limit_policy(task).concurrency_for(
            task.market_type
        )
        return get_shared_rate_limit_semaphore(rule, fallback=max(1, int(limit)))

    def _route_before_gate(self, task: BackfillTask) -> bool:
        config = getattr(self._transport, "config", None)
        return (
            task.exchange == "binance" and task.market_type == "futures"
            and getattr(config, "proxy_mode", None) == "pool"
            and getattr(config, "proxy_strategy", "failover") == "balanced"
        )

    @staticmethod
    def _tunnel_gate(request: TransportRequest):
        # A single proxy can have a tighter limit than the exchange IP.
        # Queue siblings locally before pool.begin can defer their whole batch.
        gates = _SIBLING_GATES.get()
        route = request.proxy_route
        if gates is None or route is None:
            return nullcontext()
        return gates.gate("proxy:" + route.url, route.max_concurrency)

    def _sibling_gate(self, task: BackfillTask, request: TransportRequest | None = None):
        """Queue one fetch's REST work behind its own siblings on an endpoint.

        Physical (CCXT) admission defers a chunk's request when the endpoint
        slot is busy. When the holder is the same chunk, deferring cannot help:
        the chunk reruns and races itself again. A bounded stream waits at
        physical admission, after vendor pacing. A waiting sibling never
        reserves quota. Other owners still defer as before.
        """
        gates = _SIBLING_GATES.get()
        if gates is None:
            return nullcontext()
        try:
            rule = self._rate_limit_rule(task, self._historical_request(task, request))
            limit = rule.max_concurrency or self._rate_limit_policy(task).concurrency_for(task.market_type)
        except Exception:
            return nullcontext()  # No known endpoint limit: keep the old behaviour.
        return gates.gate(rule.bucket_key, max(1, int(limit)), endpoint=True)

    def _global_fetch_concurrency(self) -> int:
        configured = getattr(self._cfg, "fetch_global_concurrency", None)
        if configured is None:
            configured = self._cfg.fetch_concurrency
        return max(1, int(configured))

    def _base_delay_for_task(self, task: BackfillTask) -> float:
        return self._rate_limit_policy(task).delay_for(task.market_type)

    def _retry_backoff_seconds(
        self,
        task: BackfillTask,
        exc: TransportError,
        request: TransportRequest | None = None,
    ) -> float:
        if self._is_rate_limited(exc):
            retry_after = getattr(exc, "retry_after", None) or 0.0
            historical_request = self._historical_request(task, request)
            rule = self._rate_limit_rule(task, historical_request)
            return max(
                rule.cooldown_seconds,
                self._base_delay_for_task(task),
                retry_after,
            )
        return 0.0

    def _rate_limit_policy(self, task: BackfillTask):
        bootstrap_default_adapters()
        try:
            plugin = get_exchange_registry().get_plugin(task.exchange)
        except KeyError:
            return RateLimitPolicy(
                default_concurrency=self._cfg.fetch_concurrency,
                default_delay_seconds=self._cfg.fetch_rate_limit_delay,
                default_retry_429_backoff_seconds=self._cfg.fetch_429_backoff_seconds,
            )
        return plugin.rate_limit_policy(self._cfg)

    def _bypasses_proxy_pool(self, task: BackfillTask) -> bool:
        """Plugin providers reach their vendors through the plugin gateway,
        never a proxy route."""
        bootstrap_default_adapters()
        try:
            plugin = get_exchange_registry().get_plugin(task.exchange)
        except KeyError:
            return False
        return bool(getattr(plugin, "bypasses_proxy_pool", False))

    def _pagination_policy(self, task: BackfillTask):
        bootstrap_default_adapters()
        try:
            plugin = get_exchange_registry().get_plugin(task.exchange)
        except KeyError:
            from app.exchanges.pagination import ReverseTimePaginationPolicy

            return ReverseTimePaginationPolicy()
        return plugin.pagination_policy(self._cfg)

    def _historical_request(
        self,
        task: BackfillTask,
        request: TransportRequest | None = None,
    ) -> HistoricalRequest:
        endpoint = self._endpoint_for_task(task, request)
        return HistoricalRequest(
            exchange=str(task.exchange or "binance").strip().lower(),
            market_type=str(task.market_type or "spot").strip().lower(),
            endpoint=endpoint,
            symbol=str(task.symbol),
            interval=str(task.interval) if task.interval is not None else None,
            start_ms=request.start_ms if request is not None else task.start_ms,
            end_ms=request.end_ms if request is not None else task.end_ms,
            limit=request.limit if request is not None else self._cfg.fetch_batch_size,
            egress_group=(request.proxy_route.egress_group
                          if request is not None and request.proxy_route is not None else None),
        )

    def _endpoint_for_task(
        self,
        task: BackfillTask,
        request: TransportRequest | None = None,
    ) -> str:
        bootstrap_default_adapters()
        try:
            plugin = get_exchange_registry().get_plugin(task.exchange)
            protocol = plugin.protocol()
            descriptor = (
                request.descriptor
                if request is not None
                else StreamDescriptor(
                    symbol=task.symbol,
                    stream_type=StreamType.KLINE,
                    interval=task.interval,
                    exchange=task.exchange,
                    market_type=task.market_type,
                )
            )
            endpoint = None
            provider_endpoint = getattr(
                plugin,
                "provider_rate_limit_endpoint",
                None,
            )
            if callable(provider_endpoint):
                endpoint = provider_endpoint(
                    request
                    or TransportRequest(
                        descriptor=descriptor,
                        limit=self._cfg.fetch_batch_size,
                    )
                )
            if not endpoint:
                endpoint = protocol.rest_path(
                    descriptor.stream_type,
                    descriptor.market_type,
                )
        except Exception:
            endpoint = None
        return endpoint or "kline"

    def _rate_limit_rule(
        self,
        task: BackfillTask,
        request: HistoricalRequest,
    ) -> RateLimitRule:
        from app.exchanges.rate_limits import scope_rate_limit_rule
        return scope_rate_limit_rule(self._rate_limit_policy(task).rule_for(request), request.egress_group)

    async def _record_rate_limit_cooldown(
        self,
        task: BackfillTask,
        exc: TransportError,
        request: TransportRequest | None = None,
    ) -> None:
        if bool(getattr(exc, "rate_limit_recorded", False)):
            return
        backoff_seconds = self._retry_backoff_seconds(task, exc, request)
        if backoff_seconds <= 0:
            return

        historical_request = self._historical_request(task, request)
        rule = self._rate_limit_rule(task, historical_request)
        extended = self._rate_limit_manager.record_response(
            rule,
            status_code=getattr(exc, "status_code", None),
            headers=getattr(exc, "headers", None),
            body_code=getattr(exc, "body_code", None),
            retry_after=getattr(exc, "retry_after", None),
            fallback_cooldown_seconds=backoff_seconds,
        )
        if extended:
            logger.warning(
                "Rate-limit cooldown active for %s backfill requests: %.1fs",
                rule.bucket_key,
                backoff_seconds,
            )

    async def _rate_limit_deferred(
        self,
        task: BackfillTask,
        request: TransportRequest | None = None,
        *,
        reservation: RateLimitReservation | None = None,
    ) -> RateLimitDeferred:
        if reservation is not None:
            return await reservation.manager.deferred_error(
                reservation.rule,
                reservation.request,
            )
        historical_request = self._historical_request(task, request)
        rule = self._rate_limit_rule(task, historical_request)
        return await self._rate_limit_manager.deferred_error(
            rule,
            historical_request,
        )

    def _record_rate_limit_response(
        self,
        task: BackfillTask,
        request: TransportRequest,
        message,
    ) -> None:
        historical_request = self._historical_request(task, request)
        rule = self._rate_limit_rule(task, historical_request)
        self._rate_limit_manager.record_response(
            rule,
            status_code=getattr(message, "http_status", None),
            headers=getattr(message, "http_headers", None),
            body_code=getattr(message, "http_body_code", None),
        )

    @staticmethod
    def _is_rate_limited(exc: TransportError) -> bool:
        return (
            getattr(exc, "status_code", None) in {418, 429}
            or getattr(exc, "body_code", None) in {"-1003", "50011"}
            or "HTTP 418" in str(exc)
            or "HTTP 429" in str(exc)
        )

    # ── Internal: Callbacks ──────────────────────────────────

    async def _fire_progress(
        self,
        task: BackfillTask,
        fetched: int,
        total: int,
    ) -> None:
        for cb in self._progress_callbacks:
            try:
                await cb(task, fetched, total)
            except Exception as exc:
                self._metrics.inc("callback_errors")
                logger.error("Progress callback error: %s", exc, exc_info=True)

    async def _fire_error(self, task: BackfillTask, error: str) -> None:
        for cb in self._error_callbacks:
            try:
                await cb(task, error)
            except Exception as exc:
                self._metrics.inc("callback_errors")
                logger.error("Error callback error: %s", exc, exc_info=True)

    # ── Internal: Helpers ────────────────────────────────────

    @staticmethod
    def _elapsed_ms(start: float) -> int:
        return int((time.monotonic() - start) * 1000)


@dataclass(frozen=True, slots=True)
class PlannedWriteWindow:
    """One window a task will write.

    A plain task writes its own window over REST; a routed task writes the
    archive objects it owns and the REST edges around them.
    """

    exchange: str
    market_type: str
    symbol: str
    interval: str
    start_ms: int
    end_ms: int
    archive: bool
    metadata: dict[str, Any]


def _routed_coverage(task: BackfillTask, refs, interval_spec):
    """Archive objects covering part of the task, and the REST ranges they leave."""
    coverage_refs = [
        ref
        for ref in refs
        if _ranges_intersect(task.start_ms, task.end_ms, ref.start_ms, ref.end_ms)
    ]
    archive_ranges = [
        (max(task.start_ms, ref.start_ms), min(task.end_ms, ref.end_ms))
        for ref in coverage_refs
    ]
    uncovered = _subtract_ranges(task.start_ms, task.end_ms, archive_ranges, interval_spec)
    return coverage_refs, archive_ranges, uncovered


def planned_write_windows(
    tasks: list[BackfillTask],
    route_plan: ArchiveRoutePlan,
) -> list[PlannedWriteWindow]:
    """The windows the tasks will write, known before their data arrives.

    A plain REST task writes its own window. Archive routing replaces a routed
    task's window with owned archive objects, REST edges and potential REST
    fallback slices. The storage fence decides which windows qualify.
    """
    windows: list[PlannedWriteWindow] = []
    for task in tasks:
        refs = route_plan.refs_for(task)
        interval_spec = parse_interval_spec(task.interval)
        if interval_spec is None:
            continue
        if not refs:
            spans = [(task.start_ms, task.end_ms, False)]
        else:
            _, covered, uncovered = _routed_coverage(task, refs, interval_spec)
            spans = [(start, end, False) for start, end in uncovered]
            # A failed object or a hole can send any covered part of this
            # task back to REST, even when a sibling owns the import.
            # Keep adjacent objects separate: a successful import changes
            # its own fingerprint while another object can still fail.
            spans += [(start, end, False) for start, end in covered]
            spans += [(ref.start_ms, ref.end_ms, True) for ref in refs if route_plan.owns_object(task, ref)]
        windows.extend(
            PlannedWriteWindow(task.exchange, task.market_type, task.symbol, task.interval,
                               int(start), int(end), archive, task.metadata)
            for start, end, archive in spans
        )
    return windows


def _slice_task(
    task: BackfillTask,
    start_ms: int,
    end_ms: int,
    *,
    lane: str,
) -> BackfillTask:
    spec = parse_interval_spec(task.interval)
    estimated = 0
    if spec is not None and start_ms <= end_ms:
        cursor = spec.floor_ms(start_ms)
        if cursor < start_ms:
            cursor = spec.next_ms(cursor)
        while cursor <= end_ms:
            estimated += 1
            cursor = spec.next_ms(cursor)
    return replace(
        task,
        start_ms=int(start_ms),
        end_ms=int(end_ms),
        estimated_bars=estimated,
        metadata={**task.metadata, "history_lane": lane},
    )


def _subtract_ranges(
    start_ms: int,
    end_ms: int,
    covered_ranges: list[tuple[int, int]],
    spec,
) -> list[tuple[int, int]]:
    if start_ms > end_ms:
        return []
    normalized = _merge_ranges(covered_ranges, spec)
    cursor = spec.floor_ms(start_ms)
    if cursor < start_ms:
        cursor = spec.next_ms(cursor)
    missing: list[tuple[int, int]] = []
    run_start: int | None = None
    previous: int | None = None
    while cursor <= end_ms:
        covered = any(left <= cursor <= right for left, right in normalized)
        if not covered:
            if run_start is None:
                run_start = cursor
            previous = cursor
        elif run_start is not None and previous is not None:
            missing.append((run_start, previous))
            run_start = None
            previous = None
        cursor = spec.next_ms(cursor)
    if run_start is not None and previous is not None:
        missing.append((run_start, previous))
    return missing


def _missing_ranges(
    start_ms: int,
    end_ms: int,
    available_open_times: set[int],
    spec,
) -> list[tuple[int, int]]:
    cursor = spec.floor_ms(start_ms)
    if cursor < start_ms:
        cursor = spec.next_ms(cursor)
    missing: list[tuple[int, int]] = []
    run_start: int | None = None
    previous: int | None = None
    while cursor <= end_ms:
        if cursor not in available_open_times:
            if run_start is None:
                run_start = cursor
            previous = cursor
        elif run_start is not None and previous is not None:
            missing.append((run_start, previous))
            run_start = None
            previous = None
        cursor = spec.next_ms(cursor)
    if run_start is not None and previous is not None:
        missing.append((run_start, previous))
    return missing


def _merge_ranges(ranges: list[tuple[int, int]], spec) -> list[tuple[int, int]]:
    ordered = sorted(
        ((int(start), int(end)) for start, end in ranges if start <= end),
        key=lambda item: (item[0], item[1]),
    )
    if not ordered:
        return []
    merged = [ordered[0]]
    for start, end in ordered[1:]:
        previous_start, previous_end = merged[-1]
        if start <= spec.next_ms(previous_end):
            merged[-1] = (previous_start, max(previous_end, end))
        else:
            merged.append((start, end))
    return merged


def _ranges_intersect(
    left_start: int,
    left_end: int,
    right_start: int,
    right_end: int,
) -> bool:
    return left_start <= right_end and right_start <= left_end
