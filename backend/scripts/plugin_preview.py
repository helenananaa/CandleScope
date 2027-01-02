"""Deterministic, offline study previews. Only the host's checked candle runtime runs."""
from __future__ import annotations

import json
from types import SimpleNamespace

from app.numeric.candles import CandleWindow
from scripts.plugin_lab_scenario import digest, require, wire
from scripts.plugin_report import page, text

STEP = 60_000
START = 1_704_067_200_000


def _bars(start, count):
    require(start + count * STEP < 2**53, "PREVIEW_TIME_RANGE")
    for i in range(count):
        price = 80 + (i % 29) * 0.5 + ((i * 7) % 11) * 0.25
        candle = {"open": price, "high": price + 2, "low": price - 1,
                  "close": price + (i % 5 - 2) * 0.25, "volume": 80 + i % 7}
        if i == count - 17:
            candle = dict.fromkeys(candle)
        yield {"open_time_ms": start + i * STEP, **candle}


def inspect_study(candidate):
    spec = candidate.manifest
    require(spec.host_api_version == 2 and spec.trust == "restricted" and not spec.permissions
            and not spec.dependencies and not spec.commands and 1 <= len(spec.contributions) <= 16
            and all(e.kind == "data" for e in spec.entries)
            and all(c.kind == "indicator/1" and c.configuration.get("input", {}).get("type") == "candles"
                    and "window" in c.configuration["input"] for c in spec.contributions),
            "EXPECTED_DATA_STUDY_OR_SCENARIO")
    require(not spec.missing_capabilities(), "CAPABILITY_REQUIRED")
    studies, charts = [], []
    for contribution in spec.contributions:
        data = contribution.configuration
        window = data["input"]["window"]
        first = window.get("anchorMs", START)
        count = max(128, window["length"] + 31)
        source = list(_bars(first, count))
        pin = digest([candidate.digest, contribution.id, source])
        signal = SimpleNamespace(snapshot_id=pin, receipt=data)
        whole, partial = CandleWindow(signal), CandleWindow(signal)
        values = []
        resumes = {count // 2, count - 18, count - 16}
        for i, bar in enumerate(source):
            if i in resumes:
                saved = json.loads(wire(partial.snapshot()))
                partial = CandleWindow(signal)
                partial.restore(saved, i)
            clock = bar["open_time_ms"] + STEP - 1
            value = whole.observe(bar, clock)
            require(partial.observe(bar, clock) == value, "PREVIEW_RESUME_MISMATCH")
            values.append(value)
        require(whole.snapshot() == partial.snapshot(), "PREVIEW_STATE_MISMATCH")
        require(any(v is not None for v in values), "NO_SYNTHETIC_OUTPUT", indicator=contribution.id)
        studies.append({"id": contribution.id, "input": pin, "output": digest(values), "steps": len(values),
                        "gaps": values.count(None), "restores": len(resumes), "firstOpenMs": first})
        charts.append((data["title"], values))
    return {"status": "passed", "profile": "candles", "pluginId": spec.id,
            "executorsAttached": False, "studies": studies}, charts


def _curve(values):
    valid = [v for v in values if v is not None]
    low, high = min(valid), max(valid)
    path, pen = [], "M"
    for i, v in enumerate(values):
        if v is None:
            pen = "M"
            continue
        x = 8 + i * 784 / (len(values) - 1)
        y = 80 if high == low else 148 - 136 * (v - low) / (high - low)
        path.append(f"{pen}{x:.2f},{y:.2f}")
        pen = "L"
    return (f'<svg viewBox="0 0 800 160" role="img" aria-label="Synthetic values from {low:.6g} to {high:.6g}">'
            '<path d="M8,80H792" stroke="#859bb54d" stroke-dasharray="4 5"/>'
            f'<path d="{" ".join(path)}" fill="none" stroke="currentColor" stroke-width="2"/></svg>'
            f'<span>Range {low:.6g} – {high:.6g}</span>')


def write_preview(file, result, charts):
    cards = []
    for item, (name, values) in zip(result.get("studies", []), charts, strict=True):
        cards.append(f'<section><h2>{text(name)}</h2>{_curve(values)}'
                     f'<p>{item["steps"]} closed bars · {item["gaps"]} gaps · {item["restores"]} restores</p>'
                     f'<code>{text(item["output"])}</code></section>')
    if not cards:
        # A scenario trace may contain plugin-specific fields. Only expose test counts and failure codes.
        cards.append(f'<section><h2>{text(result.get("stage", "Offline scenario"))}</h2>'
                     f'<p>{text(result.get("error", "Completed"))}</p>'
                     f'<span>{len(result.get("trace", []))} steps</span></section>')
    title = "Preview passed" if result["status"] == "passed" else "Preview failed"
    page(file, title, "Synthetic inputs · No external data · Disposable test profile", "".join(cards))
