"""Version 2 indicator expressions. Execute checked instructions over immutable samples only."""
from __future__ import annotations

import math
from collections import deque
from collections.abc import Mapping

from .manifest import ManifestError
from .public_api import ENUMS, FORMULA, valid_wire
from .rolling import valid_sample


def validate_program(plan, *, candles):
    if not valid_wire("Program", plan) or plan["warmup"] > plan["length"]:
        raise ManifestError("invalid program shape or warmup")
    steps = plan["steps"]
    length = plan["length"]
    anchored = "anchorMs" in plan
    if anchored and not candles:
        raise ManifestError("only candles can pin an initial opening")
    limit = FORMULA["windowWork" if candles else "publishedWork"]
    if not anchored and len(steps) * length > limit:
        raise ManifestError("program exceeds work budget")
    delay = 0
    previous = False
    for index, step in enumerate(steps):
        op = step["op"]
        arity = FORMULA["arity"][op]
        fields = {"op"}
        if arity:
            fields.add("args")
        if op == "constant":
            fields.add("value")
        if op == "field":
            if not candles:
                raise ManifestError("series programs only receive the selected field")
            fields.add("field")
        if op == "lag":
            fields.add("period")
        args = step.get("args", [])
        if set(step) != fields or len(args) != arity:
            raise ManifestError("invalid instruction operands")
        if op == "lag":
            delay += step["period"]
            if delay > FORMULA["delaySlots"] or step["period"] >= length:
                raise ManifestError("lag exceeds available history")
        if op == "prior":
            previous = True
            if args[0] >= len(steps):
                raise ManifestError("unknown prior register")
            args = args[1:]
        if any(k >= index for k in args):
            raise ManifestError("instructions must only read earlier results")
    # Do not install hidden/unreferenced state or disguise a constant as an indicator.
    used = {len(steps) - 1}
    pending = list(used)
    while pending:
        for key in steps[pending.pop()].get("args", ()):
            if key not in used:
                pending.append(key)
                used.add(key)
    if len(used) != len(steps) or not any(step["op"] == "sample" for step in steps):
        raise ManifestError("all steps and the primary measurement must contribute")
    if previous and length < 2:
        raise ManifestError("prior needs at least two observations")
    return plan


def fields_for(spec):
    """All fields count toward coverage and the signed measurement budget."""
    plan = spec.get("window")
    names = [spec["field"]]
    if isinstance(plan, dict) and plan.get("version") == 2:
        names.extend(s["field"] for s in plan["steps"] if s["op"] == "field")
    return tuple(dict.fromkeys(names))


def _operation(op, left, right):
    if op == "add":
        return left + right
    if op == "subtract":
        return left - right
    if op == "multiply":
        return left * right
    if op == "divide":
        return left / right if right else None
    if op == "minimum":
        return min(left, right)
    if op == "maximum":
        return max(left, right)
    if op == "greater":
        return float(left > right)
    if op == "less":
        return float(left < right)
    if op == "equal":
        return float(left == right)
    raise ManifestError("unknown program operation")


class Registers:
    """Rolling operators and preceding values are per evaluation, never shared by runs."""

    def __init__(self, plan, fields):
        self.steps = plan["steps"]
        self.warmup = plan["warmup"]
        self.code = [(s["op"], s.get("args", ()), fields.index(s["field"]) if "field" in s else 0, s.get("value"))
                     for s in self.steps]
        self.delays = {i: deque(maxlen=s["period"]) for i, s in enumerate(self.steps) if s["op"] == "lag"}
        self.reset()

    def reset(self):
        self.count = 0
        self.previous = []
        for q in self.delays.values():
            q.clear()

    def push(self, sample):
        if sample is None:
            self.reset()
            return None
        row = []
        for i, (op, args, field, literal) in enumerate(self.code):
            if op == "sample" or op == "field":
                v = sample[field]
            elif op == "constant":
                v = literal
            elif op == "prior":
                v = self.previous[args[0]] if self.count else row[args[1]]
            elif op == "lag":
                q = self.delays[i]
                v = q[0] if len(q) == q.maxlen else None
                q.append(row[args[0]])
            else:
                left = row[args[0]]
                if left is None:
                    v = None
                elif op == "select":
                    v = row[args[1] if left else args[2]]
                elif op == "abs":
                    v = abs(left)
                elif op == "negate":
                    v = -left
                elif op == "sqrt":
                    v = math.sqrt(left) if left >= 0 else None
                else:
                    right = row[args[1]]
                    v = _operation(op, left, right) if right is not None else None
            row.append(float(v) if valid_sample(v) else None)
        self.count += 1
        self.previous = row
        return row[-1] if self.count >= self.warmup else None

    def snapshot(self):
        return {"count": self.count, "previous": list(self.previous),
                "delays": {str(i): list(q) for i, q in self.delays.items()}}

    def restore(self, state, observed):
        def valid(values, n):
            return (isinstance(values, list) and len(values) == n
                    and all(v is None or valid_sample(v) for v in values))

        if (not isinstance(state, dict) or set(state) != {"count", "previous", "delays"}
                or type(state["count"]) is not int or not 0 <= state["count"] <= observed
                or not valid(state["previous"], len(self.steps) if state["count"] else 0)
                or not isinstance(state["delays"], dict)
                or set(state["delays"]) != {str(i) for i in self.delays}
                or any(not valid(state["delays"][str(i)], min(q.maxlen, state["count"]))
                       for i, q in self.delays.items())):
            raise ValueError("invalid program state")
        self.reset()
        self.count = state["count"]
        self.previous = list(state["previous"])
        for i, q in self.delays.items():
            q.extend(state["delays"][str(i)])


def replay(registers, samples):
    registers.reset()
    value = None
    for sample in samples:
        value = registers.push(sample)
    return value


def series_value(plan, values):
    """Called for a validated program with a suffix already trimmed in event order."""
    return replay(Registers(plan, ("sample",)), [(v,) if valid_sample(v) else None for v in values])


class Program:
    """Author API for the same checked runtime used on finalized host measurements."""

    def __init__(self, spec):
        if spec.get("type") != "candles" or spec.get("field") not in ENUMS["CandleField"]:
            raise ManifestError("invalid candle input")
        plan = validate_program(spec["window"], candles=True)
        self.fields = fields_for(spec)
        self.length = plan["length"]
        self.anchor = plan.get("anchorMs")
        self.registers = Registers(plan, self.fields)
        self.rolling = self.anchor is None and (any(s["op"] == "prior" for s in plan["steps"])
                                                or sum(q.maxlen for q in self.registers.delays.values()) >= self.length)
        self.rows = deque(maxlen=self.length)
        self.last = None

    def observe(self, opening_ms: int, row: Mapping):
        if type(opening_ms) is not int or not 0 <= opening_ms <= 2**53 - 1 or (
                self.last is not None and opening_ms <= self.last):
            raise ValueError("invalid or unordered program timestamp")
        if self.anchor is not None:
            if opening_ms < self.anchor:
                return None
            if self.last is None and opening_ms != self.anchor:
                raise ValueError("missing program anchor")
        values = [row.get(k) for k in self.fields]
        sample = values if all(valid_sample(v) for v in values) else None
        self.last = opening_ms
        if self.anchor is not None:
            return self.registers.push(sample)
        self.rows.append(sample)
        if not self.rolling or len(self.rows) < self.length:
            return self.registers.push(sample)
        return replay(self.registers, self.rows)

    def snapshot(self):
        if self.anchor is not None:
            return self.registers.snapshot()
        return {"rows": [None if row is None else list(row) for row in self.rows]}

    def restore(self, saved, last, observed):
        if type(observed) is not int or observed < 0 or (
                last is not None if not observed else type(last) is not int or not 0 <= last <= 2**53 - 1):
            raise ValueError("invalid program clock")
        if self.anchor is not None:
            if observed and (last < self.anchor or (observed == 1) != (last == self.anchor)):
                raise ValueError("invalid initial opening")
            self.registers.restore(saved, observed)
        else:
            if (not isinstance(saved, dict) or set(saved) != {"rows"} or not isinstance(saved["rows"], list)
                    or len(saved["rows"]) != min(observed, self.length)
                    or any(r is not None and (not isinstance(r, list) or len(r) != len(self.fields)
                               or not all(valid_sample(x) for x in r)) for r in saved["rows"])):
                raise ValueError("invalid program history")
            self.rows = deque((list(r) if r is not None else None for r in saved["rows"]), maxlen=self.length)
            replay(self.registers, self.rows)
        self.last = last
