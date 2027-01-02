"""Synthetic scores. No market, account, filesystem or network inputs."""
from candlescope_plugin_sdk.unified.study import StudyPlugin


class Metrics(StudyPlugin):
    def __init__(self):
        super().__init__("engine", publisher="example", license="GPL-3.0-only")
        self.references = {}

    def service(self, method, call):
        asset = call.inputs["asset"]
        days = call.inputs["days"]
        values = {"BTC": 36, "ETH": 18, "SOL": 25}
        score = values[asset] + days
        if method == "summary":
            return [{"asset": asset, "score": score, "anchor": self.references.get(call.consumer)}]
        if method == "compare":
            return [{"asset": name, "score": value + days} for name, value in values.items()]
        if method == "pulse":
            return [{"index": i, "score": score + ((i * 7) % 13) - 6}
                    for i in range(call.sequence, call.sequence + 16)]
        if method == "anchor":
            self.references[call.consumer] = score
            return [{"asset": asset, "anchor": score}]
        raise ValueError("Unknown method")


if __name__ == "__main__":
    raise SystemExit(Metrics().serve())
