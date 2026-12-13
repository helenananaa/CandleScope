"""L4 Normalize Layer - raw exchange payloads to MarketEvent.

The layer owns pipeline metrics, callback delivery, and malformed payload
handling. Exchange-specific schema mapping lives under
``app.data_engine.ingestion.normalizers``.
"""

from __future__ import annotations

import logging
from typing import Awaitable, Callable

from .config import IngestionConfig
from .metrics import LayerMetrics
from .models import DataSource, MarketEvent, RawMessage, StreamDescriptor, StreamType
from .normalizers import create_normalizer, truncate_payload

logger = logging.getLogger("ingestion.L4_Normalize")


class NormalizeLayer:
    """Converts ``RawMessage`` to ``MarketEvent``."""

    def __init__(
        self,
        config: IngestionConfig,
        descriptor: StreamDescriptor,
    ) -> None:
        self._cfg = config
        self._descriptor = descriptor
        self._metrics = LayerMetrics("L4_Normalize")
        self._normalizer = create_normalizer(config, descriptor)
        self._bar_contracts = {}
        self._on_event: Callable[[MarketEvent], Awaitable[None]] | None = None

    @property
    def metrics(self) -> LayerMetrics:
        return self._metrics

    def snapshot(self) -> dict:
        return {
            "layer": "L4_Normalize",
            "stream_key": self._descriptor.key,
            "normalizer": self._normalizer.__class__.__name__,
            "metrics": self._metrics.snapshot(),
        }

    def on_event(self, callback: Callable[[MarketEvent], Awaitable[None]]) -> None:
        """Register upstream callback consumed by L5 Continuity."""
        self._on_event = callback

    async def ingest(self, msg: RawMessage) -> None:
        """Normalize a raw message and forward the resulting MarketEvent."""
        self._metrics.inc("messages_received")
        if self._cfg.ccxt_fork_kline_enabled and self._descriptor.exchange in {
            "binance",
            "okx",
        }:
            from app.core.executors import run_storage
            from app.data_engine.storage import market_sources
            from app.exchanges.ccxt_ext.source_capture import RAW_ONLY
            from app.exchanges.ccxt_ext.unified import CCXT_UNIFIED_MARKER
            from .models import DataSource, StreamType

            capture_only = isinstance(msg.payload, dict) and msg.payload.get(RAW_ONLY)
            unified = (
                isinstance(msg.payload, dict)
                and msg.payload.get("schema") == CCXT_UNIFIED_MARKER
            )
            if self._cfg.market_source_capture_enabled and msg.source == DataSource.WEBSOCKET and (
                capture_only
                or (self._descriptor.stream_type != StreamType.KLINE and not unified)
            ):
                await run_storage(market_sources.record_ws, self._descriptor, msg)
            if capture_only:
                return

        if isinstance(msg.payload, dict) and self._cfg.ccxt_fork_kline_enabled:
            from app.exchanges.ccxt_ext.fork_kline import (
                SCHEMAS,
                prepare_source_messages,
            )

            if msg.payload.get("schema") in SCHEMAS:
                try:
                    await prepare_source_messages([msg], self._descriptor)
                except ValueError as exc:
                    self._metrics.inc("parse_errors")
                    logger.warning("Rejected invalid fork source candle: %s", exc)
                    return
                if msg.payload["_source_receipt"]["status"] == "reconcile":
                    await self._reconcile_source(msg)
                    return
        try:
            events = self.parse_all(msg)
        except Exception as exc:
            self._metrics.inc("parse_errors")
            logger.warning(
                "Failed to parse raw message: %s - payload: %s",
                exc,
                truncate_payload(msg.payload),
            )
            return

        if not events:
            self._metrics.inc("messages_skipped")
            return

        for event in events:
            self._metrics.inc("events_emitted")
            self._metrics.mark("last_event_at")
            if self._on_event:
                await self._on_event(event)

    async def _reconcile_source(self, message: RawMessage) -> None:
        from app.exchanges import get_exchange_registry
        from .models import TransportRequest

        plugin = get_exchange_registry().get_plugin(self._descriptor.exchange)
        opened = int(message.payload["timestamp"])
        messages = await plugin.fetch_history_with_config(
            TransportRequest(self._descriptor, limit=1, start_ms=opened, end_ms=opened),
            self._cfg,
        )
        if not messages:
            raise RuntimeError("source reconciliation returned no candle")
        self._metrics.inc("source_reconciliations")
        for resolved in messages:
            await self.ingest(resolved)

    async def replay_source_pending(self) -> None:
        if not self._cfg.ccxt_fork_kline_enabled:
            return
        from app.core.executors import run_storage
        from app.data_engine.storage import kline_sources

        while True:
            messages = await run_storage(kline_sources.pending, self._descriptor)
            if not messages:
                return
            for message in messages:
                await self.ingest(message)
            remaining = await run_storage(kline_sources.pending, self._descriptor, 1)
            if (
                remaining
                and remaining[0].payload["_source_receipt"]["ref"]
                == messages[0].payload["_source_receipt"]["ref"]
            ):
                return  # Recovery may buffer until its missing range is available.

    def parse_raw(self, msg: RawMessage) -> MarketEvent | None:
        """Parse a raw message into a MarketEvent without triggering callbacks."""
        events = self.parse_all(msg)
        return events[-1] if events else None

    def parse_all(self, msg: RawMessage) -> list[MarketEvent]:
        parse_many = getattr(self._normalizer, "parse_many", None)
        if callable(parse_many):
            events = list(parse_many(msg) or [])
        else:
            event = self._normalizer.parse(msg)
            events = [] if event is None else [event]
        for event in events:
            if event.event_type is not StreamType.KLINE:
                continue
            purpose = "history" if msg.source == DataSource.HTTP_BACKFILL else "realtime"
            interval = event.data["interval"]
            if event.data.get("trade_candle_source") is True:
                from app.exchanges.trade_candles import fixed_trade_spec, uses_trade_candles
                from app.data_engine.bar_basis import BarBasis
                if msg.source not in {DataSource.HTTP, DataSource.HTTP_BACKFILL} or not uses_trade_candles(event.exchange, event.market_type, interval):
                    raise ValueError("trade_candle_source_not_admitted")
                spec = fixed_trade_spec(interval)
                opened, closed = int(event.data["open_time"]), int(event.data["close_time"])
                if spec.floor_ms(opened) != opened or spec.next_ms(opened) - 1 != closed:
                    self._metrics.inc("boundary_errors")
                    raise ValueError("trade_candle_boundary_mismatch")
                event.data["basis_id"] = BarBasis.parse(interval).basis_id
                event.data["basis_qualification"] = "trade_event_time"
                continue
            key = (purpose, interval)
            if key not in self._bar_contracts:
                from app.exchanges import get_exchange_registry
                from app.data_engine.bar_basis import native_bar_spec
                caps = get_exchange_registry().get_capabilities(event.exchange)
                factory = getattr(caps, "bar_spec", None)
                self._bar_contracts[key] = (factory(event.market_type, interval, purpose) if callable(factory)
                                            else native_bar_spec(event.exchange, event.market_type, interval, purpose))
            contract = self._bar_contracts[key]
            try:
                opened, closed = int(event.data["open_time"]), int(event.data["close_time"])
                if event.exchange == "twelvedata" and interval == "1d":
                    from app.exchanges.plugins.twelvedata.identity import uses_equity_provider_date

                    contract.validate(opened, closed, provider_date=uses_equity_provider_date(self._descriptor))
                else:
                    contract.validate(opened, closed)
            except ValueError:
                self._metrics.inc("boundary_errors")
                raise
            event.data["basis_id"] = contract.to_dict()["basis"]["basis_id"]
            event.data["basis_qualification"] = contract.qualification
        return events
