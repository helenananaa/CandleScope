"""Synthetic cross-section for trying a live heatmap without a supplier or a key."""
import time

from candlescope_plugin_sdk.unified.study import StudyPlugin


CHANGES = {
    "BTC": 2.84, "ETH": 1.35, "SOL": -1.62, "BNB": 0.40,
    "XRP": -0.85, "ADA": 0, "LINK": 3.20, "AVAX": -2.70,
    "DOT": None, "LTC": -0.23, "ATOM": 1.68, "UNI": -0.72,
}


class Markets(StudyPlugin):
    def read(self, source, asset):
        if source != "daily":
            raise ValueError("Unknown field source")
        now = time.time_ns() // 1_000_000
        return [{"eventTimeMs": now, "availableAtMs": now, "revision": 1,
                 "values": {"change": CHANGES[asset]}}]


if __name__ == "__main__":
    raise SystemExit(Markets("source", publisher="example", license="GPL-3.0-only").serve())
