"""Scenario checks shared by the author CLI and the disposable worker."""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from urllib.parse import urlsplit


class LabError(ValueError):
    def __init__(self, code, **details):
        self.code, self.details = code, details
        super().__init__(code)


def require(condition, code="INVALID_SCENARIO", **details):
    if not condition:
        raise LabError(code, **details)


def wire(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, allow_nan=False, separators=(",", ":")).encode()


def digest(value):
    return "sha256:" + hashlib.sha256(wire(value)).hexdigest()


def _object(items):
    result = dict(items)
    require(len(items) == len(result))
    return result


def _positive(value, maximum=2**53-1):
    return type(value) is int and 0 < value <= maximum


def endpoint(url, scheme):
    require(isinstance(url, str) and len(url) <= 2048 and url.isascii())
    target = urlsplit(url)
    require(target.scheme == scheme and target.hostname and not target.username
            and not target.password and not target.fragment)
    return (target.hostname, target.port or 443, (target.path or "/") + ("?" + target.query if target.query else ""))


def scenario(raw):
    require(0 < len(raw) <= 512 * 1024)
    try:
        doc = json.loads(raw, object_pairs_hook=_object)
        wire(doc)
        require(isinstance(doc, dict) and doc.get("schema") == "candlescope.plugin-lab/1"
                and not set(doc) - {"schema", "nowMs", "steps", "http", "mockCredentials"}
                and _positive(doc.get("nowMs"), 8640000000000000)
                and type(doc.get("mockCredentials", False)) is bool)
        mocks = doc.get("http", [])
        require(isinstance(mocks, list) and len(mocks) <= 64)
        for entry in mocks:
            require(isinstance(entry, dict) and set(entry) == {"url", "status", "body"}
                    and _positive(entry["status"], 599) and entry["status"] >= 200)
            endpoint(entry["url"], "https")
        steps = doc.get("steps")
        require(isinstance(steps, list) and 1 <= len(steps) <= 64)
        for i, step in enumerate(steps):
            require(isinstance(step, dict), step=i)
            if step.get("op") == "advance":
                require(set(step) == {"op", "ms"} and _positive(step["ms"], 366 * 86400000), step=i)
                continue
            keys = set(step) - {"expect", "inspect", "error"}
            if step.get("op") == "read":
                require(keys == {"op", "id", "input"} and isinstance(step["id"], str)
                        and isinstance(step["input"], dict)
                        and set(step["input"]) <= {"params", "market", "range", "bars", "close"}, step=i)
            else:
                require(step.get("op") == "stream"
                        and keys == {"op", "symbol", "exchange", "interval", "frames", "count", "url"}
                        and all(isinstance(step[k], str) and 1 <= len(step[k]) <= 80
                                for k in ("symbol", "exchange", "interval"))
                        and isinstance(step["frames"], list) and 1 <= len(step["frames"]) <= 128
                        and _positive(step["count"], 128), step=i)
                endpoint(step["url"], "wss")
            checks, probes = step.get("expect", {}), step.get("inspect", [])
            require(isinstance(checks, dict) and isinstance(probes, list) and len(checks) + len(probes) <= 32, step=i)
            require(all(isinstance(p, str) and p.startswith("/") and len(p) <= 160
                        for p in [*checks, *probes]), step=i)
            require(all(type(v) in (int, float, bool, str, type(None)) for v in checks.values()), step=i)
            if "error" in step:
                require(not checks and not probes and isinstance(step["error"], str)
                        and re.fullmatch("[A-Z][A-Z0-9_]{0,63}", step["error"]), step=i)
        return doc
    except LabError:
        raise
    except (ValueError, OverflowError, RecursionError, TypeError, KeyError):
        raise LabError("INVALID_SCENARIO") from None


def select(value, pointer):
    try:
        for part in pointer[1:].split("/"):
            key = part.replace("~1", "/").replace("~0", "~")
            if isinstance(value, list):
                require(key == "#" or re.fullmatch("0|[1-9][0-9]*", key), "INVALID_POINTER")
                value = len(value) if key == "#" else value[int(key)]
            else:
                require(isinstance(value, dict), "INVALID_POINTER")
                value = value[key]
        require(type(value) in (int, float, bool, type(None))
                or (isinstance(value, str) and len(value) <= 128), "NOT_A_SCALAR")
        return value
    except (KeyError, IndexError, OverflowError):
        raise LabError("MISSING_VALUE", pointer=pointer) from None


def check(step, result, error=None):
    if error != step.get("error"):
        raise LabError(error or "EXPECTED_ERROR", expected=step.get("error"))
    if error:
        return {"expectedError": error}
    fields = {}
    for pointer, expected in step.get("expect", {}).items():
        actual = select(result, pointer)
        require(actual == expected and isinstance(actual, bool) == isinstance(expected, bool),
                "UNEXPECTED_VALUE", pointer=pointer)
        fields[pointer] = actual
    for pointer in step.get("inspect", []):
        fields[pointer] = select(result, pointer)
    return {"sha256": digest(result), "bytes": len(wire(result)), "values": fields}


@dataclass
class DataClock:
    stamp: int

    def advance(self, ms):
        require(_positive(ms) and self.stamp + ms <= 8640000000000000, "INVALID_CLOCK")
        self.stamp += ms

    def now_ms(self):
        return self.stamp

    def seconds(self):
        return self.stamp / 1000
