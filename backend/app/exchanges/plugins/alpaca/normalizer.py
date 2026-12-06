from __future__ import annotations

import logging
import math

from app.data_engine.ingestion.config import IngestionConfig
from app.data_engine.ingestion.models import MarketEvent, RawMessage, StreamDescriptor, StreamType

from .timeline import BUILT_FROM, bar_close_ms, bar_open_ms, is_final


logger = logging.getLogger("ingestion.normalizers.alpaca")


def finite_float(value: object, field_name: str) -> float:
    if value is None or isinstance(value, bool):
        raise ValueError(f"missing Alpaca {field_name}")
    parsed = float(value)
    if not math.isfinite(parsed):
        raise ValueError(f"non-finite Alpaca {field_name}")
    return parsed


class AlpacaNormalizer:
    def __init__(self, config: IngestionConfig, descriptor: StreamDescriptor) -> None:
        self._cfg = config
        self._descriptor = descriptor

    def parse(self, msg: RawMessage) -> MarketEvent | None:
        if msg.stream_type != StreamType.KLINE:
            return None
        row = msg.payload
        if not isinstance(row, dict):
            return None
        interval = str(self._descriptor.interval or "")
        try:
            if "error" in row:
                # A built bar with a bad base bar, or a page that held no whole bar.
                raise ValueError(row["error"])
            if interval in BUILT_FROM:
                # Built by the protocol (built_bars) with CandleScope's open.
                open_time = row.get("open_ms")
                if type(open_time) is not int:
                    raise ValueError("built Alpaca bar has no open")
            else:
                open_time = bar_open_ms(interval, row.get("t"))
            if open_time is None:
                return None
            close_time = bar_close_ms(interval, open_time)
            volume = finite_float(row.get("v"), "volume")
            if volume < 0:
                raise ValueError("negative Alpaca volume")
            data = {
                "interval": interval,
                "open_time": open_time,
                "close_time": close_time,
                "open": finite_float(row.get("o"), "open"),
                "high": finite_float(row.get("h"), "high"),
                "low": finite_float(row.get("l"), "low"),
                "close": finite_float(row.get("c"), "close"),
                "volume": volume,
                "volume_available": True,
                "is_closed": is_final(interval, open_time, msg.received_at_ms),
                "provider_meta": {
                    "feed": "sip", "trade_count": row.get("n"), "vwap": row.get("vw"),
                    **({"built_from": BUILT_FROM[interval]} if interval in BUILT_FROM else {}),
                },
            }
        except (TypeError, ValueError) as exc:
            logger.warning("Rejected Alpaca K-line row: %s", exc)
            return None
        return MarketEvent(
            event_type=StreamType.KLINE,
            symbol=self._descriptor.symbol,
            exchange=self._descriptor.exchange,
            event_time_ms=open_time,
            received_at_ms=msg.received_at_ms,
            source=msg.source,
            data=data,
            stream_key=self._descriptor.key,
            sequence=open_time,
            market_type=self._descriptor.market_type,
        )


__all__ = ["AlpacaNormalizer", "finite_float"]
