"""Settings → AI MCP → External model connections. Desktop-session protected.

Every route needs the trusted desktop session (loopback, the desktop Origin and
the session token); a change also needs the CSRF token and a user-action header,
so a local program cannot turn its own access on. The change only saves the
choice: the running process keeps what it started with.
"""

from __future__ import annotations

import asyncio

from candlescope_plugin_sdk.platform_v2 import PlatformContractError, loads_strict
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from app.core.external_model_setting import ENVIRONMENT_VARIABLE, ExternalModelSetting
from app.plugin_security_v2.management import LocalManagementGuard

router = APIRouter(prefix="/settings/external-models", tags=["settings"])
_MAX_BODY = 256


async def _authorized(request: Request) -> tuple[ExternalModelSetting, bool]:
    state = request.app.state
    guard = getattr(state, "plugin_platform_v2_management_guard", None)
    if not isinstance(guard, LocalManagementGuard):
        # The same desktop session, when the plugin platform itself failed to start.
        guard = getattr(state, "unified_management_guard", None)
    setting = getattr(state, "external_model_setting", None)
    service = getattr(state, "backtest_service", None)
    if not isinstance(guard, LocalManagementGuard) or not isinstance(setting, ExternalModelSetting) or service is None:
        raise HTTPException(503, detail={"code": "EXTERNAL_MODELS_UNAVAILABLE"})
    await guard(request)
    return setting, service.settings.external_provider_enabled


def _failure(code: str) -> JSONResponse:
    return JSONResponse(status_code=409, content={"error": {"code": code}})


async def _status(setting: ExternalModelSetting, active: bool) -> dict:
    saved = await asyncio.to_thread(setting.saved)
    return {
        "schemaVersion": 1,
        "active": active,
        "saved": saved,
        "environmentVariable": ENVIRONMENT_VARIABLE,
        "environmentSet": setting.environment_set,
        "restartRequired": not setting.environment_set and saved != active,
        "startupFailed": setting.startup_failed,
    }


async def _enabled(request: Request) -> bool | None:
    raw = bytearray()
    async for chunk in request.stream():
        raw.extend(chunk)
        if len(raw) > _MAX_BODY:
            return None
    try:
        value = loads_strict(bytes(raw))
    except (PlatformContractError, ValueError):
        return None
    if not isinstance(value, dict) or set(value) != {"enabled"} or type(value["enabled"]) is not bool:
        return None
    return value["enabled"]


@router.get("")
async def get_status(request: Request):
    return await _status(*await _authorized(request))


@router.post("")
async def save_choice(request: Request):
    setting, active = await _authorized(request)
    enabled = await _enabled(request)
    if enabled is None:
        return _failure("EXTERNAL_MODELS_REQUEST_INVALID")
    if setting.environment_set:
        return _failure("EXTERNAL_MODELS_SET_BY_ENVIRONMENT")
    try:
        await asyncio.to_thread(setting.save, enabled)
    except OSError:
        return _failure("EXTERNAL_MODELS_SAVE_FAILED")
    return await _status(setting, active)
