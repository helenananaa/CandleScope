from __future__ import annotations

from copy import deepcopy
from decimal import Decimal, ROUND_FLOOR, ROUND_HALF_EVEN, localcontext
import json
from random import Random

import pytest

from app.backtest.strategy.builtin import (
    BuiltinExpressionModelProvider,
    BuiltinOrderCommandProvider,
    BuiltinRsiReversionProvider,
    BuiltinSmaCrossProvider,
)
from app.backtest.strategy.history_hash import HistoryHash
from app.backtest.strategy.pine_adapter import PineStrategyProvider, PINE_LONG_FLAT_SOURCE
from app.backtest.strategy.protocol import ObservationFrame, canonical_hash


def frame(i, close):
    return ObservationFrame("run", i, i, i, "EVALUATION", {}, "hash",
                            bar={"close": close, "open": "100"})


@pytest.mark.parametrize("kind,params", [
    (BuiltinSmaCrossProvider, {"fast": 3, "slow": 5}),
    (BuiltinSmaCrossProvider, {"fast": 17, "slow": 120}),
    (BuiltinRsiReversionProvider, {"length": 2}),
    (BuiltinRsiReversionProvider, {"length": 14}),
    (BuiltinRsiReversionProvider, {"length": 120}),
])
def test_rolling_outputs_match_full_history_after_context_changes_and_restore(kind, params):
    # Subclasses always use full sums and canonical_hash over the entire array.
    class Reference(kind):
        pass

    fast, reference = kind(), Reference()
    rng = Random(822)
    for provider in (fast, reference):
        provider.prepare({"parameters": params})
    signals = 0
    with localcontext() as context:
        for i in range(1, 901):
            context.prec = 9 if 301 <= i < 320 else 28
            context.rounding = ROUND_FLOOR if 331 <= i < 340 else ROUND_HALF_EVEN
            context.capitals = (i // 100) % 2
            price = 100 + (i if i % 300 < 150 else 300 - i % 300) % 300
            text = f"{price}.{rng.randrange(100):02d}" + "0" * (i % 6)
            if 401 <= i < 440:
                text = "100.00"
            if i in (250, 580):
                text = "999999999999.999999999999"
            if i == 620:
                text = "1e-13"  # unqualified precision must use reference sums
            if i in (177, 450, 803):
                saved = fast.snapshot()
                fast = kind()
                fast.restore(saved)
            observation = frame(i, text)
            if i < 20 or i == 240:
                fast.warmup(observation)
                reference.warmup(observation)
            else:
                actual = fast.step(observation)
                assert actual == reference.step(observation), i
                signals += actual is not None
            if kind is BuiltinRsiReversionProvider and fast._window and fast._window.end == i - 1:
                values = fast._closes[-params["length"] - 1:]
                changes = [b - a for a, b in zip(values, values[1:])]
                assert fast._window.gains.as_tuple() == sum(
                    (max(x, Decimal(0)) for x in changes), Decimal(0)
                ).as_tuple()
                assert fast._window.losses.as_tuple() == sum(
                    (max(-x, Decimal(0)) for x in changes), Decimal(0)
                ).as_tuple()
    assert signals > 0
    assert fast.snapshot() == reference.snapshot()
    assert fast.close() == reference.close()


@pytest.mark.parametrize("kind,source", [
    (BuiltinExpressionModelProvider, "close - open"),
    (PineStrategyProvider, PINE_LONG_FLAT_SOURCE),
    (BuiltinOrderCommandProvider, json.dumps({"commands": [
        {"sequence": i, "side": "BUY", "qty": "1"} for i in (3, 41, 203)
    ]})),
])
def test_seen_hash_covers_warmup_gaps_reuse_and_restore(kind, source):
    provider = kind()
    for _ in range(2):
        provider.prepare({"source": source})
        provider.warmup(frame(1, "99"))
        for i in range(3, 205, 2):
            if i == 35:
                saved = provider.snapshot()
                provider = kind()
                provider.restore(saved)
            if i == 101:
                provider = deepcopy(provider)
            output = provider.step(frame(i, str(100 + i % 3)))
            if output is not None:
                assert output.state_hash == canonical_hash(provider.snapshot()["seen"])


def test_hash_replacement_shortening_and_noninteger_fallback():
    digest = HistoryHash()
    values = [1, 3, 5]
    assert digest.digest(values) == canonical_hash(values)
    values.pop()
    assert digest.digest(values) == canonical_hash(values)
    for other in ([2, 4], [True, 7], [2**90, 2**91], ["old", 5]):
        assert digest.digest(other) == canonical_hash(other)
