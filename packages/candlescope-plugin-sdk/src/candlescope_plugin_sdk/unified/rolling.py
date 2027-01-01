"""Public bounded window operations for declarative indicators."""
from __future__ import annotations

import math

from .manifest import ManifestError

FIELDS = ("open", "high", "low", "close", "volume")
OPERATIONS = ("mean", "sum", "minimum", "maximum", "change", "deviation", "upperBand", "lowerBand")
LIMIT = 2**53 - 1


def validate_window(plan):
    if (not isinstance(plan, dict) or set(plan) != {"version", "operation", "length"}
            or type(plan["version"]) is not int or plan["version"] != 1
            or plan["operation"] not in OPERATIONS
            or type(plan["length"]) is not int or not 1 <= plan["length"] <= 256):
        raise ManifestError("invalid version 1 window")
    return plan


def valid_sample(value):
    return type(value) in (float, int) and abs(value) <= LIMIT and math.isfinite(value)


def evaluate(plan, samples):
    """Samples are the latest observations in event order, oldest first."""
    n = plan["length"]
    if len(samples) != n or not all(valid_sample(x) for x in samples):
        return None
    operation = plan["operation"]
    if operation == "minimum":
        return min(samples)
    if operation == "maximum":
        return max(samples)
    # Neumaier compensation in the same order on both hosts. Avoid a one-ulp
    # drift at the threshold when summing consecutive decimal prices.
    total = correction = 0.0
    for sample in samples:
        value = float(sample)
        next_sum = total + value
        if abs(total) >= abs(value):
            correction += (total - next_sum) + value
        else:
            correction += (value - next_sum) + total
        total = next_sum
    total += correction
    mean = total / n
    if operation == "mean":
        return mean if valid_sample(mean) else None
    if operation == "sum":
        value = total
    elif operation == "change":
        value = float(samples[-1]) - samples[0]
    else:
        variance = 0.0
        for sample in samples:
            delta = sample - mean
            variance += delta * delta
        sigma = math.sqrt(variance / n)
        if operation == "deviation":
            value = sigma
        elif operation in ("upperBand", "lowerBand"):
            value = mean + (2 if operation == "upperBand" else -2) * sigma
        else:
            raise ManifestError("unknown window operation")
    return value if valid_sample(value) else None
