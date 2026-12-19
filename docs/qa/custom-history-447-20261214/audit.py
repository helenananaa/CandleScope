"""Offline comparison for probe.mjs. No app imports, HTTP or database writes."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from contextlib import closing
import json
import math
from pathlib import Path
import sqlite3

FIELDS = ("open", "high", "low", "close", "volume", "quote_volume",
          "trades", "taker_buy_base", "taker_buy_quote")
UNITS = {"s": 1_000, "m": 60_000, "h": 3_600_000, "d": 86_400_000}


def width(interval):
    return int(interval[:-1]) * UNITS[interval[-1]]


def same_value(field, actual, expected):
    if actual is None or expected is None:
        return actual is expected
    if field == "trades":
        return actual == expected
    return math.isclose(actual, expected, rel_tol=1e-12, abs_tol=1e-8)


def compare_runs(chart, reference):
    """Detect a change of inputs even if each run agrees with its own storage."""
    def closed_rows(sample):
        return {r["time"]: r for r in sample["rows"] if r.get("is_closed")}

    current, previous = closed_rows(chart), closed_rows(reference)
    matched = current.keys() & previous.keys()
    changes = {}
    for t in sorted(matched):
        fields = [field for field in FIELDS
                  if not same_value(field, current[t].get(field), previous[t].get(field))]
        if fields:
            changes[t] = fields
    return {"matched": len(matched), "onlyCurrent": len(current) - len(matched),
            "onlyReference": len(previous) - len(matched), "changed": len(changes),
            "examplesByOpenSeconds": dict(list(changes.items())[:5])}


def reduce_cover(inputs, start, stop):
    # An open can reach the right edge if a whole native bar ends at
    # another reachable open. Prefer the finest usable source at each
    # step. Never split a candle or count the same time twice.
    path = {stop: None}
    for opened in sorted(inputs, reverse=True):
        for row in inputs[opened]:
            if row["close_time"] + 1 in path:
                path[opened] = row
                break
    if start not in path:
        return None
    rows = []
    while start < stop:
        row = path[start]
        rows.append(row)
        start = row["close_time"] + 1
    values = [rows[0]["open"], max(r["high"] for r in rows),
              min(r["low"] for r in rows), rows[-1]["close"]]
    for field in FIELDS[4:]:
        parts = [r[field] for r in rows]
        values.append(None if None in parts else math.fsum(parts))
    return dict(zip(FIELDS, values))


def check_ema(chart, differences):
    """Check every point aligned with a closed candle, excluding live previews."""
    rows = [bar for bar in chart["rows"] if bar.get("is_closed")]
    lines = {line.get("indicatorId", "").rsplit("-", 1)[-1]: line["data"]
             for line in chart.get("lines", [])}
    checked = 0
    for period in (20, 60):
        points = lines.get(str(period), [])
        name = f"EMA{period}"
        if len(rows) < period or len(points) < len(rows) - period + 1:
            differences[name] += 1
            continue
        value = math.fsum(row["close"] for row in rows[:period]) / period
        for i in range(period - 1, len(rows)):
            if i >= period:
                value += (rows[i]["close"] - value) * 2 / (period + 1)
            actual = points[i - period + 1]
            checked += 1
            if actual["time"] != rows[i]["time"] or not math.isclose(
                    actual["value"], value, rel_tol=1e-12, abs_tol=1e-8):
                differences[name] += 1
    return checked


def check_chart(db, meta, chart):
    target = chart["interval"]
    rows = chart["rows"]
    step = width(target)
    if not rows:
        raise ValueError(f"empty chart {target}")
    jumps = sum((b["time"] - a["time"]) * 1000 != step for a, b in zip(rows, rows[1:]))
    exchange = meta["exchange"]
    # Even the default 89m route may source one interior from a native
    # 15m bar when a daily archive starts partway through the window.
    grids = ["1s"] if target.endswith("s") else ["1m"]
    if exchange == "binance" and meta["marketType"] == "futures" and step > 60_000:
        grids += [iv for iv in ("5m", "15m", "1h", "4h", "1d") if width(iv) < step]
    first, stop = rows[0]["time"] * 1000, rows[-1]["time"] * 1000 + step
    source = defaultdict(lambda: defaultdict(list))
    query = f"""
        SELECT interval,open_time,close_time,{','.join(FIELDS)} FROM klines
        WHERE exchange=? AND market_type=? AND symbol=? AND provider_id=? AND venue=?
        AND asset_class='crypto' AND series_variant='native' AND price_adjustment='raw'
        AND session_variant='continuous' AND volume_semantics='base_asset'
        AND interval IN ({','.join('?' for _ in grids)}) AND open_time>=? AND close_time<?
        ORDER BY open_time,close_time
    """
    for r in db.execute(query, (exchange, meta["marketType"], meta["symbol"],
                                exchange, exchange, *grids, first, stop)):
        opened = r["open_time"]
        duration = width(r["interval"])
        if opened % duration == 0 and r["close_time"] + 1 == opened + duration:
            source[opened - opened % step][opened].append(r)
    closed, checked = 0, 0
    differences = Counter()
    for bar in rows:
        if not bar.get("is_closed"):
            continue
        closed += 1
        start = bar["time"] * 1000
        expected = reduce_cover(source[start], start, start + step)
        if expected is None:
            continue
        checked += 1
        for key, value in expected.items():
            if not same_value(key, bar.get(key), value):
                differences[key] += 1
    ema = check_ema(chart, differences) if meta.get("ema") else 0
    mirrored = 0
    if meta.get("jsClose"):
        lines = [line for line in chart["lines"] if line.get("indicatorId", "").endswith("-js-close")]
        if len(lines) != 1:
            differences["jsLines"] += 1
        else:
            data = lines[0]["data"]
            points = {point["time"]: point["value"] for point in data}
            if len(points) != len(data):
                differences["jsRepeatedTime"] += 1
            for bar in rows:
                if bar.get("is_closed"):
                    mirrored += 1
                    if points.get(bar["time"]) != bar["close"]:
                        differences["jsClose"] += 1
    return {"closed": closed, "checked": checked, "uncovered": closed - checked, "emaPoints": ema,
            "jsClosePoints": mirrored, "gaps": jumps, "differences": dict(differences)}


def main():
    args = argparse.ArgumentParser()
    args.add_argument("sample", type=Path, help="first or reopen folder written by probe.mjs")
    args.add_argument("--db", type=Path, help="optional path to the isolated QA database")
    args.add_argument("--compare", type=Path, help="also require identical closed candles in a reference run")
    opts = args.parse_args()
    directory = opts.sample.resolve()
    path = opts.db or directory.parent / "data" / "candlescope.db"
    meta = json.loads((directory / "results.json").read_text(encoding="utf-8"))
    charts = json.loads((directory / "bars.json").read_text(encoding="utf-8"))
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        report = {c["interval"]: check_chart(db, meta, c) for c in charts}
        observations = []
        for index, point in enumerate(meta.get("samples", [])):
            current = report if not index else {
                c["interval"]: check_chart(db, meta, c) for c in json.loads(
                    (directory / f"bars-{index}.json").read_text(encoding="utf-8"))}
            observations.append({"t": point["t"], "settled": point["settled"], "charts": current})
    mismatch = False
    if opts.compare:
        other = json.loads((opts.compare / "results.json").read_text(encoding="utf-8"))
        reference = {c["interval"]: c for c in json.loads(
            (opts.compare / "bars.json").read_text(encoding="utf-8"))}
        if set(reference) != set(report) or any(
                other[k] != meta[k] for k in ("exchange", "marketType", "symbol")):
            args.error("The reference must have the same instruments and intervals")
        for c in charts:
            interval = c["interval"]
            comparison = compare_runs(c, reference[interval])
            report[interval]["comparison"] = comparison
            mismatch |= bool(comparison["changed"] or comparison["onlyCurrent"] or comparison["onlyReference"])
    print(json.dumps({"observations": observations} if observations else report, ensure_ascii=False))
    periods = meta.get("periods") or meta["interval"].split(",")
    def failed(checks):
        return set(checks) != set(periods) or any(
            not r["closed"] or r["gaps"] or r["uncovered"] or r["differences"] for r in checks.values())
    if (mismatch or failed(report) or not (meta.get("readyMs") or meta.get("ready")) or meta.get("errors")
            or any(not sample["settled"] or failed(sample["charts"]) for sample in observations)):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
