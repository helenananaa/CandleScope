from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from app.data_engine.ingestion.models import StreamDescriptor, TransportRequest


class HistoricalPaginationPolicy(Protocol):
    """Exchange-owned pagination policy for historical REST backfills."""

    def first_request(
        self,
        task,
        *,
        batch_size: int,
        now_ms: int,
    ) -> TransportRequest:
        ...

    def next_request(
        self,
        task,
        previous_request: TransportRequest,
        bars: list,
        *,
        batch_size: int,
    ) -> TransportRequest | None:
        ...


class ReverseTimePaginationPolicy:
    """Default inclusive time-window pagination used by Binance-like APIs."""

    def first_request(
        self,
        task,
        *,
        batch_size: int,
        now_ms: int,
    ) -> TransportRequest:
        from app.data_engine.ingestion.models import TransportRequest

        return TransportRequest(
            descriptor=self._descriptor(task),
            limit=batch_size,
            start_ms=int(task.start_ms) if task.start_ms is not None else None,
            end_ms=int(task.end_ms) if task.end_ms is not None else now_ms,
        )

    def next_request(
        self,
        task,
        previous_request: TransportRequest,
        bars: list,
        *,
        batch_size: int,
    ) -> TransportRequest | None:
        from app.data_engine.ingestion.models import TransportRequest

        if not bars:
            return None
        cursor_end_ms = previous_request.end_ms
        if cursor_end_ms is None:
            return None
        oldest_bar_time = min(int(bar.open_time) for bar in bars)
        if oldest_bar_time > cursor_end_ms:
            return None
        start_ms = previous_request.start_ms
        if start_ms is not None and oldest_bar_time <= start_ms:
            return None
        return TransportRequest(
            descriptor=previous_request.descriptor,
            limit=batch_size,
            start_ms=start_ms,
            end_ms=oldest_bar_time - 1,
        )

    @staticmethod
    def _descriptor(task) -> StreamDescriptor:
        from app.data_engine.ingestion.models import StreamDescriptor, StreamType
        from app.data_engine.series_identity import identity_from_metadata

        return StreamDescriptor(
            symbol=task.symbol,
            stream_type=StreamType.KLINE,
            interval=task.interval,
            exchange=task.exchange,
            market_type=task.market_type,
            series_identity=identity_from_metadata(task.exchange, task.metadata),
        )


class BybitHistoricalPaginationPolicy(ReverseTimePaginationPolicy):
    """Bybit selects the newest rows within an inclusive bounded range."""

    def first_request(
        self, task, *, batch_size: int, now_ms: int,
    ) -> TransportRequest:
        from app.data_engine.interval_policy import parse_interval_spec

        request = super().first_request(task, batch_size=batch_size, now_ms=now_ms)
        spec = parse_interval_spec(task.interval)
        if spec is not None:
            if request.start_ms is not None:
                first = spec.floor_ms(request.start_ms)
                request.start_ms = first if first == request.start_ms else spec.next_ms(first)
            last_closed = spec.previous_ms(spec.floor_ms(now_ms))
            if request.start_ms is None or request.start_ms <= last_closed:
                request.end_ms = min(request.end_ms, last_closed)
        return request


class BinanceHistoricalPaginationPolicy(ReverseTimePaginationPolicy):
    """Forward pagination for Binance's ``startTime``/``endTime`` API.

    Binance returns the earliest ``limit`` bars when both bounds are present.
    Advancing the lower bound is therefore required; the generic reverse-time
    policy would see the first bar at ``task.start_ms`` and stop after one page.
    """

    @staticmethod
    def _page_limit(task, start_ms, end_ms, batch_size):
        # USD-M charges by requested limit, even when the window is tiny.
        # An inclusive fixed-width span cannot contain more opens than this,
        # including when the forward cursor is one ms after the previous open.
        if task.market_type != "futures" or start_ms is None or end_ms is None:
            return batch_size
        from app.data_engine.interval_policy import (
            IntervalAlignment,
            parse_interval_spec,
        )

        spec = parse_interval_spec(task.interval)
        if spec is None or spec.timezone or spec.alignment is IntervalAlignment.CALENDAR_MONTH:
            return batch_size
        return min(batch_size, max(1, (end_ms - start_ms) // spec.nominal_ms + 1))

    def first_request(self, task, *, batch_size: int, now_ms: int) -> TransportRequest:
        request = super().first_request(task, batch_size=batch_size, now_ms=now_ms)
        request.limit = self._page_limit(task, request.start_ms, request.end_ms, batch_size)
        return request

    def next_request(
        self,
        task,
        previous_request: TransportRequest,
        bars: list,
        *,
        batch_size: int,
    ) -> TransportRequest | None:
        from app.data_engine.ingestion.models import TransportRequest

        if not bars:
            return None

        newest_bar_time = max(int(bar.open_time) for bar in bars)
        end_ms = previous_request.end_ms
        if end_ms is None:
            end_ms = int(task.end_ms) if task.end_ms is not None else None
        if end_ms is not None and newest_bar_time >= end_ms:
            return None

        next_start_ms = newest_bar_time + 1
        previous_start_ms = previous_request.start_ms
        if previous_start_ms is not None and next_start_ms <= previous_start_ms:
            return None
        if task.end_ms is not None and next_start_ms > int(task.end_ms):
            return None

        return TransportRequest(
            descriptor=previous_request.descriptor,
            limit=self._page_limit(task, next_start_ms, end_ms, batch_size),
            start_ms=next_start_ms,
            end_ms=end_ms,
        )


class OkxHistoricalPaginationPolicy(ReverseTimePaginationPolicy):
    """OKX historical pagination policy.

    TransportRequest keeps CandleScope's inclusive start/end intent. The OKX
    protocol converts those bounds to OKX's exclusive before/after params.
    """
