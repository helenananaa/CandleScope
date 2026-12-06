"""Indicator and Script WebSocket handlers backed by DataManager events."""
from __future__ import annotations

from app.indicator.series_reference import identity_for_meta

import asyncio
from copy import deepcopy
import json
import logging
import time
from typing import Any

from fastapi import WebSocket, WebSocketDisconnect

from app.api.v1.stream_indicator_payloads import (
    _indicator_event_to_ws_message,
    _patch_from_snapshot,
    builtin_indicator_seed_limit,
    confirmed_indicator_seed_bars,
    store_indicator_seed_cache,
)
from app.api.v1.stream_script_subscriptions import handle_script_indicator_subscribe
from app.api.v1.stream_utils import (
    close_for_resync,
    normalize_exchange as _normalize_exchange,
    normalize_market_type as _normalize_market_type,
    send_json_with_timeout as _send_json_with_timeout,
    send_text_with_timeout as _send_text_with_timeout,
    validate_ws_interval as _validate_ws_interval,
)
from app.core import config
from app.core.operator_origin import (
    is_trusted_operator_origin,
    origin_from,
)
from app.core.executors import run_storage
from app.core.runtime_metrics import ws_runtime_metrics
from app.data_engine.consumer_recovery import terminate_queue
from app.data_engine.interval_policy import parse_interval_ms, parse_interval_spec
from app.data_engine.interval_resolution import IntervalResolutionError
from app.indicator import registry as indicator_registry
from app.indicator.events import IndicatorEvent
from app.indicator.calculation_owner import CalculationOwnerError
from app.indicator.resume import plan_indicator_resume
from app.indicator.runtime_routes import IndicatorRuntimeRoutesError
from app.indicator.serial_owner import IndicatorInputChanged, SerialIndicatorOwner, call_engine, drain_control_task
from app.indicator.serialization import (
    build_indicator_snapshot_payload,
    build_ws_error_payload,
)

logger = logging.getLogger("candlescope.indicator.stream")

_INDICATOR_SEED_REVISION_ATTEMPTS = 2
_INDICATOR_SUBSCRIBE_PENDING_MESSAGES = 16


def _revision_token(revision: dict[str, Any] | None) -> str:
    if not isinstance(revision, dict):
        return ""
    explicit = str(revision.get("revisionToken") or "").strip()
    if explicit:
        return explicit
    return (
        f"{revision.get('serverEpoch', '')}:"
        f"{revision.get('correctionRevision', 0)}"
    )


def _indicator_subscription_failure(
    *,
    client_id: str,
    requested_interval: str,
    interval: str,
    code: str,
    message: str,
    hint: str,
) -> dict[str, Any]:
    """Build a terminal per-indicator acknowledgement for a rejected subscription."""
    payload = build_ws_error_payload(
        code,
        message,
        client_id=client_id,
        hint=hint,
    )
    payload.update({
        "type": "indicator.subscribed",
        "ok": False,
        "subscriptionStatus": "failed",
        "realtimeStatus": "unavailable",
        "requestedInterval": requested_interval,
        "canonicalInterval": interval,
        "interval": interval,
        "failure": {
            "interval": interval,
            "code": code,
            "message": message,
        },
    })
    return payload


def _indicator_stream_failure(
    *,
    client_id: str,
    requested_interval: str,
    interval: str,
    exc: Exception,
) -> dict[str, Any]:
    if isinstance(exc, IntervalResolutionError):
        detail = exc.to_dict()
        code = str(detail.get("code") or "INDICATOR_STREAM_SUBSCRIPTION_FAILED")
        message = str(detail.get("message") or exc)
        hint = "实时指标订阅不可用；前端应停止该订阅，并通过 HTTP 历史接口补齐已收盘指标值。"
    elif isinstance(exc, CalculationOwnerError):
        code, message, hint = exc.code, str(exc), '请恢复图表计算域后重新订阅。'
        if code == "INDICATOR_SNAPSHOT_WRITER_BUSY":
            message = "Another connection still owns this Pine snapshot session."
            hint = "请等待旧连接完成清理后重新订阅，或为独立图表使用不同的订阅 ID。"
        elif code == "INDICATOR_PINE_CHART_TRANSPORT_MISMATCH":
            message = "The selected Pine chart transport differs from the server startup configuration."
            hint = "请按同一 Pine 图表传输配置重启客户端与后端。"
    elif isinstance(exc, IndicatorRuntimeRoutesError):
        code = "INDICATOR_LANGUAGE_UNAVAILABLE"
        message = str(exc)
        hint = "请安装支持该语言的 runtime，并在 Indicator route 文件中显式配置。"
    else:
        code = "INDICATOR_STREAM_SUBSCRIPTION_FAILED"
        message = f"Realtime indicator stream is unavailable for interval {interval}."
        hint = "实时指标订阅不可用；前端应停止该订阅，并通过 HTTP 历史接口补齐已收盘指标值。"
    return _indicator_subscription_failure(
        client_id=client_id,
        requested_interval=requested_interval,
        interval=interval,
        code=code,
        message=message,
        hint=hint,
    )


async def stream_indicators(
    websocket: WebSocket,
    dm,
    indicator_engine,
    *,
    runtime_service=None,
) -> None:
    """Handle a multi-indicator WS connection."""
    queue: asyncio.Queue[dict] = asyncio.Queue(maxsize=max(int(config.INDICATOR_WS_QUEUE_SIZE), 1))
    subscribed: dict[str, Any] = {}
    custom_handles: dict[str, Any] = {}
    custom_tasks: dict[str, asyncio.Task] = {}
    client_meta: dict[str, dict] = {}
    script_correction_state: dict[str, Any] = {
        "handle": None,
        "callbacks": {},
    }
    seed_query_cache: dict[tuple[str, str, str, str, int], dict[str, Any]] = {}
    ws_closed = False
    seq = 0

    loop = asyncio.get_running_loop()

    def _deliver_event(event: IndicatorEvent) -> None:
        if ws_closed or getattr(queue, "_resync_required", False):
            return
        for client_id, key in list(subscribed.items()):
            if key != event.key:
                continue
            meta = client_meta.get(client_id, {})
            msg = _indicator_event_to_ws_message(client_id, event, meta)
            if msg is not None:
                range_service = getattr(indicator_engine, "indicator_range_service", None)
                if range_service is not None:
                    current_revision = range_service.data_revision_for_meta(meta)
                    input_revision = event.detail.get("dataRevision")
                    if isinstance(input_revision, dict) and _revision_token(input_revision) != _revision_token(current_revision):
                        msg = {"type": "resync_required"}
                    else:
                        msg["dataRevision"] = input_revision or current_revision
                if event.detail.get("resyncRequired"):
                    msg = {"type": "resync_required"}
                pending = meta.get("_pendingMessages")
                _queue_indicator_message(pending if pending is not None else queue, msg)

    def _listener(event: IndicatorEvent) -> None:
        # Subscription tables and range revisions belong to this loop. The
        # production owner already delivers here; retain a detached fallback
        # for explicitly standalone engines supplied by embedding callers.
        try:
            in_owner_loop = asyncio.get_running_loop() is loop
        except RuntimeError:
            in_owner_loop = False
        if in_owner_loop:
            _deliver_event(event)
        else:
            loop.call_soon_threadsafe(_deliver_event, deepcopy(event))

    indicator_engine.add_listener(_listener)

    def _with_seq(data: dict) -> dict:
        nonlocal seq
        seq += 1
        return {"seq": seq, **data}

    async def _safe_send_json(data: dict) -> bool:
        nonlocal ws_closed
        if ws_closed:
            return False
        try:
            await _send_json_with_timeout(websocket, _with_seq(data))
            return True
        except Exception:
            ws_closed = True
            return False

    async def _safe_send_text(data: str) -> bool:
        nonlocal ws_closed
        if ws_closed:
            return False
        try:
            await _send_text_with_timeout(websocket, data)
            return True
        except Exception:
            ws_closed = True
            return False

    async def _forwarder() -> None:
        nonlocal ws_closed
        while not ws_closed:
            msg = await queue.get()
            if msg.get("type") == "resync_required":
                ws_closed = True
                await close_for_resync(websocket)
                return
            if not await _safe_send_json(msg):
                return

    async def _heartbeat() -> None:
        interval = float(config.INDICATOR_WS_HEARTBEAT_SECONDS)
        if interval <= 0:
            return
        loop = asyncio.get_running_loop()
        next_due = loop.time() + interval
        while not ws_closed:
            await asyncio.sleep(max(0.0, next_due - loop.time()))
            now = loop.time()
            ws_runtime_metrics.record_heartbeat_delay(
                "indicators",
                max(0.0, (now - next_due) * 1000),
            )
            next_due = now + interval
            if not await _safe_send_json({
                "type": "heartbeat",
                "stream": "indicators",
                "queueSize": queue.qsize(),
                "subscriptions": len(subscribed) + len(custom_handles),
            }):
                return

    forwarder_task = asyncio.create_task(_forwarder(), name="indicator_ws_forwarder")
    heartbeat_task = asyncio.create_task(_heartbeat(), name="indicator_ws_heartbeat")

    try:
        await _safe_send_json({"type": "connected", "stream": "indicators"})

        while not ws_closed:
            raw = await websocket.receive_text()
            if raw.strip().lower() == "ping":
                if not await _safe_send_text("pong"):
                    break
                continue

            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                await _safe_send_json(build_ws_error_payload(
                    "INVALID_JSON",
                    "Invalid JSON command.",
                    hint="WebSocket 命令必须是合法 JSON 对象。",
                ))
                continue

            action = str(msg.get("action", "")).strip().lower()
            if action == "subscribe":
                await _handle_indicator_subscribe(
                    websocket=websocket,
                    dm=dm,
                    indicator_engine=indicator_engine,
                    subscribed=subscribed,
                    custom_handles=custom_handles,
                    custom_tasks=custom_tasks,
                    queue=queue,
                    client_meta=client_meta,
                    seed_query_cache=seed_query_cache,
                    script_correction_state=script_correction_state,
                    send_json=_safe_send_json,
                    msg=msg,
                    runtime_service=runtime_service,
                )
            elif action == "unsubscribe":
                client_id = str(msg.get("clientId") or "").strip()
                await _unsubscribe_indicator_client(
                    client_id,
                    dm=dm,
                    indicator_engine=indicator_engine,
                    subscribed=subscribed,
                    custom_handles=custom_handles,
                    custom_tasks=custom_tasks,
                    client_meta=client_meta,
                )
                await _safe_send_json({
                    "type": "indicator.unsubscribed",
                    "clientId": client_id,
                })
            else:
                await _safe_send_json(build_ws_error_payload(
                    "UNKNOWN_ACTION",
                    f"Unknown action: {action}",
                    hint="指标 WS 当前只支持 subscribe、unsubscribe 和 ping；历史区间请使用 HTTP /indicators/range。",
                ))

    except WebSocketDisconnect:
        ws_closed = True
    finally:
        ws_closed = True
        forwarder_task.cancel()
        heartbeat_task.cancel()
        try:
            await forwarder_task
        except (asyncio.CancelledError, Exception):
            pass
        try:
            await heartbeat_task
        except (asyncio.CancelledError, Exception):
            pass
        indicator_engine.remove_listener(_listener)
        async def dispose_connection():
            client_ids = set(subscribed) | set(custom_handles) | set(custom_tasks) | set(client_meta)
            for client_id in list(client_ids):
                await _unsubscribe_indicator_client(
                    client_id,
                    dm=dm,
                    indicator_engine=indicator_engine,
                    subscribed=subscribed,
                    custom_handles=custom_handles,
                    custom_tasks=custom_tasks,
                    client_meta=client_meta,
                )
            subscribed.clear()
            custom_handles.clear()
            custom_tasks.clear()
            client_meta.clear()
        await drain_control_task(asyncio.create_task(dispose_connection(), name="indicator-ws-dispose"))


async def _handle_indicator_subscribe(
    websocket: WebSocket,
    dm,
    indicator_engine,
    subscribed: dict[str, Any],
    custom_handles: dict[str, Any],
    custom_tasks: dict[str, asyncio.Task],
    queue: asyncio.Queue,
    client_meta: dict[str, dict],
    seed_query_cache: dict[tuple[str, str, str, str, int], dict[str, Any]],
    send_json,
    msg: dict,
    runtime_service=None,
    script_correction_state: dict[str, Any] | None = None,
    _builtin_seed_attempt: int = 0,
) -> None:
    client_id = str(msg.get("clientId") or "").strip()
    symbol = str(msg.get("symbol") or "BTCUSDT").upper().strip()
    requested_interval = str(msg.get("interval") or "1m").strip()
    interval = requested_interval
    try:
        exchange = _normalize_exchange(str(msg.get("exchange") or "binance"))
    except ValueError as exc:
        await send_json(
            build_ws_error_payload(
                "INDICATOR_EXCHANGE_UNSUPPORTED",
                str(exc),
                client_id=client_id,
            )
        )
        return
    identity = identity_for_meta({**msg, "exchange": exchange})
    if not identity.is_legacy_default_for(exchange):
        await send_json(
            build_ws_error_payload(
                "INDICATOR_SERIES_STREAM_UNSUPPORTED",
                "Realtime indicators are unavailable for this series identity; use indicator history.",
                client_id=client_id,
            )
        )
        return
    market_type = _normalize_market_type(str(msg.get("market_type") or msg.get("marketType") or "spot"))
    indicator_name = str(msg.get("name") or msg.get("indicator") or "").upper().strip()
    params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
    history_limit = int(msg.get("historyLimit") or 500)
    history_limit = min(max(history_limit, 1), max(int(config.SCRIPT_MAX_BARS), 1))
    kind = str(msg.get("kind") or "").strip().lower()
    language = (
        str(msg.get("language")).strip().lower()
        if msg.get("language") is not None
        else None
    )
    script = msg.get("script") if isinstance(msg.get("script"), str) else ""
    custom_id = str(
        msg.get("customId")
        or msg.get("customIndicatorId")
        or ""
    ).strip()
    is_script = kind in {"script", "custom"} or bool(custom_id) or (script and not indicator_name)

    if not client_id:
        await send_json(build_ws_error_payload(
            "INDICATOR_CLIENT_ID_REQUIRED",
            "clientId is required.",
            hint="每个指标订阅都需要稳定 clientId，用于后续更新和取消订阅。",
        ))
        return
    is_existing_client = (
        client_id in subscribed
        or client_id in custom_handles
        or client_id in client_meta
    )
    if not is_existing_client and len(client_meta) >= int(config.INDICATOR_WS_MAX_SUBSCRIPTIONS):
        await send_json(_indicator_subscription_failure(
            client_id=client_id,
            requested_interval=requested_interval,
            interval=interval,
            code="INDICATOR_SUBSCRIPTION_LIMIT",
            message=f"Too many indicator subscriptions (max {config.INDICATOR_WS_MAX_SUBSCRIPTIONS}).",
            hint="请减少同一 WS 连接上的指标数量，或调大 INDICATOR_WS_MAX_SUBSCRIPTIONS。",
        ))
        return
    interval_spec = parse_interval_spec(requested_interval)
    if interval_spec is None or not _validate_ws_interval(requested_interval):
        await send_json(_indicator_subscription_failure(
            client_id=client_id,
            requested_interval=requested_interval,
            interval=requested_interval,
            code="INVALID_INTERVAL",
            message=f"Unsupported interval: {requested_interval}.",
            hint="请使用后端支持的原生或自定义周期。",
        ))
        return
    interval = interval_spec.canonical
    if is_script:
        range_service = getattr(indicator_engine, "indicator_range_service", None)
        script_revision = (
            _indicator_subscription_revision(
                range_service,
                {
                    "exchange": exchange,
                    "market_type": market_type,
                    "symbol": symbol,
                    "interval": interval,
                },
                client_server_epoch=msg.get("serverEpoch") or msg.get("server_epoch"),
                client_correction_revision=(
                    msg.get("correctionRevision")
                    if msg.get("correctionRevision") is not None
                    else msg.get("correction_revision")
                ),
            )
            if range_service is not None
            else None
        )
        stream_consumer_id = (
            f"ws:indicator:{exchange}:{market_type}:{symbol}:{interval}:"
            f"{client_id}:{id(websocket)}"
        )
        try:
            # A reference selects calculation transport. New snapshot clients
            # declare their route; old unmarked clients retain compatibility.
            if "calculation" in msg:
                if "pineChartTransport" in msg or config.PINE_CHART_TRANSPORT != "calculation":
                    raise CalculationOwnerError("INDICATOR_PINE_CHART_TRANSPORT_MISMATCH")
                from app.api.v1.chart_calculation_stream import handle_chart_calculation_subscribe
                from app.api.v1.indicators import IndicatorRangeRequest, _build_range_meta
                chart_meta = _build_range_meta(IndicatorRangeRequest.model_validate({**msg,'start':1,'end':1}),
                    trusted_origin=is_trusted_operator_origin(origin_from(websocket.headers)))
                await handle_chart_calculation_subscribe(dm=dm,service=runtime_service,meta=chart_meta,
                    reference=msg['calculation'],client_id=client_id,stream_consumer_id=stream_consumer_id,
                    client_meta=client_meta,custom_handles=custom_handles,custom_tasks=custom_tasks,
                    correction_state=script_correction_state,send_json=send_json,queue=queue,
                    queue_critical=_queue_indicator_critical_message,
                    unsubscribe_client=lambda cid, **kwargs:_unsubscribe_indicator_client(cid,dm=dm,
                        indicator_engine=indicator_engine,subscribed=subscribed,custom_handles=custom_handles,
                        custom_tasks=custom_tasks,client_meta=client_meta,**kwargs),
                    coordinator=getattr(indicator_engine,'backfill_coordinator',None))
                return
            if "pineChartTransport" in msg and (
                msg["pineChartTransport"] != "snapshot" or config.PINE_CHART_TRANSPORT != "snapshot"
            ):
                raise CalculationOwnerError("INDICATOR_PINE_CHART_TRANSPORT_MISMATCH")
            await handle_script_indicator_subscribe(
                dm=dm,
                custom_handles=custom_handles,
                custom_tasks=custom_tasks,
                queue=queue,
                client_meta=client_meta,
                client_id=client_id,
                symbol=symbol,
                interval=interval,
                requested_interval=requested_interval,
                exchange=exchange,
                market_type=market_type,
                name=str(msg.get("displayName") or msg.get("name") or client_id),
                language=language,
                custom_id=custom_id,
                script=script,
                params=params,
                security_mode=msg.get("securityMode"),
                trusted_origin=is_trusted_operator_origin(
                    origin_from(websocket.headers)
                ),
                history_limit=history_limit,
                send_json=send_json,
                stream_consumer_id=stream_consumer_id,
                unsubscribe_client=lambda cid, **kwargs: _unsubscribe_indicator_client(
                    cid,
                    dm=dm,
                    indicator_engine=indicator_engine,
                    subscribed=subscribed,
                    custom_handles=custom_handles,
                    custom_tasks=custom_tasks,
                    client_meta=client_meta,
                    **kwargs,
                ),
                queue_message=_queue_indicator_message,
                queue_critical_message=_queue_indicator_critical_message,
                range_service=range_service,
                backfill_coordinator=getattr(
                    indicator_engine,
                    "backfill_coordinator",
                    None,
                ),
                data_revision=script_revision,
                resume_from=msg.get("resumeFrom") or msg.get("resume_from"),
                client_server_epoch=msg.get("serverEpoch") or msg.get("server_epoch"),
                client_correction_revision=(
                    msg.get("correctionRevision")
                    if msg.get("correctionRevision") is not None
                    else msg.get("correction_revision")
                ),
                runtime_service=runtime_service,
                script_correction_state=script_correction_state,
                seed_query_cache=seed_query_cache,
            )
        except Exception as exc:
            had_meta = client_id in client_meta
            await _unsubscribe_indicator_client(
                client_id,
                dm=dm,
                indicator_engine=indicator_engine,
                subscribed=subscribed,
                custom_handles=custom_handles,
                custom_tasks=custom_tasks,
                client_meta=client_meta,
            )
            if not had_meta:
                await _release_indicator_stream(dm, {
                    "exchange": exchange,
                    "market_type": market_type,
                    "symbol": symbol,
                    "interval": interval,
                    "streamConsumerId": stream_consumer_id,
                })
            await send_json(_indicator_stream_failure(
                client_id=client_id,
                requested_interval=requested_interval,
                interval=interval,
                exc=exc,
            ))
        return
    if not indicator_name:
        await send_json(_indicator_subscription_failure(
            client_id=client_id,
            requested_interval=requested_interval,
            interval=interval,
            code="INDICATOR_NAME_REQUIRED",
            message="Builtin indicator name is required.",
            hint="builtin 订阅需要传 name，例如 MA、MACD、RSI。",
        ))
        return
    if indicator_registry.get(indicator_name) is None:
        await send_json(_indicator_subscription_failure(
            client_id=client_id,
            requested_interval=requested_interval,
            interval=interval,
            code="INDICATOR_NOT_FOUND",
            message=f"Unknown builtin indicator: {indicator_name}.",
            hint="请检查指标名称是否存在于 /api/v1/indicators/registry。",
        ))
        return
    seed_limit = builtin_indicator_seed_limit(history_limit, indicator_name, params)

    await _unsubscribe_indicator_client(
        client_id,
        dm=dm,
        indicator_engine=indicator_engine,
        subscribed=subscribed,
        custom_handles=custom_handles,
        custom_tasks=custom_tasks,
        client_meta=client_meta,
    )

    consumer_id = (
        f"ws:indicator:{exchange}:{market_type}:{symbol}:{interval}:"
        f"{client_id}:{id(websocket)}"
    )
    stream_ensured = False
    try:
        await dm.ensure_stream(
            symbol,
            interval,
            exchange=exchange,
            market_type=market_type,
            focus_scope="websocket",
            subscription_tier="indicator",
            consumer_id=consumer_id,
        )
        stream_ensured = True
        range_service = getattr(indicator_engine, "indicator_range_service", None)
        series_meta = {
            "exchange": exchange,
            "market_type": market_type,
            "symbol": symbol,
            "interval": interval,
        }
        seed_cache_key = (exchange, market_type, symbol, interval, seed_limit)
        current_revision = None
        query_bars: list[Any] = []
        seed_attempts = (
            _INDICATOR_SEED_REVISION_ATTEMPTS
            if range_service is not None
            else 1
        )
        for seed_attempt in range(seed_attempts):
            current_revision = (
                range_service.data_revision_for_meta(series_meta)
                if range_service is not None
                else None
            )
            cached_seed = seed_query_cache.get(seed_cache_key)
            cache_age = (
                time.monotonic() - float(cached_seed.get("at", 0))
                if cached_seed is not None
                else float("inf")
            )
            current_correction = (
                str(current_revision.get("correctionRevision", "0"))
                if isinstance(current_revision, dict)
                else "0"
            )
            cached_until = (
                int(cached_seed.get("closedThrough", 0))
                if cached_seed
                else 0
            )
            current_closed = int(
                (current_revision or {}).get("closedThrough") or 0
            )
            queried = not (
                cached_seed is not None
                and cache_age <= max(
                    0.0,
                    float(config.INDICATOR_WS_SEED_CACHE_SECONDS),
                )
                and str(cached_seed.get("correctionRevision", "0"))
                == current_correction
                and current_closed <= cached_until
            )
            if queried:
                query_result = await run_storage(
                    dm.query_latest,
                    symbol,
                    interval,
                    limit=seed_limit + 1,
                    exchange=exchange,
                    market_type=market_type,
                    auto_backfill=False,
                )
            else:
                query_result = cached_seed["result"]
            query_bars = list(query_result.bars or [])

            observed_revision = (
                range_service.data_revision_for_meta(series_meta)
                if range_service is not None
                else current_revision
            )
            confirmed_query_bars = confirmed_indicator_seed_bars(query_bars)[
                -seed_limit:
            ]
            confirmed_query_end = max(
                (int(bar.time) for bar in confirmed_query_bars),
                default=0,
            )
            observed_closed = int(
                (observed_revision or {}).get("closedThrough") or 0
            )
            if (
                _revision_token(observed_revision)
                != _revision_token(current_revision)
                or observed_closed > confirmed_query_end
            ):
                seed_query_cache.pop(seed_cache_key, None)
                if seed_attempt + 1 >= seed_attempts:
                    raise RuntimeError(
                        "Indicator seed state changed repeatedly."
                    )
                continue

            current_revision = observed_revision
            if queried:
                store_indicator_seed_cache(seed_query_cache, seed_cache_key, {
                    "at": time.monotonic(),
                    "result": query_result,
                    "correctionRevision": current_correction,
                    # Do not let a forming tail masquerade as cached closed
                    # coverage.  When that same timestamp later closes, the
                    # revision frontier must force a fresh seed query.
                    "closedThrough": confirmed_query_end,
                })
            break

        seed_bars = confirmed_indicator_seed_bars(query_bars)[-seed_limit:]
        def adopt_subscription(pair):
            subscribed_key, _ = pair
            subscribed[client_id] = subscribed_key
            client_meta[client_id] = {
                "kind": "builtin", "exchange": exchange, "symbol": symbol,
                "interval": interval, "market_type": market_type,
                "name": indicator_name, "params": params,
                "indicatorId": subscribed_key.uid, "streamConsumerId": consumer_id,
                "historyLimit": history_limit, "_seedQueryCache": seed_query_cache,
                "_pendingMessages": asyncio.Queue(maxsize=_INDICATOR_SUBSCRIBE_PENDING_MESSAGES),
                **({"_engineGeneration": indicator_engine.generation}
                   if isinstance(indicator_engine, SerialIndicatorOwner) else {}),
            }

        key, result = await call_engine(
            indicator_engine, "subscribe",
            symbol=symbol,
            interval=interval,
            market_type=market_type,
            indicator_name=indicator_name,
            params=params,
            bars=seed_bars,
            exchange=exchange,
            data_revision=current_revision,
            desired_seed_bars=seed_limit,
            adopt=adopt_subscription,
        )
    except BaseException as exc:
        if stream_ensured:
            client_meta.setdefault(client_id, {
                "exchange": exchange, "market_type": market_type,
                "symbol": symbol, "interval": interval,
                "streamConsumerId": consumer_id,
            })
        await _unsubscribe_indicator_client(
            client_id, dm, indicator_engine, subscribed, custom_handles, custom_tasks, client_meta,
        )
        if not isinstance(exc, Exception):
            raise
        if isinstance(exc, IndicatorInputChanged) and _builtin_seed_attempt + 1 < _INDICATOR_SEED_REVISION_ATTEMPTS:
            seed_query_cache.pop(seed_cache_key, None)
            await _handle_indicator_subscribe(
                websocket=websocket, dm=dm, indicator_engine=indicator_engine,
                subscribed=subscribed, custom_handles=custom_handles, custom_tasks=custom_tasks,
                queue=queue, client_meta=client_meta, seed_query_cache=seed_query_cache,
                send_json=send_json, msg=msg, runtime_service=runtime_service,
                script_correction_state=script_correction_state,
                _builtin_seed_attempt=_builtin_seed_attempt + 1,
            )
            return
        if isinstance(exc, IndicatorInputChanged):
            # A reconnect can reach us while the owned process is still
            # rebuilding. Keep the client in its bounded reconnect protocol;
            # STREAM_UNAVAILABLE would permanently switch it to HTTP fallback.
            _queue_indicator_message(queue, {"type": "resync_required"})
            return
        await send_json(_indicator_stream_failure(
            client_id=client_id,
            requested_interval=requested_interval,
            interval=interval,
            exc=exc,
        ))
        return

    try:
        subscribed_payload = {
            "type": "indicator.subscribed",
            "ok": True,
            "clientId": client_id,
            "indicatorId": key.uid,
            "kind": "builtin",
            "exchange": key.exchange,
            "symbol": symbol,
            "interval": interval,
            "requestedInterval": requested_interval,
            "canonicalInterval": interval,
            "subscriptionStatus": "accepted",
            "realtimeStatus": "live",
            "market_type": market_type,
            "name": indicator_name,
            "seeded": result is not None,
            "seedBars": len(seed_bars),
        }
        range_service = getattr(indicator_engine, "indicator_range_service", None)
        resume_patch = None
        initial_preview = None
        if range_service is not None:
            data_revision = _indicator_subscription_revision(
                range_service,
                client_meta[client_id],
                client_server_epoch=msg.get("serverEpoch") or msg.get("server_epoch"),
                client_correction_revision=(
                    msg.get("correctionRevision")
                    if msg.get("correctionRevision") is not None
                    else msg.get("correction_revision")
                ),
            )
            interval_ms = parse_interval_ms(interval)
            resume_plan = plan_indicator_resume(
                resume_from=msg.get("resumeFrom") or msg.get("resume_from"),
                client_server_epoch=msg.get("serverEpoch") or msg.get("server_epoch"),
                client_correction_revision=(
                    msg.get("correctionRevision")
                    if msg.get("correctionRevision") is not None
                    else msg.get("correction_revision")
                ),
                data_revision=data_revision,
                closed_bar_times=(int(bar.time) for bar in seed_bars),
                max_patch_bars=max(0, int(config.INDICATOR_WS_RESUME_MAX_BARS)),
                interval_seconds=(max(interval_ms // 1000, 1) if interval_ms else None),
            )
            subscribed_payload["dataRevision"] = data_revision
            subscribed_payload["resumeStatus"] = resume_plan.status
            subscribed_payload["resumeReason"] = resume_plan.reason
            if resume_plan.start is not None and resume_plan.end is not None:
                subscribed_payload["resumeRange"] = {
                    "start": resume_plan.start,
                    "end": resume_plan.end,
                }
            if resume_plan.status == "patch" and result is not None:
                snapshot = build_indicator_snapshot_payload(
                    client_id=client_id,
                    indicator_id=key.uid,
                    exchange=key.exchange,
                    symbol=symbol,
                    interval=interval,
                    market_type=market_type,
                    name=indicator_name,
                    params=params,
                    result=result,
                )
                resume_patch = _patch_from_snapshot(
                    snapshot,
                    reason="ws-resume",
                    start_s=int(resume_plan.start),
                    end_s=int(resume_plan.end),
                )
                resume_patch["dataRevision"] = data_revision

        # The seed intentionally excludes the forming bar so its values never
        # become durable history.  Still, a newly opened/reconnected chart should
        # not have to wait for another market tick before its realtime VOL (or
        # other hosted indicator) gets the current point.  Compute this one
        # non-committing preview directly and send it *after* the acknowledgement
        # (and any resume patch) to keep the client-side subscription state ordered.
        forming_bar = next(
            (
                bar
                for bar in reversed(query_bars)
                if not getattr(bar, "is_closed", True)
                and (not seed_bars or int(bar.time) > int(seed_bars[-1].time))
            ),
            None,
        )
        preview_for_key = getattr(indicator_engine, "preview_for_key", None)
        if forming_bar is not None and (callable(preview_for_key) or isinstance(indicator_engine, SerialIndicatorOwner)):
            try:
                preview_values = await call_engine(indicator_engine, "preview_for_key", key, forming_bar,
                    expected_generation=client_meta[client_id].get("_engineGeneration"),
                    input_revision=current_revision)
            except IndicatorInputChanged:
                raise IndicatorInputChanged("Initial preview revision changed")
            if preview_values:
                initial_preview = {
                    "type": "indicator.preview",
                    "clientId": client_id,
                    "indicatorId": key.uid,
                    "exchange": key.exchange,
                    "symbol": symbol,
                    "interval": interval,
                    "market_type": market_type,
                    "barTime": int(forming_bar.time),
                    "timestampMs": int(time.time() * 1000),
                    "values": preview_values,
                    "bar": forming_bar.to_dict(),
                }
        if isinstance(indicator_engine, SerialIndicatorOwner) and client_meta[client_id].get("_engineGeneration") != indicator_engine.generation:
            raise IndicatorInputChanged("Subscription generation changed")
        if range_service is not None and _revision_token(current_revision) != _revision_token(range_service.data_revision_for_meta(series_meta)):
            raise IndicatorInputChanged("Subscription revision changed before acknowledgement")
        await send_json(subscribed_payload)
        if resume_patch is not None:
            await send_json(resume_patch)
        if initial_preview is not None:
            await send_json(initial_preview)
        pending = client_meta[client_id].pop("_pendingMessages", None)
        if pending is not None:
            while not pending.empty():
                _queue_indicator_message(queue, pending.get_nowait())
    except BaseException as exc:
        await _unsubscribe_indicator_client(
            client_id, dm, indicator_engine, subscribed, custom_handles, custom_tasks, client_meta,
        )
        if isinstance(exc, IndicatorInputChanged):
            _queue_indicator_message(queue, {"type": "resync_required"})
            return
        raise


def _indicator_subscription_revision(
    range_service: Any,
    meta: dict[str, Any],
    *,
    client_server_epoch: Any = None,
    client_correction_revision: Any = None,
) -> dict[str, Any]:
    """Return current revision plus changes since the reconnecting client."""
    current = range_service.data_revision_for_meta(meta)
    current_epoch = str(current.get("serverEpoch") or "")
    if client_server_epoch is None or str(client_server_epoch) != current_epoch:
        if client_server_epoch is not None:
            current["historyInvalid"] = True
        return current
    if client_correction_revision is None:
        current["historyInvalid"] = True
        return current
    try:
        since = int(client_correction_revision)
    except (TypeError, ValueError):
        current["historyInvalid"] = True
        return current
    revisions = range_service.revisions.snapshot(
        str(meta.get("symbol") or ""),
        str(meta.get("interval") or ""),
        exchange=str(meta.get("exchange") or "binance"),
        market_type=str(meta.get("market_type") or meta.get("marketType") or "spot"),
        since_correction_revision=since,
    )
    revisions["revisionToken"] = (
        f"{revisions['serverEpoch']}:{revisions['correctionRevision']}"
    )
    return revisions


async def _unsubscribe_indicator_client(
    client_id: str,
    dm,
    indicator_engine,
    subscribed: dict[str, Any],
    custom_handles: dict[str, Any],
    custom_tasks: dict[str, asyncio.Task],
    client_meta: dict[str, dict],
    *,
    originating_task: asyncio.Task | None = None,
) -> None:
    meta = client_meta.get(client_id)
    if not any(client_id in table for table in (subscribed, custom_handles, custom_tasks, client_meta)):
        return
    task = (meta or {}).get("_disposeTask")
    if task is None:
        if meta is not None:
            meta["_disposed"] = True
        task = asyncio.create_task(_dispose_indicator_client(
            client_id, dm, indicator_engine, subscribed, custom_handles, custom_tasks, client_meta,
            originating_task=originating_task,
        ), name="indicator-client-dispose")
        if meta is not None:
            meta["_disposeTask"] = task
    await drain_control_task(task)


async def _dispose_indicator_client(
    client_id, dm, indicator_engine, subscribed, custom_handles, custom_tasks, client_meta,
    *, originating_task: asyncio.Task | None,
) -> None:
    meta = client_meta.get(client_id)
    if meta is not None:
        meta["_disposed"] = True
    key = subscribed.pop(client_id, None)
    if key is not None and indicator_engine is not None:
        try:
            await call_engine(indicator_engine, "unsubscribe", key,
                              expected_generation=(meta or {}).get("_engineGeneration"))
        except Exception:
            # Owner failure already invalidates the generation. External
            # leases and script handles still have to be released.
            logger.exception("Indicator owner release failed")

    raw_handles = custom_handles.pop(client_id, None)
    handles = (
        list(raw_handles)
        if isinstance(raw_handles, (list, tuple, set))
        else ([raw_handles] if raw_handles is not None else [])
    )
    # A recovery callback awaiting this cleanup still has to notify the client.
    unsubscribe_options = {"originating_task": originating_task} if originating_task is not None else {}
    for handle in handles:
        try:
            dm.unsubscribe(handle, **unsubscribe_options)
        except Exception:
            pass

    task = custom_tasks.pop(client_id, None)
    if task is not None:
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass

    meta = client_meta.pop(client_id, None)
    if meta is not None:
        correction_state = meta.pop("_scriptCorrectionState", None)
        if isinstance(correction_state, dict):
            callbacks = correction_state.get("callbacks")
            if isinstance(callbacks, dict):
                callbacks.pop(client_id, None)
                if not callbacks:
                    correction_handle = correction_state.get("handle")
                    if correction_handle is not None:
                        try:
                            dm.unsubscribe(correction_handle, **unsubscribe_options)
                        except Exception:
                            pass
                    correction_state["handle"] = None
                    snapshot_tasks = correction_state.get("snapshot_tasks")
                    if isinstance(snapshot_tasks, dict):
                        for snapshot_task in snapshot_tasks.values():
                            if (
                                isinstance(snapshot_task, asyncio.Task)
                                and not snapshot_task.done()
                            ):
                                snapshot_task.cancel()
                        snapshot_tasks.clear()
        seed_cache = meta.pop("_seedQueryCache", None)
        if isinstance(seed_cache, dict):
            series_identity = (
                str(meta.get("exchange") or "binance").lower().strip(),
                str(meta.get("market_type") or "spot").lower().strip(),
                str(meta.get("symbol") or "").upper().strip(),
                str(meta.get("interval") or "").strip(),
            )
            still_subscribed = any(
                (
                    str(other.get("exchange") or "binance").lower().strip(),
                    str(other.get("market_type") or "spot").lower().strip(),
                    str(other.get("symbol") or "").upper().strip(),
                    str(other.get("interval") or "").strip(),
                ) == series_identity
                for other in client_meta.values()
            )
            if not still_subscribed:
                for cache_key in list(seed_cache):
                    if tuple(cache_key[:4]) == series_identity:
                        seed_cache.pop(cache_key, None)
        replacement_task = custom_tasks.pop(client_id, None)
        if replacement_task is not None and replacement_task is not task:
            replacement_task.cancel()
            try:
                await replacement_task
            except (asyncio.CancelledError, Exception):
                pass
        await _release_indicator_stream(dm, meta)
        release_inputs = meta.pop("_releaseRuntimeInputs", None)
        if release_inputs is not None:
            await release_inputs()


async def _release_indicator_stream(dm, meta: dict) -> None:
    release_stream = getattr(dm, "release_stream", None)
    consumer_id = meta.get("streamConsumerId")
    if not callable(release_stream) or not consumer_id:
        return
    try:
        await release_stream(
            meta["symbol"],
            meta["interval"],
            exchange=meta.get("exchange", "binance"),
            market_type=meta.get("market_type", "spot"),
            focus_scope="websocket",
            subscription_tier="indicator",
            consumer_id=consumer_id,
        )
    except Exception:
        pass


def _queue_indicator_message(queue: asyncio.Queue, msg: dict) -> None:
    if getattr(queue, "_resync_required", False):
        return
    if msg.get("type") == "resync_required":
        queue._resync_required = True
        terminate_queue(queue, msg)
        return
    try:
        queue.put_nowait(msg)
    except asyncio.QueueFull:
        if _is_droppable_indicator_preview(msg):
            _coalesce_indicator_preview(queue, msg)
        else:
            # Evict a replaceable preview before declaring a reliable gap.
            kept = []
            removed = False
            while not queue.empty():
                current = queue.get_nowait()
                if not removed and _is_droppable_indicator_preview(current):
                    removed = True
                else:
                    kept.append(current)
            if removed:
                for current in kept:
                    queue.put_nowait(current)
                queue.put_nowait(msg)
            else:
                queue._resync_required = True
                queue.put_nowait({"type": "resync_required"})


def _is_droppable_indicator_preview(msg: dict) -> bool:
    return bool(
        msg.get("type") == "indicator.preview"
        or (
            msg.get("type") == "indicator.patch"
            and msg.get("reason") == "bar_update"
        )
    )


async def _queue_indicator_critical_message(queue: asyncio.Queue, msg: dict) -> None:
    """Bounded admission; a terminal marker forces canonical reinitialization."""
    _queue_indicator_message(queue, msg)


def _coalesce_indicator_preview(queue: asyncio.Queue, msg: dict) -> None:
    """Replace an older preview for the same client when the WS queue is full."""
    client_id = msg.get("clientId")
    if not client_id:
        return

    kept: list[dict] = []
    removed = False
    while True:
        try:
            item = queue.get_nowait()
        except asyncio.QueueEmpty:
            break
        if (
            not removed
            and _is_droppable_indicator_preview(item)
            and item.get("clientId") == client_id
        ):
            removed = True
            continue
        kept.append(item)

    for item in kept:
        try:
            queue.put_nowait(item)
        except asyncio.QueueFull:
            break

    if removed:
        try:
            queue.put_nowait(msg)
        except asyncio.QueueFull:
            pass
