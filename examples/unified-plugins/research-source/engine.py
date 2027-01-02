"""Three synthetic instruments. No network, clock, files, accounts or trading."""
from candlescope_plugin_sdk.unified.alignment import Publication, align, index
from candlescope_plugin_sdk.unified.study import StudyPlugin


def sample(days):
    # Only published values count. The next correction is deliberately invisible.
    close = days * 86_400_000
    markets = {
        asset: index([Publication(close, close + delay, score + days),
                      Publication(close, close + 5000, 99, revision=2)], max_age_ms=86_400_000)
        for asset, score, delay in (("BTC", 39, 250), ("SOL", 24, 500), ("ETH", 53, 1300))
    }
    snapshot, = align(markets, [close + 1500], revealed_ms=close + 1500)
    return {key: reading.value for key, reading in snapshot.items()}


class Research(StudyPlugin):
    def __init__(self):
        super().__init__("engine", publisher="example", license="GPL-3.0-only")
        self.references = {}

    def service(self, method, call):
        asset, days = call.inputs["asset"], call.inputs["days"]
        values = sample(days)
        score = values[asset]
        if method == "summary":
            return [{"asset": asset, "score": score, "anchor": self.references.get(call.consumer)}]
        if method == "compare":
            return [{"asset": name, "score": value, "sample": days} for name, value in values.items()]
        if method == "pulse":
            return [{"index": i, "score": score + (i * 11 % 19) - 9 + (i % 5)}
                    for i in range(call.sequence, call.sequence + 16)]
        if method == "anchor":
            self.references[call.consumer] = score
            return [{"asset": asset, "anchor": score}]
        raise ValueError("Unknown method")


if __name__ == "__main__":
    raise SystemExit(Research().serve())
