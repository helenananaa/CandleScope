from __future__ import annotations

import ast
import importlib.util
from pathlib import Path

import pytest


BACKEND_ROOT = Path(__file__).parents[1]
REPLAY_ROOT = BACKEND_ROOT / "app" / "replay"

FORBIDDEN_MODULE_PREFIXES = (
    "app.data_engine.data_manager",
    "app.indicator.data_manager_bridge",
)
FORBIDDEN_MODULE_PARTS = {
    "api_key",
    "api_keys",
    "credentials",
    "private_api",
    "private_trading",
    "signing",
    "trading_client",
}
FORBIDDEN_SYMBOLS = {"DataManager", "EventBus", "SignedOrderClient", "TradingClient"}
DOMAIN_FORBIDDEN_MODULES = {"fastapi", "sqlite3", "starlette", "websockets"}


def _imports(path: Path) -> list[tuple[str, str | None, int]]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    imports: list[tuple[str, str | None, int]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports.extend((alias.name, None, node.lineno) for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            imports.extend((module, alias.name, node.lineno) for alias in node.names)
    return imports


def _forbidden_replay_imports(root: Path) -> list[str]:
    violations: list[str] = []
    for path in sorted(root.rglob("*.py")):
        for module, symbol, line in _imports(path):
            parts = set(module.lower().split("."))
            forbidden_module = module.startswith(FORBIDDEN_MODULE_PREFIXES) or bool(
                parts & FORBIDDEN_MODULE_PARTS
            )
            if forbidden_module or symbol in FORBIDDEN_SYMBOLS:
                violations.append(f"{path.relative_to(root)}:{line}:{module}:{symbol or ''}")
    return violations


def _unresolved_relative_imports(root: Path, package: str) -> list[str]:
    """Return relative imports, lazy ones inside functions included, that name no module."""
    unresolved: list[str] = []
    for path in sorted(root.rglob("*.py")):
        parts = (package, *path.relative_to(root).with_suffix("").parts)
        current = ".".join(parts[:-1])  # the package a module (or __init__) imports from
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"), filename=str(path))):
            if not isinstance(node, ast.ImportFrom) or not node.level:
                continue
            target = importlib.util.resolve_name("." * node.level + (node.module or ""), current)
            try:
                found = importlib.util.find_spec(target) is not None
            except ModuleNotFoundError:
                found = False
            if not found:
                unresolved.append(f"{path.relative_to(root).as_posix()}:{node.lineno}:{target}")
    return unresolved


def test_replay_relative_imports_name_existing_modules() -> None:
    # A lazy import only fails on the path that reaches it, so check them all statically.
    assert _unresolved_relative_imports(REPLAY_ROOT, "app.replay") == []


def test_relative_import_guard_fails_closed_for_moved_lazy_import(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    package = tmp_path / "relative_guard_fixture"
    (package / "inner").mkdir(parents=True)
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "helper.py").write_text("", encoding="utf-8")
    (package / "inner" / "__init__.py").write_text("", encoding="utf-8")
    (package / "inner" / "moved.py").write_text(
        "from .. import helper\n"
        "def run():\n"
        "    from .helper import value\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    assert _unresolved_relative_imports(package, "relative_guard_fixture") == [
        "inner/moved.py:3:relative_guard_fixture.inner.helper",
    ]


def test_replay_package_has_no_live_bus_or_private_trading_imports() -> None:
    assert REPLAY_ROOT.is_dir()
    assert _forbidden_replay_imports(REPLAY_ROOT) == []


def test_replay_import_guard_fails_closed_for_forbidden_fixture(tmp_path: Path) -> None:
    package = tmp_path / "replay"
    package.mkdir()
    (package / "bad.py").write_text(
        "from app.data_engine.data_manager import DataManager\n"
        "from app.data_engine.data_manager.event_bus import EventBus\n"
        "from app.exchanges.private_trading import SignedOrderClient\n",
        encoding="utf-8",
    )
    violations = _forbidden_replay_imports(package)
    assert len(violations) == 3


def test_domain_models_and_errors_do_not_depend_on_transport_or_storage() -> None:
    domain_paths = (
        REPLAY_ROOT / "models.py",
        REPLAY_ROOT / "errors.py",
        REPLAY_ROOT / "training" / "models.py",
        REPLAY_ROOT / "training" / "commands.py",
        REPLAY_ROOT / "training" / "events.py",
    )
    for domain_path in domain_paths:
        assert domain_path.is_file(), domain_path
        imported_modules = {
            module.split(".", 1)[0] for module, _, _ in _imports(domain_path)
        }
        assert imported_modules.isdisjoint(DOMAIN_FORBIDDEN_MODULES), domain_path.name
