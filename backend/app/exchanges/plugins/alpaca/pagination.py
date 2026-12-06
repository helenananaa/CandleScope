from __future__ import annotations

from app.exchanges.pagination import ReverseTimePaginationPolicy

from .timeline import HISTORY_START_MS, last_readable_open_ms


class AlpacaHistoricalPaginationPolicy(ReverseTimePaginationPolicy):
    """Newest rows first within a bounded range, ending at the last readable bar.

    A range with no readable bar yet sends no request: the free plan refuses
    queries for the latest 15 minutes of SIP data. Nor does a range before
    Alpaca's history starts.
    """

    def first_request(self, task, *, batch_size: int, now_ms: int):
        request = super().first_request(task, batch_size=batch_size, now_ms=now_ms)
        readable = last_readable_open_ms(task.interval, now_ms)
        if readable is None:
            return None
        request.end_ms = min(int(request.end_ms), readable)
        if request.end_ms < HISTORY_START_MS:
            return None
        if request.start_ms is not None and request.start_ms > request.end_ms:
            return None
        return request


__all__ = ["AlpacaHistoricalPaginationPolicy"]
