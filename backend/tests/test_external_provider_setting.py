"""Settings → AI MCP → External model connections: off by default, saved, applied at the next start."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys

from fastapi import FastAPI
import httpx
import pytest

from app.api.v1.external_model_setting import router
from app.backtest.runtime import BacktestRuntime
from app.core.config import load_backtest_settings
from app.core.external_model_setting import ENVIRONMENT_VARIABLE, FILE_NAME, ExternalModelSetting
from app.plugin_security_v2.management import LocalManagementGuard

BASE = "/api/v1/settings/external-models"


def start(root: Path, environment: dict[str, str] | None = None):
    """What a backend start does: read the saved choice, then load the settings."""
    environment = {"BACKTEST_ENABLED": "1", "BACKTEST_BAR_ENABLED": "1", **(environment or {})}
    setting = ExternalModelSetting(root / FILE_NAME, environment)
    settings = load_backtest_settings(setting.apply(environment), data_dir=root,
                                      klines_db_path=root / "market.db", replay_db_path=root / "replay.db")
    return setting, settings


def test_a_new_profile_is_off_and_writes_nothing(tmp_path):
    setting, settings = start(tmp_path)
    assert settings.external_provider_enabled is False
    assert setting.saved() is False and setting.environment_set is False
    assert list(tmp_path.iterdir()) == []


def test_the_saved_choice_decides_the_next_start(tmp_path):
    setting, settings = start(tmp_path)
    setting.save(True)
    # The running process keeps what it started with.
    assert settings.external_provider_enabled is False
    assert start(tmp_path)[1].external_provider_enabled is True
    start(tmp_path)[0].save(False)
    assert start(tmp_path)[1].external_provider_enabled is False
    assert [path.name for path in tmp_path.iterdir()] == [FILE_NAME]


@pytest.mark.parametrize(("saved", "value", "expected"), [(False, "1", True), (True, "0", False), (True, "1", True)])
def test_an_explicit_environment_variable_wins_and_keeps_the_saved_choice(tmp_path, saved, value, expected):
    start(tmp_path)[0].save(saved)
    setting, settings = start(tmp_path, {ENVIRONMENT_VARIABLE: value})
    assert setting.environment_set is True
    assert settings.external_provider_enabled is expected
    assert setting.saved() is saved


def test_an_invalid_environment_variable_still_fails_the_start(tmp_path):
    start(tmp_path)[0].save(True)
    with pytest.raises(ValueError):
        start(tmp_path, {ENVIRONMENT_VARIABLE: "maybe"})


@pytest.mark.parametrize("content", [
    b"", b"{", b"true", b"[]", b"{}", b'{"enabled": 1}', b'{"enabled": "true"}', b'{"enabled": null}', b"\xff\xfe",
    b"[" * 200_000,
])
def test_a_damaged_file_means_off_and_can_be_saved_again(tmp_path, content):
    (tmp_path / FILE_NAME).write_bytes(content)
    setting, settings = start(tmp_path)
    assert settings.external_provider_enabled is False
    setting.save(True)
    assert start(tmp_path)[1].external_provider_enabled is True


def test_a_failed_save_keeps_the_old_choice_and_leaves_no_temporary_file(tmp_path, monkeypatch):
    setting, _ = start(tmp_path)
    setting.save(True)

    def refuse(*_):
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", refuse)
    with pytest.raises(OSError):
        setting.save(False)
    assert setting.saved() is True
    assert [path.name for path in tmp_path.iterdir()] == [FILE_NAME]


def test_off_starts_no_connection_store_and_on_does(tmp_path):
    _, settings = start(tmp_path)
    runtime = BacktestRuntime.start(settings, local_data_dir=tmp_path / "local-data", start_worker=False)
    try:
        assert runtime.service.capabilities()["flags"][ENVIRONMENT_VARIABLE] is False
        assert not runtime.service.external.directory.exists()
    finally:
        runtime.shutdown()
    start(tmp_path)[0].save(True)
    runtime = BacktestRuntime.start(start(tmp_path)[1], local_data_dir=tmp_path / "local-data", start_worker=False)
    try:
        assert runtime.service.capabilities()["flags"][ENVIRONMENT_VARIABLE] is True
        assert runtime.service.external.store.path.exists()
    finally:
        runtime.shutdown()
    start(tmp_path)[0].save(False)
    runtime = BacktestRuntime.start(start(tmp_path)[1], local_data_dir=tmp_path / "local-data", start_worker=False)
    try:
        assert runtime.service.capabilities()["flags"][ENVIRONMENT_VARIABLE] is False
        assert runtime.service.external.waiting_reason("epc_any") == "EXTERNAL_PROVIDER_DISABLED"
    finally:
        runtime.shutdown()


def desktop_start(data_dir: Path, value: str | None = None) -> bool:
    """Start the real sidecar module up to the server; True when it published the client endpoint."""
    endpoint = data_dir / "external-providers" / "host-endpoint.json"
    endpoint.unlink(missing_ok=True)
    code = """
import sys, uvicorn
from app.desktop_sidecar import serve
from app.core.config import BACKTEST_SETTINGS
def stop(*_, **__):
    print('ON' if BACKTEST_SETTINGS.external_provider_enabled else 'OFF', flush=True)
    sys.exit(0)
uvicorn.Config = stop
serve('127.0.0.1', 18079)
"""
    environment = {key: item for key, item in os.environ.items() if key != ENVIRONMENT_VARIABLE}
    environment["CANDLE_DATA_DIR"] = str(data_dir)
    if value is not None:
        environment[ENVIRONMENT_VARIABLE] = value
    result = subprocess.run([sys.executable, "-c", code], env=environment, capture_output=True, text=True, timeout=60,
                            cwd=Path(__file__).resolve().parents[1])
    assert result.returncode == 0, result.stderr
    enabled = result.stdout.split()[-1] == "ON"
    assert endpoint.exists() is enabled
    return enabled


def test_each_desktop_start_follows_the_saved_choice_or_the_environment(tmp_path):
    assert desktop_start(tmp_path) is False
    assert not (tmp_path / "external-providers").exists()
    setting = ExternalModelSetting(tmp_path / FILE_NAME, {})
    setting.save(True)
    assert desktop_start(tmp_path) is True
    assert desktop_start(tmp_path, "0") is False
    setting.save(False)
    assert desktop_start(tmp_path) is False
    assert desktop_start(tmp_path, "1") is True


class Service:
    def __init__(self, settings) -> None:
        self.settings = settings


def api(root: Path, environment: dict[str, str] | None = None):
    setting, settings = start(root, environment)
    app = FastAPI()
    guard = LocalManagementGuard(["http://127.0.0.1:61234"])
    app.state.plugin_platform_v2_management_guard = guard
    app.state.external_model_setting = setting
    app.state.backtest_service = Service(settings)
    app.include_router(router, prefix="/api/v1")
    return app, guard


def client(app: FastAPI, host: str = "127.0.0.1") -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=(host, 61235)), base_url="http://127.0.0.1:8000")


def test_the_switch_is_saved_and_reports_the_restart(tmp_path):
    async def run():
        app, guard = api(tmp_path)
        headers = guard.trusted_headers(user_action="external-models.save")
        async with client(app) as http:
            off = {"schemaVersion": 1, "active": False, "saved": False, "environmentVariable": ENVIRONMENT_VARIABLE,
                   "environmentSet": False, "restartRequired": False}
            assert (await http.get(BASE, headers=headers)).json() == off
            turned_on = (await http.post(BASE, json={"enabled": True}, headers=headers)).json()
            assert turned_on == {**off, "saved": True, "restartRequired": True}
            # Changing back before the restart leaves nothing to restart for.
            assert (await http.post(BASE, json={"enabled": False}, headers=headers)).json() == off
            await http.post(BASE, json={"enabled": True}, headers=headers)

        app, guard = api(tmp_path)
        headers = guard.trusted_headers(user_action="external-models.save")
        async with client(app) as http:
            on = {**off, "active": True, "saved": True}
            assert (await http.get(BASE, headers=headers)).json() == on
            assert (await http.post(BASE, json={"enabled": False}, headers=headers)).json() == {
                **on, "saved": False, "restartRequired": True}
    asyncio.run(run())


def test_the_environment_variable_locks_the_switch(tmp_path):
    async def run():
        app, guard = api(tmp_path, {ENVIRONMENT_VARIABLE: "1"})
        headers = guard.trusted_headers(user_action="external-models.save")
        async with client(app) as http:
            response = await http.post(BASE, json={"enabled": True}, headers=headers)
            assert response.status_code == 409
            assert response.json()["error"]["code"] == "EXTERNAL_MODELS_SET_BY_ENVIRONMENT"
            status = (await http.get(BASE, headers=headers)).json()
        assert status["active"] is True and status["environmentSet"] is True
        assert status["saved"] is False and status["restartRequired"] is False
        assert not (tmp_path / FILE_NAME).exists()
    asyncio.run(run())


def test_only_the_desktop_session_can_read_or_change_the_switch(tmp_path):
    async def run():
        app, guard = api(tmp_path)
        headers = guard.trusted_headers(user_action="external-models.save")
        async with client(app) as http:
            assert (await http.get(BASE)).status_code == 403
            for name in headers:
                partial = {key: value for key, value in headers.items() if key != name}
                assert (await http.post(BASE, json={"enabled": True}, headers=partial)).status_code == 403
            evil = {**headers, "Origin": "http://evil.example"}
            assert (await http.post(BASE, json={"enabled": True}, headers=evil)).status_code == 403
            # A model program's own connection credential is not a session.
            bearer = {"Authorization": "Bearer " + "t" * 43}
            assert (await http.post(BASE, json={"enabled": True}, headers=bearer)).status_code == 403
        async with client(app, host="192.0.2.5") as http:
            assert (await http.post(BASE, json={"enabled": True}, headers=headers)).status_code == 403
        assert not (tmp_path / FILE_NAME).exists()
    asyncio.run(run())


def test_invalid_requests_and_failed_saves_change_nothing(tmp_path, monkeypatch):
    async def run():
        app, guard = api(tmp_path)
        headers = guard.trusted_headers(user_action="external-models.save")
        async with client(app) as http:
            for content in ["", "{", "true", "[]", "{}", '{"enabled": 1}', '{"enabled": "true"}',
                            '{"enabled": true, "other": 1}', '{"enabled": true, "enabled": true}',
                            json.dumps({"enabled": True}) + " " * 300]:
                response = await http.post(BASE, content=content, headers=headers)
                assert response.status_code == 409, content
                assert response.json()["error"]["code"] == "EXTERNAL_MODELS_REQUEST_INVALID"
            assert not (tmp_path / FILE_NAME).exists()

            def refuse(*_):
                raise OSError("disk full")

            monkeypatch.setattr(os, "replace", refuse)
            response = await http.post(BASE, json={"enabled": True}, headers=headers)
            assert response.status_code == 409
            assert response.json()["error"]["code"] == "EXTERNAL_MODELS_SAVE_FAILED"
        assert list(tmp_path.iterdir()) == []
    asyncio.run(run())


@pytest.mark.parametrize("missing", ["plugin_platform_v2_management_guard", "external_model_setting", "backtest_service"])
def test_the_switch_is_unavailable_without_its_owners(tmp_path, missing):
    async def run():
        app, guard = api(tmp_path)
        delattr(app.state, missing)
        async with client(app) as http:
            response = await http.get(BASE, headers=guard.trusted_headers(user_action="external-models.save"))
        assert response.status_code == 503
    asyncio.run(run())


def test_the_desktop_backend_serves_the_switch():
    from app.main import app

    assert any(getattr(route, "path", "") == BASE for route in app.routes)
