"""The host-contracts receipt needs both unified archive smoke tests to pass."""
from __future__ import annotations

import importlib.util
from pathlib import Path

# Loaded by path: the gate runs pytest from backend/, where `scripts` is another package.
_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "qualify_host_contracts.py"
_SPEC = importlib.util.spec_from_file_location("pine_qualify_host_contracts", _SCRIPT)
qualify = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(qualify)

PYTHON_SMOKE = "test_python_indicator_runs_from_bundled_activation"
PINE_SMOKE = "test_host_pine_engine_oracle"


def _report(tmp_path: Path, *cases: str) -> Path:
    path = tmp_path / "host-contracts.xml"
    path.write_text("<testsuites><testsuite>" + "".join(cases) + "</testsuite></testsuites>", encoding="utf-8")
    return path


def test_passing_smoke_tests_qualify_with_or_without_a_module_name(tmp_path: Path) -> None:
    # A run that also collects the engine's own tests leaves classname empty (seen on CI);
    # a backend-only run names the module.
    report = _report(
        tmp_path,
        f'<testcase classname="" name="{PYTHON_SMOKE}"/>',
        f'<testcase classname="tests.test_strategy_run_oracles_pine" name="{PINE_SMOKE}[book]"/>',
    )
    assert qualify.archive_smoke_failures(report) == []


def test_skipped_failed_or_missing_smoke_tests_block_the_receipt(tmp_path: Path) -> None:
    report = _report(
        tmp_path,
        f'<testcase classname="" name="{PYTHON_SMOKE}"><skipped message="no descriptor"/></testcase>',
        '<testcase classname="" name="test_unrelated"/>',
    )
    assert qualify.archive_smoke_failures(report) == [
        f"test_unified_script_runtime::{PYTHON_SMOKE}",
        f"test_strategy_run_oracles_pine::{PINE_SMOKE}",
    ]
    failed = _report(tmp_path, f'<testcase classname="" name="{PINE_SMOKE}"><failure message="x"/></testcase>')
    assert f"test_strategy_run_oracles_pine::{PINE_SMOKE}" in qualify.archive_smoke_failures(failed)


def test_another_module_with_the_same_test_name_does_not_count(tmp_path: Path) -> None:
    report = _report(
        tmp_path,
        f'<testcase classname="tests.test_other" name="{PYTHON_SMOKE}"/>',
        f'<testcase classname="" name="{PINE_SMOKE}"/>',
    )
    assert qualify.archive_smoke_failures(report) == [f"test_unified_script_runtime::{PYTHON_SMOKE}"]
