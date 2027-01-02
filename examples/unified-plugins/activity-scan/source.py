"""Offline sample. Each score belongs to one UTC day, including zero and gaps."""
import json
import time
from pathlib import Path

from candlescope_plugin_sdk.unified.study import StudyPlugin

DAY = 86_400_000
SCORES = json.loads(Path(__file__).with_name("activity.json").read_bytes())


class Activity(StudyPlugin):
    def read(self, source, asset):
        if source != "scores" or asset not in SCORES:
            return []
        end = time.time_ns() // 1_000_000 // DAY * DAY
        values = SCORES[asset]
        rows = []
        for i, score in enumerate(values):
            ts = end - (len(values) - 1 - i) * DAY
            rows.append({"eventTimeMs": ts, "availableAtMs": ts, "revision": 1, "values": {"score": score}})
        return rows


if __name__ == "__main__":
    raise SystemExit(Activity("source", publisher="example", license="GPL-3.0-only").serve())
