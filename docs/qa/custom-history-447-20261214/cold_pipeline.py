"""Compare exactly the same 128 historical targets through both branches, offline."""
import asyncio
from collections import Counter
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

import pytest


async def measure(manager):
    from app.data_engine.data_manager.backfill_coordinator import BackfillCoordinator
    from app.data_engine.storage import klines_repo
    from app.data_engine.storage.gap_ledger import GapLedger
    from tests.test_mixed_backfill_composed_admission import (
        ClosingUpstream, CONTRACT, WIDTH, engine_for, options,
    )

    engine = engine_for(manager.query_engine)
    batches = []

    class Observed(ClosingUpstream):
        async def fetch(self, tasks, **kwargs):
            if tasks:
                gap = tasks[0].parent_gap
                batches.append((gap.start_ms // WIDTH, gap.end_ms // WIDTH))
            return await super().fetch(tasks, **kwargs)

    engine._fetcher = upstream = Observed()
    coordinator = BackfillCoordinator(
        storage=manager.query_engine.storage,
        bars_backfilled=manager.on_bars_backfilled,
        emit_event=manager.emit_event,
        source_available=manager.source_storage_available,
        engine=engine, loop=asyncio.get_running_loop(),
        gap_ledger=GapLedger(klines_repo.KLINES_DB_PATH), max_concurrency=1,
        chunk_bars=1000, max_retries=1,
    )
    manager.set_backfill_trigger(coordinator.trigger)
    first, stop = 2865, 2993
    params = {**options(manager), "start_ms": first * WIDTH, "end_ms": stop * WIDTH - 1,
              "limit": stop - first}
    try:
        start = time.monotonic()
        query = manager.query_composed("BTCUSDT", "10007m", **params,
            auto_backfill=True, backfill_reason="initial_history", backfill_requester="klines_history",
            backfill_metadata={"history_calendar_id": "crypto.24x7.utc"})
        result = await asyncio.wait_for(coordinator.wait_for_request(
            query.metadata["backfill_request_ids"][0]), 180)
        assert result.verified_contiguous and result.remaining_missing_bars == 0, result.error
        final = manager.query_composed("BTCUSDT", "10007m", **params)
        elapsed = round((time.monotonic() - start) * 1000)
        assert final.complete
        assert [bar.time_ms for bar in final.bars] == list(range(first * WIDTH, stop * WIDTH, WIDTH))
        for bar in final.bars:
            assert bar.trusted_final and (bar.open, bar.high, bar.low, bar.close, bar.volume,
                bar.quote_volume, bar.trades, bar.taker_buy_base, bar.taker_buy_quote) == (
                100, 102, 99, 101, 10007, 20014, 10007, 10007, 20014)
        assert batches[0] == (stop - 1, stop - 1)
        assert all(t.metadata["required_history_composition"] == CONTRACT for t in upstream.calls)
        print(json.dumps({"closed": len(final.bars), "sourceTasks": len(upstream.calls),
                          "sourceRows": sum(t.estimated_bars for t in upstream.calls),
                          "groupsBySize": Counter(hi - lo + 1 for lo, hi in batches),
                          "byInterval": Counter(t.interval for t in upstream.calls),
                          "elapsedMs": elapsed}))
    finally:
        await coordinator.shutdown()


if __name__ == "__main__":
    # Let the process that owns the SQLite handles exit before the parent
    # removes its scratch profile, including on Windows.
    if len(sys.argv) == 1:
        with tempfile.TemporaryDirectory() as directory:
            subprocess.run([sys.executable, __file__, directory], check=True)
        raise SystemExit(0)
    directory = Path(sys.argv[1])
    if not directory.is_dir() or any(directory.iterdir()):
        raise ValueError("The child requires a fresh, empty scratch directory")
    root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(root / "backend"), *(str(root / "packages" / package / "src")
        for package in ("candlescope-backtest-sdk", "candlescope-plugin-sdk"))]
    with pytest.MonkeyPatch.context() as patch:
        os.environ["CANDLE_DATA_DIR"] = str(directory)
        from tests.test_mixed_backfill_composed_admission import composed_dm
        fixture = composed_dm.__wrapped__(directory, patch)
        try:
            asyncio.run(measure(next(fixture)))
        finally:
            next(fixture, None)
