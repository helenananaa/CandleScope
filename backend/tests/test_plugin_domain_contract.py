"""No author import or signed package is needed to test an offline consumer."""
from __future__ import annotations

import ast
import json
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import pytest
from app.backtest.errors import BacktestError
from app.backtest.strategy.registry import (
    StrategyRevisionDescriptor,
    StrategyRevisionRegistry,
)
from app.backtest.strategy_inputs import StrategyInputs
from app.numeric.contract import InputError
from app.numeric.projection import Timeline

APP = Path(__file__).resolve().parents[1] / "app"


def test_numeric_consumers_do_not_name_package_implementations():
    sources = [APP / path for path in (
        "alerts/runtime.py", "backtest/service.py", "backtest/strategy_inputs.py",
        "backtest/continuous_provider.py", "backtest/release_input.py",
    )] + list((APP / "numeric").glob("*.py"))
    for source in sources:
        tree = ast.parse(source.read_bytes())
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                assert not (node.module or "").startswith("app.plugins."), (source, node.lineno)
            if isinstance(node, ast.Import):
                assert not any(a.name.startswith("app.plugins.") for a in node.names)
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                assert not node.value.startswith(("example.", "test.releases", "demo.feed"))
        if source.name in ("service.py", "continuous_provider.py", "strategy_inputs.py"):
            assert "BUILTIN_RELEASE_REVISION" not in source.read_text(encoding="utf8")
            assert "extension_snapshot" not in source.read_text(encoding="utf8")


class SampleAdapter:
    """A second host implementation consuming an immutable field with its own identity."""

    source = "market"
    receipt_key = "fixtureInput"
    checkpoint_key = "fixtureTail"

    def freeze(self, source, config, parameters):
        return tuple(source(parameters["id"]))

    def receipt(self, frozen):
        return {"values": list(frozen)}

    def open(self, frozen, parameters):
        return Cursor(frozen)


@dataclass
class Cursor:
    samples: tuple
    index: int = 0

    def fields(self, bar, watermark_ms):
        assert bar["open_time_ms"] <= watermark_ms
        current = self.samples[self.index]
        self.index += 1
        return {"score": current}

    def resume(self, checkpoint, observed):
        if checkpoint["fixtureTail"] != {"index": observed}:
            raise BacktestError("CHECKPOINT_CORRUPT", "incorrect position")
        self.index = observed

    def snapshot(self):
        return {"index": self.index}


def test_ordinary_and_second_fixed_provider_can_share_one_registry_and_worker():
    registry = StrategyRevisionRegistry()
    registry.register(StrategyRevisionDescriptor("plain", "MODEL", SimpleNamespace))
    registry.register(StrategyRevisionDescriptor("sample", "MODEL", SimpleNamespace, fixed_input=SampleAdapter()))
    host = StrategyInputs(registry)
    worker = StrategyInputs(registry)
    host.sources["market"] = lambda symbol: [1, 0, None] if symbol == "AAA" else []
    running = {"fixtureInput": {"untrusted": True}}
    host.persist(running, {}, "{}")
    assert not running and host.start("plain", {}, worker=False) is None
    params = {"id": "AAA"}
    execution = {}
    host.admit(host.adapter("sample"), running, params, execution)
    host.persist(running, execution, json.dumps(params))
    current = host.start("sample", running, worker=False)
    checkpoint = {}
    bar = {"open_time_ms": 1}
    assert current.augment({"close": "0.125"}, bar, 2) == {"close": "0.125", "score": 1}
    current.checkpoint(checkpoint)
    offline = worker.start("sample", running, worker=True, supplied=current.frozen)
    worker.resume(offline, json.loads(json.dumps(checkpoint)), 1)
    assert offline.augment({}, bar, 2) == {"score": 0}
    assert offline.augment({}, bar, 2) == {"score": None}
    with pytest.raises(BacktestError):
        worker.start("sample", running, worker=True, supplied=(8,))
    with pytest.raises(BacktestError):
        host.start("plain", running, worker=False)
    with pytest.raises(BacktestError):
        host.start("sample", running, worker=False, supplied=current.frozen)
    with pytest.raises(BacktestError):
        host.resume(None, checkpoint, 1)
    with pytest.raises(BacktestError):
        current.augment({"score": 6}, bar, 2)


def test_publication_index_preserves_zero_and_respects_both_domain_clocks():
    index = Timeline.build([{"eventTimeMs": 10, "availableAtMs": 12, "revision": 1, "values": {"x": 0}}],
                           {"field": "x", "maxAgeMs": 5})
    assert index.at(15, 11).state == "unreleased"
    assert index.at(12, 20).value == 0
    assert index.at(15, 15).state == "expired"
    for invalid in (True, -1, 1.5, 2**53):
        with pytest.raises(InputError):
            index.at(12, invalid)
