"""Timed public Binance USD-M REST replay of the fixed #447 window on an empty database."""

import argparse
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


def install_connection_timings(patch):
    """Mark connection establishment and reuse without recording URLs, headers or peers."""
    import aiohttp

    active = ContextVar("active_qa_http_request", default=None)
    original = aiohttp.ClientSession.__init__

    def stamp(label):
        async def callback(*_):
            selected = active.get()
            if selected is not None:
                record, start = selected
                record[label] = round(time.perf_counter() - start, 5)

        return callback

    def init(session, *args, **kwargs):
        trace = aiohttp.TraceConfig()
        trace.on_connection_create_start.append(stamp("connectStart"))
        trace.on_connection_create_end.append(stamp("connectEnd"))
        trace.on_connection_reuseconn.append(stamp("reusedAt"))
        trace.on_request_headers_sent.append(stamp("sentAt"))
        kwargs["trace_configs"] = [*(kwargs.get("trace_configs") or ()), trace]
        original(session, *args, **kwargs)

    patch.setattr(aiohttp.ClientSession, "__init__", init)
    return active


class PublicResponses:
    """The HTTP boundary only. Leave CCXT parsing, pacing, admission and writes live."""

    def __init__(self, options):
        self.options = options
        self.records = {}
        if options.replay:
            self.records = json.loads(options.replay.read_text(encoding="utf-8"))

    def respond(self, endpoint, params):
        if endpoint in {"exchangeInfo", "time"}:
            return self.records[endpoint]
        if endpoint != "klines" or params["symbol"][0] != "BTCUSDT":
            raise ValueError("Missing public response in the fixed BTCUSDT recording")
        from app.data_engine.interval_policy import parse_interval_ms

        interval = params["interval"][0]
        rows = self.records["klines"][interval]
        first, last = (int(params[name][0]) for name in ("startTime", "endTime"))
        step = parse_interval_ms(interval)
        # A different request partition may need two captured pages. Misses
        # must fail loudly, never turn into evidence of an empty market range.
        opens = range(first, last + 1, step)[: int(params["limit"][0])]
        return [rows[str(t)] for t in opens]

    def remember(self, endpoint, params, response):
        if endpoint in {"exchangeInfo", "time"}:
            self.records[endpoint] = response
        elif endpoint == "klines" and params["symbol"] == ["BTCUSDT"]:
            rows = self.records.setdefault("klines", {}).setdefault(params["interval"][0], {})
            for row in response:
                if rows.setdefault(str(row[0]), row) != row:
                    raise ValueError("Conflicting rows in public recording")
        else:
            raise ValueError("Unexpected endpoint in public recording")


def meter_slots(patch, gate):
    """Measure total slot-seconds for both the original and physical download gates."""
    acquire, release = gate.acquire, gate.release
    started = []
    totals = {"seconds": 0.0, "peak": 0}

    async def enter():
        result = await acquire()
        started.append(time.perf_counter())
        totals["peak"] = max(totals["peak"], len(started))
        return result

    def leave():
        # The sum is independent of the order in which owners release.
        totals["seconds"] += time.perf_counter() - started.pop()
        return release()

    patch.setattr(gate, "acquire", enter)
    patch.setattr(gate, "release", leave)
    return totals


def wall_times(calls, elapsed):
    """Use disjoint wall intervals even when downloads overlap each other and pacing."""

    def covered(spans):
        total = end = 0
        for start, stop in sorted(spans):
            stop = min(stop, elapsed)
            total += max(0, stop - max(start, end))
            end = max(end, stop)
        return total

    http = [(r["start"], r["end"]) for r in calls if "end" in r]
    pacing = [tuple(r["throttleSpan"]) for r in calls if r.get("throttleSpan")]
    busy = covered(http)
    combined = covered(http + pacing)
    return {
        "wallHttpSeconds": round(busy, 4),
        "wallPacingOnlySeconds": round(combined - busy, 4),
        "wallOtherSeconds": round(elapsed - combined, 4),
    }


async def measure(manager, directory, patch, options_cli):
    from app.core.config import BACKFILL_COORDINATOR_MAX_CONCURRENCY
    from app.data_engine.backfill.fetcher import HistoricalFetcher
    from app.data_engine.data_manager.backfill_coordinator import BackfillCoordinator
    from app.data_engine.ingestion.config import IngestionConfig
    from app.data_engine.ingestion.transport import TransportLayer
    from app.data_engine.storage import klines_repo
    from app.data_engine.storage.gap_ledger import GapLedger
    from ccxt.async_support.binanceusdm import binanceusdm
    from tests.test_mixed_backfill_composed_admission import WIDTH, engine_for, options

    active_request = install_connection_timings(patch) if options_cli.trace_connections else None
    cfg = IngestionConfig()
    transport = TransportLayer(cfg)
    engine = engine_for(manager.query_engine)
    engine._fetcher = HistoricalFetcher(engine._cfg, transport, cfg)
    engine._fetcher.memory_budget = engine.memory_budget
    slots = meter_slots(patch, engine._fetcher._semaphore)
    if options_cli.cool_second:
        from app.exchanges.plugins.binance.plugin import BinancePlugin
        from app.exchanges.rate_limits import HistoricalRequest, scope_rate_limit_rule

        request = HistoricalRequest("binance", "futures", "/fapi/v1/klines", "BTCUSDT", limit=83)
        quota = BinancePlugin._rate_limit_policy(engine._cfg).rule_for(request)
        engine._fetcher._rate_limit_manager.record_response(
            scope_rate_limit_rule(quota, "exit1"), status_code=429, retry_after=300
        )
    calls = []
    raw = binanceusdm.fetch
    responses = PublicResponses(options_cli)
    routes = {}
    throttle = binanceusdm.throttle
    last_wait = ContextVar("last_ccxt_wait", default=None)

    async def timed_throttle(client, cost=None):
        if options_cli.replay and options_cli.skip_replay_throttle:
            # No outbound HTTP in this experiment. Keep application admission,
            # the scheduler and all normal parsing/persistence unchanged.
            return None
        begin = time.monotonic()
        result = await throttle(client, cost)
        last_wait.set((begin, time.monotonic()))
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
        record["interval"] = params.get("interval", [""])[0]
        wait = last_wait.get()
        record["throttleSeconds"] = round(wait[1] - wait[0], 4) if wait else None
        if wait:
            record["throttleSpan"] = [round(t - start, 4) for t in wait]
        last_wait.set(None)
        calls.append(record)
        number = len(calls)
        active += 1
        peak = max(peak, active)
        if active_request is not None:
            token = active_request.set((record, time.perf_counter()))
        try:
            if options_cli.replay:
                delays = options_cli.delay_ms
                await asyncio.sleep(delays[record["route"] % len(delays)] / 1000)
                result = responses.respond(endpoint, params)
            else:
                result = await raw(client, url, *args, **kwargs)
                if options_cli.capture:
                    responses.remember(endpoint, params, result)
            if endpoint == "klines":
                record["rows"] = len(result)
            return result
        except BaseException as exc:
            record["error"] = type(exc).__name__
            raise
        finally:
            if active_request is not None:
                active_request.reset(token)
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
        if options_cli.pool_backoff_ms:
            from app.core.proxy_pool import get_proxy_pool

            pool = get_proxy_pool()
            for route in pool.routes(cfg, "binance"):
                pool.health(route, "binance").retry_at = start + options_cli.pool_backoff_ms / 1000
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
        if options_cli.cool_second and "exit1" in routes:
            raise AssertionError("Replay used the cooling egress")
        summary = {
            **wall_times(calls, elapsed),
            "scheduler": engine._fetcher.metrics.snapshot()["counters"],
            "slotSeconds": round(slots["seconds"], 4),
            "slotPeak": slots["peak"],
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
            "cancelled": sum(r.get("error") == "CancelledError" for r in calls),
            "mode": "replay" if options_cli.replay else "live",
            "skippedReplayThrottle": options_cli.skip_replay_throttle,
            "lookaheadRequests": engine._fetcher.metrics.get_counter("lookahead_requests"),
            "lookaheadHits": engine._fetcher.metrics.get_counter("lookahead_hits"),
            "slices": engine._fetcher.metrics.get_counter("lookahead_slices"),
        }
        if options_cli.capture:
            (directory / "public.json").write_text(json.dumps(responses.records), encoding="utf-8")
        print(json.dumps(summary), flush=True)
        (directory / "summary.json").write_text(json.dumps(summary))
        if options_cli.replay and summary["errors"] != summary["cancelled"]:
            raise AssertionError("A recorded response failed even though a later fetch completed the window")
        if options_cli.expect_sha256 and options_cli.expect_sha256 != summary["sha256"]:
            raise AssertionError("Unexpected time or market field in the closed window")
    finally:
        try:
            await coordinator.shutdown()
        finally:
            await transport.stop()
            (directory / "timeline.json").write_text(json.dumps(calls))


if __name__ == "__main__":
    root = Path.cwd()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--capture", action="store_true", help="save public.json for subsequent offline runs")
    mode.add_argument("--replay", type=Path, help="replace CCXT network calls with recorded public responses")
    parser.add_argument("--delay-ms", type=int, nargs="+", default=[90], help="replay delays in route order")
    parser.add_argument("--trace-connections", action="store_true", help="record aiohttp connection timings")
    parser.add_argument(
        "--expect-sha256", help="fail unless all expected closed times and market fields match"
    )
    parser.add_argument("--replay-pool", action="store_true", help="one simulated egress per replay delay")
    parser.add_argument("--cool-second", action="store_true", help="simulate a 300s quota cooldown on exit1")
    parser.add_argument(
        "--pool-backoff-ms", type=int, default=0, help="start every simulated proxy in transport backoff"
    )
    parser.add_argument(
        "--skip-replay-throttle",
        action="store_true",
        help="offline only, measure the contribution of CCXT pacing with recorded responses",
    )
    cli = parser.parse_args()
    if cli.skip_replay_throttle and not cli.replay:
        parser.error("--skip-replay-throttle requires --replay and cannot be used with a live request")
    if min(cli.delay_ms) < 0:
        parser.error("--delay-ms must be nonnegative")
    if cli.replay_pool and not cli.replay:
        parser.error("--replay-pool requires an offline --replay file")
    if cli.cool_second and (not cli.replay_pool or len(cli.delay_ms) < 2):
        parser.error("--cool-second requires --replay-pool with at least two delays")
    if cli.pool_backoff_ms < 0 or (cli.pool_backoff_ms and not cli.replay_pool):
        parser.error("--pool-backoff-ms needs a nonnegative delay and --replay-pool")
    directory = cli.directory.resolve()
    if not directory.is_dir() or any(p.name != "proxy_settings.json" for p in directory.iterdir()):
        raise ValueError("Provide a fresh directory containing at most proxy_settings.json")
    if cli.replay_pool:
        routes = [
            {"id": f"r{i}", "egress_group": f"exit{i}", "url": f"http://127.0.0.1:{31820 + i}"}
            for i in range(len(cli.delay_ms))
        ]
        with (directory / "proxy_settings.json").open("x", encoding="utf-8") as fp:
            json.dump({"mode": "pool", "strategy": "balanced", "routes": routes}, fp)
    sys.path[:0] = [
        str(root / "backend"),
        *(str(root / "packages" / p / "src") for p in ("candlescope-backtest-sdk", "candlescope-plugin-sdk")),
    ]
    os.environ["CANDLE_DATA_DIR"] = os.environ["DATA_DIR"] = str(directory)
    with pytest.MonkeyPatch.context() as patch:
        from tests.test_mixed_backfill_composed_admission import composed_dm

        fixture = composed_dm.__wrapped__(directory, patch)
        try:
            asyncio.run(measure(next(fixture), directory, patch, cli))
        finally:
            next(fixture, None)
