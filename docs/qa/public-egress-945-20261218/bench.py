"""Offline public REST benchmark. Run from the checkout to be measured.

Use a fresh directory for each run. The provider sleeps before admission and
at the vendor HTTP boundary. No request leaves the process. This isolates the
scheduler from exchange latency changes, candle parsing and SQLite commits.
"""

import argparse
import asyncio
import json
import os
import sys
import time
from collections import Counter
from pathlib import Path
from types import SimpleNamespace


async def run(opts):
    import pytest
    from app.core.proxy_pool import ProxyPool
    from app.data_engine.backfill.config import BackfillConfig
    from app.data_engine.backfill.fetcher import HistoricalFetcher
    from app.data_engine.ingestion.config import IngestionConfig
    from app.data_engine.ingestion.transport import TransportLayer
    from app.data_engine.memory_budget import MemoryBudget
    from app.exchanges.ccxt_ext.admission import PublicCcxtAdmissionMixin
    from app.exchanges.plugins.binance.plugin import BinancePlugin
    from app.exchanges.public_admission import get_public_admission
    from app.exchanges.rate_limits import (
        HistoricalRequest,
        RateLimitManager,
        scope_rate_limit_rule,
    )
    from tests.test_binance_history_concurrency import task

    quota = RateLimitManager()
    pool = ProxyPool()
    routes = [
        {
            "id": f"r{i}",
            "url": f"http://127.0.0.1:{31820 + i}",
            "egress_group": "e0" if opts.shared else f"e{i}",
        }
        for i in range(len(opts.delay_ms))
    ]
    cfg = IngestionConfig(proxy_mode="pool", proxy_strategy="balanced", proxy_routes=routes)
    backfill = BackfillConfig(
        fetch_global_concurrency=opts.slots,
        fetch_binance_futures_concurrency=2,
        history_archive_enabled=False,
    )
    policy = BinancePlugin._rate_limit_policy(backfill)
    path = "/fapi/v1/klines"
    request = HistoricalRequest("binance", "futures", path, "BTCUSDT", limit=83)
    rule = policy.rule_for(request)
    if opts.cool_second:
        quota.record_response(scope_rate_limit_rule(rule, "e1"), status_code=429, retry_after=300)

    inflight = Counter()
    peaks = Counter()
    counts = Counter()
    peak = 0

    class FakeVendor:
        id = "binanceusdm"
        _candlescope_rate_limit_policy = policy
        _candlescope_rate_limit_manager = quota

        def __init__(self, config, route):
            self._candlescope_public_config = config
            self.route = route

        async def throttle(self, cost):
            await asyncio.sleep(opts.pace_ms / 1000)

        async def fetch(self, url, *args):
            nonlocal peak
            group = self.route.egress_group
            counts[self.route.id] += 1
            inflight[group] += 1
            peak = max(peak, sum(inflight.values()))
            peaks[group] = max(peaks[group], inflight[group])
            try:
                await asyncio.sleep(opts.delay_ms[int(self.route.id[1:])] / 1000)
                return []
            finally:
                inflight[group] -= 1

    class Client(PublicCcxtAdmissionMixin, FakeVendor):
        pass

    async def page(req, config):
        client = Client(config, req.proxy_route)
        await client.throttle(1)
        return await client.fetch(f"https://example.invalid{path}?symbol=BTCUSDT&limit={req.limit}")

    binding = SimpleNamespace(
        manages_physical_admission=True,
        supports_download_window=True,
        fetch_history_with_config=page,
    )
    transport = TransportLayer(cfg)
    transport._registry = SimpleNamespace(get_plugin=lambda _: binding)
    transport._rate_limits = quota
    fetcher = HistoricalFetcher(backfill, transport, cfg)
    fetcher._rate_limit_manager = quota
    fetcher.memory_budget = MemoryBudget()
    fetcher.memory_budget.register("history-backfill", limit_bytes=128 * 1024 * 1024, usage=dict)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("app.core.proxy_pool.get_proxy_pool", lambda: pool)
        jobs = [task(i * 6_000_000) for i in range(opts.pages)]
        started = time.perf_counter()
        receipts = await fetcher.fetch(jobs, on_native_page=lambda _: pytest.fail("unexpected data"))
        elapsed = time.perf_counter() - started
    state = get_public_admission(quota).snapshot()
    assert len(receipts) == sum(counts.values()) == state["counts"]["completed"] == opts.pages
    assert peak <= opts.slots and max(peaks.values()) <= 2
    assert not opts.cool_second or counts["r1"] == 0
    assert not any(inflight.values()) and not any(pool._active.values())
    assert state["in_flight"] == state["pending"] == state["protected"] == 0
    assert fetcher.memory_budget.snapshot()["reserved_bytes"] == 0
    return {
        "seconds": round(elapsed, 4),
        "pages": opts.pages,
        "peak": peak,
        "peakByGroup": peaks,
        "pagesByRoute": counts,
        "scheduler": fetcher.metrics.snapshot()["counters"],
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--slots", type=int, choices=range(1, 5), default=2)
    parser.add_argument("--pages", type=int, default=24)
    parser.add_argument("--delay-ms", type=int, nargs="+", default=[100])
    parser.add_argument("--pace-ms", type=int, default=50)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--cool-second", action="store_true")
    mode.add_argument(
        "--shared",
        action="store_true",
        help="simulate several routes sharing one public IP",
    )
    args = parser.parse_args()
    if not 1 <= args.pages <= 64 or not 1 <= len(args.delay_ms) <= 4:
        parser.error("choose 1–64 pages and 1–4 routes")
    if args.cool_second and len(args.delay_ms) < 2:
        parser.error("--cool-second needs a second route")
    if min(args.delay_ms + [args.pace_ms]) < 0:
        parser.error("delays must be nonnegative")
    output = args.directory.resolve()
    if not output.is_dir() or any(output.iterdir()):
        parser.error("provide an empty directory")
    os.environ["CANDLE_DATA_DIR"] = os.environ["DATA_DIR"] = str(output)
    root = Path.cwd()
    sys.path[:0] = [
        str(root / "backend"),
        *(str(root / "packages" / p / "src") for p in ("candlescope-backtest-sdk", "candlescope-plugin-sdk")),
    ]
    summary = asyncio.run(run(args))
    (output / "summary.json").write_text(json.dumps(summary), encoding="utf-8")
    print(json.dumps(summary))
