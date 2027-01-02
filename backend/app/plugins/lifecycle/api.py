"""Unified management, realm sync and revocable assets under the existing guard."""

from __future__ import annotations

import asyncio
import mimetypes
import tempfile
from contextlib import nullcontext
from pathlib import Path

from candlescope_plugin_sdk.platform_v2 import (
    JsonLimits,
    PlatformContractError,
    loads_strict,
)
from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import JSONResponse

from app.plugins.security.management import LocalManagementGuard

from .activation import activate_observed as _activate
from .bundle import MAX_PACKAGE_BYTES
from .legacy_extensions import legacy_extensions
from .runtime import CommandInputError
from .store import LifecycleError


async def _runtime(request, *, background=False):
    guard = getattr(request.app.state, "plugin_platform_v2_management_guard", None)
    if not isinstance(guard, LocalManagementGuard):
        guard = getattr(request.app.state, "unified_management_guard", None)
    if not isinstance(guard, LocalManagementGuard):
        raise HTTPException(503, "Plugin management is unavailable")
    await (guard.authorize_background(request) if background else guard(request))
    runtime = getattr(request.app.state, "unified_plugin_runtime", None)
    if runtime is None:
        raise HTTPException(503, "Unified lifecycle is unavailable")
    return runtime


async def _body(request, *, max_bytes=64 * 1024):
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > max_bytes:
            raise HTTPException(413, "Plugin operation is too large")
        body.extend(chunk)
    try:
        value = loads_strict(
            bytes(body), limits=JsonLimits(max_message_bytes=max_bytes)
        )
        if not isinstance(value, dict):
            raise TypeError("object required")
        return value
    except (ValueError, TypeError, PlatformContractError) as exc:
        raise HTTPException(400, "Invalid plugin operation") from exc


async def _decorate(runtime, review: dict):
    """A package review that says when this build cannot activate it.

    The plugin center then explains instead of offering a confirmation that
    activation would refuse. Activation still validates on its own. The review
    is sent as it is: FastAPI's default encoder drops keys that start with
    ``_sa``, and plugin-defined scopes and configuration may use any key.
    """
    from candlescope_plugin_sdk.unified import Manifest

    try:
        await asyncio.to_thread(
            runtime.validate_activation, Manifest.from_wire(review["manifest"])
        )
    except LifecycleError as exc:
        review.setdefault("activationBlocked", str(exc))
    from .impact import change_impact

    if review["manifest"]["id"] in runtime.packages:
        review["impact"] = await change_impact(runtime, review["manifest"]["id"])
    return review


async def _review(runtime, review: dict) -> JSONResponse:
    return JSONResponse(await _decorate(runtime, review))


async def _settle(coroutine):
    task = asyncio.create_task(coroutine)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await asyncio.gather(task, return_exceptions=True)
        raise


def create_unified_router():
    router = APIRouter(prefix="/api/v2/plugins", tags=["unified-plugins"])

    @router.get("/manage/unified")
    async def catalog(request: Request):
        runtime = await _runtime(request)
        # The list must still open when the owner cannot reconcile, so the user
        # can see the error and disable or remove what causes it.
        failure = None
        try:
            await runtime.reconcile()
        except (ValueError, OSError) as exc:
            failure = str(exc)
        async with runtime.lock:
            try:
                result = await asyncio.to_thread(runtime.catalog)
            except (ValueError, OSError) as exc:
                raise HTTPException(409, str(exc)) from exc
        if failure is not None:
            result["errors"] = {**result["errors"], "runtime": failure}
        return result

    @router.get("/manage/unified/legacy-extensions")
    async def legacy(request: Request):
        runtime = await _runtime(request)
        try:
            return await asyncio.to_thread(legacy_extensions, runtime.store)
        except (ValueError, OSError) as exc:
            raise HTTPException(409, str(exc)) from exc

    @router.post("/manage/unified/stage-appearance")
    async def migrate_appearance(request: Request):
        await _runtime(request)
        raise HTTPException(
            410, "PLUGIN_SIGNATURE_UPDATE_REQUIRED: install the publisher's dual-signed appearance package"
        )

    @router.api_route(
        "/manage/extensions", methods=["GET", "POST"], include_in_schema=False
    )
    @router.api_route(
        "/manage/extensions/{operation:path}",
        methods=["GET", "POST"],
        include_in_schema=False,
    )
    async def retired_extensions(request: Request):
        await _runtime(request)
        raise HTTPException(
            410, "Trusted extensions require an updated unified plugin package"
        )

    @router.post("/manage/unified/stage")
    async def stage(request: Request):
        runtime = await _runtime(request)
        # Streaming spool keeps uploads out of memory and outside executable trees.
        with tempfile.TemporaryDirectory(
            prefix="candlescope-unified-upload-"
        ) as directory:
            path = Path(directory) / "upload.cspkg"
            size = 0
            with path.open("wb") as output:
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > MAX_PACKAGE_BYTES:
                        raise HTTPException(
                            413, "Plugin package exceeds its byte budget"
                        )
                    output.write(chunk)
            try:
                # Under the owner lock, no reconcile can start a restored copy
                # between the archive being written and its hold.
                async with runtime.lock:
                    # A package this build cannot activate is reviewed from the
                    # upload: kept, it would hold space no record could free.
                    package, restored = await asyncio.to_thread(
                        runtime.store.stage_restoring, path, for_review=True
                    )
                    if restored:
                        snapshot = await asyncio.to_thread(runtime.store.snapshot)
                        runtime.restored(package.manifest.id, package.sha256, snapshot)
                    review = await asyncio.to_thread(runtime.store.review_package, package, reserve=True)
                return await _review(runtime, review)
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from exc

    @router.post("/manage/unified/archives")
    async def archives(request: Request):
        runtime = await _runtime(request)
        body = await _body(request)
        try:
            platform = getattr(request.app.state, "plugin_platform_v2", None)
            market = getattr(platform, "marketplace", None)
            # A closed review must release its hold even if a separate
            # marketplace state is unreadable.
            owner = market if (getattr(market, "unified", None) is runtime
                               and "release" not in body and "history" not in body) else runtime.store
            async with runtime.lock:
                return await asyncio.to_thread(owner.archive_action, body)
        except (ValueError, OSError) as exc:
            raise HTTPException(409, str(exc)) from exc

    @router.post("/manage/unified/impact")
    async def impact(request: Request):
        from .impact import change_impact

        runtime = await _runtime(request)
        body = await _body(request)
        if set(body) != {"id"} or not isinstance(body["id"], str):
            raise HTTPException(400, "Invalid plugin identity")
        return await change_impact(runtime, body["id"])

    @router.post("/manage/unified/diagnostics")
    async def diagnostics(request: Request):
        from .diagnostics import inspect_runtime

        runtime = await _runtime(request)
        if await _body(request):
            raise HTTPException(400, "Diagnostics accept no inputs")
        if getattr(runtime, "_inspecting", False):
            raise HTTPException(409, "BUSY")
        runtime._inspecting = True
        try:
            return await _settle(inspect_runtime(runtime))
        except (ValueError, OSError) as exc:
            raise HTTPException(409, "DIAGNOSTICS_UNAVAILABLE") from exc
        finally:
            runtime._inspecting = False

    @router.post("/manage/unified/sets")
    async def package_set(request: Request):
        from .package_sets import activate_set, export_set, plan

        runtime = await _runtime(request)
        body = await _body(request, max_bytes=128 * 1024)
        try:
            if body.get("action") == "export" and not body.keys() - {"action", "selected"}:
                return await asyncio.to_thread(export_set, runtime.store, selected=body.get("selected"))
            if body.get("action") == "plan" and set(body) == {"action", "digests", "lock"}:
                lock = body["lock"]
                if isinstance(lock, str):
                    lock = loads_strict(lock.encode("utf-8"), limits=JsonLimits(max_message_bytes=128 * 1024))
                    if not isinstance(lock, dict):
                        raise LifecycleError("Invalid plugin set")
                result = await asyncio.to_thread(plan, runtime.store, body["digests"], lock,
                                                 refresh=set(runtime.held), reserve=True)
                try:
                    for review in result["reviews"]:
                        await _decorate(runtime, review)
                    return JSONResponse(result)
                except BaseException:
                    for review in result["reviews"]:
                        await asyncio.to_thread(runtime.store.archive_action, {"release": review["lease"]})
                    raise
            if body.get("action") == "apply" and set(body) == {"action", "revision", "lock", "items"}:
                platform = getattr(request.app.state, "plugin_platform_v2", None)
                marketplace = getattr(platform, "marketplace", None)
                cutover = marketplace.cutover_lock if marketplace is not None else nullcontext()
                return await _settle(activate_set(runtime, body, cutover))
            raise LifecycleError("Invalid plugin set operation")
        except (ValueError, OSError, PlatformContractError) as exc:
            raise HTTPException(409, str(exc)) from exc

    @router.post("/manage/unified/change")
    async def change(request: Request):
        runtime = await _runtime(request)
        body = await _body(request)
        action = body.get("action")
        try:
            activation_fields = {"action", "digest", "revision", "acknowledgement"}
            if (action == "activate" and set(body) == activation_fields) or (
                action == "approve-local" and set(body) == activation_fields | {"decision", "fingerprint"}
                and isinstance(body["decision"], str)
            ):
                platform = getattr(request.app.state, "plugin_platform_v2", None)
                marketplace = getattr(platform, "marketplace", None)
                cutover = marketplace.cutover_lock if marketplace is not None else nullcontext()
                return await _settle(_activate(runtime, body, cutover))
            elif action == "select-appearance" and set(body) == {
                "action",
                "id",
                "kind",
                "revision",
            }:
                result = await asyncio.to_thread(
                    runtime.store.select_appearance,
                    body["kind"],
                    body["id"],
                    expected_revision=body["revision"],
                )
            elif action in {"disable", "uninstall", "revoke-local"} and set(body) == {
                "action",
                "id",
                "revision",
            }:
                result = await asyncio.to_thread(
                    getattr(runtime.store, action.replace("-", "_")),
                    body["id"],
                    expected_revision=body["revision"],
                )
                if action in {"disable", "uninstall"} and runtime.retire_update_receipts:
                    await asyncio.to_thread(runtime.retire_update_receipts, body["id"])
            else:
                raise LifecycleError("Invalid unified lifecycle operation")
            await runtime.reconcile()
            async with runtime.lock:
                catalog = await asyncio.to_thread(runtime.catalog)
            return {"revision": result["revision"], "catalog": catalog}
        except (ValueError, TypeError) as exc:
            raise HTTPException(409, str(exc)) from exc

    @router.post("/manage/unified/review")
    async def review(request: Request):
        runtime = await _runtime(request)
        body = await _body(request)
        if set(body) != {"digest"}:
            raise HTTPException(400, "digest required")
        try:
            return await _review(
                runtime, await asyncio.to_thread(runtime.store.review, body["digest"])
            )
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @router.post("/manage/unified/end-session")
    async def end_session(request: Request):
        runtime = await _runtime(request, background=True)
        body = await _body(request)
        if set(body) != {"sessionId"} or not isinstance(body["sessionId"], str):
            raise HTTPException(400, "Invalid session")
        runtime.end_session(body["sessionId"])
        return {"ended": True}

    @router.post("/manage/unified/realm")
    async def realm(request: Request):
        runtime = await _runtime(request, background=True)
        body = await _body(request)
        try:
            from .impact import view_references

            fields = {"clientId", "realm"}
            if set(body) == fields | {"references"} and body["realm"] == "frontend":
                references = view_references(body["references"])
                return await runtime.realm_plan(body["clientId"], body["realm"], references=references)
            if set(body) != fields:
                raise LifecycleError("Invalid realm request")
            return await runtime.realm_plan(body["clientId"], body["realm"])
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @router.post("/manage/unified/check")
    async def check(request: Request):
        runtime = await _runtime(request, background=True)
        body = await _body(request)
        try:
            if set(body) != {"sessionId", "instanceId"}:
                raise LifecycleError("Invalid instance check")
            runtime.check_remote(body["sessionId"], body["instanceId"])
            return {"ok": True}
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @router.post("/manage/unified/report")
    async def report(request: Request):
        runtime = await _runtime(request, background=True)
        body = await _body(request)
        if (
            set(body) - {"sessionId", "instanceId", "state", "error"}
            or not {"sessionId", "instanceId", "state"} <= body.keys()
        ):
            raise HTTPException(400, "Invalid execution report")
        try:
            runtime.report(
                body["sessionId"], body["instanceId"], body["state"], body.get("error")
            )
            if body["state"] == "failed":
                await runtime.reconcile()
            return {"ok": True}
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @router.post("/manage/unified/invoke")
    async def invoke(request: Request):
        runtime = await _runtime(request)
        body = await _body(request)
        try:
            if set(body) != {"pluginId", "entryId", "identity", "instanceId", "input"}:
                raise LifecycleError("Invalid invocation")
            return {
                "identity": body["identity"],
                "instanceId": body["instanceId"],
                "result": await runtime.invoke(
                    body["pluginId"],
                    body["entryId"],
                    body["identity"],
                    body["instanceId"],
                    body["input"],
                ),
            }
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @router.get("/manage/unified/commands")
    async def commands(request: Request):
        runtime = await _runtime(request)
        async with runtime.lock:
            return {"commands": await asyncio.to_thread(runtime.command_catalog)}

    @router.post("/manage/unified/commands/invoke")
    async def invoke_command(request: Request):
        runtime = await _runtime(request)
        body = await _body(request, max_bytes=JsonLimits().max_message_bytes)
        if set(body) != {"pluginId", "commandId", "identity", "instanceId", "input"}:
            raise HTTPException(400, "Invalid unified command invocation")
        job = asyncio.create_task(
            runtime.invoke_command(
                body["pluginId"],
                body["commandId"],
                body["identity"],
                body["instanceId"],
                body["input"],
            )
        )
        try:
            return {
                "identity": body["identity"],
                "instanceId": body["instanceId"],
                "result": await job,
            }
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                raise
            raise HTTPException(409, "Unified command was revoked") from None
        except CommandInputError as exc:
            raise HTTPException(400, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @router.post("/manage/unified/extensions")
    async def extensions(request: Request):
        from candlescope_plugin_sdk.unified.manifest import PRESENTATION_KINDS, WORKSPACE

        runtime = await _runtime(request, background=True)
        if await _body(request):
            raise HTTPException(400, "Unexpected extension filter")
        entries, services = await runtime.providers.extensions.discovery()
        surfaces = [item for item in entries if item["kind"] in PRESENTATION_KINDS]
        desks = [item for item in entries if item["kind"] == WORKSPACE]
        scanners = runtime.providers.extensions.scanners.catalog(entries)
        return {"contributions": [item for item in entries if item["kind"] not in PRESENTATION_KINDS | {WORKSPACE}],
                **({"workspaces": desks} if desks else {}),
                **({"presentations": surfaces} if surfaces else {}),
                **({"scanners": scanners} if scanners else {}),
                **({"services": services} if services else {})}

    @router.post("/manage/unified/extensions/scan")
    async def scan_extensions(request: Request):
        from app.plugins.capabilities.series.contract import ExtensionError

        runtime = await _runtime(request)
        body = await _body(request)
        try:
            return await while_connected(request, runtime.providers.extensions.scanners.run(body))
        except ExtensionError as exc:
            raise HTTPException(409, {"code": str(exc)}) from exc

    async def practice_request(request, *, native=False, status=False):
        runtime = await _runtime(request, background=status)
        if not getattr(runtime, "practice", None):
            raise HTTPException(403, {"code": "PRACTICE_DISABLED"})
        from app.plugins.capabilities.practice.contract import Refused

        body = await _body(request, max_bytes=4096)
        if status:
            if body:
                raise HTTPException(400, {"code": "PRACTICE_INVALID"})
            body = {"action": "status"}
        credential = request.headers.get("x-candlescope-exercise-approval", "") if native else None
        try:
            return JSONResponse(await runtime.practice.dispatch(body, native_key=credential, background=status),
                                headers={"Cache-Control": "no-store"})
        except Refused as exc:
            code = str(exc)
            raise HTTPException(403 if code in ("PRACTICE_DISABLED", "PRACTICE_NATIVE_REQUIRED") else 409,
                                {"code": code}) from exc

    @router.post("/manage/unified/extensions/practice")
    async def practice_action(request: Request):
        return await practice_request(request)

    @router.post("/manage/unified/extensions/practice/status")
    async def practice_status(request: Request):
        return await practice_request(request, status=True)

    @router.post("/manage/unified/extensions/practice/decision")
    async def practice_decision(request: Request):
        return await practice_request(request, native=True)

    async def call_method(request, *, command):
        from app.plugins.capabilities.series.contract import ExtensionError
        from app.plugins.capabilities.series.methods import call

        runtime = await _runtime(request, background=not command)
        body = await _body(request, max_bytes=4096)
        try:
            return await while_connected(request, call(runtime.providers.extensions.services, body, command=command))
        except ExtensionError as exc:
            raise HTTPException(409, {"code": str(exc)}) from exc

    @router.post("/manage/unified/extensions/service/read")
    async def read_method(request: Request):
        return await call_method(request, command=False)

    @router.post("/manage/unified/extensions/service/command")
    async def service_command(request: Request):
        return await call_method(request, command=True)

    @router.post("/manage/unified/extensions/service")
    async def review_service(request: Request):
        from app.plugins.capabilities.series.contract import ExtensionError

        runtime = await _runtime(request)
        try:
            body = await _body(request)
            async with runtime.lock if body.get("approved") is True else nullcontext():
                return await runtime.providers.extensions.services.review(body)
        except ExtensionError as exc:
            raise HTTPException(409, {"code": str(exc)}) from exc

    @router.post("/manage/unified/extensions/history")
    async def review_history(request: Request):
        from app.plugins.capabilities.series.contract import ExtensionError

        runtime = await _runtime(request)
        try:
            body = await _body(request)
            async with runtime.lock if body.get("approved") is True else nullcontext():
                return await runtime.providers.extensions.review_history(body)
        except ExtensionError as exc:
            raise HTTPException(409, {"code": str(exc)}) from exc

    @router.post("/manage/unified/extensions/replay")
    async def replay_extension(request: Request):
        from app.plugins.capabilities.series.contract import ExtensionError

        runtime = await _runtime(request, background=True)
        body = await _body(request, max_bytes=96 * 1024)
        training = getattr(getattr(request.app.state, "replay_service", None), "training", None)
        try:
            return await while_connected(request, runtime.providers.extensions.replay(training, body))
        except ExtensionError as exc:
            raise HTTPException(409, {"code": str(exc)}) from exc

    @router.post("/manage/unified/extensions/read")
    async def read_extension(request: Request):
        from app.plugins.capabilities.series.contract import ExtensionError

        runtime = await _runtime(request, background=True)
        body = await _body(request, max_bytes=128 * 1024)
        try:
            return await while_connected(request, runtime.providers.extensions.query(body))
        except ExtensionError as exc:
            raise HTTPException(409, {"code": str(exc)}) from exc

    @router.post("/manage/unified/extensions/events")
    async def calendar_events(request: Request):
        from app.plugins.capabilities.series.contract import ExtensionError

        runtime = await _runtime(request, background=True)
        body = await _body(request)
        training = getattr(getattr(request.app.state, "replay_service", None), "training", None)
        try:
            return await while_connected(request, runtime.providers.extensions.events(training, body))
        except ExtensionError as exc:
            raise HTTPException(409, {"code": str(exc)}) from exc

    @router.post("/manage/unified/invoke-chart")
    async def invoke_chart(request: Request):
        runtime = await _runtime(request, background=True)
        body = await _body(request)
        if set(body) != {"target", "scope", "bars", "input"}:
            raise HTTPException(400, "Invalid chart computation")
        try:
            return await while_connected(request, runtime.compute_chart(
                body["target"], body["scope"], body["bars"], body["input"]
            ))
        except (ValueError, TypeError) as exc:
            raise HTTPException(409, str(exc)) from exc

    async def while_connected(request, operation):
        # A renderer losing the chart cancels the HTTP request. Stop awaiting
        # that entry when the connection closes, including on window teardown.
        async def disconnect():
            while (await request.receive())["type"] != "http.disconnect":
                pass

        job = asyncio.create_task(operation)
        gone = asyncio.create_task(disconnect())
        try:
            done, _ = await asyncio.wait(
                {job, gone}, return_when=asyncio.FIRST_COMPLETED
            )
            if gone in done:
                return Response(status_code=499)
            if job.cancelled():
                raise HTTPException(409, "Chart computation was revoked")
            return job.result()
        finally:
            for task in (job, gone):
                if not task.done():
                    task.cancel()
            await asyncio.gather(job, gone, return_exceptions=True)

    @router.get("/unified-assets/{ticket}/{name:path}")
    async def asset(ticket: str, name: str, request: Request):
        runtime = getattr(request.app.state, "unified_plugin_runtime", None)
        try:
            if runtime is None:
                raise LifecycleError("Unavailable")
            data, sandbox = runtime.asset(ticket, name)
            headers = {
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
                "Referrer-Policy": "no-referrer",
            }
            if sandbox:
                headers["Content-Security-Policy"] = (
                    "sandbox allow-scripts; default-src 'none'; script-src 'self' 'unsafe-inline'; "
                    "style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'none'; base-uri 'none'; form-action 'none'"
                )
            media = (
                "text/javascript"
                if name.endswith((".mjs", ".js"))
                else mimetypes.guess_type(name)[0] or "application/octet-stream"
            )
            return Response(data, media_type=media, headers=headers)
        except (ValueError, OSError) as exc:
            raise HTTPException(404, "Plugin asset unavailable") from exc

    return router
