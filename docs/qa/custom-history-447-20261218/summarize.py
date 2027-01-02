"""Summarize anonymized #447 request timelines. Durations below are seconds."""

import json
import statistics
import sys
from collections import Counter
from pathlib import Path


def covered(spans, elapsed):
    """Clip to the timed query and count overlapping intervals only once."""
    end = total = 0.0
    for left, right in sorted(spans):
        right = min(elapsed, right)
        total += max(0.0, right - max(end, left))
        end = max(end, right)
    return total


def summarize(directory):
    def read(name):
        return json.loads((directory / name).read_text(encoding="utf-8"))

    summary = read("summary.json")
    calls = read("timeline.json")
    elapsed = summary["elapsed"]
    klines = [row for row in calls if row["endpoint"] == "klines"]
    assert summary["closed"] == 128
    assert len(calls) == summary["http"] and len(klines) == summary["klines"]
    http = [(row["start"], row["end"]) for row in calls]
    waits = [tuple(row["throttleSpan"]) for row in calls if "throttleSpan" in row]
    durations = [right - left for left, right in http]
    assert all(t >= 0 for t in durations)
    routes = {}
    for row in klines:
        routes.setdefault(row["route"], []).append(row["end"] - row["start"])
    http_seconds = covered(http, elapsed)
    result = {
        "elapsed": elapsed,
        "http": len(calls),
        "klines": len(klines),
        "weight": summary["weight"],
        "peak": summary["peak"],
        "routes": sorted((len(times) for times in routes.values()), reverse=True),
        "routeMedianMs": sorted(round(1000 * statistics.median(times)) for times in routes.values()),
        "errors": summary["errors"],
        "over1s": sum(d >= 1 for d in durations),
        "maxHttp": round(max(durations), 3),
        "httpUnion": round(http_seconds, 3),
        "lookaheadRequests": summary["lookaheadRequests"],
        "lookaheadHits": summary["lookaheadHits"],
        "slices": summary["slices"],
    }
    if result["errors"]:
        result["attemptErrors"] = dict(Counter(row["error"] for row in calls if "error" in row))
    if any("connectStart" in row for row in calls):
        result["connections"] = sum("connectStart" in row for row in calls)
        result["reuse"] = sum("reusedAt" in row for row in calls)
        result["slowConnections"] = sorted(
            (
                round(row["connectEnd"] - row["connectStart"], 3)
                for row in calls
                if row.get("connectEnd", 0) - row.get("connectStart", 0) >= 1
            ),
            reverse=True,
        )
        result["slowReuse"] = sum("reusedAt" in row and row["end"] - row["start"] >= 1 for row in calls)
        result["sent"] = sum("sentAt" in row for row in calls)
    if waits and len(waits) == sum(r.get("throttleSeconds") is not None for r in calls):
        any_io = covered(http + waits, elapsed)
        result["throttleUnion"] = round(covered(waits, elapsed), 3)
        result["onlyThrottle"] = round(any_io - http_seconds, 3)
        result["outsideBoth"] = round(elapsed - any_io, 3)
    return summary["sha256"], result


if __name__ == "__main__":
    samples = {}
    hashes = set()
    for arg in sys.argv[1:]:
        folder = Path(arg).resolve()
        digest, sample = summarize(folder)
        hashes.add(digest)
        if folder.name in samples:
            raise ValueError("Give every input a distinct name")
        samples[folder.name] = sample
    if len(hashes) != 1:
        raise ValueError("Expected one or more runs with identical candles")
    print(json.dumps({"closed": 128, "sha256": hashes.pop(), "samples": samples}, indent=2))
