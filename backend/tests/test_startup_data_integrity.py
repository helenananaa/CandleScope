"""Startup boundaries with isolated fixtures, without launching the desktop."""
import asyncio
import json
import sqlite3

import pytest

from app.core import startup_failure
from app.core.config import load_replay_settings
from app.data_engine.data_manager.cache_behavior import CacheAccessEvent, CacheBehaviorStore
from app.data_engine.data_manager.models import SeriesKey
from app.replay.runtime import ReplayStartupError, start_replay_runtime
from app.replay.storage import REPLAY_SCHEMA_VERSION
from app.trading_accounts.store import SCHEMA_VERSION, TradingStore


def test_corrupt_heat_cache_disables_only_optional_access_learning(tmp_path):
    path = tmp_path / "cache_behavior.sqlite"
    damaged = b"damaged cache" * 64
    path.write_bytes(damaged)
    cache = CacheBehaviorStore(path)
    key = SeriesKey("TEST", "1m")
    assert cache.snapshot()["available"] is False
    assert cache.record(CacheAccessEvent(key, "chart-active")) == {}
    assert cache.heat_for(key) is None and cache.heat_map() == {}
    assert path.read_bytes() == damaged


def test_future_trading_journal_is_refused_before_any_schema_writes(tmp_path):
    path = tmp_path / "journal.sqlite"
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE meta(key TEXT PRIMARY KEY,value TEXT NOT NULL)")
        connection.execute("INSERT INTO meta VALUES ('schema_version',?)", (str(SCHEMA_VERSION + 1),))
    connection.close()
    before = path.read_bytes()
    with pytest.raises(RuntimeError, match="newer than supported"):
        TradingStore(path)
    assert before == path.read_bytes()
    assert not path.with_name(path.name + "-wal").exists()


def test_replay_startup_reports_future_version_without_exposing_arbitrary_causes(tmp_path, monkeypatch):
    settings = load_replay_settings({"REPLAY_ENABLED": "1"}, data_dir=tmp_path, klines_db_path=tmp_path / "k.db")
    with sqlite3.connect(settings.db_path) as connection:
        connection.execute("CREATE TABLE replay_schema_version(singleton INTEGER PRIMARY KEY, version INTEGER, applied_at_ms INTEGER)")
        connection.execute("INSERT INTO replay_schema_version VALUES (1,99,1)")
    connection.close()
    failure = tmp_path / "failure.json"
    monkeypatch.setenv(startup_failure.ENVIRONMENT, str(failure))
    with pytest.raises(ReplayStartupError) as caught:
        asyncio.run(start_replay_runtime(settings))
    assert startup_failure.record(caught.value)
    payload = json.loads(failure.read_text())
    assert f"replay schema 99 is newer than supported {REPLAY_SCHEMA_VERSION}" in payload["message"]
    assert payload["code"] == "REPLAY_SCHEMA_TOO_NEW"
    wrapped = ReplayStartupError("generic startup failure")
    wrapped.__cause__ = RuntimeError("private detail")
    assert "private detail" not in startup_failure.describe(wrapped)["message"]


def test_failed_engine_does_not_hide_the_cause_behind_an_unbound_replay_core(monkeypatch):
    from types import SimpleNamespace
    from app import main

    async def broken_engine():
        raise sqlite3.DatabaseError("simulated initialization failure")

    monkeypatch.setattr(main, "app", SimpleNamespace(state=SimpleNamespace(replay_service=object())))
    monkeypatch.setattr(main, "startup_factory", lambda *_: broken_engine)
    with pytest.raises(sqlite3.DatabaseError, match="simulated initialization failure"):
        asyncio.run(main._init_data_manager())
