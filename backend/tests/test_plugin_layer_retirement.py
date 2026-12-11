"""Retired plugin-layer code stays gone (ADR-PLUGIN-001).

These checks enforce removal, not compatibility: no product module, build
script, package script or test may import a retired module again, even lazily
inside a function.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from scripts.check_architecture import dependencies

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
    # Schema-1 `.cspkg` builders and the release scripts built on them. The desktop
    # build packs unified archives; `release_lock.py` keeps the lock and wheel checks.
    "packages/candlescope-plugin-pine-compat/scripts/build_bundle.py",
    "packages/candlescope-plugin-pine-compat/scripts/qualify_release.py",
    "packages/candlescope-plugin-pine-compat/scripts/qualify_source_candidate.py",
    "packages/candlescope-plugin-pine-compat/scripts/prepare_qualified_release.py",
    "packages/candlescope-plugin-python-indicator/scripts/build_bundle.py",
)
# The v1 script runtime still backs some tests until it is deleted, but nothing
# that builds the desktop app may depend on it again.
BUILD_ONLY_RETIRED_MODULES = ("app.plugin_runtime",)
BUILD_ROOTS = (
    ("frontend/scripts", "**/*.py"),
    ("packages", "*/scripts/**/*.py"),
)
# Pine runs through ScriptRuntimeHost in these shared test fixtures and the tests built on
# them (ADR-PLUGIN-001 P1): none may start Pine through the v1 runtime again.
UNIFIED_PINE_TESTS = (
    "backend/tests/unified_pine_owner.py",
    "backend/tests/chart_calculation_browser_server.py",
    "backend/tests/test_chart_calculation_transports.py",
    "backend/tests/test_chart_calculation_ack_loss.py",
    "backend/tests/test_chart_calculation_real_bus.py",
    "backend/tests/test_chart_calculation_source_fencing.py",
    "backend/tests/test_runtime_owned_output.py",
    "backend/tests/test_indicator_calculation_owner.py",
    "backend/tests/test_pine_calculation_runtime.py",
    "backend/tests/test_runtime_stream_release.py",
    "backend/tests/test_pine_replay_clock.py",
    "backend/tests/test_pyne_removal.py",
)
# Where a retired file could be launched from: desktop code, build and smoke
# scripts, npm scripts and CI workflows.
LAUNCHERS = (
    ("frontend/desktop", "**/*.*js"),
    ("frontend/scripts", "**/*"),
    ("frontend", "package.json"),
    (".github/workflows", "*.yml"),
    (".github/workflows", "*.yaml"),
)
# Python that runs in the product, the desktop build or CI.
PYTHON_ROOTS = (
    "backend/app",
    "backend/scripts",
    "backend/tests",
    "packages",
    "frontend/scripts",
    "frontend/browser/host",
    "examples",
)


def _module_of(path: Path) -> str:
    """The import name of a backend file; elsewhere a path-shaped name that only
    resolves the file's own relative imports and can never name `app`."""
    root = next(
        (base for base in (REPO / "backend", REPO) if path.is_relative_to(base)), path.parent
    )
    parts = list(path.relative_to(root).with_suffix("").parts)
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _imported_names(path: Path) -> set[str]:
    """Static and literal dynamic imports, as the architecture check reads them."""
    return {
        dependency.target
        for dependency in dependencies(
            path.read_text(encoding="utf-8"), _module_of(path),
            is_package=path.name == "__init__.py",
        )
    }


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


def _has_code(directory: Path) -> bool:
    """A directory holds code unless every file sits in an ignored bytecode cache."""
    return any(
        path.is_file() and "__pycache__" not in path.relative_to(directory).parts
        for path in directory.rglob("*")
    )


def _loadable(module: str) -> bool:
    spec = importlib.util.find_spec(module)
    if spec is None:
        return False
    if spec.origin not in (None, "namespace"):
        return True
    # Git removes a deleted package's sources but leaves its ignored __pycache__,
    # which Python reports as an empty namespace package. That is not a restore.
    return any(_has_code(Path(location)) for location in spec.submodule_search_locations or ())


@pytest.mark.parametrize("module", RETIRED_MODULES)
def test_retired_plugin_module_is_absent(module: str) -> None:
    assert not _loadable(module)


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
        if path.is_file()
        and "__pycache__" not in path.parts
        and name.encode() in path.read_bytes()
    )
    assert users == []


def test_desktop_build_does_not_import_the_v1_runtime() -> None:
    offenders = sorted(
        f"{path.relative_to(REPO)} imports {name}"
        for root, pattern in BUILD_ROOTS
        for path in (REPO / root).glob(pattern)
        if "__pycache__" not in path.parts
        for name in _imported_names(path)
        if any(name == module or name.startswith(module + ".") for module in BUILD_ONLY_RETIRED_MODULES)
    )
    assert offenders == []


@pytest.mark.parametrize("relative", UNIFIED_PINE_TESTS)
def test_unified_pine_tests_do_not_import_the_v1_runtime(relative: str) -> None:
    path = REPO / relative
    assert path.is_file(), relative
    assert not [
        name for name in _imported_names(path)
        if any(name == module or name.startswith(module + ".") for module in BUILD_ONLY_RETIRED_MODULES)
    ]


def test_cache_only_directory_is_not_code(tmp_path: Path) -> None:
    (tmp_path / "__pycache__").mkdir()
    (tmp_path / "__pycache__" / "bridge.cpython-312.pyc").write_bytes(b"\x00\xff")
    assert not _has_code(tmp_path)
    (tmp_path / "bridge.py").write_text("", encoding="utf-8")
    assert _has_code(tmp_path)


def test_guard_sees_lazy_imports(tmp_path: Path) -> None:
    sample = tmp_path / "sample.py"
    sample.write_text(
        "def later():\n    from app.plugin_compat_v1 import bridge\n", encoding="utf-8"
    )
    assert _retired("app.plugin_compat_v1.bridge") == "app.plugin_compat_v1"
    assert "app.plugin_compat_v1.bridge" in _imported_names(sample)


def test_guard_sees_dynamic_imports(tmp_path: Path) -> None:
    sample = tmp_path / "sample.py"
    sample.write_text(
        "import importlib\n"
        "def later():\n    return importlib.import_module('app.trusted_extensions.runtime')\n",
        encoding="utf-8",
    )
    assert "app.trusted_extensions.runtime" in _imported_names(sample)
