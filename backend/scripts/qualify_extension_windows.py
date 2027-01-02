"""Check the chart, BAR, alert and publication windows against each other offline."""
from __future__ import annotations

import hashlib
import json
import os
import random
import struct
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

if __package__:
    from .plugin_sdk_isolation import (
        BACKEND_ROOT,
        REPOSITORY_ROOT,
        pin_in_repo_plugin_sdk,
    )
else:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from plugin_sdk_isolation import (
        BACKEND_ROOT,
        REPOSITORY_ROOT,
        pin_in_repo_plugin_sdk,
    )

pin_in_repo_plugin_sdk(BACKEND_ROOT)

from app.numeric.candles import CandleWindow, alert_values
from app.numeric.projection import Timeline
from candlescope_plugin_sdk.unified.formula import Formula
from candlescope_plugin_sdk.unified.rolling import FIELDS, OPERATIONS, validate_window

SEED = 1063
LENGTHS = (1, 2, 3, 7, 20, 71, 250, 256)
CHECKPOINTS = (1, 127, 254, 336)
LIMIT = 2**53 - 1


def fixtures():
    rng = random.Random(SEED)
    boundary = [-LIMIT, -1e14, -123456.0004, -1.0, -0.01, 0, 0.1, 0.01, 0.3333333333, 1.0, 100.07, 1e15, LIMIT]
    # Include a full valid prefix even for the longest sum before exercising overflow and gaps.
    values = [rng.uniform(-1e4, 1e4) if i < 258 or i % 7 else rng.choice(boundary) for i in range(530)]
    values[258:266] = [0.1, 0.2, 0.3, 0.4, 1e14, -1e14, 0.99, None]
    values[429] = None
    specs = [
        {"field": FIELDS[(j + k) % len(FIELDS)], "type": "candles",
         "window": validate_window({"version": 1, "operation": op, "length": n})}
        for j, op in enumerate(OPERATIONS) for k, n in enumerate(LENGTHS)
    ]
    for length in (8, 41, 96):
        graph = Formula()
        result = graph.value.ema(7)
        specs.append({"field": "close", "type": "candles",
                      "window": graph.compile(result, length=length, warmup=4)})
    graph = Formula()
    close = graph.value
    score = (abs(close).sqrt() / 3).minimum(400).maximum(-2)
    mixed = (close > close.lag(2)).choose(score, -score)
    specs.append({"field": "close", "type": "candles", "window": graph.compile(mixed, length=30)})
    graph = Formula()
    prior = graph.previous(graph.value)
    result = prior + (graph.value - prior) * (graph.value < prior).choose(0.5, 0.1)
    prior.update(result)
    specs.append({"field": "close", "type": "candles",
                  "window": graph.compile(result, length=1024, warmup=2, anchor_ms=1000)})
    observations = []

    def publish(event, revision, delay, value):
        observations.append({
            "eventTimeMs": event * 1000, "availableAtMs": (event + delay) * 1000,
            "revision": revision, "values": {"value": value},
            "status": "withdrawn" if value is None else "published",
        })

    for i in range(1, 365):
        second = i * 10
        publish(second, 1, rng.choice((0, 1, 3, 12, 75)), rng.uniform(-1e6, 1e6))
        if i % 4 == 0 or i % 13 == 0:
            publish(second, 2, rng.choice((90, 131, 171, 202)), None if i in (300, 324) else rng.uniform(-1e4, 1e4))
        if i % 12 == 0:
            publish(second, 3, 211, rng.uniform(-1e6, 1e6))
    observations.sort(key=lambda r: (r["availableAtMs"], r["eventTimeMs"], r["revision"]))
    times = {row["availableAtMs"] // 1000 + offset for row in observations for offset in (-1, 0, 1)}
    times.update((0, 1, 3939, 3940, 3941, 4101))
    return {"values": values, "specs": specs, "observations": observations, "times": sorted(times)}


def calculate(signal, samples):
    model = CandleWindow(signal)
    result = []
    for i, value in enumerate(samples):
        at = (i + 1) * 1000
        bar = {"open_time_ms": at, signal.receipt["input"]["field"]: value}
        result.append(model.observe(bar, at))
        if i in CHECKPOINTS:
            saved = json.loads(json.dumps(model.snapshot()))
            model = CandleWindow(signal)
            model.restore(saved, i + 1)
    return result


def qualify():
    case = fixtures()
    chart = subprocess.run(
        ["node", "--import", "tsx", "scripts/desktop-window-parity.mjs"],
        cwd=REPOSITORY_ROOT / "frontend", env={**os.environ, "TSX_DISABLE_CACHE": "1"},
        input=json.dumps(case).encode(), stdout=subprocess.PIPE, check=True, timeout=120,
    )
    counts = {}
    digest = hashlib.sha256()
    values, times = case["values"], case["times"]

    def compare(plan, name, actual, expected):
        for i, (x, y) in enumerate(zip(actual, expected, strict=True)):
            if x != y or isinstance(x, bool):
                raise AssertionError(f"{plan} {name}[{i}] chart={x!r} host={y!r}")
            digest.update(b"X" if x is None else b"V" + struct.pack(">d", float(x) or 0.0))
        counts[name] = counts.get(name, 0) + len(actual)

    for spec, output in zip(case["specs"], json.loads(chart.stdout), strict=True):
        plan = spec["window"]
        signal = SimpleNamespace(snapshot_id="offline", receipt={"input": spec})
        full = calculate(signal, values)
        if not any(x is not None for x in full):
            raise AssertionError(f"No complete candle windows for {plan}")
        compare(plan, "all", output["all"], full)
        compare(plan, "prefix", output["prefix"], full[:263])
        compare(plan, "rewound", output["rewound"], full[:147])
        edited = [v if i != 131 else 0.6084 for i, v in enumerate(values)]
        compare(plan, "after", output["after"], calculate(signal, edited))
        bars = [SimpleNamespace(time_ms=(i + 1) * 1000, **{spec["field"]: v}) for i, v in enumerate(values)]
        for i in (0, 1, 19, 127, 254, 255, 256, 265, 399, 430, 529):
            current, prior = alert_values(spec, bars[:i + 1], (i + 1) * 1000, i * 1000 if i else None)
            compare(plan, "alerts", [full[i], full[i - 1] if i else None], [current, prior])
        if "anchorMs" in plan:
            continue
        timeline = Timeline.build(case["observations"], {"window": plan, "field": "value", "maxAgeMs": 300000})
        expected = [timeline.at(s * 1000, s * 1000).value for s in times]
        if not any(x is not None for x in expected):
            raise AssertionError(f"No complete published windows for {plan}")
        compare(plan, "timeline", output["timeline"], expected)
        rewind = [timeline.at(5_000_000, s * 1000).value for s in reversed(times)]
        compare(plan, "reverseTimeline", output["timeline"][::-1], rewind)
    return {
        "result": "passed", "seed": SEED, "operations": OPERATIONS, "lengths": LENGTHS, "fields": FIELDS,
        "programs": sum(s["window"]["version"] == 2 for s in case["specs"]),
        "profiles": len(case["specs"]), "candles": len(values), "publications": len(case["observations"]),
        "asOfTimes": len(times), "checkpointRestores": len(case["specs"]) * 2 * len(CHECKPOINTS),
        "counts": counts, "total": sum(counts.values()), "digest": digest.hexdigest(),
    }


if __name__ == "__main__":
    print(json.dumps(qualify(), sort_keys=True))
