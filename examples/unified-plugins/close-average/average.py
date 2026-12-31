"""A window-relative calculation. Receives only close values and its period."""
from math import fsum

from candlescope_plugin_sdk.unified.study import StudyPlugin


class Average(StudyPlugin):
    def compute(self, indicator, close, params):
        period = params["period"]
        return [
            fsum(close[end - period:end]) / period if end >= period else None
            for end in range(1, len(close) + 1)
        ]


if __name__ == "__main__":
    raise SystemExit(Average("study", publisher="example", license="GPL-3.0-only").serve())
