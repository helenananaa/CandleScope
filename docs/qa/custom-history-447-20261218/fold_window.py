"""Time the 10,007-minute current source fold on an isolated synthetic journal."""

import json
import os
import statistics
import sys
import time
from contextlib import closing
from dataclasses import asdict
from pathlib import Path


def measure(directory):
    from tests.test_source_window_recovery import (
        fold,
        kline_sources,
        klines_repo,
        record,
    )

    count = 10007
    klines_repo.KLINES_DB_PATH = directory / "source.sqlite"
    klines_repo.init_klines_storage()
    with closing(klines_repo._connect()) as conn, conn:
        kline_sources._schema(conn)
        conn.execute("BEGIN IMMEDIATE")
        for index in range(count):
            record(index, conn=conn)
    with closing(klines_repo._connect()) as conn:
        rows = [
            json.loads(row[0])
            for row in conn.execute("SELECT data_json FROM kline_source_observations ORDER BY open_time")
        ]
    for offset in range(0, count, 500):
        page = rows[offset : offset + 500]
        written = klines_repo.upsert_klines("BTCUSDT", "1m", page, source="backfill", market_type="futures")
        assert written == len(page)

    queries = 0
    connect = klines_repo._connect

    def count_reads(sql):
        nonlocal queries
        if "FROM klines WHERE" in sql:
            queries += 1

    def traced(*args, **kwargs):
        conn = connect(*args, **kwargs)
        conn.set_trace_callback(count_reads)
        return conn

    klines_repo._connect = traced
    try:
        summary = fold(count)
    finally:
        klines_repo._connect = connect
    assert summary.pages == 79 and summary.version.closed_count == count
    # The triggering open is held out of the summary for the live owner.
    assert len(summary.parts) == 1 and summary.parts[0].count == count - 1
    times = []
    for _ in range(5):
        start = time.perf_counter()
        assert fold(count) == summary
        times.append(round(time.perf_counter() - start, 4))
    return {
        "duration": times,
        "median": statistics.median(times),
        "queries": queries,
        "pages": summary.pages,
        "values": asdict(summary.parts[0].values),
    }


if __name__ == "__main__":
    root = Path.cwd()
    directory = Path(sys.argv[1]).resolve()
    if not directory.is_dir() or any(directory.iterdir()):
        raise ValueError("Use a new empty directory")
    sys.path[:0] = [
        str(root / "backend"),
        *(str(root / "packages" / p / "src") for p in ("candlescope-backtest-sdk", "candlescope-plugin-sdk")),
    ]
    os.environ["CANDLE_DATA_DIR"] = os.environ["DATA_DIR"] = str(directory)
    print(json.dumps(measure(directory)))
