"""Backtest worker start-up: lean worker imports (#920)."""
import os
from pathlib import Path
import subprocess
import sys

import pytest

BACKEND = Path(__file__).resolve().parents[1]


def test_worker_imports_leave_out_parent_only_modules():
    # The same imports a standby makes before its run arrives.
    probe = (
        "import sys\n"
        "import app.backtest.colocated\n"
        "from app.backtest.service import BacktestService\n"
        "from app.backtest.strategy.pine_adapter import PineStrategyProvider\n"
        "from app.backtest.strategy.registry import build_default_strategy_registry\n"
        "from app.backtest.strategy.local_python import LocalPythonRunner\n"
        "build_default_strategy_registry()\n"
        "import app.backtest.pine_chart_window  # every BAR and dual-clock run imports it\n"
        "parent_only = ('app.local_data', 'app.data_engine.history', 'app.exchanges',\n"
        "               'app.backtest.request_contracts', 'app.backtest.external_provider.contracts',\n"
        "               'pydantic', 'app.backtest.native', 'app.backtest.pine_stream')\n"
        "print(sorted(name for name in sys.modules if name.startswith(parent_only)))\n"
    )
    environment = {**os.environ, "PYTHONPATH": os.pathsep.join(filter(None, [str(BACKEND), os.environ.get("PYTHONPATH")]))}
    output = subprocess.run([sys.executable, "-c", probe], cwd=BACKEND, env=environment,
                            capture_output=True, text=True, check=True).stdout
    assert output.strip() == "[]"


def test_chart_window_discovery_off_runs_once_and_keeps_errors():
    from app.backtest.pine_chart_window import ChartWindowDiscovery
    from app.backtest.pine_stream import WindowRebaseRequired

    discovery = ChartWindowDiscovery(object(), None, object(), None, enabled=True, new_planner=None,
                                     deadline=0, control=lambda: pytest.fail("no control for other providers"))
    assert not discovery.enabled and not discovery.pending()
    calls = []
    assert discovery.execute(lambda: calls.append(1) or "result", lambda: pytest.fail("no reset")) == "result"
    assert calls == [1]

    def rebase():
        raise WindowRebaseRequired()
    with pytest.raises(WindowRebaseRequired):
        discovery.execute(rebase, lambda: pytest.fail("no reset"))


def test_moved_identity_strings_keep_their_values():
    from app.backtest.external_provider import CONNECTION_PROTOCOL, EXTERNAL_REVISION, contracts

    assert contracts.EXTERNAL_REVISION == EXTERNAL_REVISION == "external-decision-provider-v1"
    assert contracts.CONNECTION_PROTOCOL == CONNECTION_PROTOCOL == "candlescope.external-provider-connection/1"
