"""Sample vendor returns daily values with a publication timestamp per revision."""
import json
from urllib.parse import urlencode

from candlescope_plugin_sdk.unified.study import HttpSeries, StudyPlugin


def parse(body):
    return [
        {
            "eventTimeMs": row["periodEnd"],
            "availableAtMs": row["published"],
            "revision": row["revision"],
            "values": {"mentions": row["posts"], "sentiment": row["index"]},
        }
        for row in json.loads(body)["days"]
    ]


class SocialData(StudyPlugin):
    def read(self, source, asset):
        url = "https://signals.example.com/daily?" + urlencode({"asset": asset})
        return HttpSeries(url, parse, credentials=("apiKey",))


if __name__ == "__main__":
    raise SystemExit(SocialData("source", publisher="example", license="GPL-3.0-only").serve())
