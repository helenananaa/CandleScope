"""Retired plugin-layer code stays gone (ADR-PLUGIN-001).

These checks enforce removal, not compatibility: no product module, build
script, package script or test may import a retired module again, even lazily
inside a function.
"""
from __future__ import annotations

import ast
import importlib.util
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]

RETIRED_MODULES = (
    "app.plugin_compat_v1",
    "app.first_party_plugin_bootstrap",
    "app.trusted_extensions.api",
    "app.trusted_extensions.runtime",
)
RETIRED_FILES = (
    "frontend/desktop/trusted-extension-host.mjs",
    # Packaged smoke for executable `.csext` extensions and its probe packages.
    "frontend/scripts/trusted-extensions-desktop-smoke.mjs",
    "backend/tests/build_trusted_extension_probes.py",
    # Qualified the published schema-1 Pine bundle, which the product cannot install.
    ".github/workflows/pine-plugin-release.yml",
)
# Where a retired file could be launched from: desktop code, build and smoke
# scripts, npm scripts and CI workflows.
LAUNCHERS = (
    ("frontend/desktop", "**/*.*js"),
    ("frontend/scripts", "**/*"),
    ("frontend", "package.json"),
    (".github/workflows", "*.yml"),
)
# Python that runs in the product, the desktop build or CI.
PYTHON_ROOTS = (
    "backend/app",
    "backend/scripts",
    "backend/tests",
    "packages",
    "frontend/scripts",
    "examples",
)


def _module_of(path: Path) -> str | None:
    try:
        relative = path.relative_to(REPO / "backend")
    except ValueError:
        return None
    parts = list(relative.with_suffix("").parts)
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _imported_names(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    module = _module_of(path)
    package = (module if path.name == "__init__.py" else (module or "").rpartition(".")[0]) or ""
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                if not package:
                    continue
                base = package.split(".")[: len(package.split(".")) - (node.level - 1)]
                name = ".".join(base + ([node.module] if node.module else []))
            else:
                name = node.module or ""
            names.add(name)
            names.update(f"{name}.{alias.name}" for alias in node.names)
    return names


def _python_files():
    for root in PYTHON_ROOTS:
        base = REPO / root
        if not base.exists():
            continue
        for path in base.rglob("*.py"):
            if "node_modules" in path.parts or ".venv" in path.parts:
                continue
            yield path


def _retired(name: str) -> str | None:
    return next(
        (module for module in RETIRED_MODULES if name == module or name.startswith(module + ".")),
        None,
    )


@pytest.mark.parametrize("module", RETIRED_MODULES)
def test_retired_plugin_module_is_absent(module: str) -> None:
    assert importlib.util.find_spec(module) is None


def test_nothing_imports_a_retired_plugin_module() -> None:
    offenders = sorted(
        f"{path.relative_to(REPO)} imports {retired}"
        for path in _python_files()
        for name in _imported_names(path)
        if (retired := _retired(name)) is not None
    )
    assert offenders == []


@pytest.mark.parametrize("relative", RETIRED_FILES)
def test_retired_file_is_absent_and_unlaunched(relative: str) -> None:
    assert not (REPO / relative).exists()
    name = Path(relative).name
    users = sorted(
        str(path.relative_to(REPO))
        for root, pattern in LAUNCHERS
        for path in (REPO / root).glob(pattern)
        if path.is_file() and name in path.read_text(encoding="utf-8")
    )
    assert users == []


def test_guard_sees_lazy_imports(tmp_path: Path) -> None:
    sample = tmp_path / "sample.py"
    sample.write_text(
        "def later():\n    from app.plugin_compat_v1 import bridge\n", encoding="utf-8"
    )
    assert _retired("app.plugin_compat_v1.bridge") == "app.plugin_compat_v1"
    assert "app.plugin_compat_v1.bridge" in _imported_names(sample)
