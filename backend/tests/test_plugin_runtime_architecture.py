from __future__ import annotations

import ast
from pathlib import Path


BACKEND_ROOT = Path(__file__).parents[1]
REPOSITORY_ROOT = BACKEND_ROOT.parent


def _imported_modules(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules.add(node.module)
    return modules


def test_backend_installs_the_shared_sdk_contract_from_the_monorepo() -> None:
    requirements = (
        (BACKEND_ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines()
    )
    assert requirements[0] == "-e ../packages/candlescope-plugin-sdk"


def test_phase4_indicator_router_depends_only_on_generic_host_contracts() -> None:
    routing_files = [
        BACKEND_ROOT / "app" / "indicator" / "runtime_routes.py",
        BACKEND_ROOT / "app" / "indicator" / "runtime_service.py",
    ]
    for path in routing_files:
        source = path.read_text(encoding="utf-8")
        assert "pyne_runtime" not in source
        assert "pine_compat" not in source
        assert "execute_pyne_script" not in source


def test_wheel_install_is_offline_wheel_only_and_never_mutates_backend_python() -> None:
    wheel_install = (
        BACKEND_ROOT / "app" / "core" / "python_wheel_install.py"
    ).read_text(encoding="utf-8")

    for forbidden in (
        "urllib",
        "requests",
        "httpx",
        "pip wheel",
        "setup.py",
        "build_sdist",
    ):
        assert forbidden not in wheel_install
    assert '"--no-index"' in wheel_install
    assert '"--no-deps"' in wheel_install
    assert '"--only-binary=:all:"' in wheel_install
    assert '"--isolated"' in wheel_install
    assert '"--target"' in wheel_install


def test_candlescope_contains_no_pyne_runtime_snapshot_or_in_process_facade() -> None:
    assert not (REPOSITORY_ROOT / "packages" / "pyne-runtime").exists()
    assert not (BACKEND_ROOT / "app" / "indicator" / "pyne").exists()

    for root in (
        BACKEND_ROOT / "app" / "api",
        BACKEND_ROOT / "app" / "indicator",
    ):
        for path in root.rglob("*.py"):
            imports = _imported_modules(path)
            assert not any(
                module == "pyne_runtime"
                or module.startswith("pyne_runtime.")
                or module == "app.indicator.pyne"
                or module.startswith("app.indicator.pyne.")
                for module in imports
            ), f"{path} still imports an in-process Pyne runtime"
