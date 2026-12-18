"""Replay v3 product routes and its gated internal adapter transport."""

from __future__ import annotations

import ipaddress
from datetime import date

from app.replay.request_contracts import (
    ReplayCanonicalIndicatorPayload,
    ReplayCommandPayload,
    TrainingRunPreparationPayload,
    TrainingRunSetupPayload,
    TrainingRunMarketSelectionPayload,
    TrainingRunMarketTrackPlanPayload,
    ReplayV2CommandPayload,
    ReplayOrderPreviewPayload,
    ReplayOrderCapacityPayload,
    ReplayReviewPayload,
    ReplayDrawingDocumentPayload,
    ReplayReviewMarkerPayload,
    ReplayNotePayload,
    ReplayNoteCapturePayload,
    ReplayReviewControlPayload,
    ReplayPublicTimeBatchPayload,
    ReplayForkPayload,
    ReplaySegmentGcPlanPayload,
    ReplaySegmentGcRunPayload,
    ReplayHistoricalBookGcPlanPayload,
    ReplayHistoricalBookGcRunPayload,
    ReplayAccountHistoryGcPlanPayload,
    ReplayAccountHistoryGcRunPayload,
    ReplayRawTradeRetentionPolicyPayload,
    ReplayRawTradeRetentionPlanPayload,
    ReplayRawTradeRetentionRunPayload,
    ReplayRawTradeRetentionRecoverPayload,
)

from typing import Awaitable, Callable, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response, StreamingResponse
from fastapi.routing import APIRoute

from app.core.config import REPLAY_SETTINGS
from app.core.executors import run_archive
from app.core.operator_origin import is_trusted_operator_origin, origin_from
from app.data_engine.data_manager.replay import optional_replay_service_from_state
from app.replay.constants import (
    REPLAY_PROTOCOL,
    CommandType,
    QualityMode,
)
from app.replay.errors import ReplayDomainError, ReplayErrorCode
from app.replay.import_warmup import warm_replay_imports
from app.replay.models import (
    MAX_COUNTER,
    MAX_TIMESTAMP_MS,
    ReplayCommand,
    validate_identifier,
)
from app.replay.service import ReplayService
from app.replay.training.errors import TrainingRunError
from app.replay.training.commands import ReplayV2Command
from app.replay.training.models import (
    REPLAY_V2_PROTOCOL,
    ReplaySource,
    TrainingCursor,
    TrainingRunCreateRequest,
    TrainingRunMarketSelectionRequest,
    TrainingRunSetupRequest,
)
from app.replay.training.service import TrainingRunService
from app.replay.training.note_view import ReplayNoteView


MAX_REPLAY_REQUEST_BYTES = 64 * 1024
MAX_REPLAY_NOTE_CAPTURE_REQUEST_BYTES = 3 * 1024 * 1024
MAX_REPLAY_DRAWING_REQUEST_BYTES = 2_100_000
MAX_REPLAY_INDICATOR_REQUEST_BYTES = 8_000_000
_MAX_HORIZON_MS = REPLAY_SETTINGS.max_horizon_days * 86_400_000


def replay_error_payload(error: ReplayDomainError) -> dict[str, object]:
    return {
        "protocol": REPLAY_PROTOCOL,
        "error": {
            "code": error.code.value,
            "message": error.message,
            "details": dict(error.details),
        },
    }


def replay_training_unavailable_payload() -> dict[str, object]:
    return {
        "protocol": REPLAY_V2_PROTOCOL,
        "error": {
            "code": "REPLAY_TRAINING_UNAVAILABLE",
            "message": "Replay training runtime is unavailable",
            "details": {},
        },
    }


class ReplayAPIRoute(APIRoute):
    """Keep v1 and v2 validation failures on their respective wire contracts."""

    def get_route_handler(self) -> Callable[[Request], Awaitable[Response]]:
        original = super().get_route_handler()

        async def handler(request: Request) -> Response:
            try:
                if request.method in {"POST", "PUT", "PATCH"}:
                    await enforce_replay_request_limit(request)
                return await original(request)
            except TrainingRunError as exc:
                if _is_adapter_request(request):
                    code = (ReplayErrorCode.SESSION_NOT_FOUND if exc.status_code == 404
                        else ReplayErrorCode.REPLAY_DISABLED if exc.code == "REPLAY_TRAINING_UNAVAILABLE"
                        else ReplayErrorCode.PERSISTENCE_DEGRADED if exc.status_code >= 500
                        else ReplayErrorCode.INVALID_STATE_TRANSITION)
                    return JSONResponse(status_code=exc.status_code, content=replay_error_payload(
                        ReplayDomainError(code, str(exc), details={**exc.details, "reason": exc.code})))
                return JSONResponse(
                    status_code=exc.status_code,
                    content=exc.to_payload(),
                )
            except ReplayDomainError as exc:
                if _is_training_run_request(request):
                    error = TrainingRunError(
                        "TRAINING_RUN_INVALID",
                        "training run request is invalid",
                        status_code=exc.http_status,
                        details={"reason": exc.code.value},
                    )
                    return JSONResponse(
                        status_code=error.status_code,
                        content=error.to_payload(),
                    )
                return JSONResponse(
                    status_code=exc.http_status,
                    content=replay_error_payload(exc),
                )
            except RequestValidationError as exc:
                details = [
                    {
                        "location": [str(value) for value in item.get("loc", ())],
                        "message": str(item.get("msg", "invalid value")),
                        "type": str(item.get("type", "validation_error")),
                    }
                    for item in exc.errors()
                ]
                if _is_training_run_request(request):
                    error = TrainingRunError(
                        "TRAINING_RUN_INVALID",
                        "training run request validation failed",
                        status_code=422,
                        details={"validation": details},
                    )
                    return JSONResponse(
                        status_code=error.status_code,
                        content=error.to_payload(),
                    )
                error = ReplayDomainError(
                    ReplayErrorCode.INVALID_STATE_TRANSITION,
                    "replay request validation failed",
                    details={"validation": details},
                )
                return JSONResponse(
                    status_code=422,
                    content=replay_error_payload(error),
                )
            except (TypeError, ValueError) as exc:
                if _is_training_run_request(request):
                    error = TrainingRunError(
                        "TRAINING_RUN_INVALID",
                        "training run request is invalid",
                        status_code=422,
                        details={"reason": str(exc)},
                    )
                    return JSONResponse(
                        status_code=error.status_code,
                        content=error.to_payload(),
                    )
                error = ReplayDomainError(
                    ReplayErrorCode.INVALID_STATE_TRANSITION,
                    "replay request is invalid",
                    details={"reason": str(exc)},
                )
                return JSONResponse(
                    status_code=422,
                    content=replay_error_payload(error),
                )

        return handler


def _is_training_run_request(request: Request) -> bool:
    return "/replay/runs" in request.url.path and not _is_adapter_request(request)


def _is_adapter_request(request: Request) -> bool:
    # These two internal endpoints retain the v1 adapter snapshot/command
    # protocol. Viewer/history/track endpoints under the same prefix are v3.
    prefix, separator, tail = request.url.path.partition("/replay/runs/session/")
    if not separator:
        return False
    parts = tail.strip("/").split("/")
    return len(parts) == 1 or (len(parts) == 2 and parts[1] == "commands")


router = APIRouter(
    prefix="/replay",
    tags=["replay"],
    route_class=ReplayAPIRoute,
)


async def enforce_replay_request_limit(request: Request) -> None:
    limit_bytes = _replay_request_limit(request)
    _validate_declared_replay_length(request, limit_bytes=limit_bytes)
    cached = getattr(request, "_body", None)
    if cached is not None:
        if len(cached) > limit_bytes:
            raise _request_too_large(limit_bytes=limit_bytes)
        return
    chunks: list[bytes] = []
    received = 0
    async for chunk in request.stream():
        received += len(chunk)
        if received > limit_bytes:
            raise _request_too_large(limit_bytes=limit_bytes)
        chunks.append(chunk)
    request._body = b"".join(chunks)


def _replay_request_limit(request: Request) -> int:
    if (request.method == "POST" and "/replay/runs/session/" in request.url.path
            and request.url.path.endswith("/indicator-compute")):
        return MAX_REPLAY_INDICATOR_REQUEST_BYTES
    if (
        request.method == "POST"
        and request.url.path.endswith("/drawings")
        and "/replay/runs/" in request.url.path
    ):
        return MAX_REPLAY_DRAWING_REQUEST_BYTES
    if request.method == "POST" and "/replay/runs/" in request.url.path and request.url.path.endswith("/note-captures"):
        return MAX_REPLAY_NOTE_CAPTURE_REQUEST_BYTES
    return MAX_REPLAY_REQUEST_BYTES


def _validate_declared_replay_length(
    request: Request,
    *,
    limit_bytes: int,
) -> None:
    raw_length = request.headers.get("content-length")
    if raw_length is None:
        return
    try:
        length = int(raw_length)
    except ValueError as exc:
        raise ReplayDomainError(
            ReplayErrorCode.SCAN_LIMIT_EXCEEDED,
            "replay request Content-Length is invalid",
        ) from exc
    if length < 0 or length > limit_bytes:
        raise _request_too_large(limit_bytes=limit_bytes)


def _request_too_large(*, limit_bytes: int) -> ReplayDomainError:
    return ReplayDomainError(
        ReplayErrorCode.SCAN_LIMIT_EXCEEDED,
        "replay request body exceeds the bounded size limit",
        details={"limit_bytes": limit_bytes},
    )


def replay_service_from_state(state: object) -> ReplayService:
    service = optional_replay_service_from_state(state)
    if service is None:
        raise ReplayDomainError(
            ReplayErrorCode.REPLAY_DISABLED,
            "K-line replay is disabled",
        )
    return service


def _service(request: Request) -> ReplayService:
    return replay_service_from_state(request.app.state)


def _session_id(value: str) -> str:
    try:
        return validate_identifier(value, field_name="session_id")
    except (TypeError, ValueError) as exc:
        raise ReplayDomainError(
            ReplayErrorCode.SESSION_NOT_FOUND,
            "replay session does not exist",
        ) from exc


async def _owned_adapter_session_id(request: Request, value: str) -> str:
    session_id = _session_id(value)
    await _training_service(request).store.run_id_for_session(session_id)
    return session_id


@router.get("/capabilities")
async def replay_capabilities(request: Request) -> dict[str, object]:
    service = optional_replay_service_from_state(request.app.state)
    if service is not None:
        return await run_archive(service.capabilities)
    return {
        "protocol": REPLAY_PROTOCOL,
        "enabled": False,
        "available": False,
        "reason": ReplayErrorCode.REPLAY_DISABLED.value,
        "sources": {
            "bar": {"enabled": False, "reason": "REPLAY_DISABLED"},
            "agg_trade": {"enabled": False, "reason": "REPLAY_DISABLED"},
        },
        "execution_models": [],
        "limits": {
            "max_active_sessions": REPLAY_SETTINGS.max_active_sessions,
            "max_warmup_bars": REPLAY_SETTINGS.max_warmup_bars,
            "max_bar_dataset_rows": REPLAY_SETTINGS.max_bar_dataset_rows,
            "max_horizon_days": REPLAY_SETTINGS.max_horizon_days,
            "event_buffer_size": REPLAY_SETTINGS.event_buffer_size,
            "subscriber_queue": REPLAY_SETTINGS.event_subscriber_queue,
        },
        "persistence": {
            "opened": False,
            "schema_version": None,
            "degraded": False,
            "degraded_reason": None,
        },
    }


def _training_service(request: Request) -> TrainingRunService:
    replay_service = optional_replay_service_from_state(request.app.state)
    training = getattr(replay_service, "training", None)
    if training is not None:
        return training
    raise TrainingRunError(
        "REPLAY_TRAINING_UNAVAILABLE",
        "Replay training runtime is unavailable",
        status_code=503,
    )


@router.get("/runs")
async def list_replay_v2_runs(
    request: Request,
    limit: int = Query(default=50, ge=1, le=100),
    cursor: str | None = Query(default=None, min_length=1, max_length=1024),
    state: str | None = Query(default=None, min_length=1, max_length=32),
    source_kind: str | None = Query(default=None, min_length=1, max_length=32),
    compatibility: str | None = Query(default=None, min_length=1, max_length=32),
) -> dict[str, object]:
    return await _training_service(request).list_runs(
        limit=limit,
        cursor=cursor,
        state=state,
        source_kind=source_kind,
        compatibility=compatibility,
    )


@router.post(
    "/runs",
    status_code=201,
    dependencies=[Depends(_training_service), Depends(enforce_replay_request_limit)],
)
async def create_replay_v2_run(
    request: Request,
    payload: TrainingRunSetupPayload,
) -> dict[str, object]:
    create_request = TrainingRunSetupRequest.from_dict(
        payload.model_dump(mode="json")
    )
    return await _training_service(request).create_empty_run(create_request)


@router.post(
    "/runs/{run_id}/markets",
    status_code=201,
    dependencies=[Depends(_training_service), Depends(enforce_replay_request_limit)],
)
async def select_initial_replay_v2_market(
    run_id: str,
    request: Request,
    payload: TrainingRunMarketSelectionPayload,
) -> dict[str, object]:
    selection = TrainingRunMarketSelectionRequest.from_dict(
        payload.model_dump(mode="json")
    )
    return await _training_service(request).select_initial_market(
        run_id,
        selection,
    )


@router.get("/runs/{run_id}/market-catalog")
async def replay_v2_run_market_catalog(
    run_id: str,
    request: Request,
) -> dict[str, object]:
    catalog = await _training_service(request).market_catalog(run_id)
    warm_replay_imports()
    return catalog


@router.post(
    "/runs/{run_id}/markets/plan",
    dependencies=[Depends(_training_service), Depends(enforce_replay_request_limit)],
)
async def plan_initial_replay_v2_market(
    run_id: str,
    request: Request,
    payload: TrainingRunMarketSelectionPayload,
) -> dict[str, object]:
    selection = TrainingRunMarketSelectionRequest.from_dict(
        payload.model_dump(mode="json")
    )
    return await _training_service(request).initial_market_plan(run_id, selection)


@router.post(
    "/runs/data-segments/plan",
    dependencies=[Depends(_training_service), Depends(enforce_replay_request_limit)],
)
async def plan_replay_v2_data_segment(
    request: Request,
    payload: TrainingRunPreparationPayload,
) -> dict[str, object]:
    create_request = TrainingRunCreateRequest.from_dict(
        payload.model_dump(mode="json")
    )
    return await _training_service(request).segment_plan(create_request)


@router.get("/runs/data-segments")
async def list_replay_v2_data_segments(request: Request) -> dict[str, object]:
    return await _training_service(request).list_data_segments()


@router.get("/runs/preparations/{preparation_id}")
async def get_replay_v2_selection_preparation(
    request: Request,
    preparation_id: str,
) -> dict[str, object]:
    return await _training_service(request).get_selection_preparation(
        preparation_id
    )


@router.post(
    "/runs/preparations/{preparation_id}/retry",
    status_code=201,
    dependencies=[Depends(_training_service), Depends(enforce_replay_request_limit)],
)
async def retry_replay_v2_selection_preparation(
    request: Request,
    preparation_id: str,
) -> dict[str, object]:
    return await _training_service(request).retry_selection_preparation(
        preparation_id
    )


@router.get("/runs/historical-books")
async def list_replay_v2_historical_books(request: Request) -> dict[str, object]:
    return await _training_service(request).list_historical_book_archives()


@router.get("/runs/account-history")
async def list_replay_v2_account_history(request: Request) -> dict[str, object]:
    return await _training_service(request).list_account_history_archives()


@router.get("/runs/storage")
async def replay_v2_storage_inventory(request: Request) -> dict[str, object]:
    return await _training_service(request).storage_inventory()

@router.get("/runs/storage/raw-trades/preview")
async def replay_v2_raw_trade_retention_preview(
    request: Request, limit: int = Query(default=100, ge=1, le=200),
) -> dict[str, object]:
    return await _training_service(request).raw_trade_retention_preview(limit=limit)


@router.get("/runs/storage/raw-trades/recheck")
async def replay_v2_raw_trade_retention_recheck(
    request: Request,
    day_id: str = Query(pattern=r"^sha256:[0-9a-f]{64}$", min_length=71, max_length=71),
    limit: int = Query(default=100, ge=1, le=200),
) -> dict[str, object]:
    return await _training_service(request).raw_trade_retention_recheck(day_id=day_id, limit=limit)


def _is_loopback_address(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _require_retention_operator(request: Request) -> None:
    peer = request.client.host if request.client else ""
    host = request.url.hostname or ""
    origin = origin_from(request.headers)
    if (not _is_loopback_address(peer)
            or (host != "localhost" and not _is_loopback_address(host))
            or (origin is not None and not is_trusted_operator_origin(origin))):
        raise TrainingRunError(
            "RETENTION_OPERATOR_REQUIRED", "raw trade retention requires a local operator", status_code=403,
        )


@router.put(
    "/runs/storage/raw-trades/policy",
    dependencies=[Depends(_require_retention_operator), Depends(_training_service), Depends(enforce_replay_request_limit)],
)
async def set_replay_v2_raw_trade_retention_policy(
    request: Request, payload: ReplayRawTradeRetentionPolicyPayload,
) -> dict[str, object]:
    return await _training_service(request).set_raw_trade_retention_policy(**payload.model_dump(mode="json"))


@router.post(
    "/runs/storage/raw-trades/plan",
    dependencies=[Depends(_require_retention_operator), Depends(_training_service), Depends(enforce_replay_request_limit)],
)
async def plan_replay_v2_raw_trade_retention(
    request: Request, payload: ReplayRawTradeRetentionPlanPayload,
) -> dict[str, object]:
    return await _training_service(request).plan_raw_trade_retention(**payload.model_dump(mode="json"))


@router.post(
    "/runs/storage/raw-trades/run",
    dependencies=[Depends(_require_retention_operator), Depends(_training_service), Depends(enforce_replay_request_limit)],
)
async def execute_replay_v2_raw_trade_retention(
    request: Request, payload: ReplayRawTradeRetentionRunPayload,
) -> dict[str, object]:
    return await _training_service(request).execute_raw_trade_retention(**payload.model_dump(mode="json"))


@router.get(
    "/runs/storage/raw-trades/day",
    dependencies=[Depends(_require_retention_operator), Depends(_training_service)],
)
async def inspect_replay_v2_raw_trade_retention(
    request: Request, day: date, symbol: str = Query(pattern=r"^[A-Z0-9]{1,64}$"),
) -> dict[str, object]:
    return await _training_service(request).inspect_raw_trade_retention(symbol=symbol, day=day.isoformat())


@router.post(
    "/runs/storage/raw-trades/recover",
    dependencies=[Depends(_require_retention_operator), Depends(_training_service), Depends(enforce_replay_request_limit)],
)
async def recover_replay_v2_raw_trade_retention(
    request: Request, payload: ReplayRawTradeRetentionRecoverPayload,
) -> dict[str, object]:
    return await _training_service(request).recover_raw_trade_retention(**payload.model_dump(mode="json"))


@router.post("/runs/{run_id}/account-audit")
async def audit_replay_v2_account(
    run_id: str,
    request: Request,
) -> dict[str, object]:
    return await _training_service(request).audit_account(run_id)


@router.post(
    "/runs/historical-books/gc/dry-run",
    dependencies=[Depends(_training_service), Depends(enforce_replay_request_limit)],
)
async def dry_run_replay_v2_historical_book_gc(
    request: Request,
    payload: ReplayHistoricalBookGcPlanPayload,
) -> dict[str, object]:
    return await _training_service(request).historical_book_gc_plan(
        target_reclaim_bytes=payload.target_reclaim_bytes,
        max_archives=payload.max_archives,
    )


@router.post(
    "/runs/historical-books/gc/run",
    dependencies=[Depends(_training_service), Depends(enforce_replay_request_limit)],
)
async def run_replay_v2_historical_book_gc(
    request: Request,
    payload: ReplayHistoricalBookGcRunPayload,
) -> dict[str, object]:
    return await _training_service(request).historical_book_gc_run(
        plan_hash=payload.plan_hash,
        target_reclaim_bytes=payload.target_reclaim_bytes,
        max_archives=payload.max_archives,
    )


@router.post(
    "/runs/historical-books/{archive_id}/rehydrate",
    dependencies=[Depends(_training_service), Depends(enforce_replay_request_limit)],
)
async def rehydrate_replay_v2_historical_book(
    request: Request,
    archive_id: str,
) -> dict[str, object]:
    return await _training_service(request).rehydrate_historical_book_archive(
        archive_id
    )


@router.post(
    "/runs/account-history/gc/dry-run",
    dependencies=[Depends(_training_service), Depends(enforce_replay_request_limit)],
)
async def dry_run_replay_v2_account_history_gc(
    request: Request,
    payload: ReplayAccountHistoryGcPlanPayload,
) -> dict[str, object]:
    return await _training_service(request).account_history_gc_plan(
        target_reclaim_bytes=payload.target_reclaim_bytes,
        max_archives=payload.max_archives,
    )


@router.post(
    "/runs/account-history/gc/run",
    dependencies=[Depends(_training_service), Depends(enforce_replay_request_limit)],
)
async def run_replay_v2_account_history_gc(
    request: Request,
    payload: ReplayAccountHistoryGcRunPayload,
) -> dict[str, object]:
    return await _training_service(request).account_history_gc_run(
        plan_hash=payload.plan_hash,
        target_reclaim_bytes=payload.target_reclaim_bytes,
        max_archives=payload.max_archives,
    )


@router.post(
    "/runs/account-history/{archive_id}/rehydrate",
    dependencies=[Depends(_training_service), Depends(enforce_replay_request_limit)],
)
async def rehydrate_replay_v2_account_history(
    request: Request,
    archive_id: str,
) -> dict[str, object]:
    return await _training_service(request).rehydrate_account_history_archive(
        archive_id
    )


@router.post(
    "/runs/data-segments/gc/dry-run",
    dependencies=[Depends(_training_service), Depends(enforce_replay_request_limit)],
)
async def dry_run_replay_v2_data_segment_gc(
    request: Request,
    payload: ReplaySegmentGcPlanPayload,
) -> dict[str, object]:
    return await _training_service(request).data_segment_gc_plan(
        target_reclaim_bytes=payload.target_reclaim_bytes,
        max_segments=payload.max_segments,
    )


@router.post(
    "/runs/data-segments/gc/run",
    dependencies=[Depends(_training_service), Depends(enforce_replay_request_limit)],
)
async def run_replay_v2_data_segment_gc(
    request: Request,
    payload: ReplaySegmentGcRunPayload,
) -> dict[str, object]:
    return await _training_service(request).data_segment_gc_run(
        plan_hash=payload.plan_hash,
        target_reclaim_bytes=payload.target_reclaim_bytes,
        max_segments=payload.max_segments,
    )


@router.get("/runs/data-segments/jobs/{job_id}")
async def get_replay_v2_data_segment_job(
    request: Request,
    job_id: str,
) -> dict[str, object]:
    normalized = validate_identifier(job_id, field_name="job_id")
    return await _training_service(request).segments.get_prepare_job(normalized)


@router.post(
    "/runs/data-segments/jobs/{job_id}/cancel",
    dependencies=[Depends(_training_service), Depends(enforce_replay_request_limit)],
)
async def cancel_replay_v2_data_segment_job(
    request: Request,
    job_id: str,
) -> dict[str, object]:
    normalized = validate_identifier(job_id, field_name="job_id")
    return await _training_service(request).segments.cancel_prepare(normalized)


@router.post(
    "/runs/data-segments/{segment_id}/rehydrate",
    dependencies=[Depends(_training_service), Depends(enforce_replay_request_limit)],
)
async def rehydrate_replay_v2_data_segment(
    request: Request,
    segment_id: str,
) -> dict[str, object]:
    normalized = validate_identifier(segment_id, field_name="segment_id")
    return await _training_service(request).segments.rehydrate(normalized)


_RUN_ROUTE_TRADING_COMMANDS = frozenset(
    {
        CommandType.PLACE_ORDER,
        CommandType.REPLACE_ORDER,
        CommandType.CANCEL_ORDER,
        CommandType.CANCEL_ORDERS,
        CommandType.CLOSE_POSITION,
        CommandType.EXECUTE_POSITION_INTENT,
        CommandType.SET_POSITION_PROTECTION,
        CommandType.SET_POSITION_LEVERAGE,
    }
)


@router.post(
    "/runs/session/{session_id}/commands",
    dependencies=[Depends(_training_service), Depends(enforce_replay_request_limit)],
)
async def command_replay_adapter_session(
    request: Request,
    session_id: str,
    payload: ReplayCommandPayload,
) -> dict[str, object]:
    owned_session_id = await _owned_adapter_session_id(request, session_id)
    command = ReplayCommand.from_dict(payload.model_dump(mode="json"))
    if command.type in _RUN_ROUTE_TRADING_COMMANDS:
        # The run command route owns the shared account and the run leverage;
        # sending orders straight to the adapter would skip both.
        raise TrainingRunError(
            "REPLAY_CONTROL_INVALID",
            "orders and positions of a training run go through its run command route",
            status_code=409,
            details={"command": command.type.value},
        )
    return await _service(request).command(owned_session_id, command)


@router.get(
    "/runs/session/{session_id}",
    dependencies=[Depends(_training_service)],
)
async def get_replay_adapter_session(
    request: Request,
    session_id: str,
) -> dict[str, object]:
    owned_session_id = await _owned_adapter_session_id(request, session_id)
    return await _service(request).get_session(owned_session_id)


@router.post(
    "/runs/{run_id}/return-to-hub",
    dependencies=[Depends(_training_service), Depends(enforce_replay_request_limit)],
)
async def return_replay_v2_run_to_hub(
    request: Request,
    run_id: str,
) -> dict[str, object]:
    result = await _training_service(request).return_to_hub(run_id)
    # Multi-track checkpoint contents are internal persistence data. The public
    # acknowledgement has the same strict contract for one or many markets.
    return {key: result[key] for key in (
        "protocol", "run_id", "state", "checkpointed", "released"
    )}


@router.get("/runs/session/{session_id}/history")
async def replay_v2_training_history(
    request: Request,
    session_id: str,
    track_id: str = Query(min_length=1, max_length=128),
    before_ms: int = Query(ge=0, le=MAX_TIMESTAMP_MS),
    revealed_boundary_ms: int = Query(ge=0, le=MAX_TIMESTAMP_MS),
    limit: int = Query(default=500, ge=1, le=1_000),
    data_epoch: str = Query(min_length=71, max_length=71),
    history_epoch: str | None = Query(default=None, min_length=71, max_length=71),
    display_interval: str | None = Query(default=None, min_length=1, max_length=32),
) -> dict[str, object]:
    return await _training_service(request).history_page(
        session_id,
        track_id=track_id,
        before_ms=before_ms,
        revealed_boundary_ms=revealed_boundary_ms,
        limit=limit,
        data_epoch=data_epoch,
        history_epoch=history_epoch,
        display_interval=display_interval,
    )


@router.post("/runs/session/{session_id}/indicator-compute")
async def replay_v2_canonical_indicator_compute(
    request: Request, session_id: str, payload: ReplayCanonicalIndicatorPayload,
) -> dict[str, object]:
    from app.replay.training.indicator_http import compute_for_observer
    return await compute_for_observer(request,
        _training_service(request).canonical_indicator_compute(session_id, **payload.model_dump()))


@router.get("/runs/session/{session_id}/display-projection")
async def replay_v2_training_display_projection(
    request: Request,
    session_id: str,
    track_id: str = Query(min_length=1, max_length=128),
    revealed_boundary_ms: int = Query(ge=0, le=MAX_TIMESTAMP_MS),
    limit: int = Query(default=1_000, ge=1, le=1_000),
    data_epoch: str = Query(min_length=71, max_length=71),
    display_interval: str = Query(min_length=1, max_length=32),
) -> dict[str, object]:
    return await _training_service(request).display_projection(
        session_id,
        track_id=track_id,
        revealed_boundary_ms=revealed_boundary_ms,
        limit=limit,
        data_epoch=data_epoch,
        display_interval=display_interval,
    )


@router.get("/runs/session/{session_id}/tape-projection")
async def replay_v2_tape_projection(
    request: Request, session_id: str,
    track_id: str = Query(min_length=1, max_length=128),
    revealed_boundary_ms: int = Query(ge=0, le=MAX_TIMESTAMP_MS),
    source_sequence: int = Query(ge=0),
    limit: int = Query(default=500, ge=1, le=500),
    data_epoch: str = Query(min_length=71, max_length=71),
    display_interval: str = Query(min_length=1, max_length=32),
    before_ms: int | None = Query(default=None, ge=0, le=MAX_TIMESTAMP_MS),
    history_epoch: str | None = Query(default=None, min_length=71, max_length=71),
) -> dict[str, object]:
    from app.replay.training.indicator_http import compute_for_observer
    return await compute_for_observer(request, _training_service(request).tape_projection(
        session_id, track_id=track_id, revealed_boundary_ms=revealed_boundary_ms,
        source_sequence=source_sequence, limit=limit, data_epoch=data_epoch,
        display_interval=display_interval, before_ms=before_ms, history_epoch=history_epoch))


@router.get("/runs/session/{session_id}/viewer")
async def replay_v2_training_viewer_by_session(
    request: Request,
    session_id: str,
) -> dict[str, object]:
    viewer = await _training_service(request).get_viewer_state_by_session(session_id)
    return {"protocol": REPLAY_V2_PROTOCOL, "viewer_state": viewer}


@router.get("/runs/session/{session_id}/tracks")
async def replay_v2_training_tracks_by_session(
    request: Request,
    session_id: str,
) -> dict[str, object]:
    return await _training_service(request).get_market_tracks_by_session(session_id)


@router.get("/runs/{run_id}/viewer")
async def replay_v2_training_viewer(
    request: Request,
    run_id: str,
) -> dict[str, object]:
    viewer = await _training_service(request).get_viewer_state(run_id)
    return {"protocol": REPLAY_V2_PROTOCOL, "viewer_state": viewer}


@router.get("/runs/{run_id}/data-segments")
async def replay_v2_training_data_segments(
    request: Request,
    run_id: str,
) -> dict[str, object]:
    return await _training_service(request).list_data_segments(run_id=run_id)


@router.post(
    "/runs/{run_id}/historical-book/resync",
    dependencies=[Depends(_training_service), Depends(enforce_replay_request_limit)],
)
async def resync_replay_v2_historical_book(
    request: Request,
    run_id: str,
) -> dict[str, object]:
    return await _training_service(request).resync_historical_book(run_id)


@router.get("/runs/{run_id}/tracks")
async def replay_v2_training_tracks(
    request: Request,
    run_id: str,
) -> dict[str, object]:
    return await _training_service(request).get_market_tracks(run_id)


@router.post(
    "/runs/{run_id}/tracks/plan",
    dependencies=[Depends(_training_service), Depends(enforce_replay_request_limit)],
)
async def plan_replay_v2_training_track(
    request: Request,
    run_id: str,
    payload: TrainingRunMarketTrackPlanPayload,
) -> dict[str, object]:
    return await _training_service(request).market_track_plan(
        run_id,
        exchange=payload.exchange,
        market_type=payload.market_type,
        symbol=payload.symbol,
        subscription_tier=payload.subscription_tier,
    )


@router.get("/runs/{run_id}/fast-forward-plan")
async def replay_v2_fast_forward_plan(
    request: Request,
    run_id: str,
    target_virtual_time_ms: int = Query(ge=0, le=MAX_TIMESTAMP_MS),
) -> dict[str, object]:
    return await _training_service(request).get_fast_forward_plan(
        run_id,
        target_virtual_time_ms=target_virtual_time_ms,
    )


@router.get("/runs/{run_id}/fast-forward-summaries")
async def replay_v2_fast_forward_summary_status(
    request: Request,
    run_id: str,
) -> dict[str, object]:
    return await _training_service(request).get_period_summary_status(run_id)


@router.post(
    "/runs/{run_id}/fast-forward-summaries/prepare",
    dependencies=[Depends(_training_service), Depends(enforce_replay_request_limit)],
)
async def prepare_replay_v2_fast_forward_summaries(
    request: Request,
    run_id: str,
) -> dict[str, object]:
    return await _training_service(request).prepare_period_summaries(run_id)


@router.get("/runs/{run_id}/trade-flow")
async def replay_v2_trade_flow_page(
    request: Request,
    run_id: str,
    track_id: str | None = Query(default=None, min_length=1, max_length=128),
    after_sequence: int | None = Query(default=None, ge=0, le=MAX_COUNTER),
    limit: int = Query(default=200, ge=1, le=1_000),
) -> dict[str, object]:
    # The panel aborts a page it no longer needs. Stop it here as well so a
    # queued read does not wait for, and then occupy, a busy actor.
    from app.replay.training.indicator_http import compute_for_observer
    return await compute_for_observer(request, _training_service(request).trade_flow_page(
        run_id,
        track_id=track_id,
        after_sequence=after_sequence,
        limit=limit,
    ))


@router.get("/runs/{run_id}/advances/{command_id}")
async def replay_v2_advance_progress(
    request: Request,
    run_id: str,
    command_id: str,
) -> dict[str, object]:
    return await _training_service(request).get_advance_progress(run_id, command_id)


@router.post(
    "/runs/{run_id}/commands",
    dependencies=[Depends(_training_service), Depends(enforce_replay_request_limit)],
)
async def command_replay_v2_run(
    request: Request,
    run_id: str,
    payload: ReplayV2CommandPayload,
    response: Response,
    include_display_tail: bool = Query(default=False),
) -> dict[str, object]:
    command = ReplayV2Command.from_dict(payload.model_dump(mode="json"))
    training = _training_service(request)
    timings: dict[str, float] = {}
    result = await training.command(
        run_id, command, include_display_tail=include_display_tail, timings=timings
    )
    response.headers["Server-Timing"] = ", ".join(
        f"replay_{stage};dur={duration:.3f}" for stage, duration in timings.items()
    )
    return training.project_public_command_result(result)


@router.post(
    "/runs/{run_id}/order-preview",
    dependencies=[Depends(_training_service), Depends(enforce_replay_request_limit)],
)
async def preview_replay_v2_order(
    request: Request,
    run_id: str,
    payload: ReplayOrderPreviewPayload,
) -> dict[str, object]:
    return await _training_service(request).preview_order(
        run_id,
        expected_revision=payload.expected_revision,
        expected_cursor=TrainingCursor.from_dict(
            payload.expected_cursor.model_dump(mode="json")
        ),
        position_intent=payload.position_intent,
        order=payload.order.model_dump(mode="json"),
        trade_plan=(
            None
            if payload.trade_plan is None
            else payload.trade_plan.model_dump(mode="json")
        ),
    )


@router.post(
    "/runs/{run_id}/order-capacity",
    dependencies=[Depends(_training_service), Depends(enforce_replay_request_limit)],
)
async def replay_v2_order_capacity(
    request: Request,
    run_id: str,
    payload: ReplayOrderCapacityPayload,
) -> dict[str, object]:
    return await _training_service(request).order_capacity(
        run_id,
        expected_revision=payload.expected_revision,
        expected_cursor=TrainingCursor.from_dict(
            payload.expected_cursor.model_dump(mode="json")
        ),
        position_intent=payload.position_intent,
        context=payload.context.model_dump(mode="json"),
    )


@router.get("/runs/{run_id}/account-records")
async def replay_v2_account_record_page(
    request: Request,
    run_id: str,
    record_type: Literal["ORDERS", "FILLS", "LEDGER"] = Query(),
    order_scope: Literal["ACTIVE", "HISTORY", "ALL"] = Query(default="ALL"),
    track_id: str | None = Query(default=None, min_length=1, max_length=128),
    cursor: str | None = Query(default=None, min_length=1, max_length=2_048),
    limit: int = Query(default=50, ge=1, le=200),
) -> dict[str, object]:
    return await _training_service(request).account_record_page(
        run_id,
        record_type=record_type,
        order_scope=order_scope,
        track_id=track_id,
        cursor=cursor,
        limit=limit,
    )


@router.get("/runs/{run_id}/integrity")
async def replay_v2_training_integrity(
    request: Request,
    run_id: str,
) -> dict[str, object]:
    return await _training_service(request).integrity(run_id)


@router.post(
    "/runs/{run_id}/public-times",
    dependencies=[Depends(_training_service), Depends(enforce_replay_request_limit)],
)
async def replay_v2_training_public_times(
    request: Request,
    run_id: str,
    payload: ReplayPublicTimeBatchPayload,
) -> dict[str, object]:
    return await _training_service(request).public_times(
        run_id,
        timeline_ms=tuple(payload.timeline_ms),
    )


@router.get("/runs/{run_id}/equity")
async def replay_v2_training_equity(
    request: Request,
    run_id: str,
    resolution: str = Query(default="AUTO", min_length=1, max_length=16),
    limit: int = Query(default=1_000, ge=1, le=5_000),
) -> dict[str, object]:
    return await _training_service(request).equity(
        run_id,
        resolution=resolution,
        limit=limit,
    )


@router.get("/runs/{run_id}/portfolio-equity", dependencies=[Depends(enforce_replay_request_limit)])
async def replay_portfolio_equity(request: Request, run_id: str, limit: int = Query(default=1000, ge=1, le=5000)):
    from app.replay.training.portfolio_history import capture, curve
    owner = _training_service(request)
    snapshot = await capture(owner, run_id)
    return await owner.store.base_store.run_worker("portfolio_curve", curve, snapshot,
        input_root=owner.hedge_inputs.root, limit=limit)


@router.get("/runs/{run_id}/portfolio-equity/export", dependencies=[Depends(enforce_replay_request_limit)])
async def export_replay_portfolio_equity(request: Request, run_id: str):
    from app.replay.training.portfolio_history import capture, export_chunks
    owner = _training_service(request)
    snapshot = await capture(owner, run_id)
    return StreamingResponse(export_chunks(snapshot, input_root=owner.hedge_inputs.root),
        media_type="application/x-ndjson",
        headers={"Content-Disposition": 'attachment; filename="portfolio-curve.ndjson"'})


@router.get("/runs/{run_id}/rules")
async def replay_v2_training_rules(
    request: Request,
    run_id: str,
) -> dict[str, object]:
    return await _training_service(request).rules(run_id)


@router.get("/runs/{run_id}/drawings/current")
async def replay_v2_training_current_drawing_document(
    request: Request,
    run_id: str,
) -> dict[str, object]:
    return await _training_service(request).current_drawing_document(run_id)


@router.post(
    "/runs/{run_id}/drawings",
    dependencies=[Depends(_training_service), Depends(enforce_replay_request_limit)],
)
async def replay_v2_training_drawing_document(
    request: Request,
    run_id: str,
    payload: ReplayDrawingDocumentPayload,
) -> dict[str, object]:
    return await _training_service(request).record_drawing_document(
        run_id,
        command_id=payload.command_id,
        document_hash=payload.document_hash,
        document=payload.document,
        entity_count=payload.entity_count,
    )


@router.post(
    "/runs/{run_id}/markers",
    dependencies=[Depends(_training_service), Depends(enforce_replay_request_limit)],
)
async def replay_v2_training_review_marker(
    request: Request,
    run_id: str,
    payload: ReplayReviewMarkerPayload,
) -> dict[str, object]:
    return await _training_service(request).record_review_marker(
        run_id,
        command_id=payload.command_id,
        text=payload.text,
    )


@router.get("/runs/{run_id}/journal")
async def replay_v2_training_journal(
    request: Request,
    run_id: str,
) -> dict[str, object]:
    return await _training_service(request).journal(run_id)


def _replay_note_view(
    training_view: bool = False,
    review_id: str | None = Query(default=None, min_length=1, max_length=128),
    review_revision: int | None = Query(default=None, ge=1, le=MAX_TIMESTAMP_MS),
) -> ReplayNoteView:
    if (review_id is None) != (review_revision is None) or (training_view and review_id is not None):
        raise HTTPException(status_code=422, detail="Select training or a complete Review cursor")
    return ReplayNoteView(training_view, review_id, review_revision)


@router.get("/runs/{run_id}/tracks/{track_id}/notes")
async def replay_v2_training_notes(request: Request, run_id: str, track_id: str,
                                   at_time_ms: int | None = Query(default=None, ge=0, le=MAX_TIMESTAMP_MS),
                                   view: ReplayNoteView = Depends(_replay_note_view)) -> dict[str, object]:
    return await _training_service(request).notes(run_id, track_id, at_time_ms=at_time_ms, view=view)


@router.post("/runs/{run_id}/tracks/{track_id}/note-captures",
             dependencies=[Depends(_training_service), Depends(enforce_replay_request_limit)])
async def replay_v2_note_capture_save(request: Request, run_id: str, track_id: str,
        payload: ReplayNoteCapturePayload,
        view: ReplayNoteView = Depends(_replay_note_view)) -> Response:
    value = await _training_service(request).save_note_capture(run_id, track_id,
        capture_id=payload.id, image=payload.image, context=payload.context.model_dump(),
        captured_context=payload.capturedContext.model_dump(), chart=payload.chart.model_dump(), view=view)
    return JSONResponse(value, headers={"Cache-Control": "no-store"})


@router.get("/runs/{run_id}/tracks/{track_id}/note-captures")
async def replay_v2_note_capture_list(request: Request, run_id: str, track_id: str,
        capture_id: str | None = Query(default=None, min_length=1, max_length=128),
        view: ReplayNoteView = Depends(_replay_note_view)) -> Response:
    value = await _training_service(request).note_captures(run_id, track_id, capture_id=capture_id, view=view)
    return JSONResponse(value, headers={"Cache-Control": "no-store"})


@router.get("/runs/{run_id}/tracks/{track_id}/notes/{note_id}/versions/{revision}/screenshots/{capture_id}")
async def replay_v2_note_capture_image(request: Request, run_id: str, track_id: str, note_id: str,
        revision: int, capture_id: str,
        view: ReplayNoteView = Depends(_replay_note_view)) -> Response:
    value = await _training_service(request).note_capture_image(run_id, track_id, note_id, revision, capture_id, view=view)
    return JSONResponse(value, headers={"Cache-Control": "no-store"})


@router.get("/runs/{run_id}/tracks/{track_id}/notes/link-options")
async def replay_v2_training_note_link_options(request: Request, run_id: str, track_id: str,
        kind: Literal["FILL", "TRADE"] = Query(),
        before_id: str | None = Query(default=None, min_length=1, max_length=128),
        limit: int = Query(default=20, ge=1, le=20),
        view: ReplayNoteView = Depends(_replay_note_view)) -> dict[str, object]:
    return await _training_service(request).note_link_options(run_id, track_id, kind=kind, before_id=before_id, limit=limit, view=view)


@router.get("/runs/{run_id}/tracks/{track_id}/notes/{note_id}/versions")
async def replay_v2_training_note_versions(request: Request, run_id: str, track_id: str, note_id: str,
        at_time_ms: int | None = Query(default=None, ge=0, le=MAX_TIMESTAMP_MS),
        before_revision: int | None = Query(default=None, ge=1, le=101),
        limit: int = Query(default=20, ge=1, le=20),
        view: ReplayNoteView = Depends(_replay_note_view)) -> dict[str, object]:
    return await _training_service(request).note_versions(run_id, track_id, note_id,
        at_time_ms=at_time_ms, before_revision=before_revision, limit=limit, view=view)


@router.post("/runs/{run_id}/tracks/{track_id}/notes",
             dependencies=[Depends(_training_service), Depends(enforce_replay_request_limit)])
async def replay_v2_training_note_save(request: Request, run_id: str, track_id: str,
                                       payload: ReplayNotePayload,
                                       view: ReplayNoteView = Depends(_replay_note_view)) -> dict[str, object]:
    return await _training_service(request).save_note(
        run_id, track_id, note_id=payload.id, fields=payload.fields,
        expected_revision=payload.expectedRevision, context=payload.context.model_dump(), view=view)


@router.get("/runs/{run_id}/report")
async def replay_v2_training_report(
    request: Request,
    run_id: str,
) -> dict[str, object]:
    return await _training_service(request).report(run_id)


@router.get("/runs/{run_id}/training-results")
async def replay_v2_training_results(
    request: Request,
    run_id: str,
    limit: int = Query(default=500, ge=1, le=2_000),
) -> dict[str, object]:
    return await _training_service(request).training_results(run_id, limit=limit)


@router.post(
    "/runs/{run_id}/review",
    dependencies=[Depends(_training_service), Depends(enforce_replay_request_limit)],
)
async def review_replay_v2_run(
    request: Request,
    run_id: str,
    payload: ReplayReviewPayload,
) -> dict[str, object]:
    return await _training_service(request).start_review(
        run_id,
        event_id=payload.event_id,
    )


@router.post(
    "/runs/{run_id}/reviews/{review_id}/cursor",
    dependencies=[Depends(_training_service), Depends(enforce_replay_request_limit)],
)
async def control_replay_v2_review(
    request: Request,
    run_id: str,
    review_id: str,
    payload: ReplayReviewControlPayload,
) -> dict[str, object]:
    return await _training_service(request).control_review(
        run_id,
        review_id,
        action=payload.action,
        event_id=payload.event_id,
        expected_cursor_revision=payload.expected_cursor_revision,
        playback_rate=payload.playback_rate,
    )


@router.post(
    "/runs/{run_id}/fork",
    status_code=201,
    dependencies=[Depends(_training_service), Depends(enforce_replay_request_limit)],
)
async def fork_replay_v2_run(
    request: Request,
    run_id: str,
    payload: ReplayForkPayload,
) -> dict[str, object]:
    return await _training_service(request).fork_run(
        run_id,
        event_id=payload.event_id,
    )


@router.get("/runs/{run_id}")
async def get_replay_v2_run(request: Request, run_id: str) -> dict[str, object]:
    return await _training_service(request).get_run(run_id)


@router.post("/runs/{run_id}/prepare-index", dependencies=[Depends(enforce_replay_request_limit)])
async def prepare_replay_v2_index(request: Request, run_id: str, client_instance_id: str | None = None) -> dict[str, object]:
    if client_instance_id is None:
        return await _training_service(request).prepare_indexed_run(run_id)
    return await _training_service(request).prepare_indexed_run(run_id, client_instance_id=client_instance_id)


@router.delete(
    "/runs/{run_id}",
    dependencies=[Depends(_training_service), Depends(enforce_replay_request_limit)],
)
async def delete_replay_v2_run(request: Request, run_id: str) -> dict[str, object]:
    return await _training_service(request).delete_run(run_id)


@router.get(
    "/catalog",
    dependencies=[Depends(_training_service)],
)
async def replay_catalog(
    request: Request,
    warmup_bars: int = Query(default=200, ge=0, le=REPLAY_SETTINGS.max_warmup_bars),
    horizon_ms: int = Query(default=86_400_000, ge=1, le=_MAX_HORIZON_MS),
    quality_mode: QualityMode = Query(default=QualityMode.EXACT),
    blind_mode: bool = Query(default=False),
    source_kind: ReplaySource = Query(default=ReplaySource.BAR),
    include_venue_roles: bool = False,
) -> dict[str, object]:
    result = await _service(request).catalog(
        warmup_bars=warmup_bars,
        horizon_ms=horizon_ms,
        quality_mode=quality_mode.value,
        blind_mode=blind_mode,
        source_kind=source_kind.value,
    )
    # Only the replay area asks for this catalog; the app shell asks for
    # capabilities. Import while the user reads the catalog, not while it is built.
    warm_replay_imports()
    if include_venue_roles and not blind_mode:
        from app.replay.market_metadata import with_venue_roles
        return with_venue_roles(result)
    return result


__all__ = [
    "MAX_REPLAY_REQUEST_BYTES",
    "ReplayCommandPayload",
    "ReplayV2CommandPayload",
    "TrainingRunPreparationPayload",
    "TrainingRunMarketSelectionPayload",
    "TrainingRunMarketTrackPlanPayload",
    "TrainingRunSetupPayload",
    "replay_error_payload",
    "replay_training_unavailable_payload",
    "replay_service_from_state",
    "router",
]
