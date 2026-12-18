"""Fill the 4h partition of a #447 capture before testing alternative gap splits.

This command sends public BTCUSDT requests through the project's USD-M client.
The target directory and source recording are separate. Existing rows must agree.
"""

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path


async def complete(recording):
    from app.data_engine.ingestion.config import IngestionConfig
    from app.data_engine.ingestion.transport import resolve_configured_proxy
    from app.exchanges.ccxt_ext.profiles.binance_usdm import BinanceUsdmCcxtProfile
    from tests.test_mixed_backfill_composed_admission import WIDTH

    config = IngestionConfig()
    if config.proxy_mode == "pool":
        raise ValueError("Use the regular system capture path for this single-client recording")
    config.http_proxy = resolve_configured_proxy(config)
    exchange = BinanceUsdmCcxtProfile().create_exchange(config, raw_event_sink=None, lifecycle_sink=None)
    step = 4 * 60 * 60 * 1000
    start = (2865 * WIDTH // step) * step
    stop = ((2993 * WIDTH + step - 1) // step) * step
    rows = recording["klines"]["4h"]
    previous = len(rows)
    try:
        for first in range(start, stop, 1000 * step):
            end = min(first + 1000 * step, stop)
            page = await exchange.fapiPublicGetKlines(
                {
                    "symbol": "BTCUSDT",
                    "interval": "4h",
                    "startTime": first,
                    "endTime": end - 1,
                    "limit": (end - first) // step,
                }
            )
            if [r[0] for r in page] != list(range(first, end, step)):
                raise ValueError("Unexpected open times in the 4h recording")
            for row in page:
                if rows.setdefault(str(row[0]), row) != row:
                    raise ValueError(f"Conflicting 4h observation at {row[0]}")
    finally:
        await exchange.close()
    print(f"4h rows before {previous}, after {len(rows)}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture", type=Path)
    parser.add_argument("output", type=Path, help="fresh directory for the completed recording")
    cli = parser.parse_args()
    if not cli.output.is_dir() or any(cli.output.iterdir()):
        parser.error("provide an empty output directory")
    os.environ["CANDLE_DATA_DIR"] = os.environ["DATA_DIR"] = str(cli.output.resolve())
    root = Path.cwd()
    sys.path[:0] = [
        str(root / "backend"),
        *(str(root / "packages" / p / "src") for p in ("candlescope-backtest-sdk", "candlescope-plugin-sdk")),
    ]
    data = json.loads(cli.capture.read_text(encoding="utf-8"))
    asyncio.run(complete(data))
    with (cli.output / "public.json").open("x", encoding="utf-8") as fp:
        json.dump(data, fp)
