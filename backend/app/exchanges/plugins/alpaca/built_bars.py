"""1h, 2h, 4h, 1w and 1M bars built from Alpaca's 30-minute and daily bars (ADR-DATA-002 §7.6, D7a3).

A built bar takes its base bars' first open, highest high, lowest low, last
close and summed volume. Alpaca sends no bar for a minute without trades, so a
missing base bar is not a hole in the built bar, and a page is the only proof
that a bucket is whole.
"""
from __future__ import annotations

from typing import Any

from .normalizer import finite_float
from .timeline import bucket_open_ms


_FIELDS = {"o": "open", "h": "high", "l": "low", "c": "close", "v": "volume"}


def _number(row: dict, field: str) -> float:
    return finite_float(row.get(field), _FIELDS[field])


def combine_rows(open_ms: int, rows: list[dict]) -> dict[str, Any]:
    """One built bar from its base rows, oldest first."""
    try:
        # Every base bar must be one the normalizer would accept.
        values = [{field: _number(row, field) for field in _FIELDS} for row in rows]
        volumes = [item["v"] for item in values]
        if any(volume < 0 for volume in volumes):
            raise ValueError("negative Alpaca volume")
        bar: dict[str, Any] = {
            "open_ms": open_ms,
            "o": values[0]["o"],
            "h": max(item["h"] for item in values),
            "l": min(item["l"] for item in values),
            "c": values[-1]["c"],
            "v": sum(volumes),
        }
    except (TypeError, ValueError) as exc:
        # The normalizer rejects it as it rejects a bad Alpaca bar.
        return {"open_ms": open_ms, "error": str(exc)}
    counts = [row.get("n") for row in rows]
    bar["n"] = sum(counts) if all(type(count) is int for count in counts) else None
    weighted = [row.get("vw") for row in rows]
    if bar["v"] > 0 and all(isinstance(item, (int, float)) and not isinstance(item, bool) for item in weighted):
        bar["vw"] = sum(float(item) * volume for item, volume in zip(weighted, volumes)) / bar["v"]
    else:
        bar["vw"] = None
    return bar


def build_bars(interval: str, rows: list[tuple[int, dict]], *, cut_ms: int | None) -> list[dict[str, Any]]:
    """``interval`` bars, newest first, from regular-session base rows and their opens.

    ``cut_ms``: where a page that the limit cut short begins (its oldest row,
    extended hours included), or None for a page that holds its whole range.
    Such a page holds every base bar from ``cut_ms`` on, so its oldest bucket
    lacks bars only when it opens before ``cut_ms``. That bucket is left out;
    the next page ends before the oldest bar returned here and reads it whole.
    A page holding only that bucket returns no bars (see ``extract_http_rows``).
    """
    buckets: dict[int, list[tuple[int, dict]]] = {}
    for base_open, row in rows:
        buckets.setdefault(bucket_open_ms(interval, base_open), []).append((base_open, row))
    opens = sorted(buckets, reverse=True)
    if cut_ms is not None and opens and opens[-1] < cut_ms:
        opens.pop()
    return [
        combine_rows(open_ms, [row for _, row in sorted(buckets[open_ms], key=lambda item: item[0])])
        for open_ms in opens
    ]


__all__ = ["build_bars", "combine_rows"]
