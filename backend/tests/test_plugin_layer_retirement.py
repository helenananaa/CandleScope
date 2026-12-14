"""Retired plugin-layer code stays gone (ADR-PLUGIN-001).

These checks enforce removal, not compatibility: no product module, build
script, package script or test may import a retired module again, even lazily
inside a function.
"""
from __future__ import annotations

import ast
import importlib.util
import sys
from pathlib import Path

import pytest

from scripts.check_architecture import dependencies

REPO = Path(__file__).resolve().parents[2]

RETIRED_MODULES = (
    "app.plugin_compat_v1",
    "app.first_party_plugin_bootstrap",
    "app.trusted_extensions.api",
    "app.trusted_extensions.runtime",
    # The v1 script runtime: schema-1 bundles, runtime-registry.json, its installer
    # and supervisor. Plugins run through app.plugins.lifecycle (ADR-PLUGIN-001 P1b-3).
    "app.plugin_runtime",
    # Platform v2 Paper trading and the Live Broker (ADR-PLUGIN-001 P4, Q2). Their
    # state and audit files stay on disk; app.plugins.lifecycle.retired_trading
    # tells installs that used them at startup.
    "app.plugin_paper_v2",
    "app.plugin_live_v2",
    # The Platform v2 execution lifecycle (ADR-PLUGIN-001 P4c): CorePluginPlatform
    # and what only it used. The plugin center lists a v2 install read-only and
    # unified packages run through app.plugins.lifecycle.
    "app.plugin_core_v2.runtime",
    "app.plugin_core_v2.adapters",
    "app.plugin_core_v2.assets",
    "app.plugin_core_v2.events",
    "app.plugin_core_v2.jobs",
    "app.plugin_core_v2.local_bundle",
    "app.plugin_market_v2",
    "app.plugin_gateway_v2.endpoints",
    "app.plugin_gateway_v2.files",
    "app.plugin_gateway_v2.runtime",
    "app.plugin_security_v2.trust",
    # The v2 installer's write path and the runtime supply only it used
    # (ADR-PLUGIN-001 P4c). The predecessor reader keeps the bundle, registry and
    # receipt models in app.plugins.legacy_v2; nothing installs a v2 package.
    "app.plugin_installer_v2.installer",
    "app.plugin_installer_v2.cli",
    "app.plugin_installer_v2.probe_runner",
    "app.plugin_core_v2.runtime_providers",
    "app.plugin_runtime_registry_v3",
    # The v2 entrypoint supervisor and contribution manager (ADR-PLUGIN-001 P4c).
    # Every sidecar now runs on app.plugins.host.transport under its own caller.
    "app.plugin_host.supervisor",
    "app.plugin_platform",
    # Old package paths (ADR-PLUGIN-001 P5, Q3): the plugin layer lives under
    # app.plugins. A merge must not bring a package back at its old path.
    "app.plugin_host",
    "app.plugin_security_v2",
    "app.plugin_installer_v2",
    "app.plugin_lifecycle",
    "app.plugin_core_v2",
    "app.plugin_marketplace_v2",
    "app.plugin_github_import_v3",
    "app.trusted_extensions",
    "app.plugin_gateway_v2",
    "app.plugin_provider_v2",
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
    # Benchmarked the v1 runtime; its recorded baselines stay under docs/perf-baselines.
    "backend/scripts/plugin_platform_phase0_baseline.py",
    # Platform v2 multi-runtime and marketplace gates built on CorePluginPlatform
    # (ADR-PLUGIN-001 P4c); their recorded evidence stays under docs/.
    "backend/scripts/plugin_platform_multi_runtime_phase2.py",
    "backend/scripts/plugin_platform_multi_runtime_phase3.py",
    "backend/scripts/plugin_platform_multi_runtime_phase4.py",
    "backend/scripts/plugin_platform_multi_runtime_phase5.py",
    "backend/scripts/plugin_platform_multi_runtime_phase6.py",
    "backend/scripts/plugin_platform_multi_runtime_phase7.py",
    "backend/scripts/plugin_platform_multi_runtime_phase8.py",
    "backend/scripts/plugin_platform_multi_runtime_phase10.py",
    "backend/scripts/plugin_platform_multi_runtime_phase11_support.py",
    # Gates and managed-runtime registry builders of the deleted v2 installer.
    "backend/scripts/plugin_platform_multi_runtime_phase0.py",
    "backend/scripts/plugin_platform_multi_runtime_phase1.py",
    "backend/scripts/build_plugin_platform_phase5_registry.py",
    "backend/scripts/build_plugin_platform_phase6_registry.py",
    "backend/scripts/build_plugin_platform_phase7_registry.py",
    "backend/scripts/build_plugin_platform_phase8_registry.py",
    "backend/scripts/candlescope_runtime_registry.py",
    # Drove the deleted supervisor and contribution manager.
    "backend/scripts/plugin_platform_phase2_probe.py",
    # The SDK's v2-only reference plugins (ADR-PLUGIN-001 P4c). The first-party
    # Market Scanner package built on market_scanner.py went with it.
    "packages/candlescope-plugin-sdk/src/candlescope_plugin_sdk/platform_v2/examples/market_scanner.py",
    "packages/candlescope-plugin-sdk/src/candlescope_plugin_sdk/platform_v2/examples/paper_broker.py",
    "packages/candlescope-plugin-sdk/src/candlescope_plugin_sdk/platform_v2/examples/sandbox_view.py",
    "packages/candlescope-plugin-sdk/src/candlescope_plugin_sdk/platform_v2/examples/scheduled_notification.py",
    "packages/candlescope-plugin-sdk/src/candlescope_plugin_sdk/platform_v2/examples/integration_gateway.py",
    # Language SDKs, reference plugins and the conformance registry that spoke only
    # candlescope.plugin/2 (ADR-PLUGIN-002). Unified sidecars speak
    # candlescope.unified-entry/1. The Rust/WASM SDK and the ta4j adapter stay
    # frozen; Phase 9/11 evidence stays under docs/.
    "packages/candlescope-plugin-sdk-java/src/main/java/io/candlescope/plugin/sdk/v2/Dispatcher.java",
    "packages/candlescope-plugin-sdk-java/src/main/java/io/candlescope/plugin/sdk/v2/JsonLineServer.java",
    "packages/candlescope-plugin-sdk-java/scripts/check.py",
    "packages/candlescope-plugin-sdk-typescript/src/index.mts",
    "packages/candlescope-plugin-sdk-typescript/release/candlescope-plugin-sdk-node-0.1.0.tgz",
    "packages/candlescope-plugin-sdk-typescript/scripts/check.py",
    "examples/plugin-platform-native-rust/src/main.rs",
    "examples/plugin-platform-node-typescript/runtime/sdk.mjs",
    "examples/plugin-platform-node-typescript/scripts/build_release.py",
    "examples/plugin-platform-wasm-rust/src/main.rs",
    "examples/plugin-platform-wasm-rust/runtime/main.wasm",
    "examples/plugin-platform-wasm-rust/scripts/build_release.py",
    "examples/plugin-platform-wasm-rust/scripts/wasmtime_policy.py",
    "packages/plugin-conformance/check.py",
    "packages/plugin-conformance/suite.json",
    "backend/scripts/plugin_platform_multi_runtime_phase9.py",
    "backend/scripts/plugin_platform_multi_runtime_phase11_sdk.py",
    "backend/scripts/plugin_platform_multi_runtime_phase11_ta4j.py",
    "backend/scripts/plugin_platform_multi_runtime_phase11_regression.py",
    "backend/scripts/plugin_platform_multi_runtime_phase11_browser_evidence.py",
    "backend/tests/test_plugin_platform_multi_runtime_phase9.py",
    "backend/tests/plugin_platform_native_testkit.py",
    "backend/tests/plugin_platform_node_testkit.py",
    "backend/tests/plugin_platform_wasm_testkit.py",
    "backend/tests/plugin_platform_java_testkit.py",
    # The SDK's chart-layer, market-consumer, Render IR v2 and Paper models; the
    # capabilities were retired by ADR-PLUGIN-001 Q1 and Q2.
    "packages/candlescope-plugin-sdk/src/candlescope_plugin_sdk/platform_v2/chart.py",
    "packages/candlescope-plugin-sdk/src/candlescope_plugin_sdk/platform_v2/market.py",
    "packages/candlescope-plugin-sdk/src/candlescope_plugin_sdk/platform_v2/paper.py",
    "packages/candlescope-plugin-sdk/src/candlescope_plugin_sdk/platform_v2/render.py",
    "packages/candlescope-plugin-sdk/tests/test_platform_v2_market_render.py",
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
    """Whether a backend module's source is on disk.

    Read from the files, not imported: importing a parent package needs
    dependencies the retirement workflow does not install, and a missing
    dependency must not pass for a deleted module. ADR-PLUGIN-001 P5 also
    retires whole parent packages, which `find_spec` cannot look inside.
    """
    base = REPO / "backend" / Path(*module.split("."))
    if base.with_suffix(".py").is_file():
        return True
    # Git removes a deleted package's sources but leaves its ignored __pycache__,
    # which Python reports as an empty namespace package. That is not a restore.
    return base.is_dir() and _has_code(base)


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


def test_guard_matches_retired_packages_not_their_namesakes() -> None:
    assert _retired("app.plugin_runtime.errors") == "app.plugin_runtime"
    assert _retired("app.plugin_runtime_extras.service") is None


def test_guard_sees_dynamic_imports(tmp_path: Path) -> None:
    sample = tmp_path / "sample.py"
    sample.write_text(
        "import importlib\n"
        "def later():\n    return importlib.import_module('app.trusted_extensions.runtime')\n",
        encoding="utf-8",
    )
    assert "app.trusted_extensions.runtime" in _imported_names(sample)


def _module_file(import_root: Path, name: str) -> Path | None:
    base = import_root.joinpath(*name.split("."))
    for candidate in (base.with_suffix(".py"), base / "__init__.py"):
        if candidate.is_file():
            return candidate
    return None


def _defined_names(source: Path) -> set[str]:
    """Names a module binds at top level: definitions, assignments and imports."""
    names: set[str] = set()
    for node in ast.parse(source.read_text(encoding="utf-8"), filename=str(source)).body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            names.update((alias.asname or alias.name).split(".")[0] for alias in node.names)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            names.update(item.id for target in targets for item in ast.walk(target)
                         if isinstance(item, ast.Name))
    return names


def _unresolved_relative_imports(root: Path, package: str, import_root: Path) -> list[str]:
    """Relative imports, lazy ones inside functions included, that name nothing.

    `from .x import y` must name a module file; `from . import y` must name a
    sibling module or a name the package binds. Resolved against the files on
    disk from `import_root`, so the check needs none of the packages'
    dependencies (this workflow installs only pytest).
    """
    unresolved: list[str] = []
    for path in sorted(root.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        parts = (package, *path.relative_to(root).with_suffix("").parts)
        current = ".".join(parts[:-1])  # the package a module (or __init__) imports from
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.ImportFrom) or not node.level:
                continue
            target = importlib.util.resolve_name("." * node.level + (node.module or ""), current)
            found = _module_file(import_root, target)
            if found is None:
                unresolved.append(f"{path.relative_to(root).as_posix()}:{node.lineno}:{target}")
            elif node.module is None:
                bound = _defined_names(found) if found.name == "__init__.py" else set()
                for alias in node.names:
                    if alias.name != "*" and alias.name not in bound and _module_file(
                        import_root, f"{target}.{alias.name}"
                    ) is None:
                        unresolved.append(
                            f"{path.relative_to(root).as_posix()}:{node.lineno}:{target}.{alias.name}"
                        )
    return unresolved


def test_plugin_package_relative_imports_name_existing_modules() -> None:
    # ADR-PLUGIN-001 P5 moved the plugin packages under app.plugins. A lazy import
    # only fails on the path that reaches it, so check every one statically.
    root = REPO / "backend" / "app" / "plugins"
    assert root.is_dir()
    assert _unresolved_relative_imports(root, "app.plugins", REPO / "backend") == []


def test_relative_import_guard_fails_closed_for_a_moved_lazy_import(tmp_path: Path) -> None:
    # Two levels, like app.plugins: `from ...` leaves the checked package.
    package = tmp_path / "top" / "relative_guard_fixture"
    (package / "inner").mkdir(parents=True)
    (tmp_path / "top" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "top" / "outside.py").write_text("", encoding="utf-8")
    (package / "__init__.py").write_text("from .helper import exported\n", encoding="utf-8")
    (package / "helper.py").write_text("", encoding="utf-8")
    (package / "inner" / "__init__.py").write_text("", encoding="utf-8")
    (package / "inner" / "moved.py").write_text(
        "from .. import helper, exported\n"
        "from ..helper import value\n"
        "def run():\n"
        "    from .helper import value\n"
        "    from . import missing_sibling\n"
        "    from ... import outside\n",
        encoding="utf-8",
    )
    assert _unresolved_relative_imports(package, "top.relative_guard_fixture", tmp_path) == [
        "inner/moved.py:4:top.relative_guard_fixture.inner.helper",
        "inner/moved.py:5:top.relative_guard_fixture.inner.missing_sibling",
    ]


def test_retired_module_check_reads_files_not_imports(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(sys.modules[__name__], "REPO", tmp_path)
    package = tmp_path / "backend" / "app" / "restored"
    package.mkdir(parents=True)
    # The parent imports a dependency nobody installed; the file is still there.
    (package / "__init__.py").write_text("import not_installed_dependency\n", encoding="utf-8")
    (package / "endpoints.py").write_text("", encoding="utf-8")
    (package / "__pycache__").mkdir()
    (package / "__pycache__" / "files.cpython-312.pyc").write_bytes(b"\x00")
    assert _loadable("app.restored.endpoints")
    assert _loadable("app.restored")
    assert not _loadable("app.restored.files")
    assert not _loadable("app.missing.endpoints")
