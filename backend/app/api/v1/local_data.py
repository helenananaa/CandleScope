"""HTTP contract for immutable user-provided data in LOCAL_OFFLINE mode."""

from __future__ import annotations

import asyncio
from datetime import date
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from starlette.background import BackgroundTask
from starlette.responses import FileResponse
from pydantic import BaseModel, Field

from app.api.v1.indicators import _spec_to_preset
from app.core.config import LOCAL_DATA_MAX_UPLOAD_BYTES, RUNTIME_MODE
from app.research_data.access import require_local_research_access
from app.indicator import registry
from app.local_data import (
    MAX_LOCAL_RESAMPLE_FACTOR,
    LocalDatasetError,
    LocalDatasetService,
    LocalImportJobManager,
    LocalImportOptions,
)
from app.local_data.analysis_cache import bind_results, result_key
from app.local_data.parquet_batch import ParquetBatchOptions, ParquetBatchStore
from app.local_data.service import IMPORT_CALENDARS, MAX_EVENT_TIME_BATCH
from app.local_data.indicator_compute import (
    LOCAL_INDICATOR_NAMES,
    MAX_LOCAL_INDICATOR_BARS,
    compute_local_indicator_batch,
)


router = APIRouter(
    prefix="/local",
    tags=["local-data"],
    dependencies=[Depends(require_local_research_access)],
)


class ResolveEventTimesRequest(BaseModel):
    data_epoch: str = Field(min_length=8, max_length=80)
    times_ms: list[int] = Field(min_length=1, max_length=MAX_EVENT_TIME_BATCH)
    mode: Literal["exact", "containing"]


class LocalIndicatorComputeItem(BaseModel):
    jobKey: str = Field(min_length=1, max_length=256)
    clientId: str = Field(min_length=1, max_length=256)
    name: str = Field(min_length=1, max_length=80)
    params: dict[str, Any] = Field(default_factory=dict)


class LocalIndicatorComputeBatchRequest(BaseModel):
    schemaVersion: Literal[1] = 1
    data_epoch: str = Field(min_length=8, max_length=80)
    interval: str | None = Field(default=None, min_length=2, max_length=32)
    requests: list[LocalIndicatorComputeItem] = Field(min_length=1, max_length=32)


class LocalDatasetMetadataPatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=160)
    archived: bool | None = None


class ActivateRevisionRequest(BaseModel):
    data_epoch: str = Field(min_length=8, max_length=80)
    expected_current_epoch: str = Field(min_length=8, max_length=80)


class ProjectExportRequest(BaseModel):
    data_epoch: str = Field(min_length=8, max_length=80)
    client_state: dict[str, Any] = Field(default_factory=dict)


def _service(request: Request) -> LocalDatasetService:
    service = getattr(request.app.state, "local_data_service", None)
    if service is None:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "local_profile_not_active",
                "message": "Local research library is not running in this process",
            },
        )
    return service


class ParquetBatchScanRequest(BaseModel):
    columns: dict[str, str | None] | None = None


class ParquetBatchImportRequest(BaseModel):
    columns: dict[str, str | None]
    # None imports every symbol in the files.
    symbols: list[Annotated[str, Field(min_length=1, max_length=80)]] | None = Field(default=None, max_length=50_000)
    start_date: date | None = None
    end_date: date | None = None
    interval: str = Field(default="1d", min_length=2, max_length=64)
    timezone: str = Field(default="UTC", min_length=1, max_length=80)
    timestamp_unit: Literal["auto", "s", "ms", "iso"] = "auto"
    calendar_id: str | None = Field(default=None, max_length=80)
    quote_asset: str | None = Field(default=None, max_length=32)


def _batches(request: Request) -> ParquetBatchStore:
    service = _service(request)
    store = getattr(request.app.state, "local_parquet_batches", None)
    if store is None or store.service is not service:
        store = ParquetBatchStore(service)
        request.app.state.local_parquet_batches = store
    return store


def _parquet_available() -> bool:
    try:
        import pyarrow.parquet  # noqa: F401
    except ImportError:
        return False
    return True


def _jobs(request: Request) -> LocalImportJobManager:
    service = _service(request)
    manager = getattr(request.app.state, "local_import_jobs", None)
    if manager is None:
        manager = LocalImportJobManager(service)
        request.app.state.local_import_jobs = manager
    return manager


def _translate_error(exc: LocalDatasetError) -> HTTPException:
    status = (
        404
        if exc.code in {"dataset_not_found", "job_not_found", "batch_not_found"}
        else 409
        if exc.code
        in {
            "dataset_corrupt",
            "dataset_revision_changed",
            "dataset_identity_conflict",
            "batch_in_use",
            "batch_limit",
        }
        else 422
    )
    return HTTPException(
        status_code=status, detail={"code": exc.code, "message": str(exc)}
    )


async def _receive_upload(
    request: Request,
    upload_path: Path,
    *,
    empty_label: str,
) -> int:
    size = 0
    with upload_path.open("xb") as handle:
        async for chunk in request.stream():
            size += len(chunk)
            if size > LOCAL_DATA_MAX_UPLOAD_BYTES:
                raise HTTPException(
                    status_code=413,
                    detail={
                        "code": "upload_too_large",
                        "message": f"Upload exceeds {LOCAL_DATA_MAX_UPLOAD_BYTES} bytes",
                    },
                )
            handle.write(chunk)
    if size == 0:
        raise HTTPException(
            status_code=422,
            detail={"code": "empty_upload", "message": f"{empty_label} body is empty"},
        )
    return size


def _runtime_mode(request: Request) -> str:
    raw = str(getattr(request.app.state, "runtime_mode", RUNTIME_MODE) or RUNTIME_MODE)
    return raw if raw in {"LIVE", "LOCAL_OFFLINE"} else RUNTIME_MODE


def _network_policy(request: Request) -> str:
    if getattr(request.app.state, "local_offline_runtime", None) is not None:
        return "loopback_only"
    if _runtime_mode(request) == "LOCAL_OFFLINE":
        return "loopback_only"
    return "trusted_local_origin"


@router.get("/capabilities")
async def capabilities(request: Request) -> dict[str, Any]:
    service = _service(request)
    return {
        "runtime_mode": _runtime_mode(request),
        "network_policy": _network_policy(request),
        "import_formats": ["csv", "contract-history-v1", *(["parquet-batch"] if _parquet_available() else [])],
        "ohlc_only": True,
        "missing_volume_semantics": "unavailable_never_zero",
        "timestamp_units": ["auto", "s", "ms", "iso"],
        "realtime": False,
        "backfill": False,
        "gaps_are_terminal": True,
        "resampling": {
            "enabled": True,
            "alignment": "fixed_epoch",
            "rule": "target_must_be_integer_multiple_of_source",
            "complete_buckets_only": True,
            "max_aggregation_factor": MAX_LOCAL_RESAMPLE_FACTOR,
            "supported_alignments": ["fixed_epoch", "fixed_minute_anchor", "calendar_c1"],
            "calendar_zones": ["UTC", "Asia/Shanghai", "America/New_York"],
            "calendar_source_rule": "continuous_fixed_source_dividing_one_hour",
            "calendar_max_aggregation_factor": 600_000,
            # ADR-DATA-002 D2i: daily bars on an import calendar derive Monday
            # weeks and calendar months from the sessions each bucket holds.
            "import_calendar_source_interval": "1d",
            "import_calendar_alignments": ["weekly_monday", "calendar_month"],
            "import_calendar_rule": "buckets_hold_their_calendar_sessions",
        },
        "import_calendars": [
            {"calendar_id": calendar_id, "intervals": list(spec["intervals"]), "market": spec["market"]}
            for calendar_id, spec in sorted(IMPORT_CALENDARS.items())
        ],
        "static_indicators": sorted(LOCAL_INDICATOR_NAMES),
        "static_indicator_max_bars": MAX_LOCAL_INDICATOR_BARS,
        "max_upload_bytes": LOCAL_DATA_MAX_UPLOAD_BYTES,
        "datasets": len(await asyncio.to_thread(service.list_datasets)),
    }


@router.get("/datasets")
async def list_datasets(
    request: Request,
    include_archived: bool = False,
) -> dict[str, Any]:
    service = _service(request)
    datasets = await asyncio.to_thread(
        service.list_datasets,
        include_archived=include_archived,
    )
    return {"datasets": datasets, "count": len(datasets)}


@router.get("/trash")
async def list_trash(request: Request) -> dict[str, Any]:
    entries = await asyncio.to_thread(_service(request).list_trash)
    return {"entries": entries, "count": len(entries)}


@router.post("/trash/{trash_id}/restore")
async def restore_trash(trash_id: str, request: Request) -> dict[str, Any]:
    try:
        return await asyncio.to_thread(_service(request).restore_trash, trash_id)
    except LocalDatasetError as exc:
        raise _translate_error(exc) from exc


@router.get("/indicators/presets")
async def list_local_indicator_presets(request: Request) -> list[dict[str, Any]]:
    """Expose the shared builtin catalog without enabling the live indicator API."""
    _service(request)
    return [_spec_to_preset(spec.to_dict()) for spec in registry.list_specs()]


@router.get("/datasets/{dataset_id}")
async def get_dataset(dataset_id: str, request: Request) -> dict[str, Any]:
    try:
        return await asyncio.to_thread(_service(request).get_manifest, dataset_id)
    except LocalDatasetError as exc:
        raise _translate_error(exc) from exc


@router.patch("/datasets/{dataset_id}")
async def update_dataset(
    dataset_id: str,
    body: LocalDatasetMetadataPatch,
    request: Request,
) -> dict[str, Any]:
    if body.name is None and body.archived is None:
        raise HTTPException(status_code=422, detail="No metadata changes were provided")
    try:
        return await asyncio.to_thread(
            _service(request).update_library_metadata,
            dataset_id,
            name=body.name,
            archived=body.archived,
        )
    except LocalDatasetError as exc:
        raise _translate_error(exc) from exc


@router.delete("/datasets/{dataset_id}")
async def trash_dataset(dataset_id: str, request: Request) -> dict[str, Any]:
    try:
        return await asyncio.to_thread(_service(request).trash_dataset, dataset_id)
    except LocalDatasetError as exc:
        raise _translate_error(exc) from exc


@router.get("/datasets/{dataset_id}/revisions")
async def list_revisions(dataset_id: str, request: Request) -> dict[str, Any]:
    try:
        revisions = await asyncio.to_thread(
            _service(request).list_revisions, dataset_id
        )
        return {"revisions": revisions, "count": len(revisions)}
    except LocalDatasetError as exc:
        raise _translate_error(exc) from exc


@router.get("/datasets/{dataset_id}/quality")
async def revision_quality(
    dataset_id: str,
    request: Request,
    data_epoch: str,
) -> dict[str, Any]:
    try:
        return await asyncio.to_thread(
            _service(request).revision_details,
            dataset_id,
            data_epoch,
        )
    except LocalDatasetError as exc:
        raise _translate_error(exc) from exc


@router.post("/datasets/{dataset_id}/contract-history", status_code=201)
async def import_contract_history(
    dataset_id: str,
    request: Request,
    data_epoch: str,
) -> dict[str, Any]:
    """Import an explicit offline bundle; this endpoint never fetches a URL."""
    service = _service(request)
    upload_path = service.new_upload_path()
    try:
        await _receive_upload(request, upload_path, empty_label="Contract history JSON")
        return await asyncio.to_thread(
            service.import_contract_history,
            upload_path,
            dataset_id=dataset_id,
            data_epoch=data_epoch,
        )
    except LocalDatasetError as exc:
        raise _translate_error(exc) from exc
    finally:
        upload_path.unlink(missing_ok=True)


@router.post("/datasets/{dataset_id}/revisions/activate")
async def activate_revision(
    dataset_id: str,
    body: ActivateRevisionRequest,
    request: Request,
) -> dict[str, Any]:
    try:
        return await asyncio.to_thread(
            _service(request).activate_revision,
            dataset_id,
            data_epoch=body.data_epoch,
            expected_current_epoch=body.expected_current_epoch,
        )
    except LocalDatasetError as exc:
        raise _translate_error(exc) from exc


@router.get("/datasets/{dataset_id}/revisions/compare")
async def compare_revisions(
    dataset_id: str,
    request: Request,
    left_epoch: str,
    right_epoch: str,
) -> dict[str, Any]:
    try:
        return await asyncio.to_thread(
            _service(request).compare_revisions,
            dataset_id,
            left_epoch=left_epoch,
            right_epoch=right_epoch,
        )
    except LocalDatasetError as exc:
        raise _translate_error(exc) from exc


@router.post("/datasets/{dataset_id}/events/resolve-times")
async def resolve_event_times(
    dataset_id: str,
    body: ResolveEventTimesRequest,
    request: Request,
) -> dict[str, Any]:
    try:
        return await asyncio.to_thread(
            _service(request).resolve_event_times,
            dataset_id,
            data_epoch=body.data_epoch,
            times_ms=body.times_ms,
            mode=body.mode,
        )
    except LocalDatasetError as exc:
        raise _translate_error(exc) from exc


@router.post("/datasets/{dataset_id}/indicators/compute/batch")
async def compute_local_indicators(
    dataset_id: str,
    body: LocalIndicatorComputeBatchRequest,
    request: Request,
) -> dict[str, Any]:
    job_keys = [item.jobKey for item in body.requests]
    client_ids = [item.clientId for item in body.requests]
    if any(value != value.strip() for value in [*job_keys, *client_ids]):
        raise HTTPException(
            status_code=422, detail="Indicator identities must be trimmed"
        )
    if len(set(job_keys)) != len(job_keys) or len(set(client_ids)) != len(client_ids):
        raise HTTPException(
            status_code=422, detail="Indicator identities must be unique"
        )
    service = _service(request)

    def _compute() -> dict[str, Any]:
        request_payload = [item.model_dump() for item in body.requests]
        manifest = service.get_manifest(dataset_id)
        plan = service.resolve_interval(
            manifest,
            body.interval or manifest["interval"],
        )
        effective_interval = plan.target.canonical
        cache_key = result_key(manifest=manifest, interval=effective_interval,
                               requests=request_payload)
        cached = (service.read_analysis_cache(
            dataset_id, data_epoch=body.data_epoch, cache_key=cache_key,
        ) if cache_key is not None else None)
        cached = bind_results(cached, request_payload) if cached is not None else None
        if cached is not None:
            cached["cache"] = "hit"
            return cached
        manifest, rows = service.load_revision_bars(
            dataset_id,
            data_epoch=body.data_epoch,
            max_rows=MAX_LOCAL_INDICATOR_BARS,
            interval=effective_interval,
        )
        result = compute_local_indicator_batch(
            dataset_id=dataset_id,
            data_epoch=body.data_epoch,
            symbol=manifest["symbol"],
            interval=effective_interval,
            volume_available=bool(manifest.get("volume_available")),
            rows=rows,
            requests=request_payload,
        )
        result["interval"] = effective_interval
        result["source_interval"] = manifest["interval"]
        result["derived"] = plan.derived
        result["aggregation_factor"] = plan.factor
        result["cache"] = "miss"
        if cache_key is not None and result.get("ok") is True:
            service.write_analysis_cache(
                dataset_id, data_epoch=body.data_epoch,
                cache_key=cache_key, payload=result,
            )
        return result

    try:
        return await asyncio.to_thread(_compute)
    except LocalDatasetError as exc:
        raise _translate_error(exc) from exc


@router.post("/imports/csv", status_code=201)
async def import_csv(
    request: Request,
    name: Annotated[str, Query(min_length=1, max_length=160)],
    symbol: Annotated[str, Query(min_length=1, max_length=80)],
    interval: Annotated[str, Query(min_length=2, max_length=64)],
    timezone_name: Annotated[
        str, Query(alias="timezone", min_length=1, max_length=80)
    ] = "UTC",
    timestamp_unit: Annotated[str, Query(pattern="^(auto|s|ms|iso)$")] = "auto",
    time_column: Annotated[str, Query(min_length=1)] = "time",
    open_column: Annotated[str, Query(min_length=1)] = "open",
    high_column: Annotated[str, Query(min_length=1)] = "high",
    low_column: Annotated[str, Query(min_length=1)] = "low",
    close_column: Annotated[str, Query(min_length=1)] = "close",
    volume_column: Annotated[str, Query(min_length=1)] = "volume",
    volume_required: bool = False,
    quote_volume_column: str | None = None,
    trades_column: str | None = None,
    taker_buy_base_column: str | None = None,
    taker_buy_quote_column: str | None = None,
    last_bar_closed: bool = True,
    dataset_id: str | None = None,
    base_asset: str | None = None,
    quote_asset: str | None = None,
    calendar_id: Annotated[str | None, Query(max_length=80)] = None,
) -> dict[str, Any]:
    service = _service(request)
    upload_path = service.new_upload_path()
    try:
        await _receive_upload(request, upload_path, empty_label="CSV")
        options = LocalImportOptions(
            name=name,
            symbol=symbol,
            interval=interval,
            timezone_name=timezone_name,
            timestamp_unit=timestamp_unit,
            time_column=time_column,
            open_column=open_column,
            high_column=high_column,
            low_column=low_column,
            close_column=close_column,
            volume_column=volume_column,
            volume_required=volume_required,
            quote_volume_column=quote_volume_column,
            trades_column=trades_column,
            taker_buy_base_column=taker_buy_base_column,
            taker_buy_quote_column=taker_buy_quote_column,
            last_bar_closed=last_bar_closed,
            dataset_id=dataset_id,
            base_asset=base_asset,
            quote_asset=quote_asset,
            calendar_id=calendar_id,
        )
        return await asyncio.to_thread(service.import_csv, upload_path, options)
    except LocalDatasetError as exc:
        raise _translate_error(exc) from exc
    finally:
        upload_path.unlink(missing_ok=True)


@router.post("/imports/market-trades/csv", status_code=201)
async def import_market_trades(
    request: Request,
    name: Annotated[str, Query(min_length=1, max_length=160)],
    symbol: Annotated[str, Query(min_length=1, max_length=80)],
    base_asset: Annotated[str, Query(min_length=1, max_length=32)],
    quote_asset: Annotated[str, Query(min_length=1, max_length=32)],
    timestamp_unit: Literal["s", "ms"],
    coverage_start_ms: int,
    coverage_end_ms: int,
    trade_kind: Literal["MARKET_TRADE", "MARKET_AGG_TRADE"],
    dataset_id: str | None = None,
) -> dict[str, Any]:
    from app.local_data.user_market_trades import UserMarketTradeOptions

    service = _service(request)
    options = UserMarketTradeOptions(
        name=name, symbol=symbol, base_asset=base_asset, quote_asset=quote_asset,
        timestamp_unit=timestamp_unit, coverage_start_ms=coverage_start_ms,
        coverage_end_ms=coverage_end_ms, trade_kind=trade_kind, dataset_id=dataset_id,
    )
    upload_path = service.new_upload_path()
    try:
        options.declaration()
        await _receive_upload(request, upload_path, empty_label="Market trade CSV")
        return await asyncio.to_thread(service.import_user_market_trades, upload_path, options)
    except LocalDatasetError as exc:
        raise _translate_error(exc) from exc
    finally:
        upload_path.unlink(missing_ok=True)


@router.post("/imports/csv/jobs", status_code=202)
async def create_import_job(
    request: Request,
    name: Annotated[str, Query(min_length=1, max_length=160)],
    symbol: Annotated[str, Query(min_length=1, max_length=80)],
    interval: Annotated[str, Query(min_length=2, max_length=64)],
    timezone_name: Annotated[
        str, Query(alias="timezone", min_length=1, max_length=80)
    ] = "UTC",
    timestamp_unit: Annotated[str, Query(pattern="^(auto|s|ms|iso)$")] = "auto",
    time_column: Annotated[str, Query(min_length=1)] = "time",
    open_column: Annotated[str, Query(min_length=1)] = "open",
    high_column: Annotated[str, Query(min_length=1)] = "high",
    low_column: Annotated[str, Query(min_length=1)] = "low",
    close_column: Annotated[str, Query(min_length=1)] = "close",
    volume_column: Annotated[str, Query(min_length=1)] = "volume",
    volume_required: bool = False,
    dataset_id: str | None = None,
    base_asset: str | None = None,
    quote_asset: str | None = None,
    calendar_id: Annotated[str | None, Query(max_length=80)] = None,
) -> dict[str, Any]:
    service = _service(request)
    upload_path = service.new_upload_path()
    submitted = False
    try:
        await _receive_upload(request, upload_path, empty_label="CSV")
        options = LocalImportOptions(
            name=name,
            symbol=symbol,
            interval=interval,
            timezone_name=timezone_name,
            timestamp_unit=timestamp_unit,
            time_column=time_column,
            open_column=open_column,
            high_column=high_column,
            low_column=low_column,
            close_column=close_column,
            volume_column=volume_column,
            volume_required=volume_required,
            dataset_id=dataset_id,
            base_asset=base_asset,
            quote_asset=quote_asset,
            calendar_id=calendar_id,
        )
        job = _jobs(request).submit(upload_path, options)
        submitted = True
        return job
    except LocalDatasetError as exc:
        raise _translate_error(exc) from exc
    finally:
        if not submitted:
            upload_path.unlink(missing_ok=True)


@router.post("/imports/parquet-batches", status_code=201)
async def create_parquet_batch(request: Request) -> dict[str, Any]:
    """ADR-DATA-002 D2j: stage the files of a long Parquet table, then import one dataset per symbol."""
    try:
        return await asyncio.to_thread(_batches(request).create)
    except LocalDatasetError as exc:
        raise _translate_error(exc) from exc


@router.post("/imports/parquet-batches/{batch_id}/files", status_code=201)
async def add_parquet_batch_file(
    batch_id: str,
    request: Request,
    name: Annotated[str, Query(min_length=1, max_length=500)],
) -> dict[str, Any]:
    store = _batches(request)
    try:
        path = store.reserve_file(batch_id)
    except LocalDatasetError as exc:
        raise _translate_error(exc) from exc
    try:
        await _receive_upload(request, path, empty_label="Parquet file")
        return await asyncio.to_thread(store.add_file, batch_id, name, path)
    except LocalDatasetError as exc:
        raise _translate_error(exc) from exc
    finally:
        if path.exists() and not await asyncio.to_thread(store.holds, batch_id, path):
            path.unlink(missing_ok=True)


@router.post("/imports/parquet-batches/{batch_id}/scan")
async def scan_parquet_batch(batch_id: str, body: ParquetBatchScanRequest, request: Request) -> dict[str, Any]:
    try:
        return await asyncio.to_thread(_batches(request).scan, batch_id, body.columns)
    except LocalDatasetError as exc:
        raise _translate_error(exc) from exc


@router.post("/imports/parquet-batches/{batch_id}/jobs", status_code=202)
async def import_parquet_batch(batch_id: str, body: ParquetBatchImportRequest, request: Request) -> dict[str, Any]:
    options = ParquetBatchOptions(
        columns=body.columns,
        symbols=tuple(body.symbols) if body.symbols is not None else None,
        start_date=body.start_date,
        end_date=body.end_date,
        interval=body.interval,
        timezone_name=body.timezone,
        timestamp_unit=body.timestamp_unit,
        calendar_id=(body.calendar_id or "").strip() or None,
        quote_asset=body.quote_asset,
    )
    store = _batches(request)
    try:
        names, paths, finish = await asyncio.to_thread(store.begin_import, batch_id, options)
    except LocalDatasetError as exc:
        raise _translate_error(exc) from exc
    try:
        return _jobs(request).submit_parquet_batch(names, paths, finish, options)
    except LocalDatasetError as exc:
        raise _translate_error(exc) from exc


@router.delete("/imports/parquet-batches/{batch_id}")
async def discard_parquet_batch(batch_id: str, request: Request) -> dict[str, Any]:
    try:
        await asyncio.to_thread(_batches(request).discard, batch_id)
    except LocalDatasetError as exc:
        raise _translate_error(exc) from exc
    return {"batch_id": batch_id, "discarded": True}


@router.get("/imports/jobs")
async def list_import_jobs(request: Request) -> dict[str, Any]:
    jobs = _jobs(request).list()
    return {"jobs": jobs, "count": len(jobs)}


@router.get("/imports/jobs/{job_id}")
async def get_import_job(job_id: str, request: Request) -> dict[str, Any]:
    try:
        return _jobs(request).get(job_id)
    except LocalDatasetError as exc:
        raise _translate_error(exc) from exc


@router.delete("/imports/jobs/{job_id}")
async def cancel_import_job(job_id: str, request: Request) -> dict[str, Any]:
    try:
        return _jobs(request).cancel(job_id)
    except LocalDatasetError as exc:
        raise _translate_error(exc) from exc


@router.post("/projects/{dataset_id}/export")
async def export_project(
    dataset_id: str,
    body: ProjectExportRequest,
    request: Request,
) -> FileResponse:
    try:
        package_path = await asyncio.to_thread(
            _service(request).export_project_package,
            dataset_id,
            data_epoch=body.data_epoch,
            client_state=body.client_state,
        )
    except LocalDatasetError as exc:
        raise _translate_error(exc) from exc
    return FileResponse(
        package_path,
        media_type="application/vnd.candlescope.local-project+zip",
        filename=f"{dataset_id}.csproject",
        background=BackgroundTask(package_path.unlink, missing_ok=True),
    )


@router.post("/projects/import", status_code=201)
async def import_project(request: Request) -> dict[str, Any]:
    service = _service(request)
    upload_path = service.new_upload_path()
    try:
        await _receive_upload(request, upload_path, empty_label="Project package")
        return await asyncio.to_thread(service.import_project_package, upload_path)
    except LocalDatasetError as exc:
        raise _translate_error(exc) from exc
    finally:
        upload_path.unlink(missing_ok=True)


def _query(
    request: Request,
    dataset_id: str,
    *,
    interval: str,
    data_epoch: str | None = None,
    limit: int,
    before_ms: int | None = None,
    start_ms: int | None = None,
    end_ms: int | None = None,
) -> dict[str, Any]:
    try:
        return _service(request).query(
            dataset_id,
            interval=interval,
            data_epoch=data_epoch,
            limit=limit,
            before_ms=before_ms,
            start_ms=start_ms,
            end_ms=end_ms,
        )
    except LocalDatasetError as exc:
        raise _translate_error(exc) from exc


@router.get("/datasets/{dataset_id}/klines/history")
async def history(
    dataset_id: str,
    request: Request,
    interval: str,
    data_epoch: str | None = None,
    days: int | None = None,
    count_back: Annotated[int, Query(ge=1, le=5_000)] = 1_000,
) -> dict[str, Any]:
    del days
    return await asyncio.to_thread(
        _query, request, dataset_id, interval=interval, data_epoch=data_epoch, limit=count_back
    )


@router.get("/datasets/{dataset_id}/klines/history/before")
async def before(
    dataset_id: str,
    request: Request,
    interval: str,
    before: Annotated[int, Query(ge=0)],
    bars: Annotated[int, Query(ge=1, le=5_000)] = 1_000,
    data_epoch: str | None = None,
) -> dict[str, Any]:
    return await asyncio.to_thread(
        _query,
        request,
        dataset_id,
        interval=interval,
        data_epoch=data_epoch,
        limit=bars,
        before_ms=before * 1_000,
    )


@router.get("/datasets/{dataset_id}/klines/range")
async def range_query(
    dataset_id: str,
    request: Request,
    interval: str,
    start: Annotated[int, Query(ge=0)],
    end: Annotated[int, Query(ge=0)],
    data_epoch: str | None = None,
    limit: Annotated[int, Query(ge=1, le=5_000)] = 5_000,
) -> dict[str, Any]:
    if end < start:
        raise HTTPException(
            status_code=422, detail="end must be greater than or equal to start"
        )
    return await asyncio.to_thread(
        _query,
        request,
        dataset_id,
        interval=interval,
        data_epoch=data_epoch,
        limit=limit,
        start_ms=start * 1_000,
        end_ms=end * 1_000,
    )


@router.get("/datasets/{dataset_id}/klines/latest")
async def latest(
    dataset_id: str,
    request: Request,
    interval: str,
    data_epoch: str | None = None,
    limit: Annotated[int, Query(ge=1, le=5_000)] = 1_000,
) -> dict[str, Any]:
    return await asyncio.to_thread(
        _query, request, dataset_id, interval=interval, data_epoch=data_epoch, limit=limit
    )
