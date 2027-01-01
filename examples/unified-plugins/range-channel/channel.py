"""Previous N-bar channel. Confirm a breakout only at close with real volume."""
from candlescope_plugin_sdk.unified.study import StudyPlugin


class Channel(StudyPlugin):
    def compute_bars(self, indicator, bars, params):
        period = params["period"]
        output = {k: [None] * len(bars) for k in ("value", "upper", "lower", "breakout", "breakdown")}
        for i in range(period, len(bars)):
            previous = bars[i-period:i]
            upper = max(row["high"] for row in previous)
            lower = min(row["low"] for row in previous)
            output["upper"][i] = upper
            output["lower"][i] = lower
            output["value"][i] = upper / 2 + lower / 2
            current = bars[i]
            if current["closed"] and current["volume"] > 0:
                close = current["close"]
                if close > upper:
                    output["breakout"][i] = close
                elif close < lower:
                    output["breakdown"][i] = close
        return output


if __name__ == "__main__":
    raise SystemExit(Channel("study", publisher="example", license="GPL-3.0-only").serve())
