"""Restricted, data-only rolling signals. Bars stay with the host."""
from __future__ import annotations

from candlescope_plugin_sdk.unified.program import Program
from candlescope_plugin_sdk.unified.rolling import evaluate, valid_sample

from .contract import InputError

EVALUATOR = "candlescope.candle-window/1"


def sample(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (ValueError, TypeError, OverflowError):
        return None
    return number if valid_sample(number) else None


class CandleWindow:
    """Per-run mutable tail. Never kept on the shared, immutable recipe."""

    def __init__(self, signal):
        self.pin = signal.snapshot_id
        self.spec = signal.receipt["input"]
        self.last = None
        self.values = []
        self.program = Program(self.spec) if self.spec["window"]["version"] == 2 else None

    def observe(self, bar, watermark_ms):
        opening = bar.get("open_time_ms")
        if (type(opening) is not int or not 0 <= opening <= watermark_ms
                or (self.last is not None and opening <= self.last)):
            raise InputError("INVALID_INPUT")
        if self.program is not None:
            try:
                if self.last is None and self.program.anchor is not None and self.program.anchor != opening:
                    raise InputError("NO_COVERAGE")
                value = self.program.observe(opening, {k: sample(bar.get(k)) for k in self.program.fields})
                self.last = opening
                return value
            except ValueError as exc:
                raise InputError("NO_COVERAGE") from exc
        self.last = opening
        plan = self.spec["window"]
        self.values.append(sample(bar.get(self.spec["field"])))
        if len(self.values) > plan["length"]:
            self.values.pop(0)
        return evaluate(plan, self.values)

    def snapshot(self):
        if self.program is not None:
            return {"snapshotId": self.pin, "lastOpenMs": self.last, "program": self.program.snapshot()}
        return {"snapshotId": self.pin, "lastOpenMs": self.last, "values": list(self.values)}

    def restore(self, saved, observed):
        if self.program is not None:
            if (not isinstance(saved, dict) or set(saved) != {"snapshotId", "lastOpenMs", "program"}
                    or saved["snapshotId"] != self.pin):
                raise InputError("INVALID_INPUT")
            try:
                self.program.restore(saved["program"], saved["lastOpenMs"], observed)
            except ValueError as exc:
                raise InputError("INVALID_INPUT") from exc
            self.last = self.program.last
            return
        if (not isinstance(saved, dict) or set(saved) != {"snapshotId", "lastOpenMs", "values"}
                or saved["snapshotId"] != self.pin or type(observed) is not int or observed < 0
                or not isinstance(saved["values"], list)
                or len(saved["values"]) != min(observed, self.spec["window"]["length"])
                or not all(v is None or valid_sample(v) for v in saved["values"])):
            raise InputError("INVALID_INPUT")
        last = saved["lastOpenMs"]
        if (observed and (type(last) is not int or not 0 <= last < 2**53)) or (not observed and last is not None):
            raise InputError("INVALID_INPUT")
        self.last = last
        self.values = list(saved["values"])


def alert_values(spec, bars, at_ms, prior_ms):
    if not bars or bars[-1].time_ms != at_ms:
        raise InputError("NO_COVERAGE")
    plan = spec["window"]
    if plan["version"] == 2:
        program = Program(spec)
        previous = current = None
        try:
            for bar in bars[-plan["length"] - 1:]:
                previous, current = current, program.observe(
                    bar.time_ms, {k: sample(getattr(bar, k, None)) for k in program.fields},
                )
        except ValueError as exc:
            raise InputError("NO_COVERAGE") from exc
        if len(bars) < 2 or bars[-2].time_ms != prior_ms:
            previous = None
        return current, previous
    samples = [sample(getattr(bar, spec["field"], None)) for bar in bars]
    count = plan["length"]
    current = evaluate(plan, samples[-count:])
    previous = None
    if prior_ms is not None and len(bars) > 1 and bars[-2].time_ms == prior_ms:
        previous = evaluate(plan, samples[-(count + 1):-1])
    return current, previous
