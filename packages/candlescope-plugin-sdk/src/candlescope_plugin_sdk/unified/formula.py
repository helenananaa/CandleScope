"""Build finite numeric instructions in an author's own process. No code travels in the manifest."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass

from .manifest import ManifestError
from .program import validate_program
from .public_api import ENUMS, TYPES
from .rolling import valid_sample


@dataclass(frozen=True, eq=False)
class Expression:
    graph: Formula
    index: int

    def __bool__(self):
        raise TypeError("use condition.choose(yes, no) instead of Python control flow")

    def __add__(self, other):
        return self.graph.op("add", self, other)

    def __radd__(self, other):
        return self.graph.op("add", other, self)

    def __sub__(self, other):
        return self.graph.op("subtract", self, other)

    def __rsub__(self, other):
        return self.graph.op("subtract", other, self)

    def __mul__(self, other):
        return self.graph.op("multiply", self, other)

    def __rmul__(self, other):
        return self.graph.op("multiply", other, self)

    def __truediv__(self, other):
        return self.graph.op("divide", self, other)

    def __rtruediv__(self, other):
        return self.graph.op("divide", other, self)

    def __neg__(self):
        return self.graph.op("negate", self)

    def __abs__(self):
        return self.graph.op("abs", self)

    def __lt__(self, other):
        return self.graph.op("less", self, other)

    def __gt__(self, other):
        return self.graph.op("greater", self, other)

    def __eq__(self, other):
        return self.equal(other)

    def __ne__(self, other):
        return self.equal(other).choose(0, 1)

    def equal(self, other):
        return self.graph.op("equal", self, other)

    def choose(self, yes, no):
        return self.graph.op("select", self, yes, no)

    def maximum(self, other):
        return self.graph.op("maximum", self, other)

    def minimum(self, other):
        return self.graph.op("minimum", self, other)

    def sqrt(self):
        return self.graph.op("sqrt", self)

    def lag(self, period=1):
        return self.graph.op("lag", self, period=period)

    def ema(self, period):
        if type(period) is not int or not 1 <= period <= 4096:
            raise ManifestError("invalid smoothing period")
        previous = self.graph.previous(initial=self)
        result = previous + (self - previous) * (2 / (period + 1))
        previous.update(result)
        return result


class Register(Expression):
    def update(self, value):
        node = self.graph.steps[self.index]
        if node["args"][0] is not None:
            raise ManifestError("register already assigned")
        node["args"][0] = self.graph.index(value)


class Formula:
    def __init__(self):
        self.steps = []
        self.value = self.op("sample")

    def index(self, value):
        if isinstance(value, Expression):
            if value.graph is not self:
                raise ManifestError("cannot mix different formulas")
            return value.index
        if not valid_sample(value):
            raise ManifestError("expected a finite constant or expression")
        return self.op("constant", value=value).index

    def op(self, operation, *values, **parameters):
        step = {"op": operation, **parameters}
        if values:
            step["args"] = [self.index(x) for x in values]
        if len(self.steps) >= TYPES["Instructions"]["list"][-1]:
            raise ManifestError("too many instructions")
        self.steps.append(step)
        return Expression(self, len(self.steps) - 1)

    def field(self, name):
        if name not in ENUMS["CandleField"]:
            raise ManifestError("unknown candle measurement")
        return self.op("field", field=name)

    def previous(self, initial):
        step = self.op("prior", args=[None, self.index(initial)])
        return Register(self, step.index)

    def compile(self, result, *, length, warmup=1, anchor_ms=None, candles=True):
        if not isinstance(result, Expression) or self.index(result) != len(self.steps) - 1:
            raise ManifestError("return the final expression")
        plan = {"version": 2, "length": length, "warmup": warmup, "steps": deepcopy(self.steps)}
        if anchor_ms is not None:
            plan["anchorMs"] = anchor_ms
        return validate_program(plan, candles=candles)
