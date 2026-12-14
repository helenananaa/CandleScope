"""Shared-bar execution for batched indicator history requests."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any

from app.api.v1.stream_indicator_payloads import (
    _compute_plugin_range_patch_from_bars,
    _indicator_warmup_bars,
    _indicator_compute_query_bounds,
    _unbound_indicator_runtime_service,
    _query_indicator_compute_bars_async,
    _replace_range_from_snapshot,
    _raise_plugin_runtime_failure,
    _script_runtime_request,
    _BUILTIN_INDICATOR_MAX_COMPUTE_BARS,
    _validated_builtin_warmup_bars,
)
from app.indicator.history_worker import run_builtin_history_range
from app.indicator.range_projection import (
    compute_builtin_range_patch_from_bars as _compute_builtin_range_patch_from_bars,
)
from app.core import config
from app.core.executors import run_indicator
from app.data_engine.interval_policy import parse_interval_ms
from app.indicator.range_result_service import IndicatorRangeResultService
from app.indicator.runtime_service import IndicatorRuntimeService
from app.indicator.serialization import rebind_indicator_payload_identity


@dataclass(frozen=True, slots=True)
class IndicatorRangeBatchJob:
    client_id: str
    meta: dict[str, Any]
    start: int
    end: int
    reason: str = "range"


def _job_target_bars(job: IndicatorRangeBatchJob) -> int:
    interval_ms = parse_interval_ms(job.meta["interval"])
    if interval_ms is None or interval_ms <= 0:
        raise ValueError(f"Unsupported interval: {job.meta['interval']}")
    return ((job.end - job.start) // max(interval_ms // 1000, 1)) + 1


def _job_warmup(job: IndicatorRangeBatchJob) -> int:
    params = job.meta.get("params") if isinstance(job.meta.get("params"), dict) else {}
    name = (
        str(job.meta.get("language") or "pine").upper()
        if job.meta.get("kind") == "script"
        else str(job.meta.get("name") or "")
    )
    return _indicator_warmup_bars(name, params)


def _validate_jobs(jobs: list[IndicatorRangeBatchJob]) -> None:
    if not jobs:
        raise ValueError("Indicator range batch is empty")
    series = {
        IndicatorRangeResultService.series_key_from_meta(job.meta) for job in jobs
    }
    if len(series) != 1:
        raise ValueError(
            "All indicator range batch items must use the same K-line series"
        )
    for job in jobs:
        target_bars = _job_target_bars(job)
        if job.meta.get("kind") == "script":
            estimated = target_bars + _job_warmup(job)
            if estimated > max(int(config.SCRIPT_MAX_BARS), 1):
                language = str(job.meta.get("language") or "pine")
                label = "Pine" if language == "pine" else f"{language} runtime"
                raise ValueError(
                    f"Too many {label} bars: {estimated} > {config.SCRIPT_MAX_BARS}"
                )
        else:
            params = (
                job.meta.get("params")
                if isinstance(job.meta.get("params"), dict)
                else {}
            )
            _validated_builtin_warmup_bars(
                str(job.meta.get("name") or ""),
                params,
                target_bars,
            )


def _shared_groups(jobs: list[IndicatorRangeBatchJob]):
    """Share sorted neighboring windows only while all compute budgets fit."""
    group = []
    interval_ms = parse_interval_ms(jobs[0].meta["interval"])
    assert interval_ms is not None
    interval = max(1, interval_ms // 1000)
    for index, job in sorted(enumerate(jobs), key=lambda item: item[1].start):
        cap = (max(1, int(config.SCRIPT_MAX_BARS)) if job.meta.get("kind") == "script"
               else _BUILTIN_INDICATOR_MAX_COMPUTE_BARS)
        warmup = _job_warmup(job)
        if group:
            span = (max(end, job.end) - start) // interval + 1
            if span + max(max_warmup, warmup) > min(limit, cap):
                yield group
                group = []
        if not group:
            start, end, max_warmup, limit = job.start, job.end, warmup, cap
        else:
            end, max_warmup, limit = max(end, job.end), max(max_warmup, warmup), min(limit, cap)
        group.append((index, job))
    yield group


async def compute_indicator_range_batch_async(
    *,
    dm: Any,
    jobs: list[IndicatorRangeBatchJob],
    range_service: IndicatorRangeResultService,
    backfill_coordinator: Any | None = None,
    runtime_service: IndicatorRuntimeService | None = None,
    request_owner_id: str | None = None,
) -> list[dict[str, Any] | BaseException]:
    """Validate first, execute bounded groups serially and restore request order."""
    _validate_jobs(jobs)
    results = {}
    for group in _shared_groups(jobs):
        indexes, items = zip(*group)
        values = await _compute_group(
            dm, items, range_service, backfill_coordinator, runtime_service, request_owner_id,
        )
        results.update(zip(indexes, values, strict=True))
    return [results[index] for index in range(len(jobs))]


async def _compute_group(
    dm, jobs, range_service, backfill_coordinator, runtime_service, request_owner_id,
):
    union_start = min(job.start for job in jobs)
    union_end = max(job.end for job in jobs)
    max_warmup = max(_job_warmup(job) for job in jobs)
    seed_meta = jobs[0].meta
    script_runtime_service = runtime_service or _unbound_indicator_runtime_service

    async def _query_segment(
        segment_start: int,
        segment_end: int,
        segment_warmup: int,
    ) -> list[Any]:
        return await _query_indicator_compute_bars_async(
            dm,
            seed_meta,
            segment_start,
            segment_end,
            warmup_bars=segment_warmup,
            backfill_coordinator=backfill_coordinator,
            wait_seconds=None,
        )

    async def _shared_bars() -> list[Any]:
        async def _query() -> list[Any]:
            return await _query_segment(union_start, union_end, max_warmup)

        return await range_service.get_or_query_bars(
            meta=seed_meta,
            start=union_start,
            end=union_end,
            warmup_bars=max_warmup,
            query=_query,
            query_segment=_query_segment,
            query_owner_id=request_owner_id,
        )

    async def _one(job: IndicatorRangeBatchJob) -> dict[str, Any]:
        target_bars = _job_target_bars(job)

        async def _compute() -> dict[str, Any]:
            bars = await _shared_bars()
            if job.meta.get("kind") == "script":
                # The bars cache and physical query may cover other jobs. A
                # script must receive the same input domain as a standalone
                # request, including its own calendar-defined warmup. Later
                # jobs must never consume a finite author window or introduce
                # future inputs into an earlier calculation.
                _, end_ms, compute_start_ms, _ = _indicator_compute_query_bounds(
                    dm, job.meta, job.start, job.end, warmup_bars=_job_warmup(job),
                )
                bars = [bar for bar in bars if compute_start_ms <= int(bar.time)*1000 <= end_ms]
                return await script_runtime_service.execute(
                    _script_runtime_request(
                        job.meta,
                        bars,
                        transport="http.range_batch",
                    ),
                    adapt_sidecar=lambda result: _compute_plugin_range_patch_from_bars(
                        job.client_id,
                        job.meta,
                        job.start,
                        job.end,
                        bars,
                        result,
                        reason=job.reason,
                        target_bars=target_bars,
                    ),
                    adapt_failure=_raise_plugin_runtime_failure,
                )
            return await (run_builtin_history_range(
                job.client_id, job.meta, job.start, job.end, bars, job.reason, target_bars,
            ) if config.INDICATOR_HISTORY_PROCESS_ENABLED else run_indicator(
                _compute_builtin_range_patch_from_bars,
                job.client_id,
                job.meta,
                job.start,
                job.end,
                bars,
                job.reason,
                target_bars,
            ))

        snapshot, cache_hit, data_revision = await range_service.get_or_compute(
            meta=job.meta,
            start=job.start,
            end=job.end,
            compute=_compute,
            request_owner_id=request_owner_id,
        )
        snapshot_range = snapshot.get("range") if isinstance(snapshot, dict) else None
        available_start = (
            int(snapshot_range.get("start", job.start))
            if isinstance(snapshot_range, dict)
            else job.start
        )
        available_end = (
            int(snapshot_range.get("end", job.end))
            if isinstance(snapshot_range, dict)
            else job.end
        )
        payload = _replace_range_from_snapshot(
            snapshot,
            reason=job.reason,
            start_s=max(job.start, available_start),
            end_s=min(job.end, available_end),
        )
        rebind_indicator_payload_identity(
            payload,
            str(job.meta.get("indicatorId") or ""),
        )
        payload["clientId"] = job.client_id
        payload["dataRevision"] = data_revision
        payload["cacheHit"] = cache_hit
        meta_payload = payload.get("meta")
        if not isinstance(meta_payload, dict):
            meta_payload = {}
            payload["meta"] = meta_payload
        meta_payload["dataRevision"] = data_revision
        return payload

    return list(
        await asyncio.gather(*(_one(job) for job in jobs), return_exceptions=True)
    )


__all__ = ["IndicatorRangeBatchJob", "compute_indicator_range_batch_async"]
