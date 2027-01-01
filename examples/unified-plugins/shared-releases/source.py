"""Deterministic public data for an offline demonstration. No host imports."""
import json
from pathlib import Path

from candlescope_plugin_sdk.unified.study import StudyPlugin


class Releases(StudyPlugin):
    def read(self, source, asset):
        histories = json.loads(Path(__file__).with_name("releases.json").read_text(encoding="utf-8"))
        ledger = next(doc for doc in histories if source == doc["source"] and asset == doc["asset"])
        return [
            {key: row[key] for key in ("eventTimeMs", "availableAtMs", "revision", "values")}
            for row in ledger["revisions"]
        ]


if __name__ == "__main__":
    raise SystemExit(Releases("source", publisher="example", license="GPL-3.0-only").serve())
