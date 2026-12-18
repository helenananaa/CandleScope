"""Trade-tape ordering and fail-closed quality checks."""

from __future__ import annotations

from app.market_dataset.snapshot import MarketDatasetError, MarketEvent


def trade_source_sequence(event: MarketEvent) -> int:
    sequence = event.payload.get("source_sequence")
    return int(event.sequence if sequence is None else sequence)


def trade_sort_key(event: MarketEvent) -> tuple[int, int, str]:
    payload = event.payload
    return (
        int(event.event_time_ms),
        trade_source_sequence(event),
        str(payload.get("tie_break") or ""),
    )


def assert_trade_stream(events: tuple[MarketEvent, ...]) -> str:
    if not events:
        raise MarketDatasetError("trade tape is empty", code="DATA_QUALITY_FAILED")
    kinds = {str(event.payload.get("source_event_kind") or "") for event in events}
    if kinds == {"RAW_TRADE"}:
        source_kind = "RAW_TRADE"
    elif kinds == {"AGG_TRADE"}:
        source_kind = "AGG_TRADE"
    else:
        raise MarketDatasetError(
            f"trade tape mixes source kinds {sorted(kinds)}",
            code="FIDELITY_MISLABEL",
        )
    previous_key = None
    for event in events:
        if event.role != "TRADES":
            raise MarketDatasetError(
                "trade kernel only accepts TRADES events",
                code="FIDELITY_UNSUPPORTED",
            )
        key = trade_sort_key(event)
        if previous_key is not None:
            if key <= previous_key:
                raise MarketDatasetError(
                    "trade events are not strictly ordered",
                    code="DATA_QUALITY_FAILED",
                )
            if key[1] <= previous_key[1]:
                raise MarketDatasetError(
                    "source sequence reset or duplicate",
                    code="DATA_GAP_REJECTED",
                )
        previous_key = key
    return source_kind
