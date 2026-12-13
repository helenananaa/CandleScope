"""Indicator WebSocket payload and range computation helpers."""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
import uuid
from collections import OrderedDict
from copy import copy
from typing import Any

from app.indicator.history_worker import run_builtin_history_range
from app.indicator.range_projection import (
    compute_builtin_range_patch_from_bars as _compute_builtin_range_patch_from_bars,
    confirmed_target_range as _confirmed_target_range,
    filter_payload_to_range as _filter_payload_to_range,
    replace_range_from_snapshot as _replace_range_from_snapshot,
)
from app.core import config
from app.core.executors import run_indicator, run_script_wait, run_storage
from app.data_engine.history.calendar import AlwaysOpenCalendar, bounded_query_pages
from app.data_engine.interval_policy import (
    compute_bucket_end_ms,
    compute_bucket_start_ms,
    parse_interval_ms,
)
from app.indicator.errors import IndicatorRangeNotReadyError, error_detail
from app.indicator.events import IndicatorEvent, IndicatorEventType
from app.indicator.runtime_service import (
    IndicatorRuntimeFailure,
    IndicatorRuntimeRequest,
    IndicatorRuntimeService,
    IndicatorRuntimeUnavailableError,
    build_unbound_indicator_runtime_service,
)
from app.indicator.serialization import (
    build_error_payload,
    build_script_runtime_snapshot_payload,
    serialize_plugin_runtime_result,
)
from app.indicator.series_reference import identity_kwargs
from app.indicator.warmup import indicator_warmup_bars as _indicator_warmup_bars

_unbound_indicator_runtime_service = build_unbound_indicator_runtime_service()

# Keep the established builtin range ceiling, but apply it to the complete
# compute dataset (target plus warmup) rather than only the visible target.
# This prevents an otherwise tiny request with an extreme period from reading
# and retaining an unbounded K-line prefix.
_BUILTIN_INDICATOR_MAX_COMPUTE_BARS = 50_000


class IndicatorRangeEmptyError(RuntimeError):
    """Target range has no closed bars yet, usually because it is forming-only."""

    def __init__(
        self,
        message: str,
        *,
        terminal_reason: str | None = None,
        earliest_available_ms: int | None = None,
        availability_revision: str | None = None,
        retryable: bool = True,
        excluded_ranges: list[dict[str, Any]] | None = None,
        history_state: str | None = None,
    ) -> None:
        super().__init__(message)
        self.terminal_reason = terminal_reason
        self.earliest_available_ms = earliest_available_ms
        self.availability_revision = availability_revision
        self.retryable = bool(retryable)
        self.excluded_ranges = list(excluded_ranges or [])
        self.history_state = history_state


def confirmed_indicator_seed_bars(bars: list[Any]) -> list[Any]:
    """Return only bars that are safe to commit into indicator history."""
    return [bar for bar in bars or [] if getattr(bar, "is_closed", True)]


def builtin_indicator_seed_limit(
    history_limit: int, name: str, params: dict[str, Any],
) -> int:
    """Closed bars that seed a realtime builtin instance.

    ``historyLimit`` sizes the client's chart. The seed must also cover the
    builtin's convergence warmup so live values continue the historical line
    rather than depending on how many bars the chart had loaded
    (ADR-INDICATOR-001).
    """
    return min(
        max(int(history_limit), _indicator_warmup_bars(name, params) + 1),
        max(int(config.SCRIPT_MAX_BARS), 1),
    )


def store_indicator_seed_cache(
    cache: dict[tuple[str, str, str, str, int], dict[str, Any]],
    key: tuple[str, str, str, str, int],
    entry: dict[str, Any],
) -> None:
    """Store one WS seed query in a TTL-pruned bounded LRU dictionary."""
    ttl_seconds = max(
        0.0,
        float(config.INDICATOR_WS_SEED_CACHE_SECONDS),
    )
    if ttl_seconds <= 0:
        cache.clear()
        return
    now = time.monotonic()
    for cached_key, cached_entry in list(cache.items()):
        if now - float(cached_entry.get("at", 0)) > ttl_seconds:
            cache.pop(cached_key, None)
    cache.pop(key, None)
    cache[key] = entry
    max_entries = max(1, int(config.INDICATOR_WS_MAX_SUBSCRIPTIONS))
    while len(cache) > max_entries:
        cache.pop(next(iter(cache)), None)


def _validated_builtin_warmup_bars(
    name: str,
    params: dict[str, Any],
    target_bars: int,
) -> int:
    """Return warmup after enforcing the builtin total-compute ceiling."""
    warmup_bars = _indicator_warmup_bars(name, params)
    _validate_builtin_compute_bars(target_bars, warmup_bars)
    return warmup_bars


def _validate_builtin_compute_bars(target_bars: int, warmup_bars: int) -> None:
    """Reject builtin target plus warmup datasets above the existing limit."""
    estimated_compute_bars = max(0, int(target_bars)) + warmup_bars
    if estimated_compute_bars > _BUILTIN_INDICATOR_MAX_COMPUTE_BARS:
        raise ValueError(
            "Too many indicator bars: "
            f"{estimated_compute_bars} > {_BUILTIN_INDICATOR_MAX_COMPUTE_BARS}"
        )


def _range_from_indicator_command(
    *,
    action: str,
    msg: dict,
    interval: str,
) -> tuple[int, int, int]:
    interval_ms = parse_interval_ms(interval)
    if interval_ms is None or interval_ms <= 0:
        raise ValueError(f"Unsupported interval: {interval}")
    interval_s = interval_ms // 1000

    if action == "load_before":
        before = int(msg.get("before") or 0)
        if before <= 0:
            raise ValueError("before must be a positive unix timestamp")
        try:
            bars = int(msg.get("bars") or 500)
        except (TypeError, ValueError):
            bars = 500
        bars = max(bars, 1)
        end_s = before - interval_s
        start_s = end_s - (bars - 1) * interval_s
        return start_s, end_s, bars

    start_s = int(msg.get("start") or 0)
    end_s = int(msg.get("end") or 0)
    if start_s <= 0 or end_s <= 0 or start_s > end_s:
        raise ValueError("start/end must be positive unix timestamps with start <= end")
    bars = ((end_s - start_s) // interval_s) + 1
    return start_s, end_s, int(bars)


def _missing_overlaps_target(
    missing_ranges: list[Any], start_ms: int, end_ms: int
) -> bool:
    for missing in missing_ranges or []:
        m_start = getattr(missing, "start_ms", None)
        m_end = getattr(missing, "end_ms", None)
        if m_start is None or m_end is None:
            continue
        if int(m_start) <= end_ms and int(m_end) >= start_ms:
            return True
    return False


def _patch_from_snapshot(
    payload: dict[str, Any],
    *,
    reason: str,
    start_s: int,
    end_s: int,
    ordered_times: bool = False,
) -> dict[str, Any]:
    patch = _filter_payload_to_range(payload, start_s, end_s, ordered_times=ordered_times)
    if patch.get("kind") == "script":
        # A script ``result`` is the structured Render IR with every
        # collection's full history. The browser's WS envelope never reads it;
        # the flat and v2 fields above carry the same outputs for this range.
        # ``drawings`` stays whole: each scene is the current native object
        # state, indexed by bar, and replaces the browser's previous scene.
        patch.pop("result", None)
    patch.update(
        {
            "type": "indicator.patch",
            "reason": reason,
            "range": {"start": start_s, "end": end_s},
        }
    )
    return patch


def _series_payload_time_range(payload: dict[str, Any]) -> tuple[int, int] | None:
    times: list[int] = []
    for line in payload.get("lines") or []:
        for point in line.get("data") or []:
            try:
                times.append(int(point.get("time")))
            except (TypeError, ValueError):
                continue
    if not times:
        for series in payload.get("series") or []:
            for point in series.get("data") or []:
                try:
                    times.append(int(point.get("time")))
                except (TypeError, ValueError):
                    continue
    if not times:
        return None
    return min(times), max(times)


def _recompute_event_range(
    event: IndicatorEvent, payload: dict[str, Any]
) -> tuple[int, int] | None:
    detail_range = event.detail.get("range") if isinstance(event.detail, dict) else None
    if isinstance(detail_range, dict):
        try:
            start_s = int(detail_range.get("start"))
            end_s = int(detail_range.get("end"))
        except (TypeError, ValueError):
            start_s = end_s = 0
        if start_s > 0 and end_s >= start_s:
            return start_s, end_s
    return _series_payload_time_range(payload)


async def compute_indicator_range_payload_async(
    *,
    dm,
    meta: dict[str, Any],
    client_id: str,
    start_s: int,
    end_s: int,
    reason: str = "range",
    backfill_coordinator: Any | None = None,
    backfill_wait_seconds: float | None = None,
    runtime_service: IndicatorRuntimeService | None = None,
) -> dict[str, Any]:
    interval_ms = parse_interval_ms(meta["interval"])
    if interval_ms is None or interval_ms <= 0:
        raise ValueError(f"Unsupported interval: {meta['interval']}")
    interval_s = max(interval_ms // 1000, 1)
    target_bars = ((end_s - start_s) // interval_s) + 1
    if meta.get("kind") == "script":
        params = meta.get("params") if isinstance(meta.get("params"), dict) else {}
        language = str(meta.get("language") or "pine")
        warmup_bars = _indicator_warmup_bars(language.upper(), params)
        max_script_bars = max(int(config.SCRIPT_MAX_BARS), 1)
        estimated_compute_bars = target_bars + warmup_bars
        if estimated_compute_bars > max_script_bars:
            label = "Pine" if language == "pine" else f"{language} runtime"
            raise ValueError(
                f"Too many {label} bars: {estimated_compute_bars} > {config.SCRIPT_MAX_BARS}"
            )
        bars = await _query_indicator_compute_bars_async(
            dm,
            meta,
            start_s,
            end_s,
            warmup_bars=warmup_bars,
            backfill_coordinator=backfill_coordinator,
            wait_seconds=backfill_wait_seconds,
        )
        service = runtime_service or _unbound_indicator_runtime_service

        request = _script_runtime_request(
            meta,
            bars,
            transport="http.range",
        )
        return await service.execute(
            request,
            adapt_sidecar=lambda result: _compute_plugin_range_patch_from_bars(
                client_id,
                meta,
                start_s,
                end_s,
                bars,
                result,
                reason=reason,
                target_bars=target_bars,
            ),
            adapt_failure=_raise_plugin_runtime_failure,
        )
    name = str(meta.get("name") or "").upper()
    params = meta.get("params") if isinstance(meta.get("params"), dict) else {}
    warmup_bars = _validated_builtin_warmup_bars(name, params, target_bars)
    bars = await _query_indicator_compute_bars_async(
        dm,
        meta,
        start_s,
        end_s,
        warmup_bars=warmup_bars,
        backfill_coordinator=backfill_coordinator,
        wait_seconds=backfill_wait_seconds,
    )
    return await (run_builtin_history_range(
        client_id, meta, start_s, end_s, bars, reason, target_bars,
    ) if config.INDICATOR_HISTORY_PROCESS_ENABLED else run_indicator(
        _compute_builtin_range_patch_from_bars,
        client_id,
        meta,
        start_s,
        end_s,
        bars,
        reason,
        target_bars,
    ))


def _query_indicator_compute_bars(
    dm,
    meta: dict[str, Any],
    start_s: int,
    end_s: int,
    *,
    warmup_bars: int,
) -> list[Any]:
    result, start_ms, end_ms = _query_indicator_compute_result(
        dm,
        meta,
        start_s,
        end_s,
        warmup_bars=warmup_bars,
        # Indicator history is read-only. The chart history request owns any
        # repair of the requested target range.
        auto_backfill=False,
    )
    return _closed_indicator_compute_bars(result, start_s, end_s, start_ms, end_ms)


def _indicator_history_calendar(dm, meta: dict[str, Any]):
    history_policy = getattr(dm, "history_policy", None)
    if history_policy is None:
        return None
    try:
        series = history_policy.series_key(
            exchange=meta["exchange"], market_type=meta["market_type"],
            symbol=meta["symbol"], channel="kline", variant=meta["interval"],
        )
        return history_policy.resolve(series).calendar
    except Exception:
        return None


def _indicator_compute_query_bounds(
    dm, meta: dict[str, Any], start_s: int, end_s: int, *, warmup_bars: int,
) -> tuple[int, int, int, int]:
    """Resolve the same calendar bounds for shared and standalone inputs."""
    interval_ms = parse_interval_ms(meta["interval"])
    if interval_ms is None or interval_ms <= 0:
        raise ValueError(f"Unsupported interval: {meta['interval']}")
    start_ms = start_s * 1000
    end_ms = end_s * 1000
    compute_start_ms = max(0, start_ms - warmup_bars * interval_ms)
    calendar = _indicator_history_calendar(dm, meta)
    if calendar is not None:
        start_bucket = compute_bucket_start_ms(
            start_ms,
            interval_ms,
            interval=meta["interval"],
        )
        anchor = calendar.previous_expected_open(
            compute_bucket_end_ms(
                start_bucket,
                interval_ms,
                interval=meta["interval"],
            ),
            meta["interval"],
        )
        if anchor is not None:
            compute_start_ms = anchor
            for _ in range(warmup_bars):
                previous = calendar.previous_expected_open(
                    compute_start_ms,
                    meta["interval"],
                )
                if previous is None:
                    break
                compute_start_ms = previous
        needed = calendar.count_expected(
            compute_start_ms,
            end_ms,
            meta["interval"],
        )
    else:
        needed = int((end_ms - compute_start_ms) // interval_ms) + 1
    return start_ms, end_ms, compute_start_ms, needed


def _query_indicator_compute_result(
    dm,
    meta: dict[str, Any],
    start_s: int,
    end_s: int,
    *,
    warmup_bars: int,
    auto_backfill: bool,
    min_revision: int | None = None,
) -> tuple[Any, int, int]:
    start_ms, end_ms, compute_start_ms, needed = _indicator_compute_query_bounds(
        dm, meta, start_s, end_s, warmup_bars=warmup_bars,
    )

    def query(first, last, count):
        return _query_indicator_window(
            dm, meta, first, last, limit=count,
            auto_backfill=auto_backfill, min_revision=min_revision,
        )

    limit = max(1, int(getattr(dm, "query_row_limit", needed + 5)))
    if needed <= limit:
        return query(compute_start_ms, end_ms, min(needed + 5, limit)), start_ms, end_ms

    # A single limited query returns the newest rows, dropping the EMA seed.
    # Split by expected calendar opens, retaining repair evidence on every page.
    calendar = _indicator_history_calendar(dm, meta) or AlwaysOpenCalendar()
    rows, missing, request_ids = [], [], []
    page = None
    for first, last, count in bounded_query_pages(
        calendar, meta["interval"], compute_start_ms, end_ms, limit,
    ):
        page = query(first, last, count)
        if not page.bars and getattr(page, "history_state", None) == "pending" and not page.missing_ranges:
            raise IndicatorRangeNotReadyError("Indicator history page is not available yet")
        rows.extend(bar for bar in page.bars if first <= int(bar.time) * 1000 <= last)
        missing.extend(page.missing_ranges)
        request_ids.extend((getattr(page, "metadata", None) or {}).get("backfill_request_ids") or [])
    if page is None:
        raise IndicatorRangeNotReadyError("Indicator history has no expected opens")
    result = copy(page)
    result.bars, result.total, result.missing_ranges = rows, len(rows), missing
    result.metadata = {**(getattr(page, "metadata", None) or {}),
                       "backfill_request_ids": list(dict.fromkeys(request_ids))}
    return result, start_ms, end_ms


def _query_indicator_window(dm, meta, start_ms, end_ms, *, limit, auto_backfill, min_revision):
    return dm.query(
        meta["symbol"], meta["interval"], start_ms=start_ms, end_ms=end_ms, limit=limit,
        exchange=meta["exchange"], market_type=meta["market_type"], auto_backfill=auto_backfill,
        **identity_kwargs(meta),
        **({"min_revision": min_revision} if min_revision is not None else {}),
    )


def _closed_indicator_compute_bars(
    result: Any,
    start_s: int,
    end_s: int,
    start_ms: int,
    end_ms: int,
) -> list[Any]:
    if _missing_overlaps_target(result.missing_ranges, start_ms, end_ms):
        raise IndicatorRangeNotReadyError("target K-line range is still backfilling")
    raw_bars = list(result.bars or [])
    bars = [
        bar for bar in raw_bars if bar.time <= end_s and getattr(bar, "is_closed", True)
    ]
    if not any(start_s <= bar.time <= end_s for bar in bars):
        raw_target_bars = [
            bar for bar in raw_bars if start_s <= int(getattr(bar, "time", 0)) <= end_s
        ]
        if raw_target_bars:
            raise IndicatorRangeEmptyError("target K-line range has no closed bars yet")
        terminal_reason = getattr(result, "terminal_reason", None)
        if (
            getattr(result, "history_state", None) == "exhausted"
            or terminal_reason
            or (
                bool(getattr(result, "complete", False))
                and not bool(getattr(result, "retryable", False))
            )
        ):
            raise IndicatorRangeEmptyError(
                "target K-line range is outside available history",
                terminal_reason=terminal_reason,
                earliest_available_ms=getattr(result, "earliest_available_ms", None),
                availability_revision=getattr(result, "availability_revision", None),
                retryable=False,
                excluded_ranges=getattr(result, "excluded_ranges", None),
                history_state=getattr(result, "history_state", None) or "ready",
            )
        raise IndicatorRangeNotReadyError("target K-line range is not available yet")
    return bars


async def _query_indicator_compute_bars_async(
    dm,
    meta: dict[str, Any],
    start_s: int,
    end_s: int,
    *,
    warmup_bars: int,
    backfill_coordinator: Any | None,
    wait_seconds: float | None,
) -> list[Any]:
    result, start_ms, end_ms = await run_storage(
        _query_indicator_compute_result,
        dm,
        meta,
        start_s,
        end_s,
        warmup_bars=warmup_bars,
        # Indicator history is a read-only consumer. K-line history/range/
        # before requests exclusively own repair of the requested target.
        auto_backfill=False,
    )
    if not _missing_overlaps_target(result.missing_ranges, start_ms, end_ms):
        return _closed_indicator_compute_bars(result, start_s, end_s, start_ms, end_ms)

    metadata = (
        result.metadata if isinstance(getattr(result, "metadata", None), dict) else {}
    )
    request_ids = list(
        dict.fromkeys(
            str(item).strip()
            for item in metadata.get("backfill_request_ids") or []
            if str(item).strip()
        )
    )
    if backfill_coordinator is None or not request_ids:
        raise IndicatorRangeNotReadyError(
            "target K-line range is still backfilling",
            request_ids=request_ids,
            waited_ms=0,
        )

    timeout_seconds = (
        config.INDICATOR_RANGE_BACKFILL_WAIT_SECONDS
        if wait_seconds is None
        else float(wait_seconds)
    )
    timeout_seconds = max(0.0, timeout_seconds)
    started = asyncio.get_running_loop().time()
    try:
        if timeout_seconds <= 0:
            raise asyncio.TimeoutError
        await asyncio.wait_for(
            asyncio.gather(
                *(
                    backfill_coordinator.wait_for_request(request_id)
                    for request_id in request_ids
                )
            ),
            timeout=timeout_seconds,
        )
    except asyncio.TimeoutError as exc:
        waited_ms = int((asyncio.get_running_loop().time() - started) * 1000)
        raise IndicatorRangeNotReadyError(
            "target K-line range is still backfilling",
            request_ids=request_ids,
            waited_ms=waited_ms,
        ) from exc

    result, start_ms, end_ms = await run_storage(
        _query_indicator_compute_result,
        dm,
        meta,
        start_s,
        end_s,
        warmup_bars=warmup_bars,
        auto_backfill=False,
    )
    if _missing_overlaps_target(result.missing_ranges, start_ms, end_ms):
        waited_ms = int((asyncio.get_running_loop().time() - started) * 1000)
        raise IndicatorRangeNotReadyError(
            "target K-line range is unavailable after its backfill completed",
            request_ids=request_ids,
            waited_ms=waited_ms,
        )
    return _closed_indicator_compute_bars(result, start_s, end_s, start_ms, end_ms)


def _compute_builtin_range_patch(
    client_id: str,
    dm,
    meta: dict[str, Any],
    start_s: int,
    end_s: int,
    reason: str,
    target_bars: int,
) -> dict[str, Any]:
    name = str(meta.get("name") or "").upper()
    params = meta.get("params") if isinstance(meta.get("params"), dict) else {}
    warmup = _validated_builtin_warmup_bars(name, params, target_bars)
    bars = _query_indicator_compute_bars(dm, meta, start_s, end_s, warmup_bars=warmup)

    return _compute_builtin_range_patch_from_bars(
        client_id,
        meta,
        start_s,
        end_s,
        bars,
        reason,
        target_bars,
    )


def _query_script_snapshot_bars(
    dm: Any,
    meta: dict[str, Any],
    *,
    bar_time: int = 0,
    seed_bars: list[Any] | None = None,
    closed_bar: Any | None = None,
) -> list[Any]:
    history_limit = int(meta["historyLimit"])
    if bar_time:
        history_limit = min(
            max(history_limit, 1),
            max(int(config.SCRIPT_TICK_RECOMPUTE_MAX_BARS), 1),
        )

    if closed_bar is not None:
        if not bar_time or int(closed_bar.time) != bar_time or not closed_bar.is_closed:
            raise ValueError("Closed indicator input does not match its close event")
        if seed_bars is None:
            # A delayed close must not calculate a later forming window. The
            # live query projection can also still contain its forming record.
            query_result = dm.query_before(
                meta["symbol"], meta["interval"], bar_time * 1000 + 1,
                limit=history_limit, exchange=meta["exchange"],
                market_type=meta["market_type"], auto_backfill=False,
                **identity_kwargs(meta),
            )
            resolved_bars = list(query_result.bars)
        else:
            resolved_bars = list(seed_bars)
        by_time = {int(bar.time): bar for bar in resolved_bars if int(bar.time) <= bar_time}
        retained = by_time.get(bar_time)
        # Keep a newer authoritative amendment already returned by the query.
        # Only the exact close event can fill/promote its absent/forming row.
        if retained is None or not retained.is_closed:
            by_time[bar_time] = closed_bar
        return [by_time[t] for t in sorted(by_time)][-history_limit:]

    if seed_bars is None:
        query_result = dm.query_latest(
            meta["symbol"],
            meta["interval"],
            limit=(history_limit + 1 if not bar_time else history_limit),
            exchange=meta["exchange"],
            market_type=meta["market_type"],
            auto_backfill=False,
            **identity_kwargs(meta),
        )
        resolved_bars = (
            confirmed_indicator_seed_bars(query_result.bars)[-history_limit:]
            if not bar_time
            else list(query_result.bars)
        )
    else:
        resolved_bars = (
            confirmed_indicator_seed_bars(seed_bars)[-history_limit:]
            if not bar_time
            else list(seed_bars)[-history_limit:]
        )
    return list(resolved_bars)


def _pine_snapshot_session_id(meta: dict[str, Any]) -> str:
    session_id = meta.get("pineRuntimeSessionId")
    if not session_id:
        owner = meta.get("pineSessionOwner")
        scope = (owner, meta.get("exchange"), meta.get("market_type"), meta.get("symbol"), meta.get("interval"))
        session_id = hashlib.sha256(str(scope).encode()).hexdigest() if owner else uuid.uuid4().hex
        meta["pineRuntimeSessionId"] = session_id
    return session_id


# The snapshot window slides while a Pine session stays open, and a reconnect
# reuses the session. Its requested rows must keep starting at the same bar.
_PINE_REQUEST_ORIGINS: OrderedDict[tuple[str, str], tuple[str, int]] = OrderedDict()
_PINE_REQUEST_ORIGIN_LIMIT = 256


def _pine_request_origin(meta: dict[str, Any], pine_options: dict[str, Any], first_time: int) -> int:
    # An edited script or input starts a new calculation, so it starts from the current window.
    # Turning alerts on or off only changes notifications.
    params = {key: value for key, value in (meta.get("params") or {}).items() if key != "__pineAlerts"}
    calculation = hashlib.sha256(json.dumps([meta.get("script"), params], sort_keys=True, default=str).encode()).hexdigest()
    key = (pine_options["pineSessionId"], str(pine_options["pineSessionEpoch"]))
    kept, origin = _PINE_REQUEST_ORIGINS.pop(key, (calculation, first_time))
    # A window reaching further back resets the session anyway; follow it.
    origin = min(origin, first_time) if kept == calculation else first_time
    _PINE_REQUEST_ORIGINS[key] = (calculation, origin)
    while len(_PINE_REQUEST_ORIGINS) > _PINE_REQUEST_ORIGIN_LIMIT:
        _PINE_REQUEST_ORIGINS.popitem(last=False)
    return origin


def _script_runtime_request(
    meta: dict[str, Any],
    bars: list[Any],
    *,
    transport: str,
    complete_output: bool = False,
) -> IndicatorRuntimeRequest:
    pine_options = {}
    if str(meta.get("language") or "pine") == "pine" and transport.startswith("websocket."):
        pine_options["pineSessionId"] = _pine_snapshot_session_id(meta)
        pine_options["pineSessionEpoch"] = (meta.get("params") or {}).get("__pineSessionEpoch", "0")
        pine_options["pineLiveUpdate"] = bool(meta.get("pineLiveUpdate"))
        pine_options["pineLiveBarTime"] = int(meta.get("pineLiveBarTime") or 0)
        pine_options["pineLeaseId"] = meta.get("streamConsumerId")
        if transport == "websocket.snapshot" and bars:
            pine_options["pineRequestOrigin"] = _pine_request_origin(meta, pine_options, int(bars[0].time))
    return IndicatorRuntimeRequest(
        language=str(meta.get("language") or "pine"),
        source=str(meta.get("script") or ""),
        exchange=str(meta["exchange"]),
        market_type=str(meta["market_type"]),
        symbol=str(meta["symbol"]),
        interval=str(meta["interval"]),
        bars=tuple(bars),
        params=(dict(meta["params"]) if isinstance(meta.get("params"), dict) else {}),
        options={
            **pine_options,
            **(
                {"securityMode": meta.get("securityMode")}
                if meta.get("securityMode") is not None
                else {}
            ),
        },
        transport=transport,
        series_identity=identity_kwargs(meta).get("series_identity"),
        complete_output=complete_output,
    )


def _plugin_runtime_failure_payload(
    failure: IndicatorRuntimeFailure,
) -> dict[str, Any]:
    return build_error_payload(
        failure.public_code,
        f"Script runtime {failure.runtime_id!r} is unavailable.",
        hint="请检查插件激活和健康状态。",
    )


def _build_plugin_snapshot_from_payload(
    client_id: str,
    meta: dict[str, Any],
    payload: dict[str, Any],
    *,
    bar_time: int = 0,
) -> dict[str, Any]:
    return build_script_runtime_snapshot_payload(
        client_id=client_id,
        indicator_id=(
            meta.get("indicatorId")
            or f"runtime:{meta['exchange']}:{meta['market_type']}:"
            f"{meta['symbol']}:{meta['interval']}:{client_id}"
        ),
        exchange=meta["exchange"],
        symbol=meta["symbol"],
        interval=meta["interval"],
        market_type=meta["market_type"],
        name=meta["name"],
        params=(meta.get("params") if isinstance(meta.get("params"), dict) else {}),
        payload=payload,
        bar_time=bar_time,
        script_hash=meta.get("scriptHash"),
    )


def _compute_plugin_range_patch_from_bars(
    client_id: str,
    meta: dict[str, Any],
    start_s: int,
    end_s: int,
    bars: list[Any],
    result: Any,
    *,
    reason: str = "load_range",
    target_bars: int | None = None,
) -> dict[str, Any]:
    payload = _build_plugin_snapshot_from_payload(
        client_id,
        meta,
        serialize_plugin_runtime_result(result),
    )
    range_start_s, range_end_s = _confirmed_target_range(bars, start_s, end_s)
    patch = _replace_range_from_snapshot(
        payload,
        reason=reason,
        start_s=range_start_s,
        end_s=range_end_s,
    )
    params = meta.get("params") if isinstance(meta.get("params"), dict) else {}
    language = str(meta.get("language") or "pine")
    patch["warmupBars"] = _indicator_warmup_bars(language.upper(), params)
    if target_bars is not None:
        patch["targetBars"] = target_bars
    return patch


def _raise_plugin_runtime_failure(
    failure: IndicatorRuntimeFailure,
) -> dict[str, Any]:
    raise IndicatorRuntimeUnavailableError(failure)


def _plugin_snapshot_or_patch_from_result(
    client_id: str,
    meta: dict[str, Any],
    bars: list[Any],
    result: Any,
    *,
    bar_time: int = 0,
    reason: str = "bar_update",
) -> dict[str, Any]:
    ordered_range = None
    if bar_time and result.ok and result.output is not None:
        update = result.meta.get("outputUpdate", result.output.meta.get("outputUpdate"))
        if isinstance(update, dict) and update.get("timeOrder") == "ascending":
            ordered_range = _render_update_range(update, bar_time)
    payload = _build_plugin_snapshot_from_payload(
        client_id,
        meta,
        serialize_plugin_runtime_result(result, ordered_range=ordered_range),
        bar_time=bar_time,
    )
    return _finish_plugin_snapshot_or_patch(
        payload,
        bars,
        bar_time=bar_time,
        reason=reason,
    )


def _plugin_snapshot_or_patch_from_failure(
    client_id: str,
    meta: dict[str, Any],
    bars: list[Any],
    failure: IndicatorRuntimeFailure,
    *,
    bar_time: int = 0,
    reason: str = "bar_update",
) -> dict[str, Any]:
    payload = _build_plugin_snapshot_from_payload(
        client_id,
        meta,
        _plugin_runtime_failure_payload(failure),
        bar_time=bar_time,
    )
    return _finish_plugin_snapshot_or_patch(
        payload,
        bars,
        bar_time=bar_time,
        reason=reason,
    )


def _render_update_range(update: Any, bar_time: int) -> tuple[int, int] | None:
    if (
        not isinstance(update, dict)
        or update.get("schema") != "render.update-range/1"
        or update.get("mode") != "range"
        or "range" not in update
    ):
        return None
    changed = update["range"]
    if changed is None:
        return bar_time, bar_time
    if (
        isinstance(changed, dict)
        and type(changed.get("start")) is int
        and type(changed.get("end")) is int
        and 0 <= changed["start"] <= changed["end"]
    ):
        return changed["start"], changed["end"]
    return None


def _finish_plugin_snapshot_or_patch(
    payload: dict[str, Any],
    bars: list[Any],
    *,
    bar_time: int,
    reason: str,
) -> dict[str, Any]:
    if bar_time:
        metadata = payload.get("meta")
        if isinstance(metadata, dict) and "outputUpdate" in metadata:
            update = metadata["outputUpdate"]
            changed = _render_update_range(update, bar_time)
            if changed is not None:
                patch = _patch_from_snapshot(
                    payload, reason=reason, start_s=changed[0], end_s=changed[1],
                    ordered_times=update.get("timeOrder") == "ascending",
                )
                # A changed range is authoritative, including point deletion.
                patch["type"] = "indicator.replace_range"
                return patch
            # Unknown or malformed ranges require a complete replacement.
            snapshot = _finish_plugin_snapshot_or_patch(payload, bars, bar_time=0, reason=reason)
            if (
                isinstance(update, dict)
                and update.get("schema") == "render.update-range/1"
                and update.get("mode") == "snapshot"
            ):
                retained = update.get("range")
                if (
                    isinstance(retained, dict)
                    and type(retained.get("start")) is int
                    and type(retained.get("end")) is int
                    and 0 <= retained["start"] <= retained["end"]
                ):
                    snapshot["range"] = dict(retained)
            return snapshot
        return _patch_from_snapshot(
            payload,
            reason=reason,
            start_s=int(bar_time),
            end_s=int(bar_time),
        )
    times = [
        int(bar.get("time") if isinstance(bar, dict) else bar.time) for bar in bars
    ]
    if times:
        payload["range"] = {"start": min(times), "end": max(times)}
    return payload


async def _compute_script_snapshot_message_async(
    client_id: str,
    dm,
    meta: dict,
    bar_time: int = 0,
    runtime_service: IndicatorRuntimeService | None = None,
    seed_bars: list[Any] | None = None,
    closed_bar: Any | None = None,
) -> dict:
    """Compute a script-runtime snapshot without blocking the event loop."""
    service = runtime_service or _unbound_indicator_runtime_service
    meta["pineLiveUpdate"] = bool(bar_time)
    meta["pineLiveBarTime"] = int(bar_time)
    # Whether this subscription's socket has the session's last output. Only a
    # live update adapted for the socket sets it again: after a reconnect, a
    # correction (its output goes to the history cache and a range read), or a
    # calculation that failed or was cancelled after the runtime kept its
    # output, the next update is a whole output.
    output_sent = bool(meta.pop("_runtimeOutputSent", False))
    bars = await run_script_wait(
        _query_script_snapshot_bars,
        dm,
        meta,
        bar_time=bar_time,
        seed_bars=seed_bars,
        closed_bar=closed_bar,
    )

    adapted = False

    def adapt(result):
        nonlocal adapted
        payload = _plugin_snapshot_or_patch_from_result(
            client_id,
            meta,
            bars,
            result,
            bar_time=bar_time,
            reason="bar_update",
        )
        adapted = result.ok
        return payload

    payload = await service.execute(
        _script_runtime_request(
            meta,
            bars,
            transport="websocket.snapshot",
            complete_output=not output_sent,
        ),
        adapt_sidecar=adapt,
        adapt_failure=lambda failure: _plugin_snapshot_or_patch_from_failure(
            client_id,
            meta,
            bars,
            failure,
            bar_time=bar_time,
            reason="bar_update",
        ),
    )
    meta["_runtimeOutputSent"] = bool(bar_time) and adapted
    return payload


def _indicator_event_to_ws_message(
    client_id: str,
    event: IndicatorEvent,
    meta: dict,
) -> dict | None:
    base = {
        "clientId": client_id,
        "indicatorId": event.key.uid,
        "exchange": event.key.exchange,
        "symbol": event.key.symbol,
        "interval": event.key.interval,
        "market_type": event.key.market_type,
        "barTime": event.bar_timestamp,
        "timestampMs": event.timestamp_ms,
    }

    if event.event_type == IndicatorEventType.INDICATOR_PREVIEW:
        return {
            **base,
            "type": "indicator.preview",
            "values": event.values,
            **(
                {"bar": event.detail["bar"]}
                if isinstance(event.detail, dict)
                and isinstance(event.detail.get("bar"), dict)
                else {}
            ),
        }
    if event.event_type == IndicatorEventType.INDICATOR_UPDATED:
        return {
            **base,
            "type": "indicator.update",
            "values": event.values,
            **(
                {"bar": event.detail["bar"]}
                if isinstance(event.detail, dict)
                and isinstance(event.detail.get("bar"), dict)
                else {}
            ),
        }
    if event.event_type == IndicatorEventType.INDICATOR_RECOMPUTED:
        recomputed_range = _recompute_event_range(event, {})
        if recomputed_range is None:
            return None
        start_s, end_s = recomputed_range
        return {
            **base,
            "type": "indicator.recomputed",
            "reason": "backfill-recomputed",
            "range": {"start": start_s, "end": end_s},
            **(
                {"dirtyRange": event.detail["dirtyRange"]}
                if isinstance(event.detail, dict)
                and isinstance(event.detail.get("dirtyRange"), dict)
                else {}
            ),
            **(
                {"dataRevision": event.detail["dataRevision"]}
                if isinstance(event.detail, dict)
                and isinstance(event.detail.get("dataRevision"), dict)
                else {}
            ),
        }
    if event.event_type == IndicatorEventType.INDICATOR_ERROR:
        message = str(event.detail or "Indicator compute error")
        return {
            **base,
            "type": "indicator.error",
            "code": "INDICATOR_COMPUTE_ERROR",
            "error": message,
            "detail": event.detail,
            "errorDetail": error_detail(
                "INDICATOR_COMPUTE_ERROR",
                message,
                hint="指标增量计算失败。请检查参数和最近 K 线数据。",
            ),
        }
    return None
