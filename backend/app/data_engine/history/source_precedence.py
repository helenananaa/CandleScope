"""Pure finer-source precedence shared by historical read and backfill plans.

The mutation mapping is a bounded, pinned D126 snapshot supplied by the caller.
These helpers perform no reads, qualify no records and retain no shared state.
"""
from dataclasses import replace

MAX_PRESENCE_WINDOWS = 4096
MAX_SPLIT_ROWS = 1024


def finer_window(start, stop, width):
    """Half-open range of finer opens that could intersect [start, stop)."""
    return max(0, start - width + 1), stop


def finer_probes(span, requirements, precedences):
    """Batch per-native-bar precedence checks without retaining the whole matrix."""
    widths = dict(precedences)
    step = span.source.width_ms
    opens = range(span.start_ms, span.end_ms, step)
    for fine, _, _, _ in requirements:
        for offset in range(0, span.rows, 256):
            yield fine, offset, tuple(finer_window(t, t + step, widths[fine]) for t in opens[offset:offset + 256])


def split_finer_runs(span, blocked):
    """Group whole source bars by whether any finer row intersects them."""
    opens = range(span.start_ms, span.end_ms, span.source.width_ms)
    boundaries = [t for i, t in enumerate(opens) if i and blocked[i] != blocked[i - 1]]
    # A uniform span needs only one plan. Cap fragmentation as well as
    # position count so alternating rows cannot explode the task count.
    if not boundaries or len(boundaries) >= 32:
        return ()
    cuts = [span.start_ms, *boundaries, span.end_ms]
    return tuple(replace(span, start_ms=lo, end_ms=hi) for lo, hi in zip(cuts, cuts[1:]))


def finer_requirements(span, precedences, mutations):
    for fine, width in precedences:
        if width >= span.source.width_ms:
            continue
        lo, hi = finer_window(span.start_ms, span.end_ms, width)
        change = mutations[fine]
        # Only the minimum open is a reliable bound for legacy malformed
        # candles/deletions whose close can precede their open.
        if change is None or change["start_ms"] >= hi:
            continue
        yield fine, lo, hi, change["delete_revision"] > 0


def collect_presence_windows(spans, precedences, mutations):
    requested = {}
    count = 0
    for span in spans:
        for fine, lo, hi, deleted in finer_requirements(span, precedences, mutations):
            if deleted or count >= MAX_PRESENCE_WINDOWS:
                continue
            bounds = requested.setdefault(fine, set())
            previous = len(bounds)
            bounds.add((lo, hi))
            count += len(bounds) - previous
    return {source: tuple(sorted(bounds)) for source, bounds in requested.items()}
