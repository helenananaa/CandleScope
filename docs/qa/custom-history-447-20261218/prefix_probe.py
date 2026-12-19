"""Compare sparse-prefix probes on a snapshot from a local chart QA run."""

import argparse
import asyncio
import hashlib
import json
import os
import sqlite3
import statistics
import time
from contextlib import closing
from pathlib import Path


async def compare(sample, target, start_ms, rounds):
    os.environ["CANDLE_DATA_DIR"] = os.environ["DATA_DIR"] = str(target)
    from app.core import config as core_config
    from app.data_engine.data_manager import DataManager
    from app.data_engine.data_manager.config import DataManagerConfig
    from app.data_engine.data_manager.history_prefix import HistoryPrefixReader
    from app.data_engine.data_manager.models import SeriesKey
    from app.data_engine.storage import klines_repo

    db = target / "candlescope.db"
    with (
        closing(
            sqlite3.connect(sample.resolve().as_uri() + "?mode=ro", uri=True)
        ) as src,
        closing(sqlite3.connect(db)) as copy,
    ):
        src.backup(copy)
        count, last = copy.execute(
            "SELECT COUNT(*), MAX(open_time) FROM klines WHERE exchange='binance' "
            "AND market_type='futures' AND symbol='BTCUSDT' AND interval='1m' "
            "AND open_time >= ?",
            (start_ms,),
        ).fetchone()
    assert count > 0 and last % 60000 == 0
    through_ms = last + 60000
    core_config.KLINES_DB_PATH = klines_repo.KLINES_DB_PATH = db
    key = SeriesKey("BTCUSDT", "1m", market_type="futures")
    results = {"off": [], "on": []}
    expected = None
    for i in range(rounds + 1):
        for enabled in [False, True] if i % 2 == 0 else [True, False]:
            cfg = DataManagerConfig()
            cfg.query.auto_backfill = False
            dm = DataManager(cfg)
            repo = klines_repo.KlinesRepoAdapter()
            dm.set_storage(repo)
            probes = []
            presence = repo.query_bars_range_presence

            def measured(*args, presence=presence, probes=probes, **kwargs):
                flags = presence(*args, **kwargs)
                probes.append(len(flags))
                return flags

            repo.query_bars_range_presence = measured if enabled else None
            try:
                reader = HistoryPrefixReader(dm.query_engine)
                timer = time.perf_counter()
                async with reader.stage(
                    key, start_ms, through_ms, require_complete=False
                ) as prefix:
                    elapsed = time.perf_counter() - timer
                    folded = prefix.summary
                    fingerprint = (
                        folded.values,
                        folded.coverage,
                        prefix.acquisition_revision,
                        tuple(r.version for r in folded.revisions),
                        prefix.complete,
                    )
                    if expected is None:
                        expected = fingerprint
                    assert fingerprint == expected
                    if i:
                        results["on" if enabled else "off"].append(
                            [
                                round(elapsed * 1000, 3),
                                prefix.pages,
                                prefix.storage_rows,
                                sum(probes),
                                folded.coverage.count,
                            ]
                        )
            finally:
                await dm.shutdown()
            assert dm.memory_budget.snapshot()["reserved_bytes"] == 0
    out = {
        "startMs": start_ms,
        "endExclusiveMs": through_ms,
        "available": count,
        "digest": hashlib.sha256(repr(expected).encode()).hexdigest(),
        "runs": results,
    }
    (target / "report.json").write_text(json.dumps(out), encoding="utf8")
    for mode, entries in results.items():
        print(
            mode,
            statistics.median(row[0] for row in entries),
            entries[0][1:],
            flush=True,
        )


if __name__ == "__main__":
    args = argparse.ArgumentParser()
    args.add_argument("database", type=Path)
    args.add_argument("out", type=Path)
    args.add_argument("--start-ms", type=int, default=1797057060000)
    args.add_argument("--rounds", type=int, default=5)
    options = args.parse_args()
    if not options.database.is_file() or options.rounds < 1:
        args.error("A QA database and a positive repeat count are required")
    options.out.mkdir(parents=True, exist_ok=False)
    asyncio.run(
        compare(options.database, options.out, options.start_ms, options.rounds)
    )
