"""Write CandleScope Python indicators that draw a coin's mentions and sentiment.

CandleScope does not pass your shell's variables to indicator code, so this
script reads the key, downloads the last days once and writes the numbers into
indicator files. It asks for 7 days; --days or ASSETFEED_DAYS asks for another
range, if the key includes it. Paste a file into the indicator editor (language: Python).

    ASSETFEED_API_KEY=... python make_indicator.py bitcoin

Data: https://assetfeed.com/market-data/api?utm_source=github&utm_medium=pr&utm_campaign=integrations&utm_content=CandleScope
"""

from __future__ import annotations

import argparse
import calendar
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

API_URL = "https://api.assetfeed.com/api/v2/get_chart_data"
DAYS = 7
ALLOWED_DAYS = (3, 7, 14, 30, 90, 180, 365)

# kind -> (file suffix, output id, output type, colour)
KINDS = {
    "mentions": ("mentions", "mentions", "histogram", "#3b82f6"),
    "index": ("sentiment", "sentiment", "line", "#f59e0b"),
}

TEMPLATE = '''# Written by make_indicator.py. Run it again to refresh the numbers.
# Data: AssetFeed, https://assetfeed.com/market-data/api?utm_source=github&utm_medium=pr&utm_campaign=integrations&utm_content=CandleScope
# A bar shows the UTC day before the day it opens on, so it never carries a day
# that was still running. Days without a number stay empty.

INDICATOR = {indicator}

# UTC midnight in seconds -> value for that day
DAILY = {daily}


def compute(bars, params):
    values = [DAILY.get(opened - opened % 86400 - 86400) for opened in bars["time"]]
    return {{"lines": {{"{output}": values}}}}
'''


class FetchError(Exception):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """urllib would copy the Authorization header to the redirect target."""

    def redirect_request(self, *args, **kwargs):
        return None


def open_url(request):
    return urllib.request.build_opener(_NoRedirect).open(request, timeout=20)


def refusal_message(status, code, days):
    """Say in plain words why the key was refused; None for any other error."""
    if status == 401:
        return "the API key was not accepted. Check ASSETFEED_API_KEY."
    if status == 403 and code == "tier_restricted":
        return f"this key does not include {days} days. Use 7 or fewer."
    if status == 429:
        return "this key has no requests left for now. Try again later."
    return None


def fetch_daily(coin, kind, key, days=DAYS):
    """Return {UTC midnight in seconds: value}, leaving out days that are null."""
    query = urllib.parse.urlencode(
        {"class": "crypto", "identifier": coin, "kind": kind, "days": days}
    )
    request = urllib.request.Request(
        f"{API_URL}?{query}",
        headers={
            "Authorization": f"Bearer {key}",
            "Accept": "application/json",
            "User-Agent": "candlescope-assetfeed-indicator",
        },
    )
    try:
        with open_url(request) as response:
            payload = json.load(response)
    except urllib.error.HTTPError as error:
        try:
            body = json.load(error)["error"]
            code, detail = body.get("code"), body["message"]
        except (ValueError, KeyError, TypeError, AttributeError):
            code, detail = None, error.reason
        plain = refusal_message(error.code, code, days)
        if plain:
            raise FetchError(f"AssetFeed: {plain} (HTTP {error.code})", error.code) from error
        raise FetchError(f"AssetFeed answered {error.code}: {detail}", error.code) from error
    except (OSError, ValueError) as error:
        raise FetchError(f"Could not read the AssetFeed reply: {error}") from error

    daily = {}
    try:
        if payload["success"] is not True:
            raise FetchError("AssetFeed did not report success")
        for point in payload["data"]["series"]:
            day = calendar.timegm(time.strptime(point["date"], "%Y-%m-%d"))
            value = point["value"]
            if value is None:
                continue
            if type(value) not in (int, float) or not math.isfinite(value):
                raise FetchError(f"Unexpected value for {point['date']}")
            daily[day] = value
    except (KeyError, TypeError, ValueError) as error:
        raise FetchError("Unexpected reply shape from AssetFeed") from error
    return daily


def indicator_source(coin, kind, daily):
    _, output, series_type, colour = KINDS[kind]
    title = "mentions" if kind == "mentions" else "sentiment (0-100)"
    indicator = {
        "name": f"AssetFeed {title}: {coin}",
        "overlay": False,
        "window": 10000,  # the most the Python runtime computes
        "outputs": [
            {"id": output, "title": f"{coin} {title}", "type": series_type, "color": colour}
        ],
    }
    return TEMPLATE.format(
        indicator=repr(indicator), daily=repr(dict(sorted(daily.items()))), output=output
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("coin", help="coin slug, for example bitcoin")
    parser.add_argument("--out", type=Path, default=Path("."), help="folder for the files")
    parser.add_argument(
        "--days",
        type=int,
        choices=ALLOWED_DAYS,
        help="days of history to ask for (default: ASSETFEED_DAYS, else 7)",
    )
    args = parser.parse_args(argv)
    days = args.days
    if days is None:
        raw = os.environ.get("ASSETFEED_DAYS", "").strip()
        if not raw:
            days = DAYS
        elif raw.isdigit() and int(raw) in ALLOWED_DAYS:
            days = int(raw)
        else:
            parser.error(f"ASSETFEED_DAYS must be one of {', '.join(map(str, ALLOWED_DAYS))}")
    coin = args.coin.strip().lower()
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", coin):
        parser.error("use the coin slug, for example bitcoin or ethereum")
    key = os.environ.get("ASSETFEED_API_KEY", "").strip()
    if not key:
        print("Set ASSETFEED_API_KEY first.", file=sys.stderr)
        return 1

    # Fetch both before writing, so a refusal leaves the folder as it was.
    ready = []
    for kind, (suffix, *_) in KINDS.items():
        try:
            daily = fetch_daily(coin, kind, key, days)
        except FetchError as error:
            print(f"{suffix}: {error}", file=sys.stderr)
            # 422: the asset has no data of this kind, the other one may exist.
            if error.status == 422:
                continue
            return 1
        if not daily:
            print(f"{suffix}: no numbers for {coin} in the last {days} days", file=sys.stderr)
            continue
        ready.append((kind, suffix, daily))

    for kind, suffix, daily in ready:
        path = args.out / f"assetfeed_{coin.replace('-', '_')}_{suffix}.py"
        args.out.mkdir(parents=True, exist_ok=True)
        path.write_text(indicator_source(coin, kind, daily), encoding="utf-8")
        newest = time.strftime("%Y-%m-%d", time.gmtime(max(daily)))
        print(f"{path}: {len(daily)} days, newest {newest}")
    return 0 if ready else 1


if __name__ == "__main__":
    sys.exit(main())
