from __future__ import annotations

import logging
import math

from app.data_engine.ingestion.config import IngestionConfig
from app.data_engine.ingestion.models import DataSource, MarketEvent, RawMessage, StreamDescriptor, StreamType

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
        # A forming bar from the IEX stream (iex_session), never final.
        live = msg.source == DataSource.WEBSOCKET or row.get("feed") == "iex"
        # A SIP bar the stream session sends to replace its IEX bar: a
        # provider correction of a bar the chart already shows.
        confirm = msg.source == DataSource.PLUGIN and not live
        try:
            if "error" in row:
                # A built bar with a bad base bar, or a page that held no whole bar.
                raise ValueError(row["error"])
            if live or interval in BUILT_FROM:
                # Built by the plugin (built_bars) with CandleScope's open.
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
                "is_closed": False if live else is_final(interval, open_time, msg.received_at_ms),
                "provider_meta": {"feed": "iex" if live else "sip", "trade_count": row.get("n"), "vwap": row.get("vw")},
            }
            built_from = ("1m" if interval != "1m" else None) if live else BUILT_FROM.get(interval)
            if built_from is not None:
                data["provider_meta"]["built_from"] = built_from
            if live:
                # IEX has no bar for a minute without trades on IEX.
                data["gap_evidence"] = False
            if confirm:
                if not data["is_closed"]:
                    raise ValueError("Alpaca SIP bar is not final yet")
                data["is_correction"] = True
                # The complete final bar: it replaces every field of the IEX
                # preview, whose extrema may include trades later cancelled.
                data["authoritative_close"] = True
            # Events the stream session sends carry their series; without it
            # the bar would go to the exchange's default (crypto) series.
            identity = getattr(self._descriptor, "series_identity", None)
            if identity is not None:
                data["series_identity"] = identity.to_dict()
            elif live:
                raise ValueError("live Alpaca bar has no series identity")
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
