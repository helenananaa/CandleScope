"""Read-only expansion of manual-history targets and storage risk."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from app.core.config import (
    HISTORY_ARCHIVE_ENABLED,
    MANUAL_HISTORY_MAX_TARGETS,
    MANUAL_HISTORY_PLAN_TTL_SECONDS,
)
from app.data_engine.history.calendar import AlwaysOpenCalendar
from app.data_engine.history.exchange_policy import ExchangeHistoryPolicyResolver
from app.data_engine.interval_policy import (
    intervals_equivalent,
    last_closed_bar_open_ms,
    parse_interval_spec,
)
from app.data_engine.manual_history.identity import (
    ResolveSeriesIdentities,
    catalog_market_type,
    resolve_catalog_series_identities,
)
from app.data_engine.manual_history.materializer import last_source_open_ms
from app.data_engine.interval_resolution import (
    IntervalPurpose,
    IntervalResolutionError,
    IntervalResolver,
    IntervalRouteKind,
)
from app.data_engine.series_identity import KlineSeriesIdentity
from app.exchanges.history_identity import supports_history_identity
from app.exchanges.symbols import normalize_symbol

PLANNER_VERSION = "manual-history.planner.v1"
DEFAULT_MEASURED_BYTES_PER_ROW = 232.711
REST_PAGE_BARS = 1_000
ARCHIVE_MIN_REST_PAGES = 3
_BUCKET_CALENDAR = AlwaysOpenCalendar()


# Market types the downloader serves, and the family each one plans as. Any
# other market type (Twelve Data stocks, ETFs, forex, indices, commodities) is
# refused with market_type_unsupported, and the Workbench picker hides it.
_MARKET_FAMILIES = {
    "": "spot",
    "spot": "spot",
    "futures": "futures",
    "perpetual": "futures",
    "perp": "futures",
    "usdt-m": "futures",
    **{
        value: value
        for value in (
            "swap", "swap.linear", "swap.inverse",
            "future", "future.linear", "future.inverse", "option",
        )
    },
}
MANUAL_HISTORY_MARKET_TYPES = tuple(sorted(value for value in _MARKET_FAMILIES if value))


def manual_history_market_type(market_type: object) -> str | None:
    """The market type a download plans as, or ``None`` when it is not served."""

    return _MARKET_FAMILIES.get(str(market_type or "").strip().lower())


class PlanErrorCode(str):
    FEATURE_FLAG_DISABLED = "feature_flag_disabled"
    INVALID_SELECTION = "invalid_selection"
    MARKET_TYPE_UNSUPPORTED = "market_type_unsupported"
    SERIES_IDENTITY_UNRESOLVED = "series_identity_unresolved"
    SERIES_IDENTITY_UNSUPPORTED = "series_identity_unsupported"
    TOO_MANY_TARGETS = "too_many_targets"
    INTERVAL_UNROUTABLE = "interval_unroutable"
    START_IN_FUTURE = "start_in_future"
    START_AFTER_LAST_CLOSED = "start_after_last_closed"
    STORAGE_CONFLICT = "storage_conflict"
    ESTIMATE_UNAVAILABLE = "estimate_unavailable"


@dataclass(frozen=True, slots=True)
class PlannedTarget:
    symbol: str
    requested_interval: str
    canonical_interval: str
    route_kind: str
    source_interval: str
    effective_start_ms: int
    initial_end_open_ms: int
    source_strategy: str
    estimated_target_rows: int | None
    estimated_source_rows: int | None
    existing_coverage: str
    error: str | None = None
    boundary_reason: str | None = None
    # The resolved series; None only on a target that failed before resolving it.
    series_identity: KlineSeriesIdentity | None = None


@dataclass(frozen=True, slots=True)
class SourceDemand:
    exchange: str
    market_type: str
    symbol: str
    source_interval: str
    start_ms: int
    end_open_ms: int


BoundsFn = Callable[..., Mapping[str, Any]]
DiskFn = Callable[[], Mapping[str, Any]]
ClockFn = Callable[[], int]


class ManualHistoryPlanner:
    """Pure planning over resolver/calendar/storage snapshots.  No writes."""

    def __init__(
        self,
        *,
        resolver: IntervalResolver | None = None,
        history_policy: ExchangeHistoryPolicyResolver | None = None,
        clock_ms: ClockFn | None = None,
        get_bounds: BoundsFn | None = None,
        disk_snapshot: DiskFn | None = None,
        sqlite_budget_bytes: int | None = None,
        reserved_bytes: int = 0,
        measured_bytes_per_row: float | None = DEFAULT_MEASURED_BYTES_PER_ROW,
        archive_enabled: bool | None = None,
        max_targets: int | None = None,
        plan_ttl_seconds: int | None = None,
        feature_enabled: bool = True,
        normalize_symbol_fn: Callable[..., str] | None = None,
        resolve_series_identities: ResolveSeriesIdentities | None = None,
    ) -> None:
        self._resolver = resolver or IntervalResolver()
        self._history_policy = history_policy
        self._clock_ms = clock_ms
        self._get_bounds = get_bounds
        self._disk_snapshot = disk_snapshot
        self._sqlite_budget_bytes = sqlite_budget_bytes
        self._reserved_bytes = max(0, int(reserved_bytes))
        self._measured_bytes_per_row = measured_bytes_per_row
        self._archive_enabled = (
            HISTORY_ARCHIVE_ENABLED if archive_enabled is None else bool(archive_enabled)
        )
        self._max_targets = int(max_targets or MANUAL_HISTORY_MAX_TARGETS)
        self._plan_ttl_ms = int(plan_ttl_seconds or MANUAL_HISTORY_PLAN_TTL_SECONDS) * 1000
        self._feature_enabled = bool(feature_enabled)
        self._normalize_symbol = normalize_symbol_fn
        self._resolve_series_identities = (
            resolve_series_identities or resolve_catalog_series_identities
        )

    def plan(
        self,
        *,
        exchange: str,
        market_type: str,
        symbols: Sequence[str],
        intervals: Sequence[str],
        start_ms: int,
        now_ms: int | None = None,
    ) -> dict[str, Any]:
        captured_at_ms = int(now_ms if now_ms is not None else self._now_ms())
        blocking: list[str] = []
        warnings: list[str] = []
        normalized_exchange = str(exchange or "").strip().lower() or "binance"
        market_value = str(market_type or "spot").strip().lower()
        # Generic providers expose settlement-specific market families. The
        # interval resolver below validates the venue capability too.
        normalized_market = manual_history_market_type(market_value)
        if normalized_market is None:
            normalized_market = market_value
            blocking.append(PlanErrorCode.MARKET_TYPE_UNSUPPORTED)
        else:
            # A legacy name plans, fetches and stores as the venue's own
            # market (OKX "swap" is its "futures"), where its chart reads.
            normalized_market = catalog_market_type(normalized_exchange, normalized_market)

        normalized_symbols = self._normalize_symbols(
            symbols, exchange=normalized_exchange, market_type=normalized_market
        )
        normalized_intervals = self._dedupe_intervals(intervals)
        if not normalized_symbols or not normalized_intervals or int(start_ms) < 0:
            blocking.append(PlanErrorCode.INVALID_SELECTION)

        cartesian = len(normalized_symbols) * len(normalized_intervals)
        if cartesian > self._max_targets:
            blocking.append(PlanErrorCode.TOO_MANY_TARGETS)

        if int(start_ms) > captured_at_ms:
            blocking.append(PlanErrorCode.START_IN_FUTURE)

        targets: list[PlannedTarget] = []
        source_demands: dict[tuple[str, str, str, str], SourceDemand] = {}
        if not {
            PlanErrorCode.INVALID_SELECTION,
            PlanErrorCode.MARKET_TYPE_UNSUPPORTED,
        } & set(blocking):
            identities = self._resolve_series_identities(
                normalized_exchange, normalized_market, tuple(normalized_symbols)
            )
            for symbol in normalized_symbols:
                for interval in normalized_intervals:
                    target = self._plan_target(
                        exchange=normalized_exchange,
                        market_type=normalized_market,
                        symbol=symbol,
                        interval=interval,
                        requested_start_ms=int(start_ms),
                        captured_at_ms=captured_at_ms,
                        identity=identities.get(symbol),
                    )
                    targets.append(target)
                    if target.error:
                        blocking.append(target.error)
                        continue
                    source_end_open_ms = last_source_open_ms(
                        target.initial_end_open_ms,
                        parse_interval_spec(target.canonical_interval),
                        parse_interval_spec(target.source_interval),
                    )
                    demand_key = (
                        normalized_exchange,
                        normalized_market,
                        symbol,
                        target.source_interval,
                    )
                    existing = source_demands.get(demand_key)
                    if existing is None:
                        source_demands[demand_key] = SourceDemand(
                            exchange=normalized_exchange,
                            market_type=normalized_market,
                            symbol=symbol,
                            source_interval=target.source_interval,
                            start_ms=target.effective_start_ms,
                            end_open_ms=source_end_open_ms,
                        )
                    else:
                        source_demands[demand_key] = SourceDemand(
                            exchange=existing.exchange,
                            market_type=existing.market_type,
                            symbol=existing.symbol,
                            source_interval=existing.source_interval,
                            start_ms=min(existing.start_ms, target.effective_start_ms),
                            end_open_ms=max(existing.end_open_ms, source_end_open_ms),
                        )

        unique_blocking = list(dict.fromkeys(blocking))
        storage = self._storage_estimate(
            targets=targets,
            source_demands=tuple(source_demands.values()),
            captured_at_ms=captured_at_ms,
        )
        if storage.get("blocking_reasons"):
            unique_blocking.extend(
                reason for reason in storage["blocking_reasons"]
                if reason not in unique_blocking
            )
        if not self._feature_enabled:
            unique_blocking.append(PlanErrorCode.FEATURE_FLAG_DISABLED)

        can_start = not unique_blocking
        selection = {
            "exchange": normalized_exchange,
            "market_type": normalized_market,
            "symbols": normalized_symbols,
            "intervals": normalized_intervals,
            "requested_start_ms": int(start_ms),
            "target_count": len(targets),
        }
        hash_payload = {
            "planner_version": PLANNER_VERSION,
            "selection": selection,
            "routes": [
                {
                    "symbol": target.symbol,
                    "canonical_interval": target.canonical_interval,
                    "route_kind": target.route_kind,
                    "source_interval": target.source_interval,
                    "effective_start_ms": target.effective_start_ms,
                    # The exchange's own series keeps the hash it had before
                    # identities existed (ADR-DATA-002 §3).
                    **(
                        {"series_identity": target.series_identity.to_dict()}
                        if target.series_identity is not None
                        and not target.series_identity.is_legacy_default_for(normalized_exchange)
                        else {}
                    ),
                }
                for target in targets
            ],
            "archive_enabled": self._archive_enabled,
            "max_targets": self._max_targets,
        }
        plan_hash = "sha256:" + hashlib.sha256(
            json.dumps(hash_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        return {
            "status": "ok",
            "can_start": can_start,
            "plan_hash": plan_hash,
            "captured_at_ms": captured_at_ms,
            "expires_at_ms": captured_at_ms + self._plan_ttl_ms,
            "planner_version": PLANNER_VERSION,
            "selection": selection,
            "targets": [self._target_dict(target) for target in targets],
            "source_demands": [
                {
                    "exchange": demand.exchange,
                    "market_type": demand.market_type,
                    "symbol": demand.symbol,
                    "source_interval": demand.source_interval,
                    "start_ms": demand.start_ms,
                    "end_open_ms": demand.end_open_ms,
                }
                for demand in source_demands.values()
            ],
            "storage": storage,
            "blocking_reasons": unique_blocking,
            "warnings": warnings,
        }

    def _now_ms(self) -> int:
        if self._clock_ms is not None:
            return int(self._clock_ms())
        import time

        return int(time.time() * 1000)

    def _normalize_symbols(
        self,
        symbols: Sequence[str],
        *,
        exchange: str,
        market_type: str,
    ) -> list[str]:
        normalized: list[str] = []
        seen: set[str] = set()
        for symbol in symbols or []:
            value = self._normalize_one(symbol, exchange=exchange, market_type=market_type)
            if not value or value in seen:
                continue
            seen.add(value)
            normalized.append(value)
        return sorted(normalized)

    def _dedupe_intervals(self, intervals: Sequence[str]) -> list[str]:
        unique: list[str] = []
        for interval in intervals or []:
            spec = parse_interval_spec(interval)
            if spec is None:
                unique.append(str(interval).strip())
                continue
            if any(intervals_equivalent(existing, spec.canonical) for existing in unique):
                continue
            unique.append(spec.canonical)
        return sorted(unique)

    def _normalize_one(self, symbol: str, *, exchange: str, market_type: str) -> str:
        if self._normalize_symbol is not None:
            return str(self._normalize_symbol(
                symbol, exchange=exchange, market_type=market_type
            ) or "").strip()
        try:
            return normalize_symbol(symbol, exchange=exchange, market_type=market_type)
        except Exception:
            raw = str(symbol or "").strip()
            return raw.replace("-", "").upper() if raw else ""

    def _plan_target(
        self,
        *,
        exchange: str,
        market_type: str,
        symbol: str,
        interval: str,
        requested_start_ms: int,
        captured_at_ms: int,
        identity: KlineSeriesIdentity | None,
    ) -> PlannedTarget:
        try:
            route = self._resolver.resolve(
                exchange=exchange,
                market_type=market_type,
                interval=interval,
                purpose=IntervalPurpose.HISTORY,
            )
        except IntervalResolutionError as exc:
            return PlannedTarget(
                symbol=symbol,
                requested_interval=interval,
                canonical_interval=interval,
                route_kind="UNROUTABLE",
                source_interval=interval,
                effective_start_ms=requested_start_ms,
                initial_end_open_ms=requested_start_ms,
                source_strategy="UNAVAILABLE",
                estimated_target_rows=None,
                estimated_source_rows=None,
                existing_coverage="UNKNOWN",
                error=(
                    PlanErrorCode.INTERVAL_UNROUTABLE
                    if exc.code.value != "no_exact_base"
                    else PlanErrorCode.INTERVAL_UNROUTABLE
                ),
            )
        identity_error = self._identity_error(
            exchange=exchange,
            market_type=market_type,
            route=route,
            identity=identity,
        )
        if identity_error is not None:
            return PlannedTarget(
                symbol=symbol,
                requested_interval=interval,
                canonical_interval=route.canonical_interval,
                route_kind="UNROUTABLE",
                source_interval=route.source_interval,
                effective_start_ms=requested_start_ms,
                initial_end_open_ms=requested_start_ms,
                source_strategy="UNAVAILABLE",
                estimated_target_rows=None,
                estimated_source_rows=None,
                existing_coverage="UNKNOWN",
                error=identity_error,
            )

        from app.data_engine.history.native_seconds import native_second_history_start
        history_start = native_second_history_start(exchange, route.source_interval, captured_at_ms)
        if route.kind is IntervalRouteKind.TRADE:
            from app.exchanges.trade_candles import trade_candle_profile
            profile = trade_candle_profile(exchange, market_type)
            if profile is not None and profile.retention_ms is not None:
                history_start = captured_at_ms - profile.retention_ms
        boundary_reason = None
        if history_start is not None and requested_start_ms < history_start:
            requested_start_ms = history_start
            boundary_reason = "provider_retention"
        if self._history_policy is not None:
            key = self._history_policy.series_key(
                exchange=exchange, market_type=market_type, symbol=symbol, variant=route.source_interval,
            )
            availability = self._history_policy.resolve(key, now_ms=captured_at_ms).availability
            bound = availability.data_start
            if (
                bound is not None and bound.confirmed and not bound.retryable
                and bound.is_active(now_ms=captured_at_ms, revision=availability.revision or None)
                and requested_start_ms < bound.value_ms
            ):
                requested_start_ms = bound.value_ms
                boundary_reason = bound.reason.value
        spec = route.spec
        aligned = spec.floor_ms(requested_start_ms)
        if aligned < requested_start_ms:
            aligned = spec.next_ms(aligned)
        last_closed = last_closed_bar_open_ms(captured_at_ms, route.canonical_interval)
        error = None
        if last_closed is None or aligned > last_closed:
            error = PlanErrorCode.START_AFTER_LAST_CLOSED
        target_rows = None
        source_rows = None
        if error is None:
            source_end = last_source_open_ms(last_closed, spec, parse_interval_spec(route.source_interval))
            target_rows = _BUCKET_CALENDAR.count_expected(aligned, last_closed, route.canonical_interval)
            source_rows = _BUCKET_CALENDAR.count_expected(aligned, source_end, route.source_interval)
        strategy = "REST"
        if error is None and route.kind is not IntervalRouteKind.TRADE and self._archive_enabled and (source_rows or 0) >= REST_PAGE_BARS * ARCHIVE_MIN_REST_PAGES:
            strategy = "ARCHIVE_PREFERRED_WITH_REST_TAIL"
        elif not self._archive_enabled:
            strategy = "REST"
        coverage = self._existing_coverage(
            exchange=exchange,
            market_type=market_type,
            symbol=symbol,
            interval=route.canonical_interval,
            effective_start_ms=aligned,
            initial_end_open_ms=last_closed or aligned,
            identity=identity,
        )
        return PlannedTarget(
            symbol=symbol,
            requested_interval=interval,
            canonical_interval=route.canonical_interval,
            route_kind="NATIVE" if route.kind is IntervalRouteKind.NATIVE else "DERIVED",
            source_interval=route.source_interval,
            effective_start_ms=aligned,
            initial_end_open_ms=int(last_closed or aligned),
            source_strategy=strategy,
            estimated_target_rows=target_rows,
            estimated_source_rows=source_rows,
            existing_coverage=coverage,
            error=error,
            boundary_reason=boundary_reason,
            series_identity=identity,
        )

    @staticmethod
    def _identity_error(
        *,
        exchange: str,
        market_type: str,
        route: Any,
        identity: KlineSeriesIdentity | None,
    ) -> str | None:
        """Refuse a target whose series is unknown or has no history route."""

        if identity is None:
            return PlanErrorCode.SERIES_IDENTITY_UNRESOLVED
        try:
            route.require_series_identity(identity)
        except IntervalResolutionError:
            return PlanErrorCode.SERIES_IDENTITY_UNSUPPORTED
        if identity.is_legacy_default_for(exchange):
            return None
        if not supports_history_identity(
            exchange=exchange,
            market_type=market_type,
            interval=route.source_interval,
            identity=identity,
        ):
            return PlanErrorCode.SERIES_IDENTITY_UNSUPPORTED
        return None

    def _existing_coverage(
        self,
        *,
        exchange: str,
        market_type: str,
        symbol: str,
        interval: str,
        effective_start_ms: int,
        initial_end_open_ms: int,
        identity: KlineSeriesIdentity | None,
    ) -> str:
        if self._get_bounds is None:
            return "UNKNOWN"
        bounds = self._get_bounds(
            symbol,
            interval,
            exchange=exchange,
            market_type=market_type,
            **(
                {"series_identity": identity}
                if identity is not None and not identity.is_legacy_default_for(exchange)
                else {}
            ),
        )
        earliest = bounds.get("earliest_open_time")
        latest = bounds.get("latest_open_time")
        count = int(bounds.get("total_count", 0) or 0)
        if count <= 0 or earliest is None or latest is None:
            return "NONE"
        if int(earliest) <= effective_start_ms and int(latest) >= initial_end_open_ms:
            return "FULL"
        return "PARTIAL"

    def _storage_estimate(
        self,
        *,
        targets: Sequence[PlannedTarget],
        source_demands: Sequence[SourceDemand],
        captured_at_ms: int,
    ) -> dict[str, Any]:
        disk = self._disk_snapshot() if self._disk_snapshot is not None else {}
        physical = int(disk.get("physical_size_bytes") or disk.get("used_bytes") or 0)
        disk_free = disk.get("free_bytes")
        bytes_per_row = self._measured_bytes_per_row
        row_sum = 0
        known = True
        for demand in source_demands:
            row_sum += _BUCKET_CALENDAR.count_expected(demand.start_ms, demand.end_open_ms, demand.source_interval)
        for target in targets:
            if target.route_kind != "DERIVED":
                continue
            if target.estimated_target_rows is None:
                known = False
                continue
            row_sum += int(target.estimated_target_rows)
        if bytes_per_row is None or bytes_per_row <= 0:
            growth = None
            confidence = "LOW"
        elif not known:
            growth = None
            confidence = "LOW"
        else:
            growth = int(row_sum * float(bytes_per_row))
            confidence = "MEDIUM"
        blocking: list[str] = []
        budget = self._sqlite_budget_bytes
        if (
            budget is not None
            and growth is not None
            and physical + growth + self._reserved_bytes > int(budget)
        ):
            blocking.append(PlanErrorCode.STORAGE_CONFLICT)
        if disk_free is not None and growth is not None:
            if int(disk_free) < growth + self._reserved_bytes:
                blocking.append(PlanErrorCode.STORAGE_CONFLICT)
        return {
            "sqlite_budget_bytes": budget,
            "physical_size_bytes": physical,
            "estimated_db_growth_bytes": growth,
            "estimated_temp_bytes": None if growth is None else int(growth * 0.15),
            "estimate_confidence": confidence,
            "disk_free_bytes": disk_free,
            "reserved_bytes": self._reserved_bytes,
            "measured_bytes_per_row": bytes_per_row,
            "blocking_reasons": blocking,
            "warnings": [],
            "captured_at_ms": captured_at_ms,
        }

    @staticmethod
    def _target_dict(target: PlannedTarget) -> dict[str, Any]:
        return {
            "symbol": target.symbol,
            "requested_interval": target.requested_interval,
            "canonical_interval": target.canonical_interval,
            "route_kind": target.route_kind,
            "source_interval": target.source_interval,
            "effective_start_ms": target.effective_start_ms,
            "initial_end_open_ms": target.initial_end_open_ms,
            "source_strategy": target.source_strategy,
            "estimated_target_rows": target.estimated_target_rows,
            "estimated_source_rows": target.estimated_source_rows,
            "existing_coverage": target.existing_coverage,
            "error": target.error,
            "boundary_reason": target.boundary_reason,
            "series_identity": (
                target.series_identity.to_dict()
                if target.series_identity is not None
                else None
            ),
        }
