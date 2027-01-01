"""Packaged Pine regression cases for chart strategy inputs and matched fees."""
from decimal import Decimal
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.v1.data_preparation import router
from app.backtest.errors import BacktestError
from tests.test_native_backtests import pytestmark as pytestmark, runtime as runtime, terminal
from tests.test_native_replay import settle


INPUTS = '''//@version=6
strategy("Limits")
period = input.int(50, "Cycle", minval=20, maxval=100)
plot(ta.ema(close, period))
'''


@pytest.mark.parametrize("mode", ["NATIVE", "CANDLESCOPE"])
def test_direct_run_rejects_out_of_range_overrides_without_allocating_a_run(runtime, mode):
    host, payload = runtime
    payload.update(source=INPUTS, execution_mode=mode)
    if mode == "CANDLESCOPE":
        payload.update(host_settings={"initial_balance": 10000, "taker_fee_bps": 4, "slippage_bps": 0})
    for key, value in (("Cycle", 10), ("1", 200)):
        with pytest.raises(BacktestError, match="PINE_INPUT_OUT_OF_RANGE") as error:
            host.native.create({**payload, "parameters": {key: value}}, "input")
        assert error.value.details == {"input": "Cycle", "min": 20, "max": 100, "value": value}
    assert not host.native.list()


def test_preparation_explains_compilation_and_input_failures_before_downloading(runtime):
    host, _ = runtime
    app = FastAPI()

    async def storage(fn, *args, **kwargs):
        return fn(*args, **kwargs)

    app.state.data_preparation_service = SimpleNamespace(
        storage=storage, repository=SimpleNamespace(by_idempotency=lambda _: None))
    app.state.backtest_runtime = SimpleNamespace(
        native=host.native, settings=SimpleNamespace(bar_effective=True, chart_context_effective=True))
    app.include_router(router)
    with TestClient(app) as client:
        for source, params, code, reason in (
            (INPUTS, {"Cycle": 10}, "PINE_INPUT_OUT_OF_RANGE", "20 ≤ Cycle ≤ 100"),
            ('//@version=6\nstrategy("Missing bracket")\nf = ta.ema(close, 10\nplot(f)\n',
             {}, "NATIVE_EXECUTION_FAILED", "Error:4:1:"),
        ):
            response = client.post("/data-preparations/native-strategy", json={
                "source": source, "language": "pine", "parameters": params, "idempotency_key": "preparation-input",
                "context": {"exchange": "binance", "market_type": "spot", "symbol": "BTCUSDT",
                            "interval": "1h", "range_mode": "CUSTOM", "fidelity_preference": "FAST",
                            "start_time_ms": 1704067200000, "end_time_ms": 1704153599999},
            })
            assert response.status_code == 409, response.text
            detail = response.json()["detail"]
            assert detail["code"] == code and reason in detail["message"]
            assert code not in detail["message"]


def test_one_fee_charges_limit_fills_in_both_directions_scenarios_and_replay(runtime):
    host, payload = runtime
    settings = {"initial_balance": 10000, "taker_fee_bps": 4, "slippage_bps": 0}
    payload.update(execution_mode="CANDLESCOPE", host_settings=settings, source='''//@version=6
strategy("Limit test", initial_capital=10000)
if bar_index == 0
    strategy.entry("L", strategy.long, qty=2, limit=9.5)
if bar_index == 1
    strategy.exit("X", "L", limit=10.5)
''')
    run = terminal(host.native, host.native.create(payload, "limits")["run_id"])
    assert run["state"] == "COMPLETED", run.get("error")
    result = run["result"]
    fills = result["trades"]
    assert [row["reason"] for row in fills] == ["LIMIT_TOUCH", "LIMIT_TOUCH"]
    assert [Decimal(row["fee"]) for row in fills] == [Decimal("0.0076"), Decimal("0.0084")]
    assert Decimal(run["commission"]["total"]) == Decimal("0.016")
    assert Decimal(result["closed_trades"][0]["profit"]) == Decimal("1.984")
    costs = result["cost_sensitivity"]["scenarios"][:3]
    assert [Decimal(row["metrics"]["fee_total"]) for row in costs] == list(map(Decimal, ("0.016", "0.020", "0.024")))
    assert "maker_fee_bps" not in settings
    assert host.native.create(payload, "limits")["run_id"] == run["run_id"]
    service = host.native.replay
    replay = service.create(run["run_id"])
    service.command(replay["replay_id"], replay["revision"], "seek", replay["total"])
    end = settle(service, replay["replay_id"])["result"]
    assert end["trades"] == fills and end["equity"] == result["equity"]
