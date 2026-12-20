"""On-demand, display-only context for automatically prepared BAR runs.

The execution revision and account cursor never change. The preparation service
owns immutable, retained chunks and handles bounded downloads, retries and disk
budgets just as it does for initial training preparation.
"""
from __future__ import annotations

import asyncio
import time
from bisect import bisect_left
from dataclasses import replace

from app.data_engine.history.expected_bars import opens_before
from app.data_engine.interval_policy import compute_bucket_start_ms
from app.replay.bars.builder import ReplayBarBuilder
from app.replay.canonical import canonical_sha256
from app.replay.catalog import replay_calendar
from app.replay.dataset import validate_replay_repository_bar
from app.replay.display_time import SourceBucketTimeMapper
from app.replay.errors import ReplayDomainError
from app.replay.models import ReplaySessionConfig
from app.replay.training.errors import TrainingRunError
from app.replay.training.history import _bound_source_start_ms, _decode_bar_snapshot, declare_market_closures

from .market_inputs import MarketRows
from .models import PreparationError, PreparationRequest, Requirement, fingerprint
from .replay_origin import (
    DAY,
    ReplayContextOrigin,
    ReplayContextOrigins,
    ReplayContextScope,
    ReplayOriginResolver,
    context_request_identity,
    source_key,
)


def _context_calendar(snapshot):
    """ADR-DATA-002 D2: the series' session calendar on its actual timeline, or None.

    Context rows are read on the actual timeline, so a blind run needs no shift.
    """
    try:
        return replay_calendar(snapshot.provenance.calendar_id)
    except ReplayDomainError as exc:
        raise TrainingRunError("HISTORY_POLICY_INVALID",
                               "replay history trading calendar is not registered", status_code=503) from exc


def _context_requirement(snapshot, start_ms, end_ms, recorded=None):
    """A context read of the run's own kline series (ADR-DATA-002 D1)."""
    identity = snapshot.identity
    series = identity.series.to_dict() if identity.series is not None else recorded
    return Requirement(exchange=identity.exchange, market_type=identity.market_type, symbol=identity.symbol,
                       start_ms=start_ms, end_ms=end_ms, **({"identity": series} if series is not None else {}))


def _traded_bucket_count(calendar, mapper, end, ordinal, want):
    """Display buckets back from ``end`` that hold ``want`` traded buckets' minutes.

    A bucket holds at most its length in traded minutes, so this many traded
    minutes span at least ``want`` buckets with trading; closures add none.
    """
    minutes = max(1, mapper.interval_ms // 60_000)
    try:
        first = opens_before(calendar, end, min(8192, want * minutes), "1m")[0]
    except LookupError:
        return want
    return max(want, ordinal - mapper.actual_bucket_ordinal(mapper.actual_containing_bucket_open(first)))


class ReplayHistoryContext:
    def __init__(self, preparation, *, wait_seconds=20, origin_resolver=None):
        self.preparation = preparation
        self.wait_seconds = wait_seconds
        self.origins = ReplayContextOrigins(preparation.repository)
        self.origin_resolver = origin_resolver or ReplayOriginResolver()
        self._recorded = {}

    async def _series(self, snapshot):
        """The kline series a route-only run's replay market holds (ADR-DATA-002 D1)."""
        identity = snapshot.identity
        if identity.series is not None:
            return None
        if identity.key not in self._recorded:
            self._recorded[identity.key] = await asyncio.to_thread(
                _recorded_series, getattr(self.preparation, "adapter", None), identity)
        return self._recorded[identity.key]

    async def origin(self, *, binding, persisted, repository, discover=False):
        key = source_key(binding, persisted)
        config = ReplaySessionConfig.from_dict(binding["config"])
        snapshot = _decode_bar_snapshot(persisted, config=config)
        revision = snapshot.provenance.source_revision
        bounds_reader = getattr(repository, "get_history_bounds_at_revision", None)
        if revision is not None and callable(bounds_reader):
            bounds = await asyncio.to_thread(bounds_reader, revision, config.symbol, config.base_interval,
                                            exchange=config.exchange, market_type=config.market_type)
            if bounds.get("history_origin_complete") is True:
                start = bounds["listing_boundary_ms"]
                if type(start) is not int or start < 0 or start % 60_000:
                    raise PreparationError("HISTORY_ORIGIN_INVALID", "Invalid verified history origin")
                generation = await self.preparation.storage(self.origins.generation)
                # The immutable source already owns its entire available
                # prefix. A legacy day-rounded context pin must not extend it
                # with mutable host data or send RSI back into prelisting time.
                # This origin is reproducible from the persisted day binding;
                # no account/session or legacy source bytes are rewritten.
                return ReplayContextOrigin(key, generation, start, start)
        selected = await self.preparation.storage(self.origins.get, key)
        if selected is not None:
            return selected
        generation = await self.preparation.storage(self.origins.generation)
        frozen_start, _ = await asyncio.to_thread(_bound_source_start_ms,
            repository=repository, config=config, snapshot=snapshot,
            actual_replay_start_ms=int(binding["history_policy"]["actual_replay_start_ms"]),
            fallback_start_ms=int(binding["history_policy"]["actual_visible_history_start_ms"]),
            interval_ms=60_000)
        if not discover:
            # A bounded display request needs stable ownership of its inputs,
            # not a network probe of the provider's entire historical prefix.
            # Do not persist this scope as a verified market listing boundary.
            actual_start = int(binding["history_policy"]["actual_replay_start_ms"])
            representable = max(0, actual_start - snapshot.replay_start_ms)
            floor = (representable + 59_999) // 60_000 * 60_000
            return ReplayContextScope(key, generation, floor, frozen_start)
        start = await self.origin_resolver(snapshot.identity, frozen_start)
        return await self.preparation.storage(self.origins.pin, key, generation, start, frozen_start)

    async def assert_origin(self, origin):
        if await self.preparation.storage(self.origins.generation) != origin.generation:
            raise TrainingRunError("HISTORY_EPOCH_MISMATCH", "History cache was released during indicator preparation")

    @staticmethod
    def public_origin(origin, mapper):
        first = mapper.actual_containing_bucket_open(origin.start_ms)
        ordinal = mapper.actual_bucket_ordinal(first) + (first < origin.start_ms)
        while mapper.public_bucket_open(ordinal) < 0:
            ordinal += 1
        return mapper.public_bucket_open(ordinal)

    @staticmethod
    def context_epoch(frozen_epoch, origin):
        payload = {"contract": "prepared-replay-context.v1", "frozen_history_epoch": frozen_epoch}
        if origin is not None:
            payload.update(contract="prepared-replay-context.v2", source=origin.revision)
        return canonical_sha256(payload)

    async def _rows(self, requirement, *, origin=None, deadline=None, cached_only=False):
        if origin is None:
            return await self._prepared_rows(requirement, deadline=deadline, cached_only=cached_only)
        if requirement.start_ms < origin.start_ms or requirement.end_ms > origin.frozen_start_ms:
            raise PreparationError("HISTORY_ORIGIN_INVALID", "Context read crossed its pinned source bounds")
        # Every viewport and interval selects the same immutable daily objects.
        # The first/last fragment is clipped to the source, never to a chart.
        deadline = time.monotonic() + self.wait_seconds if deadline is None else deadline
        parts, cursor = [], requirement.start_ms
        while cursor < requirement.end_ms:
            if time.monotonic() >= deadline:
                raise PreparationError("HISTORY_DOWNLOAD_PENDING", "Earlier history is still preparing; retry to continue", retryable=True)
            start = max(origin.start_ms, cursor // DAY * DAY)
            end = min(origin.frozen_start_ms, (cursor // DAY + 1) * DAY)
            part = requirement.model_copy(update={"start_ms": start, "end_ms": end})
            parts.append(part)
            cursor = end
        # Submit independent daily selections together. Calendar buckets can
        # exceed 8192 source minutes, so bound observer tasks as well as the
        # acquisition service's worker pool. One deadline covers every batch.
        async def prepare(part):
            if time.monotonic() >= deadline:
                raise PreparationError("HISTORY_DOWNLOAD_PENDING", "Earlier history is still preparing; retry to continue", retryable=True)
            return await self._prepared_rows(part, origin=origin, deadline=deadline, cached_only=cached_only)

        selections = []
        for offset in range(0, len(parts), 8):
            tasks = [asyncio.create_task(prepare(part)) for part in parts[offset:offset + 8]]
            try:
                selections.extend(await asyncio.gather(*tasks))
            finally:
                for task in tasks:
                    if not task.done():
                        task.cancel()
                from .storage import finish_before_cancel
                await finish_before_cancel(asyncio.gather(*tasks, return_exceptions=True))
        await self.assert_origin(origin)
        return MarketRows.join(selections, requirement.start_ms, requirement.end_ms)

    async def _prepared_rows(self, requirement, *, origin=None, deadline=None, cached_only=False):
        service = self.preparation
        request = PreparationRequest(
            idempotency_key="replay-context-" + (fingerprint(requirement.model_dump()) if origin is None
                                                else context_request_identity(requirement, origin)),
            consumer="PREFETCH", requirements=[requirement],
            intent={"purpose": "replay_display_history"},
        )
        if cached_only:
            job = await service.storage(service.repository.cached_replay_context, request)
            if job is None:
                raise PreparationError("HISTORY_CACHE_UNAVAILABLE", "Earlier history is not cached", retryable=True)
        else:
            job = await service.submit(request)

        async def retry(job_id):
            try:
                return await service.retry(job_id)
            except PreparationError:
                # Another chart may already have retried this shared job.
                current = await service.storage(service.repository.get, job_id)
                if current["state"] not in {"QUEUED", "RUNNING", "READY"}:
                    raise
                return current

        # A failed daily batch cancels its observers, not the shared downloads.
        # A new read can join one just before its earlier timeout is recorded.
        joined_running = job["state"] == "RUNNING"
        if job["state"] in {"FAILED", "CANCELLED", "BLOCKED_STORAGE"}:
            job = await retry(job["id"])
        deadline = time.monotonic() + self.wait_seconds if deadline is None else deadline
        while job["state"] != "READY":
            if job["state"] in {"FAILED", "CANCELLED", "BLOCKED_STORAGE"}:
                if (joined_running and job["state"] == "FAILED"
                        and job["error"]["retryable"] and time.monotonic() < deadline):
                    joined_running = False
                    job = await retry(job["id"])
                    continue
                raise PreparationError("HISTORY_DOWNLOAD_FAILED",
                    "Earlier history could not be prepared; retry to continue", retryable=True)
            if time.monotonic() >= deadline:
                raise PreparationError("HISTORY_DOWNLOAD_PENDING",
                    "Earlier history is still downloading; retry to continue", retryable=True)
            await asyncio.sleep(0.15)
            job = await service.storage(service.repository.get, job["id"])
        selections = []
        for item in job["result"]["inputs"]:
            chunk = await service.storage(service.repository.chunk, item["key"], owner=job["id"])
            if chunk is None:
                raise PreparationError("HISTORY_CACHE_UNAVAILABLE",
                    "Prepared history is unavailable; retry the preparation", retryable=True)
            # A covering cache object may be larger than this job's selection.
            chunk = {**chunk, "source_requirement": chunk["requirement"],
                     "requirement": item["requirement"]}
            reader = getattr(service.adapter, 'read_shared', service.adapter.read)
            selections.append(await service.storage(reader, chunk))
        selections.sort(key=lambda rows: rows[0]['open_time'] if rows else 0)
        return MarketRows.join(selections, requirement.start_ms, requirement.end_ms)

    async def _frozen_rows(self, repository, snapshot, config, start, end):
        """Share the immutable archive side of a context/archive seam too."""
        from .market_inputs import frozen_object

        identity = snapshot.identity
        revision = snapshot.provenance.source_revision
        cache = getattr(self.preparation.adapter, 'market_inputs', None)

        def read():
            return repository.query_bars_at_revision(revision, identity.symbol, config.base_interval,
                exchange=identity.exchange, market_type=identity.market_type,
                start_ms=start, end_ms=end - 1, limit=(end - start) // 60_000, order='ASC')

        if cache is None or revision is None:
            return await asyncio.to_thread(read)
        source = ('market-revision.v1', snapshot.provenance.source_fingerprint, revision,
                  identity.exchange, identity.market_type, identity.symbol, config.base_interval, start, end)
        rows = await self.preparation.storage(cache.get, source, lambda: frozen_object(read()))
        return MarketRows(rows, ((source, start, end),), cache)

    async def complete_projection(self, *, page, binding, persisted, repository, limit):
        """Fill a projection bucket whose prefix predates the warmup."""
        config = ReplaySessionConfig.from_dict(binding["config"])
        snapshot = _decode_bar_snapshot(persisted, config=config)
        actual_start = int(binding["history_policy"]["actual_replay_start_ms"])
        mapper = SourceBucketTimeMapper.create(interval=page["display_interval"],
            actual_replay_start_ms=actual_start, public_replay_start_ms=snapshot.replay_start_ms,
            source_bucket_anchor_ms=binding.get("display_source_bucket_anchor_ms"))
        end = actual_start + ((page["revealed_boundary_ms"] + 1 - snapshot.replay_start_ms) // 60_000) * 60_000
        calendar = _context_calendar(snapshot)
        if calendar is None:
            start = mapper.actual_containing_bucket_open(end - 1)
        else:
            # ADR-DATA-002 D2: the forming bucket holds the last revealed traded minute.
            try:
                start = mapper.actual_containing_bucket_open(opens_before(calendar, end, 1, "1m")[0])
            except LookupError:
                return page
        origin = await self.origin(binding=binding, persisted=persisted, repository=repository)
        frozen_start = origin.frozen_start_ms
        include_active = True
        cached_only = False
        if calendar is not None and mapper.monthly_count is not None and len(page["bars"]) < limit:
            previous = mapper.actual_containing_bucket_open(start - 1)
            if previous < frozen_start < start:
                # History paging owns cold preparation once the new candle is available.
                cached_only = bool(page["bars"] and
                    page["bars"][-1]["open_time_ms"] == mapper.public_from_actual(start))
                start, end = previous, start
                include_active = False
        public_start = mapper.public_from_actual(start)
        if (not origin.start_ms <= start < frozen_start or public_start < 0
                or any(bar["open_time_ms"] == public_start for bar in page["bars"])):
            return page
        identity = snapshot.identity
        try:
            rows = await self._rows(
                _context_requirement(snapshot, start, frozen_start, await self._series(snapshot)),
                origin=origin, cached_only=cached_only)
            tail = await self._frozen_rows(repository, snapshot, config, frozen_start, end)
            rows = MarketRows.join((rows, tail), start, end)
            projected = await asyncio.to_thread(project_context, rows, start, end, mapper,
                                               identity, include_active=include_active, calendar=calendar)
        except (PreparationError, ReplayDomainError) as exc:
            if cached_only:
                return page
            raise TrainingRunError(getattr(exc.code, "value", exc.code), str(exc), status_code=503,
                                   details={"retryable": True}) from exc
        if not projected:
            return page
        bars = sorted([*page["bars"], *projected], key=lambda bar: bar["open_time_ms"])
        return {**page, "bars": bars, "history_before_ms": bars[0]["open_time_ms"],
                "projection_epoch": canonical_sha256({"frozen": page["projection_epoch"],
                                                      "context_tail": projected})}

    async def extend(self, *, page, binding, persisted, repository,
                     before_ms, limit, expected_history_epoch, origin=None, deadline=None):
        result = await self._extend(page=page, binding=binding, persisted=persisted, repository=repository,
            before_ms=before_ms, limit=limit, expected_history_epoch=expected_history_epoch,
            origin=origin, deadline=deadline)
        config = ReplaySessionConfig.from_dict(binding["config"])
        snapshot = _decode_bar_snapshot(persisted, config=config)
        calendar = _context_calendar(snapshot)
        if calendar is None:
            return result
        # ADR-DATA-002 D2: context bars meet the page across closures too.
        mapper = SourceBucketTimeMapper.create(interval=result["identity"]["display_interval"],
            actual_replay_start_ms=int(binding["history_policy"]["actual_replay_start_ms"]),
            public_replay_start_ms=snapshot.replay_start_ms,
            source_bucket_anchor_ms=binding.get("display_source_bucket_anchor_ms"))
        return declare_market_closures(result, calendar=calendar, mapper=mapper, before_ms=before_ms)

    async def _extend(self, *, page, binding, persisted, repository,
                      before_ms, limit, expected_history_epoch, origin=None, deadline=None):
        if origin is None:
            origin = await self.origin(binding=binding, persisted=persisted, repository=repository)
        epoch = self.context_epoch(page["history_epoch"], origin)
        if expected_history_epoch is not None and expected_history_epoch != epoch:
            raise TrainingRunError("HISTORY_EPOCH_MISMATCH", "training history epoch does not match")
        result = {**page, "history_epoch": epoch}
        # A frozen archive can already contain older complete buckets while
        # its warmup begins partway through the last closed bucket. Complete
        # that seam even when the older page advertises more history.
        result = await self._complete_history_seam(page=result, binding=binding,
            persisted=persisted, repository=repository, before_ms=before_ms, limit=limit,
            origin=origin, deadline=deadline)
        page = result
        if page["has_more"] and origin is None:
            return result
        config = ReplaySessionConfig.from_dict(binding["config"])
        snapshot = _decode_bar_snapshot(persisted, config=config)
        actual_start = int(binding["history_policy"]["actual_replay_start_ms"])
        mapper = SourceBucketTimeMapper.create(
            interval=page["identity"]["display_interval"],
            actual_replay_start_ms=actual_start,
            public_replay_start_ms=snapshot.replay_start_ms,
            source_bucket_anchor_ms=binding.get("display_source_bucket_anchor_ms"),
        )
        boundary = 0 if origin is None else self.public_origin(origin, mapper)
        result["history_boundary_ms"] = boundary
        if page["has_more"]:
            result["has_more"] = int(page["next_before_ms"]) > boundary
            return result
        cursor = page["bars"][0]["open_time_ms"] if page["bars"] else before_ms
        # Pages are exclusive and must never fetch future/execution inputs.
        public_end = compute_bucket_start_ms(cursor, mapper.interval_ms, interval=mapper.interval)
        end = mapper.actual_containing_bucket_open(min(mapper.actual_from_public(public_end), actual_start))
        ordinal = mapper.actual_bucket_ordinal(end)
        remaining = limit - len(page["bars"])
        count = min(remaining, max(1, 8192 // max(1, mapper.interval_ms // 60_000)))
        calendar = _context_calendar(snapshot)
        if calendar is not None and count > 0:
            count = _traded_bucket_count(calendar, mapper, end, ordinal, count)
        while count > 0 and (mapper.actual_bucket_open(ordinal - count) < 0
                            or mapper.public_bucket_open(ordinal - count) < boundary):
            count -= 1
        if count == 0:
            result["has_more"] = public_end > boundary and (remaining == 0 or ordinal > 0)
            return result
        start = mapper.actual_bucket_open(ordinal - count)
        frozen_start, _ = await asyncio.to_thread(_bound_source_start_ms,
            repository=repository, config=config, snapshot=snapshot,
            actual_replay_start_ms=actual_start,
            fallback_start_ms=int(binding["history_policy"]["actual_visible_history_start_ms"]),
            interval_ms=60_000)
        identity = snapshot.identity
        rows = []
        try:
            if start < frozen_start:
                rows = await self._rows(_context_requirement(snapshot, start, min(end, frozen_start),
                    await self._series(snapshot)), origin=origin, deadline=deadline)
            if end > frozen_start:
                # Preserve the original revision even if the host later corrects
                # overlapping bars. Only strictly older context is acquired.
                tail = await self._frozen_rows(repository, snapshot, config, max(start, frozen_start), end)
                rows = MarketRows.join((rows, tail) if rows else (tail,), start, end)
            added = await asyncio.to_thread(project_context, rows, start, end, mapper, identity,
                                            calendar=calendar)
        except (PreparationError, ReplayDomainError) as exc:
            raise TrainingRunError(getattr(exc.code, "value", exc.code), str(exc), status_code=503,
                                   details={"retryable": True}) from exc
        if calendar is not None:
            # Reaching over closures can span more buckets than the page holds.
            added = added[-remaining:]
            if not added:
                # Nothing trades between the origin and this page.
                result["has_more"] = False
                return result
        if not added:
            raise TrainingRunError("HISTORY_SOURCE_INCOMPLETE",
                                   "Earlier history could not form a complete chart bar", status_code=503)
        result["bars"] = added + page["bars"]
        result["next_before_ms"] = added[0]["open_time_ms"]
        result["has_more"] = added[0]["open_time_ms"] > boundary
        return result

    async def _complete_history_seam(self, *, page, binding, persisted, repository,
                                     before_ms, limit, origin=None, deadline=None):
        config = ReplaySessionConfig.from_dict(binding["config"])
        snapshot = _decode_bar_snapshot(persisted, config=config)
        actual_start = int(binding["history_policy"]["actual_replay_start_ms"])
        mapper = SourceBucketTimeMapper.create(interval=page["identity"]["display_interval"],
            actual_replay_start_ms=actual_start, public_replay_start_ms=snapshot.replay_start_ms,
            source_bucket_anchor_ms=binding.get("display_source_bucket_anchor_ms"))
        public_end = compute_bucket_start_ms(before_ms, mapper.interval_ms, interval=mapper.interval)
        end = mapper.actual_from_public(public_end)
        calendar = _context_calendar(snapshot)
        if calendar is None:
            start = mapper.actual_bucket_open(mapper.actual_bucket_ordinal(end) - 1)
        else:
            # ADR-DATA-002 D2: the seam is the last bucket that trades before ``end``.
            try:
                start = mapper.actual_containing_bucket_open(opens_before(calendar, end, 1, "1m")[0])
            except LookupError:
                return page
            end = mapper.actual_bucket_end(start)
        public_start = mapper.public_from_actual(start)
        if start < (0 if origin is None else origin.start_ms) or public_start < 0 or any(
            bar["open_time_ms"] == public_start for bar in page["bars"]
        ):
            return page
        revealed_end = actual_start + page["revealed_boundary_ms"] + 1 - snapshot.replay_start_ms
        if end > revealed_end:
            return page
        frozen_start, _ = await asyncio.to_thread(_bound_source_start_ms,
            repository=repository, config=config, snapshot=snapshot,
            actual_replay_start_ms=actual_start,
            fallback_start_ms=int(binding["history_policy"]["actual_visible_history_start_ms"]),
            interval_ms=60_000)
        if not start < frozen_start < end:
            return page
        identity = snapshot.identity
        try:
            rows = await self._rows(_context_requirement(snapshot, start, frozen_start,
                await self._series(snapshot)), origin=origin, deadline=deadline)
            tail = await self._frozen_rows(repository, snapshot, config, frozen_start, end)
            rows = MarketRows.join((rows, tail), start, end)
            added = await asyncio.to_thread(project_context, rows, start, end, mapper, identity,
                                            calendar=calendar)
        except (PreparationError, ReplayDomainError) as exc:
            raise TrainingRunError(getattr(exc.code, "value", exc.code), str(exc), status_code=503,
                                   details={"retryable": True}) from exc
        if not added:
            return page
        bars = sorted([*page["bars"], *added], key=lambda bar: bar["open_time_ms"])
        return {**page, "bars": bars[-limit:], "next_before_ms": bars[-limit:][0]["open_time_ms"],
                "has_more": page["has_more"] or len(bars) > limit}


def _recorded_series(adapter, identity):
    """The series a replay market recorded with its history, or None."""
    describe = getattr(getattr(getattr(adapter, "replay_service", None), "_repository", None),
                       "describe_catalog", None)
    if not callable(describe):
        return None
    from app.replay.history_archive import ReplayHistoryArchiveError
    try:
        recorded = describe(identity.symbol, "1m", exchange=identity.exchange, market_type=identity.market_type)
    except ReplayHistoryArchiveError:
        return None
    return recorded["identity"].get("series_identity")


def _numeric_policy():
    from decimal import getcontext

    arithmetic = getcontext()
    return (arithmetic.prec, arithmetic.rounding, arithmetic.Emin, arithmetic.Emax, arithmetic.clamp,
            tuple(sorted(signal.__name__ for signal, enabled in arithmetic.traps.items() if enabled)))


def _session_context(rows, start, end, mapper, identity, calendar, *, include_active=False):
    """Display buckets of a session-calendar series (ADR-DATA-002 D2).

    The rows must be exactly the calendar's traded minutes of ``[start, end)``.
    A bucket the market never trades yields no bar.
    """
    from .market_projection import project_session_bucket

    try:
        opens = [int(value) for value in calendar.expected_opens(start, end - 1, "1m")]
    except ValueError as exc:
        raise PreparationError("HISTORY_SOURCE_INCOMPLETE", "Earlier history is outside its trading calendar",
                               retryable=False) from exc
    if len(rows) != len(opens):
        raise PreparationError("HISTORY_SOURCE_INCOMPLETE", "Earlier history contains missing bars", retryable=True)
    shared = isinstance(rows, MarketRows)
    numeric_policy = _numeric_policy() if shared else None
    projected, index = [], 0
    while index < len(opens):
        bucket = mapper.actual_containing_bucket_open(opens[index])
        bucket_end = mapper.actual_bucket_end(bucket)
        stop = bisect_left(opens, bucket_end, index)
        now = min(end, bucket_end)

        def reduce(selected=rows[index:stop], bucket_opens=opens[index:stop], bucket=bucket,
                   bucket_end=bucket_end, now=now):
            return project_session_bucket(
                selected, bucket_opens, bucket, bucket_end, now, identity,
                expected_components=int(calendar.count_expected(bucket, bucket_end - 1, "1m")),
                include_active=include_active)

        if shared:
            sources = tuple(sorted({key for key, left, right in rows.sources
                                    if left < now and right > bucket}))
            key = ('market-projection.v1', identity.exchange, identity.market_type, identity.symbol,
                   mapper.interval, mapper.source_bucket_anchor_ms, max(start, bucket), now, include_active,
                   sources, numeric_policy, calendar.calendar_id)
            projected.extend(rows.cache.get(key, reduce))
        else:
            projected.extend(reduce())
        index = stop
    return tuple(projected)


def _actual_context(rows, start, end, mapper, identity, *, include_active=False):
    if len(rows) != (end - start) // 60_000:
        raise PreparationError("HISTORY_SOURCE_INCOMPLETE", "Earlier history contains missing bars", retryable=True)
    bars = tuple(validate_replay_repository_bar(row, identity=identity, interval="1m",
        interval_ms=60_000, expected_open_ms=start + index * 60_000, now_ms=end)
        for index, row in enumerate(rows))
    phase = (0 if mapper.monthly_count is not None else mapper.source_bucket_anchor_ms
             - compute_bucket_start_ms(mapper.source_bucket_anchor_ms, mapper.interval_ms,
                                       interval=mapper.interval))
    if phase:
        bars = tuple(bar.with_time_offset(-phase) for bar in bars)
    builder = ReplayBarBuilder(base_interval="1m", display_interval=mapper.interval,
                              replay_start_ms=end - phase, warmup_bars=bars,
                              max_closed_bars=max(1, len(bars)))
    projected = (*builder.closed_bars, *((builder.active_bar,) if include_active and builder.active_bar else ()))
    if phase:
        projected = tuple(replace(bar, open_time_ms=bar.open_time_ms + phase,
            close_time_ms=bar.close_time_ms + phase,
            first_base_open_ms=bar.first_base_open_ms + phase,
            last_base_open_ms=bar.last_base_open_ms + phase) for bar in projected)
    return projected


def project_context(rows, start, end, mapper, identity, *, include_active=False, calendar=None):
    if calendar is not None:
        actual = _session_context(rows, start, end, mapper, identity, calendar, include_active=include_active)
    elif not isinstance(rows, MarketRows):
        actual = _actual_context(rows, start, end, mapper, identity, include_active=include_active)
    else:
        from .market_projection import project_bucket

        numeric_policy = _numeric_policy()
        # Cache closed source buckets, not a chart window or public-time result.
        # Overlapping MA/RSI prefixes and different runs share the same objects.
        # Partial buckets bind their exact end and stay separate from closed ones.
        if len(rows) != (end - start) // 60_000:
            raise PreparationError("HISTORY_SOURCE_INCOMPLETE", "Earlier history contains missing bars", retryable=True)
        projected, cursor = [], start
        while cursor < end:
            ordinal = mapper.actual_bucket_ordinal(mapper.actual_containing_bucket_open(cursor))
            stop = min(end, mapper.actual_bucket_open(ordinal + 1))
            selected = rows.rows[(cursor - start) // 60_000:(stop - start) // 60_000]
            sources = tuple(sorted({key for key, left, right in rows.sources
                                    if left < stop and right > cursor}))
            key = ('market-projection.v1', identity.exchange, identity.market_type, identity.symbol,
                   mapper.interval, mapper.source_bucket_anchor_ms, cursor, stop, include_active, sources, numeric_policy)
            projected.extend(rows.cache.get(key, lambda selected=selected, cursor=cursor, stop=stop: project_bucket(
                selected, cursor, stop, mapper, identity, include_active=include_active, fallback=_actual_context)))
            cursor = stop
        actual = tuple(projected)
    result = []
    for bar in actual:
        public = mapper.public_from_actual(bar.open_time_ms)
        # Match the replay's source bucket mapping, including blind calendars.
        public_end = mapper.public_bucket_end(public)
        if calendar is not None:
            # ADR-DATA-002 D2: closures are not components; keep the traded span.
            shift = public - bar.open_time_ms
            closed = bar.is_closed and (
                not include_active or mapper.monthly_count is None or bar.close_time_ms < end
            )
            result.append(replace(bar, open_time_ms=public, close_time_ms=public_end - 1,
                first_base_open_ms=bar.first_base_open_ms + shift,
                last_base_open_ms=min(bar.last_base_open_ms + shift, public_end - 60_000),
                is_closed=closed).to_dict())
            continue
        components = (public_end - public) // 60_000
        result.append(replace(bar, open_time_ms=public, close_time_ms=public_end - 1,
            first_base_open_ms=public, last_base_open_ms=(public_end - 60_000 if bar.is_closed else public + bar.last_base_open_ms - bar.open_time_ms),
            component_count=(components if bar.is_closed else bar.component_count), expected_components=components).to_dict())
    return result
