"""Timed public Binance USD-M REST replay of the fixed #447 window on an empty database."""

import asyncio
import hashlib
import json
import os
import sys
import time
from collections import Counter
from contextvars import ContextVar
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest


async def measure(manager, directory, patch):
    from app.core.config import BACKFILL_COORDINATOR_MAX_CONCURRENCY
    from app.data_engine.backfill.fetcher import HistoricalFetcher
    from app.data_engine.data_manager.backfill_coordinator import BackfillCoordinator
    from app.data_engine.ingestion.config import IngestionConfig
    from app.data_engine.ingestion.transport import TransportLayer
    from app.data_engine.storage import klines_repo
    from app.data_engine.storage.gap_ledger import GapLedger
    from ccxt.async_support.binanceusdm import binanceusdm
    from tests.test_mixed_backfill_composed_admission import WIDTH, engine_for, options

    cfg = IngestionConfig()
    transport = TransportLayer(cfg)
    engine = engine_for(manager.query_engine)
    engine._fetcher = HistoricalFetcher(engine._cfg, transport, cfg)
    engine._fetcher.memory_budget = engine.memory_budget
    calls = []
    raw = binanceusdm.fetch
    routes = {}
    throttle = binanceusdm.throttle
    last_wait = ContextVar("last_ccxt_wait", default=None)

    async def timed_throttle(client, cost=None):
        begin = time.monotonic()
        result = await throttle(client, cost)
        last_wait.set(round(time.monotonic() - begin, 4))
        return result

    peak = active = 0

    async def timed(client, url, *args, **kwargs):
        nonlocal active, peak
        parsed = urlsplit(url)
        endpoint = parsed.path.split("/")[-1]
        params = parse_qs(parsed.query)
        limit = int(params.get("limit", [0])[0])
        group = client._candlescope_public_config.proxy_egress_group
        record = {
            "endpoint": endpoint,
            "limit": limit,
            "route": routes.setdefault(group, len(routes)),
            "start": round(time.monotonic() - start, 4),
        }
        record["throttleSeconds"] = last_wait.get()
        last_wait.set(None)
        calls.append(record)
        number = len(calls)
        active += 1
        peak = max(peak, active)
        try:
            result = await raw(client, url, *args, **kwargs)
            if endpoint == "klines":
                record["rows"] = len(result)
            return result
        except BaseException as exc:
            record["error"] = type(exc).__name__
            raise
        finally:
            active -= 1
            record["end"] = round(time.monotonic() - start, 4)
            if number % 50 == 0:
                print(number, record["end"], peak, flush=True)

    patch.setattr(binanceusdm, "throttle", timed_throttle)
    patch.setattr(binanceusdm, "fetch", timed)
    coordinator = BackfillCoordinator(
        storage=manager.query_engine.storage,
        bars_backfilled=manager.on_bars_backfilled,
        emit_event=manager.emit_event,
        source_available=manager.source_storage_available,
        engine=engine,
        loop=asyncio.get_running_loop(),
        gap_ledger=GapLedger(klines_repo.KLINES_DB_PATH),
        max_concurrency=BACKFILL_COORDINATOR_MAX_CONCURRENCY,
        chunk_bars=1000,
        max_retries=1,
    )
    manager.set_backfill_trigger(coordinator.trigger)
    stop = 2993
    count = int(os.environ.get("QA_BARS", "128"))
    if not 1 <= count <= 128:
        raise ValueError("QA_BARS must be between 1 and 128")
    first = stop - count
    params = {
        **options(manager),
        "start_ms": first * WIDTH,
        "end_ms": stop * WIDTH - 1,
        "limit": stop - first,
    }
    await transport.start()
    start = time.monotonic()
    try:
        query = manager.query_composed(
            "BTCUSDT",
            "10007m",
            **params,
            auto_backfill=True,
            backfill_reason="initial_history",
            backfill_requester="klines_history",
            backfill_metadata={"history_calendar_id": "crypto.24x7.utc"},
        )
        result = await asyncio.wait_for(
            coordinator.wait_for_request(query.metadata["backfill_request_ids"][0]), 680
        )
        assert result.verified_contiguous and result.remaining_missing_bars == 0, result.error
        final = manager.query_composed("BTCUSDT", "10007m", **params)
        elapsed = round(time.monotonic() - start, 3)
        assert final.complete and all(b.trusted_final for b in final.bars)
        assert [bar.time_ms for bar in final.bars] == list(range(first * WIDTH, stop * WIDTH, WIDTH))
        rows = [
            [
                b.time_ms,
                b.open,
                b.high,
                b.low,
                b.close,
                b.volume,
                b.quote_volume,
                b.trades,
                b.taker_buy_base,
                b.taker_buy_quote,
            ]
            for b in final.bars
        ]
        klines = [r for r in calls if r["endpoint"] == "klines"]
        assert klines, "no physical kline requests observed"
        summary = {
            "elapsed": elapsed,
            "closed": len(rows),
            "sha256": hashlib.sha256(json.dumps(rows).encode()).hexdigest(),
            "http": len(calls),
            "klines": len(klines),
            "peak": peak,
            "routes": Counter(r["route"] for r in klines),
            "weight": sum(
                1 if r["limit"] < 100 else 2 if r["limit"] < 500 else 5 if r["limit"] <= 1000 else 10
                for r in klines
            ),
            "errors": sum("error" in r for r in calls),
        }
        print(json.dumps(summary), flush=True)
        (directory / "summary.json").write_text(json.dumps(summary))
    finally:
        try:
            await coordinator.shutdown()
        finally:
            await transport.stop()
            (directory / "timeline.json").write_text(json.dumps(calls))


if __name__ == "__main__":
    root = Path.cwd()
    directory = Path(sys.argv[1]).resolve()
    if not directory.is_dir() or any(p.name != "proxy_settings.json" for p in directory.iterdir()):
        raise ValueError("Provide a fresh directory containing at most proxy_settings.json")
    sys.path[:0] = [
        str(root / "backend"),
        *(str(root / "packages" / p / "src") for p in ("candlescope-backtest-sdk", "candlescope-plugin-sdk")),
    ]
    os.environ["CANDLE_DATA_DIR"] = os.environ["DATA_DIR"] = str(directory)
    with pytest.MonkeyPatch.context() as patch:
        from tests.test_mixed_backfill_composed_admission import composed_dm

        fixture = composed_dm.__wrapped__(directory, patch)
        try:
            asyncio.run(measure(next(fixture), directory, patch))
        finally:
            next(fixture, None)
