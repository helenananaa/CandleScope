"""Synthetic eight-hour funding, explicitly mapped to the underlying spot charts."""
import time

from candlescope_plugin_sdk.unified.study import StudyPlugin


HOURS_8 = 8 * 60 * 60 * 1000
RATES = {"BTC": 0.012, "ETH": -0.008, "SOL": 0.042, "ADA": 0,
         "DOT": None, "BNB": -0.023, "XRP": 0.031}


class Funding(StudyPlugin):
    def read(self, source, asset):
        if source != "settlements" or asset not in RATES:
            raise ValueError("Unknown series or asset")
        end = time.time_ns() // 1_000_000 // HOURS_8 * HOURS_8
        rows = []
        for i in range(41, -1, -1):
            stamp = end - i * HOURS_8
            rate = RATES[asset]
            value = rate if rate is None or not i else round(rate + (i % 7 - 3) * 0.007, 4)
            rows.append({"eventTimeMs": stamp, "availableAtMs": stamp, "revision": 1,
                         "values": {"rate": value, "contracts": 9000 + i * 37}})
        return rows


if __name__ == "__main__":
    raise SystemExit(Funding("source", publisher="example", license="GPL-3.0-only").serve())
