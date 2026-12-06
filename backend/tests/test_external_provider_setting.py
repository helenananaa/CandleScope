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
from app.backtest.external_provider.repository import ExternalConnectionRepository
from app.backtest.external_provider.startup import publish_endpoint, start_runtime
from app.backtest.runtime import BacktestRuntime, BacktestWorker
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


def desktop_runtime(root: Path, environment: dict[str, str] | None = None):
    """What the desktop sidecar does: publish the endpoint, then start the runtime."""
    setting, settings = start(root, environment)
    publish_endpoint(settings, setting, host="127.0.0.1", port=18079)
    return setting, start_runtime(settings, setting, local_data_dir=root / "local-data", start_worker=False)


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
    b'{"enabled": false, "enabled": true}', b'{"enabled": true, "other": 1}', b'[["enabled", true]]',
    b"[" * 200_000, b'{"enabled": true}' + b" " * 300,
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
    _, runtime = desktop_runtime(tmp_path)
    try:
        assert runtime.service.capabilities()["flags"][ENVIRONMENT_VARIABLE] is False
        assert not runtime.service.external.directory.exists()
    finally:
        runtime.shutdown()
    start(tmp_path)[0].save(True)
    setting, runtime = desktop_runtime(tmp_path)
    try:
        assert runtime.service.capabilities()["flags"][ENVIRONMENT_VARIABLE] is True
        assert runtime.service.external.store.path.exists()
        assert runtime.service.external.endpoint_file.is_file()
        assert setting.startup_failed is False
    finally:
        runtime.shutdown()
    start(tmp_path)[0].save(False)
    _, runtime = desktop_runtime(tmp_path)
    try:
        assert runtime.service.capabilities()["flags"][ENVIRONMENT_VARIABLE] is False
        assert runtime.service.external.waiting_reason("epc_any") == "EXTERNAL_PROVIDER_DISABLED"
    finally:
        runtime.shutdown()


@pytest.fixture
def damaged(tmp_path):
    start(tmp_path)[0].save(True)
    store = tmp_path / "external-providers" / "connections.sqlite3"
    store.parent.mkdir()
    store.write_bytes(b"not a database" * 1000)
    return store


def test_unusable_connection_data_keeps_the_saved_choice_off_for_this_start_only(tmp_path, damaged):
    content = damaged.read_bytes()
    setting, runtime = desktop_runtime(tmp_path)
    try:
        assert runtime.service.capabilities()["flags"][ENVIRONMENT_VARIABLE] is False
    finally:
        runtime.shutdown()
    assert setting.startup_failed is True and setting.saved() is True
    assert damaged.read_bytes() == content, "the damaged data is left for the user"
    damaged.unlink()
    setting, runtime = desktop_runtime(tmp_path)
    try:
        assert runtime.service.settings.external_provider_enabled is True and setting.startup_failed is False
    finally:
        runtime.shutdown()


def test_unusable_connection_data_still_fails_an_explicit_environment_variable(tmp_path, damaged):
    with pytest.raises(Exception, match="not a database"):
        desktop_runtime(tmp_path, {ENVIRONMENT_VARIABLE: "1"})


def test_a_host_that_publishes_no_endpoint_follows_only_the_environment(tmp_path):
    start(tmp_path)[0].save(True)
    for environment, expected in [({}, False), ({ENVIRONMENT_VARIABLE: "1"}, True)]:
        setting, settings = start(tmp_path, environment)
        runtime = start_runtime(settings, setting, local_data_dir=tmp_path / "local-data", start_worker=False)
        try:
            assert runtime.service.settings.external_provider_enabled is expected
            assert runtime.service.external.directory.exists() is expected
            assert setting.startup_failed is False
        finally:
            runtime.shutdown()


def test_connections_are_reset_once_per_start_and_not_when_the_endpoint_cannot_be_written(tmp_path, monkeypatch):
    start(tmp_path)[0].save(True)
    resets = []
    original = ExternalConnectionRepository.reset_client_leases
    monkeypatch.setattr(ExternalConnectionRepository, "reset_client_leases",
                        lambda store: (resets.append(1), original(store)))
    desktop_runtime(tmp_path)[1].shutdown()
    assert len(resets) == 1
    endpoint = tmp_path / "external-providers" / "host-endpoint.json"
    endpoint.unlink()
    endpoint.mkdir()
    setting, runtime = desktop_runtime(tmp_path)
    try:
        assert setting.startup_failed is True and runtime.service.settings.external_provider_enabled is False
    finally:
        runtime.shutdown()
    assert len(resets) == 1


@pytest.mark.parametrize("saved", [True, False])
def test_a_start_that_fails_for_another_reason_is_not_retried(tmp_path, monkeypatch, saved):
    attempts = []

    def fail_once(_worker):
        attempts.append(1)
        if len(attempts) == 1:
            raise RuntimeError("unrelated")

    monkeypatch.setattr(BacktestWorker, "start", fail_once)
    start(tmp_path)[0].save(saved)
    setting, settings = start(tmp_path)
    publish_endpoint(settings, setting, host="127.0.0.1", port=18079)
    with pytest.raises(RuntimeError, match="unrelated"):
        start_runtime(settings, setting, local_data_dir=tmp_path / "local-data")
    assert len(attempts) == 1 and setting.startup_failed is False


def desktop_start(data_dir: Path, value: str | None = None, mode: str = "LIVE") -> bool:
    """Start the real sidecar module up to the server and the runtime; True when connections are on."""
    endpoint = data_dir / "external-providers" / "host-endpoint.json"
    if endpoint.is_file():
        endpoint.unlink()
    code = """
import dotenv, sys, uvicorn
dotenv.load_dotenv = lambda *_, **__: False  # a developer's .env may name a real profile
from app.desktop_sidecar import serve
from app.backtest.external_provider.startup import start_runtime
from app.core.config import BACKTEST_SETTINGS, DATA_DIR, EXTERNAL_MODEL_SETTING
def stop(*_, **__):
    runtime = start_runtime(BACKTEST_SETTINGS, EXTERNAL_MODEL_SETTING, local_data_dir=DATA_DIR / 'local-data', start_worker=False)
    print('ON' if runtime.service.settings.external_provider_enabled else 'OFF', flush=True)
    runtime.shutdown()
    sys.exit(0)
uvicorn.Config = stop
serve('127.0.0.1', 18079)
"""
    # Inherited database paths would make the child publish beside a real profile.
    ignored = {ENVIRONMENT_VARIABLE, "BACKTEST_ENABLED", "BACKTEST_DB_PATH", "REPLAY_DB_PATH", "KLINES_DB_PATH",
               "CANDLESCOPE_DESKTOP_ENDPOINT_FILE"}
    environment = {key: item for key, item in os.environ.items() if key not in ignored}
    environment["CANDLE_DATA_DIR"] = str(data_dir)
    environment["CANDLESCOPE_RUNTIME_MODE"] = mode
    if value is not None:
        environment[ENVIRONMENT_VARIABLE] = value
    result = subprocess.run([sys.executable, "-c", code], env=environment, capture_output=True, text=True, timeout=60,
                            cwd=Path(__file__).resolve().parents[1])
    assert result.returncode == 0, result.stderr
    enabled = result.stdout.split()[-1] == "ON"
    assert endpoint.is_file() or not enabled
    return enabled


def test_the_desktop_app_starts_with_unusable_connection_data(tmp_path, damaged):
    assert desktop_start(tmp_path) is False


def test_the_desktop_app_starts_when_the_endpoint_file_cannot_be_written(tmp_path):
    ExternalModelSetting(tmp_path / FILE_NAME, {}).save(True)
    (tmp_path / "external-providers" / "host-endpoint.json").mkdir(parents=True)
    assert desktop_start(tmp_path) is False


def test_the_offline_profile_has_no_switch_and_follows_only_the_environment(tmp_path):
    ExternalModelSetting(tmp_path / FILE_NAME, {}).save(True)
    assert desktop_start(tmp_path, mode="LOCAL_OFFLINE") is False
    assert not (tmp_path / "external-providers").exists()
    assert desktop_start(tmp_path, "1", mode="LOCAL_OFFLINE") is True


def test_the_web_version_does_not_read_the_setting_while_importing(tmp_path):
    """The web build keeps a memory snapshot of the import, so it must not touch the data directory."""
    ExternalModelSetting(tmp_path / FILE_NAME, {}).save(True)
    code = """
import dotenv, sys
dotenv.load_dotenv = lambda *_, **__: False
sys.platform = sys.argv[1]
opened = []
sys.addaudithook(lambda event, args: opened.append(str(args[0])) if event == 'open' else None)
from app.core.config import BACKTEST_SETTINGS
print(BACKTEST_SETTINGS.external_provider_enabled, any(sys.argv[2] in path for path in opened))
"""
    environment = {key: item for key, item in os.environ.items() if key not in {ENVIRONMENT_VARIABLE, "CANDLESCOPE_RUNTIME_MODE"}}
    environment["CANDLE_DATA_DIR"] = str(tmp_path)
    for platform, expected in [("emscripten", "False False"), (sys.platform, "True True")]:
        result = subprocess.run([sys.executable, "-c", code, platform, str(tmp_path)], env=environment, capture_output=True,
                                text=True, timeout=60, cwd=Path(__file__).resolve().parents[1])
        assert result.stdout.strip() == expected, result.stderr


def test_each_desktop_start_follows_the_saved_choice_or_the_environment(tmp_path):
    assert desktop_start(tmp_path) is False
    assert not (tmp_path / "external-providers").exists()
    setting = ExternalModelSetting(tmp_path / FILE_NAME, {})
    setting.save(True)
    assert desktop_start(tmp_path) is True
    endpoint = tmp_path / "external-providers" / "host-endpoint.json"
    assert desktop_start(tmp_path, "0") is False and not endpoint.exists()
    setting.save(False)
    assert desktop_start(tmp_path) is False and not endpoint.exists()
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
                   "environmentSet": False, "restartRequired": False, "startupFailed": False}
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


def test_a_failed_start_is_reported_until_the_switch_is_turned_off(tmp_path, damaged):
    async def run():
        app, guard = api(tmp_path)
        setting, runtime = desktop_runtime(tmp_path)
        runtime.shutdown()
        app.state.external_model_setting, app.state.backtest_service = setting, runtime.service
        headers = guard.trusted_headers(user_action="external-models.save")
        async with client(app) as http:
            status = (await http.get(BASE, headers=headers)).json()
            assert status["startupFailed"] is True and status["active"] is False and status["saved"] is True
            status = (await http.post(BASE, json={"enabled": False}, headers=headers)).json()
            assert status["saved"] is False and status["restartRequired"] is False
        assert start(tmp_path)[1].external_provider_enabled is False
    asyncio.run(run())


def test_the_switch_works_when_the_plugin_platform_failed_to_start(tmp_path):
    async def run():
        app, guard = api(tmp_path)
        app.state.plugin_platform_v2_management_guard = None
        app.state.unified_management_guard = guard
        headers = guard.trusted_headers(user_action="external-models.save")
        async with client(app) as http:
            assert (await http.get(BASE)).status_code == 403
            partial = {key: value for key, value in headers.items() if key != "X-CandleScope-CSRF"}
            assert (await http.post(BASE, json={"enabled": True}, headers=partial)).status_code == 403
            assert (await http.post(BASE, json={"enabled": True}, headers=headers)).json()["saved"] is True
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
