"""Read already composed windows as a hint for *speculative* native audits.

A declared request by itself proves nothing. Require retained aggregate
rows or a previously completed composition invalidated by a native import.
Never use this result as native availability, deletion authority or query data.
"""
from collections import defaultdict
from contextlib import closing

from app.data_engine.interval_policy import parse_interval_ms
from .gap_ledger import _LEGACY_TABLE, _metadata_object, _series_scope
from .revisions import IDENTITY_COLUMNS, series_values


def retained_compositions(store, exchange, market_type, symbol):
    """Return bounded (target, contract, start, exclusive stop) runs for one family."""
    family = [name for name in IDENTITY_COLUMNS if name != "interval"]
    key = dict(zip(IDENTITY_COLUMNS, series_values(symbol, "", exchange, market_type)))
    where = " AND ".join(f"d.{name}=?" for name in family)
    exact = " AND ".join(f"{name}=?" for name in IDENTITY_COLUMNS)
    with closing(store.connect()) as conn:
        conn.execute("BEGIN")
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                            (_LEGACY_TABLE,)).fetchone():
            return ()
        # Bound the number and size of advisory receipts. An absent, invalid
        # or compacted receipt simply leaves that gap with the normal audit.
        family_values = tuple(key[name] for name in family)
        # A native revision discards its derived projections, whereas an
        # explicit deletion also advances the durable permission watermark.
        # A completed demand can inform scheduling only across the former.
        deletion = conn.execute(f"""
            SELECT COALESCE(MAX(revision), 0) FROM kline_delete_permissions d WHERE {where}
        """, family_values).fetchone()[0]
        same_target = " AND ".join(f"c.{name}=d.{name}" for name in IDENTITY_COLUMNS)
        rows = conn.execute(f"""
            SELECT g.interval, g.start_ms, g.end_ms, g.status, g.expected_count,
                   g.missing_count, g.resolved_at, c.delete_revision,
                   CASE WHEN length(g.metadata_json)<=16384 THEN g.metadata_json END AS meta
            FROM kline_derived_series d JOIN {_LEGACY_TABLE} g USING(exchange, market_type, symbol, interval)
            JOIN kline_series_changes c ON {same_target}
            WHERE {where} AND g.status IN ('filled', 'verifying', 'repairing', 'partial', 'queued')
            LIMIT 128
        """, family_values)
        demands = defaultdict(list)
        spans = []
        for row in rows:
            meta = _metadata_object(row["meta"])
            contract = meta.get("required_history_composition")
            if not isinstance(contract, str) or not contract or _series_scope(exchange, meta):
                continue
            target = row["interval"]
            width = parse_interval_ms(target)
            first, last = row["start_ms"], row["end_ms"]
            if (width and type(first) is int and type(last) is int and 0 <= first <= last
                    and first % width == last % width == 0):
                floor = meta.get("acquisition_revision")
                if (row["status"] == "filled" and row["resolved_at"] is not None
                        and row["missing_count"] == 0 and row["expected_count"] == (last - first) // width + 1
                        and type(floor) is int and deletion <= floor < row["delete_revision"]):
                    spans.append((target, contract, first, last + width))
                else:
                    demands[target, contract, width].append((first, last))

        remaining = 2048
        for (target, contract, width), ranges in demands.items():
            values = series_values(symbol, target, exchange, market_type)
            stop = None
            for low, high in sorted(ranges):
                if stop is not None:
                    low = max(low, stop)
                if low > high:
                    continue
                bars = conn.execute(f"""
                    SELECT open_time,close_time,source FROM klines WHERE {exact}
                    AND open_time BETWEEN ? AND ? ORDER BY open_time LIMIT ?
                """, (*values, low, high, remaining))
                for opened, closed, source in bars:
                    remaining -= 1
                    if (source in ("backfill_aggregated", "data_manager_composite_closed")
                            and opened % width == 0 and closed == opened + width - 1):
                        if stop == opened:
                            spans[-1] = (target, contract, spans[-1][2], closed + 1)
                        else:
                            spans.append((target, contract, opened, closed + 1))
                        stop = closed + 1
                    if not remaining:
                        return spans
        return spans
