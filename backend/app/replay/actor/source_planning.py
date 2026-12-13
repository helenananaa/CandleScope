"""Source planning and positioning for the replay session actor."""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Mapping
from typing import Callable

from ..canonical import canonical_sha256
from ..constants import SessionState
from ..errors import ReplayDomainError, ReplayErrorCode
from ..models import validate_counter, validate_timestamp_ms
from ..source_chain import initial_source_chain_hash, next_source_chain_hash, source_event_payload
from ..sources.bar_source import PagedBarReplaySource
from ..sources.base import ReplayMarketSource
from ..sources.trade_source import TradeReplaySource, trade_read_worker
from .models import COMMAND_EVENT_LOOP_YIELD_INTERVAL, _DIGEST_PATTERN, _SeekPlan


class SourcePlanningMixin:
    """Preflight, plan and position the replay source."""

    async def _preflight_event_count(self, count: int) -> None:
        self._enforce_command_source_event_limit(count)
        if type(self._source) is TradeReplaySource:
            await self._source.prepare_page(count=count)
        source = self._fork_current_source()
        for index in range(count):
            if type(source) is TradeReplaySource and not source.buffered_count:
                await source.prepare_page()
            if source.next() is None:
                raise ReplayDomainError(
                    ReplayErrorCode.SESSION_ENDED,
                    "step count exceeds remaining source events",
                    details={"count": count},
                )
            self._metrics["command_preflight_events"] = (
                int(self._metrics["command_preflight_events"] or 0) + 1
            )
            if (index + 1) % COMMAND_EVENT_LOOP_YIELD_INTERVAL == 0:
                await asyncio.sleep(0)

    async def _prepare_indexed_source(self, target, *, shared=True):
        from ..broker.execution import ConservativeBarBroker
        from ..bars.builder import ReplayBarBuilder
        from ..broker.prepared_cache import prepare

        if (
            type(self._reducer) is not ConservativeBarBroker
            or type(self._reducer._bar_builder) is not ReplayBarBuilder
            or self._state is not SessionState.PAUSED
            or not callable(getattr(self._source, "fork_at_sequence", None))
        ):
            return {}
        index = getattr(self, "_prepared_bar_interval", None)
        prepared_now = index is None or not index.compatible(
            self._source, self._reducer._bar_builder, self._event_chain_hash
        )
        if prepared_now:
            rebase = getattr(index, "rebased", None) if shared else None
            index = rebase(self._source, self._reducer, self._event_chain_hash) if callable(rebase) else None
            if index is None and shared and callable(getattr(self._source, "shared_market_range", None)):
                from ..broker.shared_prepared import SharedPreparedInterval
                try:
                    index = await asyncio.to_thread(SharedPreparedInterval, self._source.fork(),
                                                    self._reducer, self._event_chain_hash)
                except ValueError:
                    pass
            if index is None:
                index = await asyncio.to_thread(
                    prepare, self._source.fork(), self._reducer,
                    self._event_chain_hash, self._next_chain_hash, self._prepared_cache_path,
                )
            self._prepared_bar_interval = index
        if getattr(index, "shared", False):
            # Shared valuation only binds a few position legs and ledger totals;
            # price scans stay lazy. Avoid a worker handoff for this tiny update.
            index.prepare_valuation(self._reducer)
        else:
            await asyncio.to_thread(index.prepare_valuation, self._reducer)
        start = self._source.cursor().source_sequence - index.start
        end = index.safe_end(self._reducer, start, index.end_for_time(target))
        return {
            "index": index,
            "start": start,
            "end": end,
            "prepared_now": prepared_now,
            "prepared_events": len(index.bars),
        }

    async def _source_chunk_plan(
        self,
        *,
        target_time_ms: int,
        max_events: int,
        screen_interactions: bool = False,
        preserve_valuation: bool = False,
        prepare_tape: bool = False,
        resident_plan=None,
    ) -> dict[str, object]:
        if type(self._source) is TradeReplaySource:
            await self._source.prepare_page(through=target_time_ms, count=max_events)
            if prepare_tape and not screen_interactions and not preserve_valuation:
                from ..sources.prepared_tape import plan_async
                return await plan_async(self, target_time_ms, max_events, resident_plan)
        source = self._fork_current_source()
        count = 0
        last_event_time_ms: int | None = None
        event_times_ms: list[int] = []
        event_prices: list[object] = []
        preview: list[object] = []
        valuation = getattr(self._reducer, "constant_valuation_prefix_length", None)
        paged_bar = isinstance(source, PagedBarReplaySource)
        while count < max_events:
            if type(source) is TradeReplaySource and not source.buffered_count:
                await source.prepare_page()
            if paged_bar:
                next_close = source.next_close_time_ms()
                if next_close is None or next_close > target_time_ms:
                    break
            event = source.peek()
            if event is None:
                break
            event_time = self._event_time_ms(event)
            if event_time > target_time_ms:
                break
            same_value = not preserve_valuation or (
                callable(valuation) and not inspect.iscoroutinefunction(valuation)
                and valuation((event,)) == 1
            )
            if not same_value and count:
                break
            if source.next() != event:
                raise ReplayDomainError(
                    ReplayErrorCode.DATASET_MISMATCH,
                    "replay source changed during chunk planning",
                )
            count += 1
            last_event_time_ms = event_time
            event_times_ms.append(event_time)
            event_prices.append(event.get('price') if isinstance(event, Mapping) else getattr(event, 'price', None))
            if screen_interactions or preserve_valuation:
                preview.append(event)
            if not same_value:
                break
        if paged_bar:
            next_time = source.next_close_time_ms()
        else:
            if type(source) is TradeReplaySource and not source.buffered_count:
                await source.prepare_page()
            next_event = source.peek()
            next_time = None if next_event is None else self._event_time_ms(next_event)
        screened_count = count
        prefix = getattr(self._reducer, "final_state_safe_prefix_length", None)
        if (screen_interactions or preserve_valuation) and preview:
            safe_count = (
                prefix(tuple(preview))
                if callable(prefix) and not inspect.iscoroutinefunction(prefix) else 0
            )
            if type(safe_count) is not int or not 0 <= safe_count <= count:
                raise TypeError("invalid interaction-free source prefix")
            if preserve_valuation:
                valuation = getattr(self._reducer, "constant_valuation_prefix_length", None)
                unchanged = (
                    valuation(tuple(preview))
                    if callable(valuation) and not inspect.iscoroutinefunction(valuation) else 0
                )
                if type(unchanged) is not int or not 0 <= unchanged <= count:
                    raise TypeError("invalid constant-valuation source prefix")
                safe_count = min(safe_count, unchanged)
            # A candidate at the cursor must execute alone, so risk and the
            # stop policy run before any later source event becomes visible.
            count = max(1, safe_count)
            event_times_ms = event_times_ms[:count]
            last_event_time_ms = event_times_ms[-1]
        return {
            "revision": self._revision,
            "cursor": self._cursor_dict(),
            "event_count": count,
            "last_event_time_ms": last_event_time_ms,
            "event_times_ms": tuple(event_times_ms),
            "event_prices": tuple(event_prices[:count]),
            "has_more_before_target": (
                count < screened_count or next_time is not None
                and next_time <= target_time_ms
            ),
            "max_events": max_events,
        }

    async def _scan_source_goal(
        self,
        *,
        max_events: int,
        cancelled: Callable[[], bool] | None = None,
    ) -> dict[str, object]:
        """Perform one O(N) read-only scan from the current pinned cursor."""

        source = self._fork_current_source()
        start_cursor = self._cursor_dict()
        count = 0
        last_event_time_ms: int | None = None
        while count < max_events:
            if cancelled is not None and cancelled():
                break
            if type(source) is TradeReplaySource and not source.buffered_count:
                await source.prepare_page()
            event = source.next()
            if event is None:
                break
            count += 1
            last_event_time_ms = self._event_time_ms(event)
            if count % COMMAND_EVENT_LOOP_YIELD_INTERVAL == 0:
                await asyncio.sleep(0)
                if cancelled is not None and cancelled():
                    break
        was_cancelled = cancelled is not None and cancelled()
        if not was_cancelled and type(source) is TradeReplaySource and not source.buffered_count:
            await source.prepare_page()
        exhausted = not was_cancelled and source.exhausted()
        return {
            "revision": self._revision,
            "start_cursor": start_cursor,
            "event_count": count,
            "last_event_time_ms": last_event_time_ms,
            "source_terminal_time_ms": self._source_terminal_time_ms(
                fallback=last_event_time_ms
            ),
            "exhausted": exhausted,
            "cancelled": was_cancelled,
            "max_events": max_events,
        }

    async def _source_events_page(
        self,
        *,
        after_sequence: int,
        limit: int,
    ) -> dict[str, object]:
        read_page = getattr(self._source, "read_revealed_page", None)
        if not callable(read_page):
            raise ReplayDomainError(
                ReplayErrorCode.UNSUPPORTED_SOURCE,
                "replay source does not expose aggregate-trade pages",
            )
        if type(self._source) is TradeReplaySource:
            cursor = self._source.fork()
            page = await trade_read_worker(
                "trade_revealed_page",
                lambda: cursor.read_revealed_page(after_sequence=after_sequence, limit=limit),
            )
        else:
            page = read_page(after_sequence=after_sequence, limit=limit)
        if not isinstance(page, Mapping):
            raise ReplayDomainError(
                ReplayErrorCode.DATASET_MISMATCH,
                "replay source page response is invalid",
            )
        return dict(page)

    def _peek_source_through(
        self, source: ReplayMarketSource, target_time_ms: int
    ) -> object | None:
        # A future BAR close is known even when its page is not published.
        if isinstance(source, PagedBarReplaySource):
            next_close = source.next_close_time_ms()
            return source.peek() if next_close is not None and next_close <= target_time_ms else None
        event = source.peek()
        return event if event is not None and self._event_time_ms(event) <= target_time_ms else None

    async def _preflight_advance_target(self, target_time_ms: int) -> int:
        if type(self._source) is TradeReplaySource:
            await self._source.prepare_page(through=target_time_ms, count=self._max_atomic_command_source_events)
        source = self._fork_current_source()
        count = 0
        while (event := self._peek_source_through(source, target_time_ms)) is not None:
            if count >= self._max_atomic_command_source_events:
                self._reject_command_resource_limit(
                    requested=count + 1,
                    operation="advance_by",
                )
            consumed = source.next()
            if consumed != event:
                raise ReplayDomainError(
                    ReplayErrorCode.DATASET_MISMATCH,
                    "replay source changed during advance preflight",
                )
            count += 1
            self._metrics["command_preflight_events"] = (
                int(self._metrics["command_preflight_events"] or 0) + 1
            )
            if type(source) is TradeReplaySource and not source.buffered_count:
                await source.prepare_page()
            if count % COMMAND_EVENT_LOOP_YIELD_INTERVAL == 0:
                await asyncio.sleep(0)
        return count

    async def _preflight_seek_target(self, target_time_ms: int) -> _SeekPlan:
        target = validate_timestamp_ms(target_time_ms, field_name="target_time_ms")
        if target < self._initial_virtual_time_ms:
            raise ReplayDomainError(
                ReplayErrorCode.INVALID_STATE_TRANSITION,
                "seek target precedes replay start",
            )
        future_journal_times = [
            int(entry["virtual_time_ms"])
            for entry in self._journal_entries
            if int(entry["virtual_time_ms"]) > target
        ]
        if future_journal_times:
            raise ReplayDomainError(
                ReplayErrorCode.SEEK_REQUIRES_FORK_OR_RESET,
                "seek target precedes a durable journal entry",
                details={
                    "target_virtual_time_ms": target,
                    "earliest_blocking_journal_time_ms": min(future_journal_times),
                    "blocking_journal_entries": len(future_journal_times),
                },
            )

        positioning_events = 0
        if target >= self._clock.virtual_time_ms:
            # Forward and identity seeks can start from the exact current
            # candidate. This avoids recounting the consumed prefix; any
            # still-unconsumed events at the same timestamp remain in budget.
            checkpoint_payload = self._checkpoint_payload()
            checkpoint_source = self._fork_current_source()
        else:
            selected = self._checkpoints.select_valid(
                self._checkpoint_codec,
                target_virtual_time_ms=target,
                validator=self._checkpoint_matches_actor,
            )
            checkpoint_payload = selected.payload
            (
                checkpoint_source,
                positioning_events,
            ) = await self._source_for_seek_checkpoint(selected.payload)

        scan_source = self._fork_source(checkpoint_source)
        previous_time = scan_source.cursor().last_event_time_ms
        if previous_time is None:
            previous_time = self._initial_virtual_time_ms
        replay_events = 0
        total_events = positioning_events
        if type(scan_source) is TradeReplaySource:
            await scan_source.prepare_page()
        while (event := scan_source.peek()) is not None:
            event_time = self._event_time_ms(event)
            if event_time < previous_time:
                raise ReplayDomainError(
                    ReplayErrorCode.DATASET_MISMATCH,
                    "source order changed during seek preflight",
                )
            if event_time > target:
                break
            if total_events >= self._max_atomic_command_source_events:
                self._reject_command_resource_limit(
                    requested=total_events + 1,
                    operation="seek_to",
                )
            consumed = scan_source.next()
            if consumed != event:
                raise ReplayDomainError(
                    ReplayErrorCode.DATASET_MISMATCH,
                    "replay source changed during seek preflight",
                )
            previous_time = event_time
            replay_events += 1
            if type(scan_source) is TradeReplaySource and not scan_source.buffered_count:
                await scan_source.prepare_page()
            total_events += 1
            self._metrics["command_preflight_events"] = (
                int(self._metrics["command_preflight_events"] or 0) + 1
            )
            if total_events % COMMAND_EVENT_LOOP_YIELD_INTERVAL == 0:
                await asyncio.sleep(0)

        if scan_source.exhausted():
            last_time = scan_source.cursor().last_event_time_ms
            if last_time is None or target > last_time:
                raise ReplayDomainError(
                    ReplayErrorCode.INVALID_STATE_TRANSITION,
                    "seek target exceeds replay horizon",
                )
        return _SeekPlan(
            target_time_ms=target,
            checkpoint_payload=checkpoint_payload,
            checkpoint_source=checkpoint_source,
            replay_event_count=replay_events,
        )

    async def _source_for_seek_checkpoint(
        self,
        payload: Mapping[str, object],
    ) -> tuple[ReplayMarketSource, int]:
        source_sequence = validate_counter(
            payload.get("source_sequence"),
            field_name="seek checkpoint source_sequence",
        )
        raw_cursor = payload.get("source_cursor")
        if not isinstance(raw_cursor, Mapping) or set(raw_cursor) != {
            "source_sequence",
            "last_event_time_ms",
            "last_base_bar_open_ms",
            "at_end",
        }:
            raise ReplayDomainError(
                ReplayErrorCode.DATASET_MISMATCH,
                "seek checkpoint source cursor is incompatible",
            )
        cursor_sequence = validate_counter(
            raw_cursor["source_sequence"],
            field_name="seek checkpoint cursor source_sequence",
        )
        if cursor_sequence != source_sequence:
            raise ReplayDomainError(
                ReplayErrorCode.DATASET_MISMATCH,
                "seek checkpoint source cursor is inconsistent",
            )
        raw_last_time = raw_cursor["last_event_time_ms"]
        last_time = (
            None
            if raw_last_time is None
            else validate_timestamp_ms(
                raw_last_time,
                field_name="seek checkpoint last_event_time_ms",
            )
        )
        raw_last_base = raw_cursor["last_base_bar_open_ms"]
        last_base = (
            None
            if raw_last_base is None
            else validate_timestamp_ms(
                raw_last_base,
                field_name="seek checkpoint last_base_bar_open_ms",
            )
        )
        at_end = raw_cursor["at_end"]
        if not isinstance(at_end, bool):
            raise ReplayDomainError(
                ReplayErrorCode.DATASET_MISMATCH,
                "seek checkpoint at_end flag is invalid",
            )
        expected_cursor = {
            "source_sequence": source_sequence,
            "last_event_time_ms": last_time,
            "last_base_bar_open_ms": last_base,
            "at_end": at_end,
        }
        expected_chain = self._require_digest(
            payload.get("event_chain_hash"),
            "seek checkpoint event_chain_hash",
        )

        fast_position = getattr(self._source, "fork_at_sequence", None)
        if callable(fast_position):
            try:
                source = fast_position(
                    source_sequence,
                    last_event_time_ms=last_time,
                )
            except ReplayDomainError:
                raise
            except Exception as exc:
                raise ReplayDomainError(
                    ReplayErrorCode.DATASET_MISMATCH,
                    "replay source rejected the seek checkpoint cursor",
                ) from exc
            self._validate_positioned_source(source, expected_cursor)
            return source, 0

        source = self._new_source()
        chain = self._initial_chain_hash()
        previous_time = self._initial_virtual_time_ms
        for index in range(source_sequence):
            if index >= self._max_atomic_command_source_events:
                self._reject_command_resource_limit(
                    requested=index + 1,
                    operation="seek_to",
                )
            if type(source) is TradeReplaySource and not source.buffered_count:
                await source.prepare_page()
            event = source.next()
            if event is None:
                raise ReplayDomainError(
                    ReplayErrorCode.DATASET_MISMATCH,
                    "seek checkpoint source cursor exceeds immutable data",
                )
            event_time = self._event_time_ms(event)
            if event_time < previous_time:
                raise ReplayDomainError(
                    ReplayErrorCode.DATASET_MISMATCH,
                    "source order changed while positioning seek checkpoint",
                )
            previous_time = event_time
            chain = self._next_chain_hash(chain, event, index + 1)
            self._metrics["command_preflight_events"] = (
                int(self._metrics["command_preflight_events"] or 0) + 1
            )
            if (index + 1) % COMMAND_EVENT_LOOP_YIELD_INTERVAL == 0:
                await asyncio.sleep(0)
        if chain != expected_chain:
            raise ReplayDomainError(
                ReplayErrorCode.DATASET_MISMATCH,
                "seek checkpoint source chain changed",
            )
        self._validate_positioned_source(source, expected_cursor)
        return source, source_sequence

    def _validate_positioned_source(
        self,
        source: ReplayMarketSource,
        expected_cursor: Mapping[str, object],
    ) -> None:
        if source is self._source:
            raise ReplayDomainError(
                ReplayErrorCode.DATASET_MISMATCH,
                "seek checkpoint source is not isolated",
            )
        if canonical_sha256(source.snapshot_ref()) != self._snapshot_ref_hash:
            raise ReplayDomainError(
                ReplayErrorCode.DATASET_MISMATCH,
                "seek checkpoint source changed immutable identity",
            )
        actual = source.cursor()
        if {
            "source_sequence": actual.source_sequence,
            "last_event_time_ms": actual.last_event_time_ms,
            "last_base_bar_open_ms": actual.last_base_bar_open_ms,
            "at_end": actual.at_end,
        } != dict(expected_cursor):
            raise ReplayDomainError(
                ReplayErrorCode.DATASET_MISMATCH,
                "seek checkpoint source does not match its durable cursor",
            )

    def _enforce_command_source_event_limit(self, count: int) -> None:
        if count > self._max_atomic_command_source_events:
            self._reject_command_resource_limit(
                requested=count,
                operation="step",
            )

    def _reject_command_resource_limit(
        self,
        *,
        requested: int,
        operation: str,
    ) -> None:
        self._metrics["command_resource_rejections"] = (
            int(self._metrics["command_resource_rejections"] or 0) + 1
        )
        raise ReplayDomainError(
            ReplayErrorCode.SCAN_LIMIT_EXCEEDED,
            "replay command source-event budget exceeded",
            details={
                "operation": operation,
                "requested_at_least": requested,
                "limit": self._max_atomic_command_source_events,
            },
        )

    def _fork_current_source(self) -> ReplayMarketSource:
        # Fork the already pinned source cursor.  Reopening the factory here
        # can revalidate a large Parquet manifest on every STEP and defeats the
        # incremental actor boundary.
        return self._fork_source(self._source)

    def _fork_source(self, original: ReplayMarketSource) -> ReplayMarketSource:
        fork = getattr(original, "fork", None)
        if not callable(fork):
            raise ReplayDomainError(
                ReplayErrorCode.DATASET_MISMATCH,
                "replay source does not provide an isolated cursor fork",
            )
        source = fork()
        if source is original:
            raise ReplayDomainError(
                ReplayErrorCode.DATASET_MISMATCH,
                "replay source cannot provide an isolated cursor fork",
            )
        snapshot_ref = source.snapshot_ref()
        if (
            type(snapshot_ref) is not type(self._snapshot_ref)
            or snapshot_ref != self._snapshot_ref
        ):
            raise ReplayDomainError(
                ReplayErrorCode.DATASET_MISMATCH,
                "forked replay source changed immutable identity",
            )
        if source.cursor() != original.cursor():
            raise ReplayDomainError(
                ReplayErrorCode.DATASET_MISMATCH,
                "forked replay source did not preserve the current cursor",
            )
        return source

    def _next_source_boundary(self) -> int:
        try:
            event = self._source.peek()
        except ReplayDomainError as exc:
            if exc.code is ReplayErrorCode.DATASET_PENDING:
                return self._clock.virtual_time_ms
            raise
        if event is None:
            return self._clock.virtual_time_ms
        return self._event_time_ms(event)

    def _source_at_sequence(
        self,
        source_sequence: int,
        *,
        expected_chain: str | None,
        shared_anchor: Mapping[str, object] | None = None,
    ) -> tuple[ReplayMarketSource, str]:
        source = self._new_source()
        chain = self._initial_chain_hash()
        previous_time = self._initial_virtual_time_ms
        first_sequence = 0
        if shared_anchor is not None:
            if (set(shared_anchor) != {"schema", "source_sequence", "last_event_time_ms", "event_chain_hash", "snapshot_ref_hash"}
                    or shared_anchor["schema"] != "shared-source-anchor.v1"
                    or shared_anchor["snapshot_ref_hash"] != self._snapshot_ref_hash):
                raise ValueError("shared source anchor identity is invalid")
            first_sequence = validate_counter(shared_anchor["source_sequence"], field_name="shared source sequence")
            if not 0 < first_sequence <= source_sequence:
                raise ValueError("shared source anchor exceeds checkpoint cursor")
            chain = self._require_digest(shared_anchor["event_chain_hash"], "shared event chain")
            source = source.fork_at_sequence(first_sequence, last_event_time_ms=shared_anchor["last_event_time_ms"])
            previous_time = source.cursor().last_event_time_ms
        for sequence in range(first_sequence + 1, source_sequence + 1):
            event = source.next()
            if event is None:
                raise ReplayDomainError(
                    ReplayErrorCode.DATASET_MISMATCH,
                    "checkpoint source cursor exceeds immutable dataset",
                )
            event_time = self._event_time_ms(event)
            if event_time < previous_time:
                raise ReplayDomainError(
                    ReplayErrorCode.DATASET_MISMATCH,
                    "immutable source event order is invalid",
                )
            previous_time = event_time
            chain = self._next_chain_hash(chain, event, sequence)
        if expected_chain is not None and chain != expected_chain:
            raise ReplayDomainError(
                ReplayErrorCode.DATASET_MISMATCH,
                "immutable source content changed at checkpoint cursor",
            )
        return source, chain

    def _new_source(self) -> ReplayMarketSource:
        source = self._source_factory()
        for method_name in (
            "snapshot_ref",
            "fork",
            "peek",
            "next",
            "advance_until",
            "cursor",
            "exhausted",
        ):
            if not callable(getattr(source, method_name, None)):
                raise TypeError(f"replay source is missing {method_name}()")
        snapshot_ref = source.snapshot_ref()
        data_epoch = self._extract_data_epoch(snapshot_ref)
        if hasattr(self, "_data_epoch") and data_epoch != self._data_epoch:
            raise ReplayDomainError(
                ReplayErrorCode.DATASET_MISMATCH,
                "source factory returned a different data_epoch",
            )
        if (
            hasattr(self, "_snapshot_ref_hash")
            and canonical_sha256(snapshot_ref) != self._snapshot_ref_hash
        ):
            raise ReplayDomainError(
                ReplayErrorCode.DATASET_MISMATCH,
                "source factory returned a different immutable snapshot_ref",
            )
        return source

    def _initial_chain_hash(self) -> str:
        return initial_source_chain_hash(self._data_epoch)

    @staticmethod
    def _next_chain_hash(previous: str, event: object, sequence: int) -> str:
        return next_source_chain_hash(previous, event, sequence)

    @staticmethod
    def _event_payload(event: object) -> dict[str, object]:
        return source_event_payload(event)

    def _source_terminal_time_ms(self, *, fallback: int | None = None) -> int:
        value = getattr(self._source, "terminal_time_ms", fallback)
        if value is None:
            cursor = self._source.cursor()
            value = cursor.last_event_time_ms
        return validate_timestamp_ms(value, field_name="source_terminal_time_ms")

    @staticmethod
    def _event_time_ms(event: object) -> int:
        if isinstance(event, Mapping):
            candidates = (
                event.get("event_time_ms"),
                event.get("trade_time_ms"),
                event.get("close_time_ms"),
            )
        else:
            candidates = (
                getattr(event, "event_time_ms", None),
                getattr(event, "trade_time_ms", None),
                getattr(event, "close_time_ms", None),
            )
        for value in candidates:
            if value is not None:
                return validate_timestamp_ms(value, field_name="source_event_time_ms")
        raise ReplayDomainError(
            ReplayErrorCode.DATASET_MISMATCH,
            "replay source event has no supported event time",
        )

    @staticmethod
    def _extract_data_epoch(snapshot_ref: object) -> str:
        value = (
            snapshot_ref.get("data_epoch")
            if isinstance(snapshot_ref, Mapping)
            else getattr(snapshot_ref, "data_epoch", None)
        )
        if not isinstance(value, str) or not _DIGEST_PATTERN.fullmatch(value):
            raise ValueError("replay source snapshot_ref data_epoch is invalid")
        return value

    @staticmethod
    def _require_digest(value: object, field_name: str) -> str:
        if not isinstance(value, str) or not _DIGEST_PATTERN.fullmatch(value):
            raise ValueError(f"{field_name} must be a SHA-256 digest")
        return value
