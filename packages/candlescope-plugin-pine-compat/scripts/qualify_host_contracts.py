"""Qualify the pinned release engine wheel with the bridge and the unified Pine and Python archives."""
from __future__ import annotations
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import xml.etree.ElementTree as ET

# Tests that start the exported unified archives; the receipt needs each of them to pass.
ARCHIVE_SMOKE_TESTS = (
    ("test_unified_script_runtime", "test_python_indicator_runs_from_bundled_activation"),
    ("test_strategy_run_oracles_pine", "test_host_pine_engine_oracle"),
)


def archive_smoke_failures(junit: Path) -> list[str]:
    # The report names a case's module only when pytest can place it under the rootdir; with the
    # engine's own tests in the same run the classname is empty. Both test names are unique.
    passed = {
        (case.get("classname", "").rpartition(".")[2], case.get("name", "").partition("[")[0])
        for case in ET.parse(junit).getroot().iter("testcase")
        if not any(child.tag in {"failure", "error", "skipped"} for child in case)
    }
    return [
        f"{module}::{name}" for module, name in ARCHIVE_SMOKE_TESTS
        if (module, name) not in passed and ("", name) not in passed
    ]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--cache", type=Path, required=True)
    parser.add_argument("--uv", default="uv")
    args = parser.parse_args()
    repo = Path(__file__).resolve().parents[3]
    output = args.output.resolve()
    recipe = json.loads((repo / "frontend/scripts/desktop-plugin-sources.json").read_text(encoding="utf-8"))
    engine_version = recipe["engines"]["pine-compat-runtime"]["version"]
    subprocess.run([sys.executable, str(repo / "frontend/scripts/prepare-desktop-plugins.py"),
                    "--output", str(output), "--cache", str(args.cache.resolve()),
                    "--uv", args.uv, "--qualification"], check=True)
    # The engine and package tests import the Pine wheels from this interpreter. The Python
    # indicator runs only from its unified archive, whose sidecar uses this interpreter too:
    # keep its wheel out, so an archive that lacks the module cannot pass on an installed copy.
    wheels = [wheel for wheel in output.glob("*.whl")
              if not wheel.name.startswith("candlescope_plugin_python_indicator-")]
    subprocess.run([sys.executable, "-m", "pip", "install", "--no-index", "--no-deps", "--force-reinstall",
                    *map(str, wheels)], check=True)
    # Look as the sidecar does (-I): only an installed copy it could import counts.
    subprocess.run([sys.executable, "-I", "-c", "import importlib.util as u; "
                    "assert u.find_spec('candlescope_plugin_python_indicator') is None, "
                    "'uninstall candlescope-plugin-python-indicator before qualifying its archive'"], check=True)
    subprocess.run([sys.executable, "-c", "import sys, importlib.metadata as m, pine_compat as p; from candlescope_plugin_pine_compat.bar_grids import supported; assert m.version('pine-compat-runtime') == sys.argv[1], m.version('pine-compat-runtime'); assert supported(p), 'host bar calendars'; assert p.EVENT_REQUEST_SERIES_CONTRACT == 'renko-event-rows/1'; assert p.ORDERED_CHART_INPUT_CONTRACT == 'ordered-chart-input/1'", engine_version], check=True)
    env = {**os.environ, "NATIVE_CALENDAR_TEST": "1", "NATIVE_TEST_PYTHON": sys.executable,
           "NATIVE_TEST_PINE_PYTHON": sys.executable, "PINE_EVENT_TEST_PYTHON": sys.executable,
           "CANDLESCOPE_TEST_QUALIFIED_PINE_DESCRIPTOR": str(output / "unified-pine.json"),
           "CANDLESCOPE_TEST_QUALIFIED_PYTHON_DESCRIPTOR": str(output / "unified-python.json"),
           "DATA_DIR": str(output / "data"), "CANDLE_DATA_DIR": str(output / "data"),
           "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
           # The startup and Pyne regressions boot the live app; an inherited offline mode must not.
           "CANDLESCOPE_RUNTIME_MODE": "LIVE"}
    cases = [output / "engine-source/python/tests" / name for name in (
        "test_renko_event_requests.py", "test_realtime_session.py",
        "test_bar_calendars.py", "test_external_ordered_chart_contract.py",
        "test_external_ordered_chart_events.py", "test_ordered_chart_input.py",
        # Frozen candle grids as host bar calendars, pinned upstream.
        "test_bar_calendar_grids.py",
        # ADR-BACKTEST-015 O1 (B-157a): an extended fixed history equals the complete dataset.
        "test_historical_extension.py")]
    cases += [repo / "packages/candlescope-plugin-pine-compat/tests" / name for name in (
        "test_runtime.py", "test_native_sessions.py", "test_event_strategy.py", "test_chart_indicator_input.py",
        "test_host_completion.py", "test_host_boundary_inputs.py", "test_prefix_reply.py",
        # Frozen candle windows as host bar calendars (the former host-bar-boundaries/1 scenarios).
        # Its basename differs from the engine's own test_bar_calendar_grids.py, which this run
        # also collects: pytest imports both test directories as top-level modules.
        "test_plugin_bar_calendar_grids.py",
        "test_ordered_chart_strategy.py", "test_chart_event_stream.py", "test_native_follow.py",
        # The receipt below needs both unified archive smoke tests to pass.
        "test_qualify_host_contracts.py")]
    cases += [repo / "backend/tests" / name for name in (
        "test_native_calendar_basis.py", "test_native_fixed_anchor.py",
        "test_pine_prefix_reply.py", "test_pyne_removal.py", "test_native_chart_indicator_input.py",
        "test_chart_signal_native_runs.py", "test_chart_event_series.py",
        "test_pine_chart_events.py", "test_native_chart_events.py", "test_chart_pine_bar_callbacks.py",
        "test_unified_script_runtime.py",
        "test_preview_update_requirements.py", "test_event_bus_routing_index.py",
        "test_deferred_component_preview.py", "test_deferred_component_preview_pipeline.py",
        "test_deferred_component_preview_prefix.py",
        "test_deferred_component_preview_source_window.py",
        "test_deferred_component_preview_continuation.py",
        "test_closed_component_retention.py",
        "test_forming_component_retention.py",
        "test_source_window_recovery.py",
        "test_history_prefix.py", "test_history_prefix_overlay.py",
        "test_history_prefix_runtime.py", "test_history_prefix_retention.py",
        "test_history_fetch_stream.py", "test_history_fetch_stream_engine.py",
        "test_chart_calculation_real_bus.py", "test_chart_calculation_ack_loss.py",
        "test_chart_calculation_source_fencing.py", "test_chart_calculation_transports.py",
        # ADR-PLUGIN-001 P2 (#152): live updates send only the changed bars and range,
        # also after a rollback to an archive that drops bar patches.
        "test_chart_calculation_increments.py",
        # Retained Pine outputs, calculation ownership and stream release through ScriptRuntimeHost.
        "test_runtime_owned_output.py", "test_indicator_calculation_owner.py",
        "test_pine_calculation_runtime.py", "test_runtime_stream_release.py",
        # Replay indicators keep the captured clock across a retry and a sidecar replacement.
        "test_pine_replay_clock.py",
        # ADR-BACKTEST-015 P0: financial oracles (host BAR, Python, aggTrade, FORWARD; Pine paths).
        "test_strategy_run_oracles.py", "test_strategy_run_oracles_pine.py", "test_run_result_pine.py",
        # ADR-BACKTEST-015 P2: Pine runs through the run facade.
        "test_strategy_runs_pine.py",
        # ADR-BACKTEST-015 P6: every bar-family fill clock x account model keeps its kernel digests,
        # and practice accounts keep their behaviour while their model becomes the shared one (P6e).
        "test_kernel_baselines.py", "test_practice_baselines.py", "test_practice_clock.py",
        "test_practice_runs.py",
        # Pine strategies in replay: native and external replay reveal and restore, and the
        # research page's selected Pine version keeps its frozen libraries and parameters.
        "test_native_replay.py", "test_external_replay.py", "test_research_selected_version.py",
        # ADR-BACKTEST-015 O1 (B-157a): extended Pine FOLLOW rebuilds equal full runs.
        "test_native_follow_sessions.py",
        # B-333b: a Pine forward run restarted mid-way equals the fixed Host run.
        "test_continuous_pine_engine.py",
        # ADR-DATA-002 §7.6: a bar a stock session cuts short executes at the session close.
        "test_pine_session_close_clock.py")]
    # Confirm every required file exists: a renamed gate must never silently disappear.
    for case in cases:
        if not case.is_file():
            raise FileNotFoundError(case)
    # The test directories have no packages, so pytest imports every case under its basename.
    names = [case.name for case in cases]
    if clashes := sorted({name for name in names if names.count(name) > 1}):
        raise ValueError(f"test modules in one run need unique basenames: {clashes}")
    command = [sys.executable, "-m", "pytest", "-q", "-o", "pythonpath=", "-p", "pytest_asyncio.plugin",
               "-p", "anyio.pytest_plugin", "-p", "pytest_timeout", "--timeout=120",
               f"--junitxml={output / 'host-contracts.xml'}", f"--basetemp={output / 'pytest-tmp'}", *map(str, cases)]
    env["PYTHONPATH"] = str(repo / "backend")
    # An inherited -k or -m must not narrow the gate.
    env.pop("PYTEST_ADDOPTS", None)
    subprocess.run(command, cwd=repo / "backend", env=env, check=True)
    missing = archive_smoke_failures(output / "host-contracts.xml")
    if missing:
        raise SystemExit(f"unified archive smoke tests did not pass: {', '.join(missing)}")
    (output / "qualification-receipt.json").write_text(json.dumps({
        "schema": "candlescope.host-contracts-qualification/1", "qualified": True,
        "head": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip(),
        "python": sys.version, "engine": engine_version, "contracts": ["host-bar-calendars/1", "renko-event-rows/1", "ordered-chart-input/1"],
        "checks": [str(p.relative_to(repo)) if p.is_relative_to(repo) else p.name for p in cases],
        "unified_pine": json.loads((output / "unified-pine.json").read_text(encoding="utf-8")),
        "unified_python": json.loads((output / "unified-python.json").read_text(encoding="utf-8")),
    }, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
