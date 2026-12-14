"""DataManager's side of the planner: which missing ranges it takes, and their lifecycle (ADR-DATA-001 S5).

With ``HISTORY_SYMBOL_PLANNER_ENABLED``, base history for a single-base derived
interval on a 1m-or-wider base (89m on 1m) becomes planner demand instead of its
own repair: a chart read's missing base range (S5a) or, for a cold mixed read
that reports its closed target buckets instead, their base slots (S5c), the forming bucket's closed
components a warm-start seed lacks (``forming``) and the warm-start tail rebuild
(``tail``, S5b). Pieces run as source-interval repairs (``CoordinatorPieceExecutor``),
so the source table has one writer lane and overlapping demand is fetched once;
a read's request ids go back to the API, which waits on and leases them as before.
Native 1m chart reads join the same source pieces and need no target run.
Everything else (other native charts, composed history, non-default identities, other
requesters, sub-minute bases such as 90s on 1s) keeps the existing path.

Reads send complete, contiguous target buckets to the existing target path
as pieces commit, newest first. Once every source slot of a demand is present
or handed back, the planner forgets it:
- the remaining prefix or a warm-start tail uses the ordinary repair path.
  With the base present that run only derives and writes
  the target bars (``backfill_aggregated``), which warm reopens read; slots of
  failed pieces are fetched there as without the planner (the engine reuses
  stored base for read repairs and for the warm-start tail);
- a seed needs no target run: the next ``/klines/latest`` poll seeds the forming
  bucket from the stored components.

Queries run in storage worker threads; the planner lives on the event loop.
``register`` hands the demand to the loop and waits briefly for the request
ids; when the loop does not answer in time, or the planner serves nothing of
the range, the caller keeps the existing path.
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from app.data_engine.interval_policy import (
    IntervalAlignment, last_closed_bar_open_ms, parse_interval_ms, parse_interval_spec,
)
from app.data_engine.interval_resolution import IntervalPurpose, IntervalResolver, IntervalRouteKind

from .coordinator_executor import CoordinatorPieceExecutor, request_fields
from .demands import Demand, DemandOwner, kind_for_reason
from .pieces import MAX_PIECE_BARS, Piece, PieceResult
from .planner import PlannerRegistry, SymbolHistoryPlanner, SymbolKey

logger = logging.getLogger("data_manager.symbol_history")

REGISTER_TIMEOUT_SECONDS = 2.0
# The scheduler runs one request per series at a time; this only bounds queued pieces.
MAX_SUBMITTED_PIECES = 16
# Chart reads (api/v1/klines.py). The engine reuses stored base slots for these and the tail.
READ_REQUESTERS = frozenset({"klines_history", "klines_history_before", "klines_range"})
# Warm-start demand (data_manager/warm_start.py): the forming bucket's components and the tail rebuild.
SEED_REQUESTER = "warm_start_custom_seed"
TAIL_REQUESTER = "warm_start_custom_tail"
PLANNED_REQUESTERS = READ_REQUESTERS | {SEED_REQUESTER, TAIL_REQUESTER}
# ...and only on these routes (BackfillEngine._reuse_derived_components): elsewhere, such as 90s on
# 1s, a served read's target run would fetch the whole base again, so those keep the existing path.
REUSED_BASE_EXCHANGES = frozenset({"binance", "okx"})
MIN_REUSED_BASE_MS = 60_000

# project_base_repair_to_target(symbol=, target_interval=, base_interval=, start_ms=, end_ms=,
#                               exchange=, market_type=) -> {"interval", "start_ms", "end_ms"} | None
ProjectTarget = Callable[..., dict[str, Any] | None]
# The existing submission: (symbol, interval, start_ms, end_ms, exchange, market_type, *, reason=,
#                           priority=, requester=, metadata=) -> request id
TriggerTarget = Callable[..., Any]


@dataclass(slots=True)
class _Origin:
    demand: Demand
    requester: str
    metadata: dict[str, Any]
    unserved_end: int


class HistoryDemandRouter:
    def __init__(
        self,
        coordinator: Any,
        *,
        loop: asyncio.AbstractEventLoop,
        project_target: ProjectTarget,
        trigger_target: TriggerTarget,
        resolver: IntervalResolver | None = None,
        clock_ms: Callable[[], int] = lambda: int(time.time() * 1000),
    ) -> None:
        self._coordinator = coordinator
        self._loop = loop
        self._project = project_target
        self._trigger_target = trigger_target
        self._resolver = resolver or IntervalResolver()
        self._clock_ms = clock_ms
        self._registry = PlannerRegistry(self._make_planner)
        self._origins: dict[tuple[SymbolKey, Any], _Origin] = {}
        # Immutable read hint for query workers. This carries no prices,
        # revision evidence or authority to mark a range complete.
        self._pending_reads: dict[tuple[SymbolKey, str, str, int], list[tuple[int, int]]] = {}
        self.metrics = {"registered": 0, "fallbacks": 0, "served_derive": 0, "served_with_fetch": 0,
                        "served_forming": 0, "served_native": 0}
        add_listener = getattr(coordinator, "add_demand_listener", None)
        if callable(add_listener):
            add_listener(self.on_demand_event)

    # Which ranges -----------------------------------------------------------

    def _publish_pending_reads(self) -> None:
        # Build a fresh snapshot. Never mutate one a storage worker may be reading.
        pending: dict[tuple[SymbolKey, str, str, int], list[tuple[int, int]]] = {}
        for (key, _), entry in self._origins.items():
            demand, owner = entry.demand, entry.demand.owner
            if (entry.requester not in READ_REQUESTERS or demand.target_interval == "1m"
                    or not owner.scope or owner.generation is None):
                continue
            index = (key, demand.target_interval, owner.scope, owner.generation)
            pending.setdefault(index, []).append((demand.start_ms, demand.end_ms))
        self._pending_reads = pending

    def pending_read(self, symbol, interval, exchange, market_type, start_ms, end_ms, metadata) -> bool:
        """Only overlapping polls of the same active chart can read committed targets directly."""
        if (not metadata or start_ms is None or end_ms is None
                or metadata.get("required_history_composition") is not None
                or metadata.get("bounded_history_batch_contract") is not None):
            return False
        key = SymbolKey(exchange, market_type, symbol)
        index = (key, interval, metadata.get("demand_scope"), metadata.get("demand_generation"))
        windows = self._pending_reads.get(index)
        if not windows:
            return False
        last = last_closed_bar_open_ms(self._clock_ms(), interval)
        if last is None or end_ms > last:
            return False
        stop = end_ms + parse_interval_ms(interval)
        return any(start_ms < right and left < stop for left, right in windows)

    def takes(self, *, exchange: str, market_type: str, target_interval: str, base_interval: str,
              requester: str, metadata: dict[str, Any] | None) -> bool:
        """Whether this missing base range goes to the planner (Q1: single-base intervals)."""
        if requester not in PLANNED_REQUESTERS:
            return False
        if metadata and (metadata.get("required_history_composition") is not None
                         or metadata.get("bounded_history_batch_contract") is not None
                         or metadata.get("series_identity") is not None):
            return False
        if exchange not in REUSED_BASE_EXCHANGES or market_type not in {"spot", "futures"}:
            return False
        if target_interval == base_interval and requester not in READ_REQUESTERS:
            return False
        if self.base_for(exchange, market_type, target_interval) != base_interval:
            return False
        for interval, min_ms in ((base_interval, MIN_REUSED_BASE_MS), (target_interval, 0)):
            spec = parse_interval_spec(interval)
            if (spec is None or spec.alignment is not IntervalAlignment.FIXED_EPOCH or spec.phase_ms
                    or spec.nominal_ms < min_ms):
                return False
        return True

    def base_range_of(self, *, exchange: str, market_type: str, target_interval: str,
                      start_ms: int, end_ms: int) -> tuple[str, int, int] | None:
        """The base slots ``(base, first open, last open)`` of target buckets ``[start_ms, end_ms]`` (opens).

        For a target gap or a native minute page sharing that target's input.
        """
        base = self.base_for(exchange, market_type, target_interval)
        target_ms, base_ms = parse_interval_ms(target_interval), parse_interval_ms(base) if base else 0
        if not base or not target_ms or not base_ms or start_ms % target_ms or end_ms % target_ms:
            return None
        return base, int(start_ms), int(end_ms) + target_ms - base_ms

    def base_for(self, exchange: str, market_type: str, interval: str) -> str | None:
        """Shared minute charts and single-base targets that fit a source piece."""
        try:
            route = self._resolver.resolve(exchange=exchange, market_type=market_type, interval=interval,
                                           purpose=IntervalPurpose.HISTORY)
        except Exception:  # noqa: BLE001 - unknown routes keep the existing path
            return None
        if route.kind is IntervalRouteKind.NATIVE and interval == "1m":
            return interval
        if route.kind is not IntervalRouteKind.DERIVED or not route.base_interval:
            return None
        # A target wider than an entire piece (e.g. 10007m) belongs to
        # the existing bounded mixed planner. Expanding a page to millions
        # of minute slots here would bypass its coarser exact-cover routes.
        width, base = parse_interval_ms(interval), parse_interval_ms(route.base_interval)
        if width and base and width > MAX_PIECE_BARS * base:
            return None
        return route.base_interval

    # Registration (any thread) -----------------------------------------------

    def register(self, *, symbol: str, exchange: str, market_type: str, target_interval: str,
                 base_interval: str, start_ms: int, end_ms: int, reason: str | None, requester: str,
                 metadata: dict[str, Any] | None) -> list[str] | None:
        """Register a missing base range ``[start_ms, end_ms]`` (inclusive opens).

        Returns the request ids of the pieces serving it, or None when the
        caller should use the existing path (nothing to serve, or the loop did
        not answer).
        """
        width = parse_interval_ms(base_interval)
        if not width:
            return None
        metadata = dict(metadata or {})
        generation = metadata.get("demand_generation")
        owner = DemandOwner(
            str(metadata.get("demand_owner_id") or f"{requester}:{exchange}:{market_type}:{symbol}@{target_interval}"),
            str(metadata["demand_scope"]) if metadata.get("demand_scope") else None,
            int(generation) if isinstance(generation, int) and not isinstance(generation, bool) else None,
            (start_ms, end_ms) if metadata.get("verification_only") or metadata.get("split_gap") else None,
        )
        demand = Demand(owner, target_interval, int(start_ms), int(end_ms) + width, kind_for_reason(reason))
        key = SymbolKey(exchange, market_type, symbol)
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        try:
            if running is self._loop:
                ids = self._register_in_loop(key, demand, requester, metadata)
            else:
                ids = self._register_from_thread(key, demand, requester, metadata)
        except (concurrent.futures.TimeoutError, concurrent.futures.CancelledError, RuntimeError) as error:
            self.metrics["fallbacks"] += 1
            logger.warning("history planner did not take %s %s@%s: %r", exchange, symbol, target_interval, error)
            return None
        if not ids:
            self.metrics["fallbacks"] += 1
            return None
        self.metrics["registered"] += 1
        return [str(request_id) for request_id in ids]

    def _register_from_thread(self, key: SymbolKey, demand: Demand, requester: str,
                              metadata: dict[str, Any]) -> list[Any]:
        """Register on the loop and wait for the ids; after a timeout the loop registers nothing.

        The caller falls back to the existing path on a timeout, so a late
        registration would fetch the range twice.
        """
        done: concurrent.futures.Future[list[Any]] = concurrent.futures.Future()

        def register_in_loop() -> None:
            if not done.set_running_or_notify_cancel():
                return
            try:
                done.set_result(self._register_in_loop(key, demand, requester, metadata))
            except BaseException as error:  # noqa: BLE001 - re-raised in the waiting thread
                done.set_exception(error)

        self._loop.call_soon_threadsafe(register_in_loop)
        try:
            return done.result(timeout=REGISTER_TIMEOUT_SECONDS)
        except concurrent.futures.TimeoutError:
            if done.cancel():
                raise
            return done.result()  # it started meanwhile: use what it registered

    def _register_in_loop(self, key: SymbolKey, demand: Demand, requester: str,
                          metadata: dict[str, Any]) -> list[Any]:
        self._registry.prune()
        planner = self._registry.get(key)
        previous = self._origins.get((key, demand.key))
        end = previous.unserved_end if previous and previous.demand == demand else demand.end_ms
        # A piece may start only after another completes; a target repair
        # always starts later. Neither may renew an earlier deletion permit.
        get_floor = getattr(self._coordinator, "acquisition_floor", None)
        floors = [metadata.get("acquisition_revision"), get_floor() if callable(get_floor) else None]
        if previous and previous.demand == demand:
            floors.append(previous.metadata.get("acquisition_revision"))
        floor = min((v for v in floors if v is not None), default=None)
        if floor is not None:
            metadata["acquisition_revision"] = floor
        self._origins[(key, demand.key)] = _Origin(demand, requester, metadata, end)
        handles = planner.register_now(demand)
        if not handles:
            # Nothing of it is planned or running here (present, handed back or
            # beyond the closed slots): the existing path keeps it.
            planner.drop(demand)
            self._origins.pop((key, demand.key), None)
        self._publish_pending_reads()
        return handles

    # Planner per symbol ------------------------------------------------------

    def _make_planner(self, key: SymbolKey) -> SymbolHistoryPlanner:
        holder: dict[str, SymbolHistoryPlanner] = {}
        def floor_for(piece: Piece) -> int | None:
            return min((entry.metadata["acquisition_revision"]
                        for demand in holder["planner"].demands_over(piece)
                        if (entry := self._origins.get((key, demand.key))) is not None
                        and "acquisition_revision" in entry.metadata), default=None)

        executor = CoordinatorPieceExecutor(self._coordinator, key, floor_for=floor_for)
        planner = SymbolHistoryPlanner(
            key, executor=executor, source_for=lambda interval: self._source_for(key, interval),
            closed_until=self._closed_until, max_running=MAX_SUBMITTED_PIECES,
            on_committed=lambda piece, result: self._settle(key, holder["planner"], piece),
            on_handed_back=lambda piece, ranges, error: self._settle(key, holder["planner"], piece),
        )
        holder["planner"] = planner
        return planner

    def _source_for(self, key: SymbolKey, interval: str) -> tuple[str, int]:
        base = self.base_for(key.exchange, key.market_type, interval) or interval
        width = parse_interval_ms(base)
        if not width:
            raise ValueError(f"no fixed width for history source {base}")
        return base, width

    def _closed_until(self, source_interval: str) -> int:
        now = self._clock_ms()
        width = parse_interval_ms(source_interval) or 60_000
        last_open = last_closed_bar_open_ms(now, source_interval)
        return last_open + width if last_open is not None else now - now % width

    def _serve_page(self, key: SymbolKey, piece_id: str, source: str, first: int, last: int) -> None:
        planner = self._registry.existing(key)
        piece = planner.active_piece(piece_id) if planner is not None else None
        if (piece is not None and source == piece.source_interval
                and piece.start_ms <= first <= last and last + piece.width_ms == piece.end_ms):
            self._settle(key, planner, piece, page_start=first)

    def _settle(self, key: SymbolKey, planner: SymbolHistoryPlanner, piece: Piece, *,
                page_start: int | None = None) -> None:
        """Release new target windows without waiting for older pieces."""
        settled = {} if page_start is not None else {
            d.key: (bounds, complete) for d, bounds, complete in planner.settled(piece)}
        for demand in planner.demands_over(piece):
            entry = self._origins[key, demand.key]
            requester, origin = entry.requester, entry.metadata
            if demand.key in settled:
                (start, end), complete = settled[demand.key]
                del self._origins[key, demand.key]
                planner.drop(demand)
                if demand.target_interval == piece.source_interval:
                    self.metrics["served_native"] += 1
                    continue
                if requester == SEED_REQUESTER:
                    # The next /klines/latest poll seeds the bucket from the stored components.
                    self.metrics["served_forming"] += 1
                    continue
                end = min(end, entry.unserved_end)
            else:
                if requester not in READ_REQUESTERS or demand.target_interval == piece.source_interval:
                    continue
                end = entry.unserved_end
                width = parse_interval_ms(demand.target_interval)
                if page_start is None:
                    start = planner.ready_suffix(piece, demand, end, width)
                else:
                    # Only the first display can use this hint. Keep all
                    # source slots in flight until their normal settlement.
                    if end != demand.end_ms or end > piece.end_ms or end % width:
                        continue
                    start = max(page_start, demand.start_ms)
                    start += (-start) % width
                complete = True
            if start >= end:
                continue
            target = self._project(symbol=key.symbol, target_interval=demand.target_interval,
                                   base_interval=piece.source_interval, start_ms=start,
                                   end_ms=end - piece.width_ms, exchange=key.exchange,
                                   market_type=key.market_type)
            if target is None:
                continue
            reason, priority = request_fields(demand.urgency)
            if requester in READ_REQUESTERS:
                carried = {name: origin[name] for name in ("demand_owner_id", "demand_scope", "demand_generation",
                                                           "query_reason", "acquisition_revision") if name in origin}
                carried["requires_trusted_finality"] = True
            else:
                # The tail keeps its warm-start fields and, like its existing repair, asks for no
                # trusted finality, so the engine reuses the stored base (_reuse_derived_components).
                carried = dict(origin)
            metadata = {
                **carried,
                "requested_range": {"start_ms": int(target["start_ms"]), "end_ms": int(target["end_ms"])},
                "derived_from": piece.source_interval,
                "base_missing_range": {"start_ms": start, "end_ms": end - piece.width_ms},
                "symbol_history_served": "derive" if complete else "fetch_handed_back",
            }
            try:
                self._trigger_target(
                    key.symbol, str(target["interval"]), int(target["start_ms"]), int(target["end_ms"]),
                    key.exchange, key.market_type, reason=reason, priority=priority, requester=requester,
                    metadata=metadata)
            except Exception:  # noqa: BLE001 - the next read registers it again
                logger.exception("history planner could not serve %s %s", key.symbol, target)
                continue
            entry.unserved_end = start
            self.metrics["served_derive" if complete else "served_with_fetch"] += 1
        if settled:
            self._publish_pending_reads()

    # Lifecycle -----------------------------------------------------------------

    def on_demand_event(self, kind: str, *args: Any) -> None:
        """Allow early target work and track demand revocation (§6)."""
        if kind == "source_page":
            page = args[0]
            key = SymbolKey(page.exchange, page.market_type, page.symbol)
            # Finish the scheduler's dispatch before submitting target work.
            self._loop.call_soon(self._serve_page, key, page.metadata["symbol_history_piece"],
                                 page.interval, page.start_ms, page.end_ms)
            return
        for planner_key in self._registry.keys():
            planner = self._registry.existing(planner_key)
            if planner is None:
                continue
            if kind == "scope":
                planner.advance_scope(str(args[0]), int(args[1]))
            elif kind == "owner":
                planner.release_owner_id(str(args[0]))
        live = {(planner_key, demand_key) for planner_key in self._registry.keys()
                for demand_key in self._registry.existing(planner_key).demand_keys()}
        for origin_key in [origin_key for origin_key in self._origins if origin_key not in live]:
            del self._origins[origin_key]
        self._publish_pending_reads()
        self._registry.prune()

    def snapshot(self) -> dict[str, Any]:
        return {"planners": self._registry.snapshot(), **self.metrics}

    async def close(self) -> None:
        await self._registry.close()
        self._origins.clear()
        self._publish_pending_reads()
