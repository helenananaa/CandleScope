"""The plugin center's HTTP API under ``/api/v2/plugins`` (ADR-PLUGIN-001 P4).

It serves the read-only list of what a retired Platform v2 install left, that
record's detail and permissions, and the signed marketplace that migrates a v2
predecessor to its unified successor. Nothing here installs, enables or runs a
v2 package: the old management routes answer "update required" (410).
"""

from __future__ import annotations

import asyncio
import hashlib
import re
import secrets
from pathlib import Path
from typing import Any

from candlescope_plugin_sdk.platform_v2 import PlatformContractError, loads_strict
from fastapi import APIRouter, HTTPException, Request

from app.plugins.legacy_v2.errors import PlatformInstallerBaseError
from app.plugins.lifecycle.predecessor import PredecessorError
from app.plugins.marketplace import MarketplaceError
from app.plugins.marketplace.models import MAX_INDEX_BYTES
from app.plugins.marketplace.service import MAX_OFFLINE_ARTIFACT_BYTES
from app.plugins.security.errors import PlatformSecurityError
from app.plugins.security.management import LocalManagementGuard

from .center import PluginCenter
from .disabled import DisabledCorePluginPlatform
from .errors import CorePluginError
from .marketplace_migration import export_marketplace_data


MAX_CORE_API_BODY_BYTES = 256 * 1024
MAX_PLUGIN_BUNDLE_BYTES = MAX_OFFLINE_ARTIFACT_BYTES
_BUNDLE_SHA256 = re.compile(r"^sha256:[0-9a-f]{64}$")

# Management routes of the retired v2 lifecycle. They stay registered so a caller
# gets the explicit "update required" refusal rather than a missing route.
_RETIRED_MANAGEMENT_ROUTES = (
    ("POST", "/manage/files/open"),
    ("POST", "/manage/files/save"),
    ("POST", "/manage/files/download"),
    ("POST", "/manage/install"),
    ("POST", "/manage/install/prepare"),
    ("POST", "/manage/install/review"),
    ("POST", "/manage/install/confirm"),
    ("POST", "/manage/{plugin_id}/trust/review"),
    ("POST", "/manage/{plugin_id}/trust/confirm"),
    ("POST", "/manage/{plugin_id}/enable"),
    ("POST", "/manage/{plugin_id}/disable"),
    ("POST", "/manage/{plugin_id}/rollback"),
    ("POST", "/manage/{plugin_id}/uninstall"),
    ("POST", "/manage/{plugin_id}/permissions/{permission_id}/{decision}"),
    ("POST", "/manage/commands/{contribution_id:path}/invoke"),
    ("POST", "/manage/jobs/{contribution_id:path}/run"),
    ("GET", "/manage/settings/{contribution_id:path}"),
    ("PUT", "/manage/settings/{contribution_id:path}"),
)


def _platform(request: Request) -> PluginCenter | DisabledCorePluginPlatform:
    platform = getattr(request.app.state, "plugin_platform_v2", None)
    if platform is None:
        return DisabledCorePluginPlatform()
    return platform


async def _guarded_center(request: Request) -> PluginCenter:
    """The owner for routes the plugin center still serves (list, detail,
    permissions and the signed marketplace), guarded like every management route."""

    platform = _platform(request)
    guard = getattr(request.app.state, "plugin_platform_v2_management_guard", None)
    if not isinstance(platform, PluginCenter) or not isinstance(
        guard, LocalManagementGuard
    ):
        raise HTTPException(status_code=503, detail="plugin platform v2 is disabled")
    await guard(request)
    return platform


def _legacy_package_update() -> HTTPException:
    return HTTPException(
        status_code=410,
        detail={
            "code": "PLUGIN_PLATFORM_PACKAGE_UPDATE_REQUIRED",
            "message": "Install an updated unified package in the plugin center.",
        },
    )


async def _body(
    request: Request,
    *,
    required: set[str],
    optional: set[str] | None = None,
) -> dict[str, Any]:
    content_length = request.headers.get("content-length")
    if content_length is not None:
        try:
            length = int(content_length)
            if length < 0:
                raise ValueError
            if length > MAX_CORE_API_BODY_BYTES:
                raise HTTPException(status_code=413, detail="request body is too large")
        except ValueError as exc:
            raise HTTPException(
                status_code=400, detail="invalid Content-Length"
            ) from exc
    raw = await request.body()
    if not 0 < len(raw) <= MAX_CORE_API_BODY_BYTES:
        raise HTTPException(status_code=400, detail="request body is required")
    try:
        value = loads_strict(raw)
    except PlatformContractError as exc:
        raise HTTPException(status_code=400, detail="body must be strict JSON") from exc
    optional = optional or set()
    if (
        not isinstance(value, dict)
        or not required <= set(value)
        or bool(set(value) - required - optional)
    ):
        raise HTTPException(status_code=400, detail="request body shape is invalid")
    return value


async def _bounded_binary_body(
    request: Request, *, maximum: int, allow_empty: bool
) -> bytes:
    content_length = request.headers.get("content-length")
    if content_length is not None:
        try:
            length = int(content_length)
        except ValueError as exc:
            raise HTTPException(
                status_code=400, detail="invalid Content-Length"
            ) from exc
        if length < 0:
            raise HTTPException(status_code=400, detail="invalid Content-Length")
        if length > maximum or (length == 0 and not allow_empty):
            raise HTTPException(status_code=413, detail="request body is too large")
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > maximum:
            raise HTTPException(status_code=413, detail="request body is too large")
    if not body and not allow_empty:
        raise HTTPException(status_code=400, detail="request body is required")
    return bytes(body)


async def _bundle_upload(
    request: Request, platform: PluginCenter
) -> tuple[Path, str]:
    expected_sha256 = request.headers.get("x-candlescope-bundle-sha256", "")
    if _BUNDLE_SHA256.fullmatch(expected_sha256) is None:
        raise HTTPException(status_code=400, detail="exact bundle SHA-256 is required")
    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip()
    if content_type not in {
        "application/octet-stream",
        "application/vnd.candlescope.plugin+zip",
    }:
        raise HTTPException(
            status_code=415, detail="plugin bundle media type is invalid"
        )
    content_length = request.headers.get("content-length")
    if content_length is not None:
        try:
            if not 0 < int(content_length) <= MAX_PLUGIN_BUNDLE_BYTES:
                raise HTTPException(
                    status_code=413, detail="plugin bundle is too large"
                )
        except ValueError as exc:
            raise HTTPException(
                status_code=400, detail="invalid Content-Length"
            ) from exc
    incoming = platform.root / "incoming-v2"
    if incoming.exists() and (incoming.is_symlink() or not incoming.is_dir()):
        raise HTTPException(status_code=409, detail="plugin upload directory is unsafe")
    await asyncio.to_thread(incoming.mkdir, parents=True, exist_ok=True)
    if incoming.is_symlink() or not incoming.is_dir():
        raise HTTPException(status_code=409, detail="plugin upload directory is unsafe")
    upload = incoming / f"upload-{secrets.token_hex(16)}.cspkg"
    size = 0
    digest = hashlib.sha256()
    try:
        with upload.open("xb") as handle:
            async for chunk in request.stream():
                if not chunk:
                    continue
                size += len(chunk)
                if size > MAX_PLUGIN_BUNDLE_BYTES:
                    raise HTTPException(
                        status_code=413, detail="plugin bundle is too large"
                    )
                digest.update(chunk)
                handle.write(chunk)
            handle.flush()
        if size == 0:
            raise HTTPException(status_code=400, detail="plugin bundle is required")
        actual_sha256 = "sha256:" + digest.hexdigest()
        if not secrets.compare_digest(actual_sha256, expected_sha256):
            raise HTTPException(
                status_code=400, detail="plugin bundle SHA-256 mismatch"
            )
        return upload, expected_sha256
    except BaseException:
        await asyncio.to_thread(upload.unlink, missing_ok=True)
        raise


def _raise_api_error(exc: Exception) -> None:
    if isinstance(exc, PlatformContractError):
        raise HTTPException(
            status_code=400,
            detail={
                "code": exc.code,
                "message": exc.message,
                **({"path": exc.path} if exc.path is not None else {}),
            },
        ) from exc
    if isinstance(
        exc,
        (
            CorePluginError,
            PlatformInstallerBaseError,
            PlatformSecurityError,
            MarketplaceError,
            PredecessorError,
        ),
    ):
        status_code = exc.status_code if isinstance(exc, MarketplaceError) else 409
        raise HTTPException(status_code=status_code, detail=exc.to_dict()) from exc
    raise HTTPException(
        status_code=500, detail="plugin platform operation failed"
    ) from exc


def create_core_plugin_router() -> APIRouter:
    router = APIRouter(prefix="/api/v2/plugins", tags=["plugin-platform-v2"])

    @router.get("/catalog")
    async def catalog(request: Request) -> dict[str, Any]:
        return _platform(request).catalog()

    @router.get("/marketplace/catalog")
    async def marketplace_catalog(request: Request) -> dict[str, Any]:
        platform = _platform(request)
        if not isinstance(platform, PluginCenter):
            raise HTTPException(status_code=404, detail="marketplace unavailable")
        try:
            return await asyncio.to_thread(platform.marketplace.public_catalog)
        except Exception as exc:
            _raise_api_error(exc)

    @router.get("/manage/marketplace/status")
    async def marketplace_status(request: Request) -> dict[str, Any]:
        platform = await _guarded_center(request)
        try:
            return await asyncio.to_thread(platform.marketplace.status)
        except Exception as exc:
            _raise_api_error(exc)

    async def _reconcile_marketplace_policy(platform: PluginCenter) -> list[str]:
        """Quarantine revoked candidates, then stop unified packages the new
        index no longer vouches for; the plugins it stopped."""
        await asyncio.to_thread(platform.marketplace.enforce_trust_policy)
        runtime = platform.marketplace.unified
        if runtime is None:
            return []
        await runtime.reconcile()
        return sorted(runtime.marketplace_blocked)

    async def _restore_marketplace_predecessor(
        platform, plugin_id, generation, revision
    ):
        marketplace = platform.marketplace
        runtime = marketplace.unified
        if plugin_id in runtime.packages or plugin_id in runtime.quarantined:
            raise MarketplaceError(
                "PLUGIN_MARKETPLACE_MIGRATION_STOP_REQUIRED",
                "unified runtime cleanup must complete before restoring the previous owner",
            )
        record = await asyncio.to_thread(
            marketplace.release_migration,
            plugin_id,
            generation,
            expected_revision=revision,
        )
        await platform.reconcile_plugin(plugin_id)
        # The restored v2 predecessor is listed again but never runs.
        return {"restoredVersion": record.version, "runtimeReady": False}

    async def _observe_unified_release(platform, plugin_id, approval):
        marketplace = platform.marketplace
        async with marketplace.cutover_lock:
            activation = await asyncio.to_thread(
                marketplace.begin_unified_activation, plugin_id, approval
            )
            generation = activation["generation"]
            digest = approval["packageSha256"]
            migration = activation["migration"]
            runtime = marketplace.unified
            health_error = None
            try:
                if migration is not None:
                    await platform.reconcile_plugin(plugin_id)
                    await asyncio.to_thread(
                        export_marketplace_data, marketplace, plugin_id, migration
                    )
                    marketplace.migration_ready.add(
                        (plugin_id, migration["generation"])
                    )
                evidence = await runtime.observe_marketplace(
                    plugin_id, digest, generation
                )
                detail = f"Host runtime health passed for {len(evidence)} entrypoint(s)"
            except Exception as exc:  # noqa: BLE001 -- any executor failure requires compensation
                health_error = exc
                evidence = []
                detail = str(exc) or type(exc).__name__
            observation = await asyncio.to_thread(
                marketplace.finish_unified_activation,
                plugin_id,
                generation,
                healthy=health_error is None,
                detail=detail,
            )
            if not observation["healthy"]:
                await runtime.reconcile()
                restored = runtime.packages.get(plugin_id)
                rollback = {
                    "restoredVersion": observation["restoredVersion"],
                    "runtimeReady": bool(
                        restored
                        and restored["coreReady"]
                        and restored["identity"].plugin_version
                        == observation["restoredVersion"]
                    ),
                }
                if migration is not None:
                    marketplace.migration_ready.discard(
                        (plugin_id, migration["generation"])
                    )
                    try:
                        rollback = await _restore_marketplace_predecessor(
                            platform,
                            plugin_id,
                            migration["generation"],
                            (await asyncio.to_thread(runtime.store.snapshot))[
                                "revision"
                            ],
                        )
                    except (
                        MarketplaceError,
                        PlatformInstallerBaseError,
                        PredecessorError,
                        OSError,
                    ) as rollback_error:
                        rollback["recoveryBlocked"] = str(rollback_error)
                raise MarketplaceError(
                    "PLUGIN_MARKETPLACE_HEALTH_ROLLBACK",
                    "unified marketplace activation was rolled back",
                    details={**rollback, "healthError": observation["detail"]},
                    status_code=409,
                ) from health_error
            return {
                "activation": activation,
                "observation": observation,
                "health": evidence,
            }

    @router.post("/manage/marketplace/{plugin_id}/rollback-migration")
    async def rollback_marketplace_migration(
        plugin_id: str, request: Request
    ) -> dict[str, Any]:
        platform = await _guarded_center(request)
        review = await _body(
            request, required={"migrationGeneration", "registryRevision"}
        )
        if any(type(value) is not int or value <= 0 for value in review.values()):
            raise HTTPException(400, "marketplace migration review is invalid")

        async def rollback():
            marketplace = platform.marketplace
            async with marketplace.cutover_lock:
                runtime = marketplace.unified
                if runtime is None or not runtime.ready or runtime.safe_mode:
                    raise MarketplaceError(
                        "PLUGIN_MARKETPLACE_UNIFIED_UNAVAILABLE",
                        "unified runtime is unavailable",
                    )
                snapshot = await asyncio.to_thread(runtime.store.snapshot)
                revision = review["registryRevision"]
                migration = snapshot.get("marketplaceMigrations", {}).get(plugin_id)
                if (
                    migration is None
                    or migration["generation"] != review["migrationGeneration"]
                    or snapshot["revision"] != revision
                ):
                    raise MarketplaceError(
                        "PLUGIN_MARKETPLACE_MIGRATION_STALE",
                        "migration rollback review is stale",
                    )
                await asyncio.to_thread(
                    marketplace.migration_source,
                    plugin_id,
                    migration,
                    for_rollback=True,
                )
                try:
                    if snapshot["plugins"].get(plugin_id, {}).get("enabled"):
                        snapshot = await asyncio.to_thread(
                            runtime.store.disable, plugin_id, expected_revision=revision
                        )
                except ValueError as exc:
                    raise MarketplaceError(
                        "PLUGIN_MARKETPLACE_MIGRATION_STALE", str(exc)
                    ) from exc
                await runtime.reconcile()
                return await _restore_marketplace_predecessor(
                    platform, plugin_id, migration["generation"], snapshot["revision"]
                )

        try:
            task = asyncio.create_task(rollback())
            task.add_done_callback(
                lambda done: None if done.cancelled() else done.exception()
            )
            return await asyncio.shield(task)
        except Exception as exc:
            _raise_api_error(exc)

    @router.post("/manage/marketplace/session")
    async def marketplace_session(request: Request) -> dict[str, Any]:
        platform = await _guarded_center(request)
        body = await _body(request, required={"enabled", "accessId"})
        if type(body["enabled"]) is not bool or not isinstance(body["accessId"], str):
            raise HTTPException(400, "invalid marketplace session decision")
        market = platform.marketplace

        async def change():
            async with market.cutover_lock:
                await asyncio.to_thread(market.set_session_access, body["enabled"], body["accessId"])
                return {"enabled": market.enabled, "disabledPlugins": await _reconcile_marketplace_policy(platform)}

        try:
            task = asyncio.create_task(change())
            task.add_done_callback(lambda done: None if done.cancelled() else done.exception())
            return await asyncio.shield(task)
        except Exception as exc:
            _raise_api_error(exc)

    @router.post("/manage/marketplace/{marketplace_id}/refresh")
    async def refresh_marketplace(
        marketplace_id: str,
        request: Request,
    ) -> dict[str, Any]:
        platform = await _guarded_center(request)
        try:
            result = await asyncio.to_thread(
                platform.marketplace.refresh,
                marketplace_id,
            )
            return {
                "refresh": result,
                "disabledPlugins": await _reconcile_marketplace_policy(platform),
            }
        except Exception as exc:
            _raise_api_error(exc)

    @router.post("/manage/marketplace/{marketplace_id}/index")
    async def import_marketplace_index(
        marketplace_id: str,
        request: Request,
    ) -> dict[str, Any]:
        platform = await _guarded_center(request)
        if (
            request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            != "application/json"
        ):
            raise HTTPException(
                status_code=415,
                detail="marketplace index media type is invalid",
            )
        data = await _bounded_binary_body(
            request,
            maximum=MAX_INDEX_BYTES,
            allow_empty=False,
        )
        try:
            result = await asyncio.to_thread(
                platform.marketplace.import_index,
                data,
                marketplace_id=marketplace_id,
            )
            return {
                "import": result,
                "disabledPlugins": await _reconcile_marketplace_policy(platform),
            }
        except Exception as exc:
            _raise_api_error(exc)

    @router.post("/manage/marketplace/{plugin_id}/prepare")
    async def prepare_marketplace_release(
        plugin_id: str,
        request: Request,
    ) -> dict[str, Any]:
        platform = await _guarded_center(request)
        value = await _body(request, required={"version"})
        if value["version"] is not None and not isinstance(value["version"], str):
            raise HTTPException(
                status_code=400,
                detail="marketplace version is invalid",
            )
        try:
            candidate = await asyncio.to_thread(
                platform.marketplace.prepare,
                plugin_id,
                version=value["version"],
            )
            return {"candidate": candidate}
        except Exception as exc:
            _raise_api_error(exc)

    @router.post("/manage/marketplace/{plugin_id}/{version}/artifact")
    async def import_marketplace_artifact(
        plugin_id: str,
        version: str,
        request: Request,
    ) -> dict[str, Any]:
        platform = await _guarded_center(request)
        upload = None
        try:
            upload, _expected_sha256 = await _bundle_upload(request, platform)
            artifact = await asyncio.to_thread(upload.read_bytes)
            candidate = await asyncio.to_thread(
                platform.marketplace.prepare,
                plugin_id,
                version=version,
                artifact_bytes=artifact,
            )
            return {"candidate": candidate}
        except HTTPException:
            raise
        except Exception as exc:
            _raise_api_error(exc)
        finally:
            if upload is not None:
                await asyncio.to_thread(upload.unlink, missing_ok=True)

    @router.post("/manage/marketplace/{plugin_id}/apply")
    async def apply_marketplace_release(
        plugin_id: str,
        request: Request,
    ) -> dict[str, Any]:
        platform = await _guarded_center(request)
        try:
            return await asyncio.to_thread(platform.marketplace.apply, plugin_id)
        except Exception as exc:
            _raise_api_error(exc)

    @router.post("/manage/marketplace/{plugin_id}/activate")
    async def activate_marketplace_release(
        plugin_id: str,
        request: Request,
    ) -> dict[str, Any]:
        platform = await _guarded_center(request)
        try:
            marketplace = platform.marketplace
            if await asyncio.to_thread(marketplace.is_unified_candidate, plugin_id):
                approval = await _body(
                    request,
                    required={"packageSha256", "permissions", "previousGeneration"},
                    optional={"legacy", "contributions"},
                )
                # Complete health compensation even if the HTTP client disconnects.
                task = asyncio.create_task(
                    _observe_unified_release(platform, plugin_id, approval)
                )
                task.add_done_callback(
                    lambda done: None if done.cancelled() else done.exception()
                )
                return await asyncio.shield(task)
            # A non-unified candidate an older app version left behind: the
            # marketplace checks it is still current, then refuses it (410).
            await asyncio.to_thread(marketplace.refuse_legacy_activation, plugin_id)
        except HTTPException:
            raise
        except Exception as exc:
            _raise_api_error(exc)

    @router.get("/manage/{plugin_id}/detail")
    async def plugin_detail(plugin_id: str, request: Request) -> dict[str, Any]:
        platform = await _guarded_center(request)
        try:
            return await asyncio.to_thread(platform.management_detail, plugin_id)
        except Exception as exc:
            _raise_api_error(exc)

    @router.get("/manage/permissions")
    async def permissions(
        request: Request, plugin_id: str | None = None
    ) -> dict[str, Any]:
        platform = await _guarded_center(request)
        try:
            values = await asyncio.to_thread(platform.permission_summary, plugin_id)
            return {"grants": list(values)}
        except Exception as exc:
            _raise_api_error(exc)

    async def retired_management_route(request: Request) -> None:
        await _guarded_center(request)
        raise _legacy_package_update()

    for method, path in _RETIRED_MANAGEMENT_ROUTES:
        # One handler answers them all, so it declares none of their path
        # parameters: listing them would publish operations OpenAPI rejects.
        router.add_api_route(
            path,
            retired_management_route,
            methods=[method],
            name=f"retired {method} {path}",
            include_in_schema=False,
        )

    return router
