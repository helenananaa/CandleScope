"""Apply Pine's compiled input constraints before committing a new strategy run."""
from collections.abc import Mapping

from .errors import BacktestError


def validate_pine_parameters(inputs, parameters):
    """Use the same call-site / exact title lookup as the native and external adapters."""
    if not parameters or not inputs:
        return
    by_name = {}
    for spec in inputs:
        if not isinstance(spec, Mapping) or "callSiteId" not in spec:
            continue
        for name in {str(spec["callSiteId"]), spec.get("title")}:
            if name is not None:
                # Ambiguous and unknown keys are errors in the adapter. Don't match
                # an arbitrary declaration and report the wrong input's limits.
                by_name[name] = None if name in by_name else spec
    for name, value in parameters.items():
        spec = by_name.get(name)
        if spec is None:
            continue
        key = str(spec.get("title") or name)[:120]
        lower, upper = spec.get("min"), spec.get("max")
        if type(value) in (int, float):
            below = type(lower) in (int, float) and value < lower
            above = type(upper) in (int, float) and value > upper
            if below or above:
                bounds = (f"{lower} ≤ " if lower is not None else "") + key
                if upper is not None:
                    bounds += f" ≤ {upper}"
                raise BacktestError("PINE_INPUT_OUT_OF_RANGE", f"{bounds} ({key} = {value})",
                                    details={"input": key, "min": lower, "max": upper, "value": value})
        options = spec.get("options")
        if isinstance(options, list) and options and value not in options:
            raise BacktestError("PINE_INPUT_OPTION_INVALID", f"{key} ∈ {options!s}"[:500])
