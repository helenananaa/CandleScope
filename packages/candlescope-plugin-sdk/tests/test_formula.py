"""Public indicator authors use the dependency-free builder, never a private host import."""
import json
import math
from copy import deepcopy

import pytest

from candlescope_plugin_sdk.unified.alignment import InputError, Publication, align, index
from candlescope_plugin_sdk.unified.formula import Formula
from candlescope_plugin_sdk.unified.manifest import ManifestError
from candlescope_plugin_sdk.unified.program import Program, validate_program


def setup_formula(length=32):
    graph = Formula()
    return graph.compile(graph.value.ema(3), length=length)


def model(plan):
    return Program({"type": "candles", "field": "close", "window": plan})


def test_builder_ema_matches_independent_full_recalculation_on_every_append_and_restart():
    plan = setup_formula()
    stream = model(plan)
    sample = [float(k) / 7 for k in range(160)] + [None, 0, 2, 2.5, None, 4]
    for i, value in enumerate(sample):
        suffix = sample[max(i - 31, 0):i + 1]
        ref = None
        for price in suffix:
            ref = price if price is None or ref is None else ref + (price - ref) * 0.5
        assert stream.observe(i, {"close": value}) == ref
        if i % 5 == 0:
            saved = json.loads(json.dumps(stream.snapshot()))
            stream = model(plan)
            stream.restore(saved, i, i + 1)
    assert len(stream.snapshot()["rows"]) == 32


def test_anchored_state_keeps_the_prefix_and_excludes_missing_samples():
    plan = {**setup_formula(3), "anchorMs": 10}
    stream = model(plan)
    assert stream.observe(7, {"close": 55}) is None
    with pytest.raises(ValueError, match="anchor"):
        stream.observe(12, {"close": 99})
    result = [stream.observe(i + 10, {"close": p}) for i, p in enumerate((32, 0, 0, 0, 0, 0))]
    assert result == [32, 16, 8, 4, 2, 1]
    saved = stream.snapshot()
    again = model(plan)
    again.restore(saved, 15, 6)
    assert again.observe(16, {"close": 4}) == 2.5
    with pytest.raises(ValueError):
        again.observe(16, {"close": 6})
    for bad in (True, math.nan, float("inf"), 2**53):
        with pytest.raises(ValueError):
            model(plan).restore({**saved, "previous": [bad] * len(saved["previous"])}, 15, 6)


def test_custom_risk_free_expression_and_invalid_numbers():
    graph = Formula()
    current = graph.value
    other = graph.field("high")
    delta = current - current.lag()
    score = (current > 0).choose(delta / current, -abs(other))
    plan = graph.compile(score, length=3)
    stream = model(plan)
    assert [stream.observe(i, {"close": p, "high": 6}) for i, p in enumerate([2, 4, 0, 3])] == [None, .5, -6, 1]
    assert stream.observe(4, {"close": 4}) is None
    assert stream.observe(5, {"close": 2, "high": 6}) is None
    with pytest.raises(ManifestError):
        validate_program(plan, candles=False)
    with pytest.raises(ManifestError):
        current + Formula().value
    with pytest.raises(TypeError):
        bool(current == 5)


@pytest.mark.parametrize("change", [
    {"op": "exec"}, {"op": "sample", "args": [0]}, {"op": "constant", "value": True},
    {"op": "constant", "value": math.inf}, {"op": "constant", "value": 1 << 60},
    {"op": "add", "args": [0, 1]}, {"op": "prior", "args": [30, 0]},
    {"op": "prior", "args": [1, 4]}, {"op": "prior", "args": [1]},
    {"op": "lag", "args": [0], "period": 0}, {"op": "lag", "args": [0], "period": 5000},
])
def test_untrusted_nodes_and_lookahead_are_rejected(change):
    plan = setup_formula()
    plan["steps"][1] = change
    with pytest.raises(ManifestError):
        validate_program(plan, candles=True)


def test_work_bound_previous_assignment_and_clone():
    with pytest.raises(ManifestError):
        setup_formula(4096)
    graph = Formula()
    prior = graph.previous(graph.value)
    with pytest.raises(ManifestError):
        graph.compile(prior, length=40)
    result = prior + graph.value
    prior.update(result)
    with pytest.raises(ManifestError):
        prior.update(result)
    original = graph.compile(result, length=40)
    altered = deepcopy(original)
    altered["steps"][1]["args"][0] = 11
    with pytest.raises(ManifestError):
        validate_program(altered, candles=True)
    assert graph.compile(result, length=40) == original


def test_common_clock_aligns_candle_closes_and_publication_revisions_across_markets():
    prices = index([Publication(10, 19, 100), Publication(20, 29, 102)], max_age_ms=20)
    score = index([
        Publication(1, 5, 10, observed_ms=6),
        Publication(11, 15, 30, observed_ms=18),
        Publication(1, 19, 18, revision=2, observed_ms=21),
        Publication(11, 28, None, revision=2, observed_ms=31, withdrawn=True),
    ], basis="observation", max_age_ms=100, window=setup_formula())
    grid = align({"marketA.10s": prices, "marketB.5s": score}, [18, 19, 21, 29, 31, 40, 19], revealed_ms=40)
    assert [[v.value for v in row.values()] for row in grid] == [
        [None, 20], [100, 20], [100, 24], [102, 24], [102, None], [None, None], [100, 20],
    ]
    assert grid[4]["marketB.5s"].state == "withdrawn" and grid[5]["marketA.10s"].state == "expired"
    with pytest.raises(InputError):
        align({"x": prices}, [21], revealed_ms=20)
    with pytest.raises(InputError):
        index([Publication(1, 2, 5)], basis="observation", max_age_ms=10)
    with pytest.raises(InputError):
        index([Publication(1, 2, 5), Publication(1, 3, 1)], max_age_ms=10)
