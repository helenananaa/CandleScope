"""Paginated synthetic observations, released every UTC day at 08:30."""
from candlescope_plugin_sdk.unified.study import CheckpointExpired, SeriesPage, StudyPlugin

DAY = 86_400_000
LAG = 30_600_000


class Activity(StudyPlugin):
    def page(self, source, request):
        published = (request.as_of_ms - LAG) // DAY
        since = int(request.since) if request.since is not None else -1
        if since > published:
            raise CheckpointExpired
        first = max(since + 1, (request.start_ms + DAY - 1) // DAY)
        last = min(request.end_ms // DAY, published)
        offset = int(request.cursor or "0")
        rows = []
        for day in range(first + offset, min(first + offset + request.limit, last + 1)):
            value = (day * 7 + (9 if request.asset == "ETH" else 0)) % 101
            rows.append({"eventTimeMs": day * DAY, "availableAtMs": day * DAY + LAG, "revision": 1,
                         "values": {"count": value * 3, "score": value if day % 11 else None}})
        resume = offset + len(rows)
        return SeriesPage(rows, str(published), str(resume) if first + resume <= last else None)


if __name__ == "__main__":
    raise SystemExit(Activity("source", publisher="example", license="GPL-3.0-only").serve())
