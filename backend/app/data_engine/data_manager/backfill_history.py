"""Plan backfill demand against source availability and trading calendars.

Owns request clamping and no-fetch outcomes only. It has no scheduler, ledger,
cache or event callback, so availability rules can be exercised independently.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any

from app.data_engine.history.calendar import AlwaysOpenCalendar, TradingCalendar
from app.data_engine.history.native_seconds import NativeSparseSecondsCalendar
from app.data_engine.history.models import (
    BoundaryReason, HistoryAvailability, HistoryDisposition,
    HistoryPlan, HistoryRequest, HistorySeriesKey, TimeBound,
)
from app.data_engine.history.planner import HistoryRequestPlanner
from app.data_engine.history.service import HistoryAvailabilityService
from app.data_engine.interval_policy import last_closed_bar_open_ms, parse_interval_ms
from app.data_engine.series_identity import identity_from_metadata
from app.exchanges.models import HistoryAvailabilityPolicy
from .backfill_contracts import HistoryPolicyResolver, RepairOutcome, RepairRequest

logger = logging.getLogger("data_manager.backfill_history")


@dataclass(slots=True)
class PreparedHistoryRequest:
    request: RepairRequest | None
    plan: HistoryPlan | None = None
    context: Any | None = None


class BackfillHistoryPlanner:
    """Availability and closed-bar admission policy for backfill requests."""

    def __init__(
        self,
        service: HistoryAvailabilityService | None = None,
        policy_resolver: HistoryPolicyResolver | None = None,
    ) -> None:
        self._history_service = service
        self._history_policy_resolver = policy_resolver

    @property
    def configured(self) -> bool:
        return self._history_service is not None or self._history_policy_resolver is not None

    def prepare(
        self,
        request: RepairRequest,
        *,
        admission: bool = False,
    ) -> PreparedHistoryRequest:
        plan, context = self.plan(request, admission=admission)
        if plan is None:
            # Alternate embeddings may omit the availability service.  Still
            # enforce the universal closed-bar edge before a request reaches
            # the fetch engine; otherwise a forming-only task is guaranteed to
            # normalize to zero historical bars and be retried as a failure.
            now_ms = int(time.time() * 1000)
            last_closed_ms = last_closed_bar_open_ms(now_ms, request.interval)
            if last_closed_ms is None or request.end_ms <= last_closed_ms:
                return PreparedHistoryRequest(request=request)
            history_request = HistoryRequest(
                series=self.series_key(request),
                interval=request.interval,
                start_ms=request.start_ms,
                end_ms=request.end_ms,
            )
            plan = HistoryRequestPlanner().plan(
                history_request,
                HistoryAvailability(calendar_id="crypto.24x7.utc"),
                now_ms=now_ms,
            )
        if not plan.has_fetch_work:
            return PreparedHistoryRequest(request=None, plan=plan, context=context)

        fetch_ranges = [
            {"start_ms": item.start_ms, "end_ms": item.end_ms}
            for item in plan.fetch_ranges
        ]
        policy = context if isinstance(context, HistoryAvailabilityPolicy) else getattr(context, "policy", None)
        page_size = getattr(policy, "max_page_size", None)
        prepared = RepairRequest(
            symbol=request.symbol,
            interval=request.interval,
            start_ms=plan.fetch_ranges[0].start_ms,
            end_ms=plan.fetch_ranges[-1].end_ms,
            exchange=request.exchange,
            market_type=request.market_type,
            reason=request.reason,
            priority=request.priority,
            requester=request.requester,
            wait_policy=request.wait_policy,
            metadata={
                **request.metadata,
                "history_fetch_ranges": fetch_ranges,
                # Carry the admitted provider limit to the physical scheduler.
                # Sparse seconds count wall-clock slots, not returned candles.
                "history_page_size": page_size,

                "history_calendar_id": plan.calendar_id,
                "history_exclusions": [
                    {
                        "start_ms": item.time_range.start_ms,
                        "end_ms": item.time_range.end_ms,
                        "disposition": item.disposition.value,
                        "reason": item.reason.value,
                    }
                    for item in plan.exclusions
                ],
            },
            request_id=request.request_id,
            _native_progress=request._native_progress,
        )
        return PreparedHistoryRequest(
            request=prepared,
            plan=plan,
            context=context,
        )

    def plan(
        self,
        request: RepairRequest,
        *,
        admission: bool = False,
    ) -> tuple[HistoryPlan | None, Any | None]:
        if self._history_service is None and self._history_policy_resolver is None:
            return None, None

        history_request = HistoryRequest(
            series=self.series_key(request),
            interval=request.interval,
            start_ms=request.start_ms,
            end_ms=request.end_ms,
        )
        context: Any | None = None
        if self._history_policy_resolver is not None:
            try:
                resolved = self._history_policy_resolver(request)
            except Exception as exc:
                logger.warning(
                    "History policy resolution failed for %s:%s:%s@%s: %s",
                    request.exchange,
                    request.market_type,
                    request.symbol,
                    request.interval,
                    exc,
                )
                return HistoryRequestPlanner.fail_closed(
                    history_request,
                    reason=BoundaryReason.AVAILABILITY_UNKNOWN,
                ), None
            if (
                isinstance(resolved, tuple)
                and len(resolved) == 2
                and isinstance(resolved[0], HistoryPlan)
            ):
                return resolved[0], resolved[1]
            context = resolved

        availability = self.availability(context)
        if availability is None:
            if self._history_policy_resolver is not None:
                return HistoryRequestPlanner.fail_closed(
                    history_request,
                    reason=BoundaryReason.AVAILABILITY_UNKNOWN,
                ), context
            availability = HistoryAvailability(calendar_id="crypto.24x7.utc")

        if self._history_service is not None:
            availability = self._history_service.resolve_availability(
                history_request.series,
                availability,
            )

        calendar = self.calendar(context, availability)
        if calendar is not None:
            if admission and isinstance(calendar, NativeSparseSecondsCalendar):
                # Synchronous admission only needs the retention, page and
                # close bounds. Each chunk rechecks learned holes on storage.
                calendar = AlwaysOpenCalendar(calendar.calendar_id)
            return HistoryRequestPlanner(calendar).plan(
                history_request,
                availability,
            ), context
        if self._history_service is not None:
            return self._history_service.plan(
                history_request,
                availability,
                calendar_id=availability.calendar_id,
            ), context
        return HistoryRequestPlanner.fail_closed(
            history_request,
            reason=BoundaryReason.CALENDAR_UNKNOWN,
            calendar_id=availability.calendar_id,
        ), context

    def series_calendar(self, request: RepairRequest) -> TradingCalendar | None:
        """The series' trading calendar, found the way ``plan`` finds it, without planning.

        A background audit has no range of its own. Planning a placeholder
        such as 0..0 asked the calendar about 1970, and a calendar with a
        bounded schedule (Twelve Data's US equities: 2000-2045) refused it, so
        every audit of a stored stock series failed.
        """
        context: Any | None = None
        if self._history_policy_resolver is not None:
            try:
                resolved = self._history_policy_resolver(request)
            except Exception as exc:
                logger.warning(
                    "History policy resolution failed for %s:%s:%s@%s: %s",
                    request.exchange,
                    request.market_type,
                    request.symbol,
                    request.interval,
                    exc,
                )
                return None
            if (
                isinstance(resolved, tuple)
                and len(resolved) == 2
                and isinstance(resolved[0], HistoryPlan)
            ):
                plan, context = resolved
                calendar = self.calendar(context, self.availability(context))
                if calendar is None and self._history_service is not None:
                    calendar = self._history_service.calendars.get(plan.calendar_id)
                return calendar
            context = resolved
        explicit = getattr(context, "calendar", None)
        if isinstance(explicit, TradingCalendar):
            return explicit
        availability = self.availability(context)
        if availability is None:
            if self._history_policy_resolver is not None:
                return None
            availability = HistoryAvailability(calendar_id="crypto.24x7.utc")
        if self._history_service is not None:
            availability = self._history_service.resolve_availability(
                self.series_key(request),
                availability,
            )
        return self.calendar(context, availability)

    @staticmethod
    def series_key(request: RepairRequest) -> HistorySeriesKey:
        return HistorySeriesKey.for_kline(
            exchange=request.exchange,
            market_type=request.market_type,
            symbol=request.symbol,
            interval=request.interval,
            identity=identity_from_metadata(request.exchange, request.metadata),
        )

    @staticmethod
    def availability(context: Any | None) -> HistoryAvailability | None:
        if isinstance(context, HistoryAvailability):
            return context
        availability = getattr(context, "availability", None)
        if isinstance(availability, HistoryAvailability):
            return availability
        policy = (
            context
            if isinstance(context, HistoryAvailabilityPolicy)
            else getattr(context, "policy", None)
        )
        if not isinstance(policy, HistoryAvailabilityPolicy):
            return None
        return HistoryAvailability(
            upstream_start=(
                TimeBound(
                    policy.available_from_ms,
                    BoundaryReason.UPSTREAM_START,
                )
                if policy.available_from_ms is not None
                else None
            ),
            upstream_end=(
                TimeBound(
                    policy.available_to_ms,
                    BoundaryReason.UPSTREAM_END,
                )
                if policy.available_to_ms is not None
                else None
            ),
            rolling_retention_ms=policy.max_age_ms,
            calendar_id=policy.calendar_id,
        )

    def calendar(
        self,
        context: Any | None,
        availability: HistoryAvailability | None = None,
    ) -> TradingCalendar | None:
        calendar = getattr(context, "calendar", None)
        if isinstance(calendar, TradingCalendar):
            return calendar
        if self._history_service is None:
            return None
        calendar_id = (
            availability.calendar_id
            if availability is not None
            else None
        )
        return self._history_service.calendars.get(calendar_id)

    @staticmethod
    def source_second_close_delay(request: RepairRequest, plan: HistoryPlan | None) -> float | None:
        """Keep a source-owned second gap pending across the local close edge.

        A provider's successor/closed observation can arrive while the host
        still classifies that second as forming. A temporary no-fetch outcome
        must not finish its sole repair request or truncate the gap's tail.
        The existing scheduler owns the wait; ordinary viewport requests keep
        their current not-expected behavior.
        """
        width = parse_interval_ms(request.interval)
        if (not request.interval.endswith("s") or width is None
                or not request.metadata.get("source_gap_id")
                or plan is None or not any(
                    item.reason is BoundaryReason.FORMING_BAR for item in plan.exclusions
                )):
            return None
        close_ms = (int(request.end_ms) // width + 1) * width
        return max(.01, (close_ms - int(time.time() * 1000)) / 1000)

    @staticmethod
    def no_fetch_outcome(
        request: RepairRequest,
        plan: HistoryPlan | None,
    ) -> RepairOutcome:
        if plan is None:
            return RepairOutcome(
                request=request,
                status="completed",
                retryable=True,
                error="history planning produced no request",
            )
        exclusion = next(
            (
                item
                for item in plan.exclusions
                if item.disposition is HistoryDisposition.TERMINAL
            ),
            plan.exclusions[0] if plan.exclusions else None,
        )
        reason = exclusion.reason.value if exclusion is not None else None
        lower_reasons = {
            BoundaryReason.DATA_START,
            BoundaryReason.LISTING,
            BoundaryReason.UPSTREAM_START,
            BoundaryReason.PROVIDER_RETENTION,
            BoundaryReason.SOURCE_EXHAUSTED,
        }
        exhausted_before_ms = (
            exclusion.bound.value_ms
            if exclusion is not None
            and exclusion.bound is not None
            and exclusion.reason in lower_reasons
            else None
        )
        retryable = plan.retryable or plan.unknown
        terminal_reason = (
            reason
            if plan.terminal or plan.disposition is HistoryDisposition.NOT_EXPECTED
            else None
        )
        return RepairOutcome(
            request=request,
            status="completed",
            verified_contiguous=(None if retryable else True),
            remaining_missing_bars=(None if retryable else 0),
            terminal_reason=terminal_reason,
            exhausted_before_ms=exhausted_before_ms,
            retryable=retryable,
            error=("history availability is unknown" if plan.unknown else None),
        )
