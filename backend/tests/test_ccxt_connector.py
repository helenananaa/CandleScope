"""The CCXT connector's compatibility contract (ADR-DATA-002 D6c)."""
from __future__ import annotations

import asyncio
import json
from types import ModuleType

import pytest

from app.exchanges.ccxt_ext import connector
from app.exchanges.ccxt_ext.connector import (
    ACCEPTED_RANGE,
    QUALIFIED_VERSION,
    ConnectorStatus,
    inspect_connector,
    version_accepted,
)

COMMIT = "1" * 40


def _fake_ccxt(version: str, *, upstream: str | None = None, schemas: dict | None = None,
               missing: str | None = None) -> ModuleType:
    module = ModuleType("fake_ccxt")
    module.__version__ = version
    declared = {
        "binance": connector.USDM_KLINE_SCHEMA,
        "binanceusdm": connector.USDM_KLINE_SCHEMA,
        "okx": connector.OKX_KLINE_SCHEMA,
        **(schemas or {}),
    }
    for exchange_id, methods in connector.REQUIRED_FORK_METHODS.items():
        attributes = {name: (lambda self: None) for name in methods if name != missing}
        if "candlescope_kline_contract" in attributes:
            schema = declared[exchange_id]
            attributes["candlescope_kline_contract"] = (
                lambda self, schema=schema: {"upstream": upstream or version, "schema": schema}
            )
        setattr(module, exchange_id, type(exchange_id, (), attributes))
    return module


def _build(monkeypatch, record: dict | None) -> None:
    monkeypatch.setattr(connector, "_read_build", lambda module: record)


def _lock(tmp_path, version: str = QUALIFIED_VERSION, commit: str = COMMIT):
    path = tmp_path / "lock.json"
    path.write_text(json.dumps({"upstream_version": version, "source_commit": commit}))
    return path


def _record(version: str, commit: str = COMMIT) -> dict:
    return {"upstream_version": version, "source_commit": commit, "schema": connector.USDM_KLINE_SCHEMA}


@pytest.mark.parametrize(("version", "accepted"), [
    ("4.5.60", True), ("4.5.61", True), ("4.5.999", True),
    ("4.5.59", False), ("4.6.0", False), ("5.0.0", False),
    ("4.5.60rc1", False), ("4.5", False), ("", False), (None, False),
])
def test_runtime_accepts_the_same_minor_from_the_qualified_patch(version, accepted):
    assert ACCEPTED_RANGE == ">=4.5.60,<4.6"
    assert version_accepted(version) is accepted


def test_the_installed_fork_is_the_qualified_build():
    status = inspect_connector()
    assert status.compatible, status.problems
    assert status.qualified
    assert status.version == QUALIFIED_VERSION
    assert status.kline_contracts == {
        "binance": connector.USDM_KLINE_SCHEMA,
        "binanceusdm": connector.USDM_KLINE_SCHEMA,
        "okx": connector.OKX_KLINE_SCHEMA,
    }
    lock = json.loads(connector.LOCK_PATH.read_text())
    assert status.source_commit == lock["source_commit"]


def test_a_newer_patch_with_the_same_contract_loads_but_is_not_qualified(monkeypatch, tmp_path):
    _build(monkeypatch, _record("4.5.61", "2" * 40))
    status = inspect_connector(_fake_ccxt("4.5.61"), lock_path=_lock(tmp_path))
    assert status.compatible, status.problems
    assert not status.qualified
    assert status.to_dict()["status"] == "loaded"


def test_the_locked_build_is_qualified(monkeypatch, tmp_path):
    _build(monkeypatch, _record(QUALIFIED_VERSION))
    status = inspect_connector(_fake_ccxt(QUALIFIED_VERSION), lock_path=_lock(tmp_path))
    assert status.compatible and status.qualified


@pytest.mark.parametrize(("module", "record", "problem"), [
    (lambda: _fake_ccxt("4.6.0"), _record("4.6.0"), "outside >=4.5.60,<4.6"),
    (lambda: _fake_ccxt("4.5.60"), None, "plain CCXT"),
    (lambda: _fake_ccxt("4.5.60"), {**_record("4.5.60"), "source_commit": ""}, "no source commit"),
    (lambda: _fake_ccxt("4.5.60"), _record("4.5.61"), "build record is for ccxt 4.5.61"),
    (lambda: _fake_ccxt("4.5.60"), {**_record("4.5.60"), "schema": "x"}, "declares schema 'x'"),
    (lambda: _fake_ccxt("4.5.60", missing="fetch_candlescope_klines"), _record("4.5.60"),
     "binance lacks the fork K-line API (fetch_candlescope_klines)"),
    (lambda: _fake_ccxt("4.5.60", schemas={"okx": "candlescope.okx.kline.v2"}), _record("4.5.60"),
     "okx declares K-line schema 'candlescope.okx.kline.v2'"),
    (lambda: _fake_ccxt("4.5.60", upstream="4.5.59"), _record("4.5.60"),
     "K-line contract is for ccxt 4.5.59"),
])
def test_builds_outside_the_contract_are_refused(monkeypatch, tmp_path, module, record, problem):
    _build(monkeypatch, record)
    status = inspect_connector(module(), lock_path=_lock(tmp_path))
    assert not status.compatible
    assert not status.qualified
    assert any(problem in item for item in status.problems), status.problems
    assert status.to_dict()["status"] == "refused"


@pytest.fixture
def refused(monkeypatch):
    status = ConnectorStatus(version="4.6.1", source_commit=None,
                             problems=("ccxt 4.6.1 is outside >=4.5.60,<4.6",))
    monkeypatch.setattr(connector, "_status", status)
    return status


def test_require_names_the_range_and_the_problems(refused):
    with pytest.raises(connector.CcxtCompatibilityError) as error:
        connector.require_compatible_connector()
    assert ACCEPTED_RANGE in str(error.value) and "4.6.1 is outside" in str(error.value)


def test_a_refused_connector_leaves_ccxt_out_and_the_rest_of_the_registry_in(monkeypatch, refused):
    from app.exchanges import registry as registry_module
    from app.exchanges.ccxt_ext.catalog import ccxt_catalog_summary
    from app.exchanges.registry import ExchangeRegistry

    fresh = ExchangeRegistry()
    monkeypatch.setattr(registry_module, "_registry", fresh)
    loaded = registry_module.bootstrap_default_adapters()
    assert loaded is fresh
    assert loaded.has("twelvedata") and loaded.has("alpaca")
    assert not loaded.has("binance") and not loaded.has("okx") and not loaded.has("bybit")
    connectors = loaded.diagnostics()["connectors"]
    assert connectors == [{
        "connector_id": "ccxt", "venues": [], "compatibility": refused.to_dict(),
    }]
    summary = ccxt_catalog_summary()
    assert summary["connector"]["status"] == "refused" and summary["rest_exchange_ids"] == 0


def test_a_compatible_connector_registers_its_venues_with_the_status(monkeypatch):
    from app.exchanges import registry as registry_module
    from app.exchanges.registry import ExchangeRegistry

    fresh = ExchangeRegistry()
    monkeypatch.setattr(registry_module, "_registry", fresh)
    loaded = registry_module.bootstrap_default_adapters()
    assert loaded.has("binance") and loaded.has("okx")
    (ccxt_entry,) = [item for item in loaded.diagnostics()["connectors"] if item["connector_id"] == "ccxt"]
    assert ccxt_entry["compatibility"]["status"] == "loaded"
    assert ccxt_entry["compatibility"]["qualified"] is True
    assert "binance" in ccxt_entry["venues"]


def test_support_diagnostics_report_the_connector(refused):
    from app.core.support_diagnostics import connector_diagnostics

    assert connector_diagnostics() == [{
        "id": "ccxt", "status": "refused", "version": "4.6.1", "build": None,
        "accepted": ACCEPTED_RANGE, "qualified": False, "qualified_version": QUALIFIED_VERSION,
        "problem_count": 1,
    }]


def test_support_diagnostics_report_the_qualified_build():
    from app.core.support_diagnostics import connector_diagnostics

    (entry,) = connector_diagnostics()
    assert entry["status"] == "loaded" and entry["qualified"] is True
    assert entry["version"] == QUALIFIED_VERSION and len(entry["build"]) == 12


def test_account_sync_refuses_a_refused_connector(tmp_path, refused):
    from app.readonly_accounts.normalization import AccountDataError
    from app.readonly_accounts.service import ReadOnlyAccountService
    from app.readonly_accounts.sync import CONNECTOR_REFUSED, TERMINAL_ERRORS, error_code

    made = []
    service = ReadOnlyAccountService(tmp_path, client_factory=lambda *args, **kwargs: made.append(1))
    with pytest.raises(AccountDataError) as error:
        service._client({"apiKey": "k"})
    assert error.value.code == CONNECTOR_REFUSED == "ACCOUNT_CONNECTOR_INCOMPATIBLE"
    assert error_code(error.value) == CONNECTOR_REFUSED and CONNECTOR_REFUSED in TERMINAL_ERRORS
    assert made == []
    asyncio.run(service.close())


def test_source_klines_record_the_installed_build(monkeypatch):
    from app.exchanges.ccxt_ext import fork_kline

    status = ConnectorStatus(version="4.5.61", source_commit="2" * 40)
    monkeypatch.setattr(connector, "_status", status)
    recorded = []

    class _Message:
        def __init__(self):
            self.payload = {}

    def normalize(message, descriptor):
        recorded.append(message.payload["_source_build"])
        raise RuntimeError("stop after stamping")

    monkeypatch.setattr(fork_kline, "normalize_fork_kline", normalize)
    with pytest.raises(RuntimeError, match="stop after stamping"):
        asyncio.run(fork_kline.prepare_source_messages([_Message()], descriptor=None))
    assert recorded == [{
        "source_commit": "2" * 40, "upstream_version": "4.5.61",
        "schema": connector.USDM_KLINE_SCHEMA,
    }]


# Modules outside ``ccxt_ext`` that may import CCXT, and why. Anything new goes
# through the connector package instead (ADR-DATA-002 §7.3, D6c).
CCXT_IMPORTS_OUTSIDE_THE_CONNECTOR = {
    # Account contribution: ``ReadOnlyAccountService._client`` asks the connector first.
    "app/readonly_accounts/okx.py",
    "app/readonly_accounts/sync.py",
    # Classifies CCXT quota errors raised through the shared proxy transport.
    "app/data_engine/ingestion/transport.py",
}


def test_ccxt_is_imported_only_inside_the_connector_boundary():
    import ast
    from pathlib import Path

    backend = Path(__file__).resolve().parents[1]
    found = set()
    for path in (backend / "app").rglob("*.py"):
        relative = path.relative_to(backend).as_posix()
        if relative.startswith("app/exchanges/ccxt_ext/"):
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=relative)
        for node in ast.walk(tree):
            names = (
                [alias.name for alias in node.names] if isinstance(node, ast.Import)
                else [node.module or ""] if isinstance(node, ast.ImportFrom) and node.level == 0
                else []
            )
            if any(name == "ccxt" or name.startswith("ccxt.") for name in names):
                found.add(relative)
    assert found == CCXT_IMPORTS_OUTSIDE_THE_CONNECTOR
