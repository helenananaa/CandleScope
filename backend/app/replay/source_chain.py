"""Canonical source-event chain shared by actors and derived replay proofs."""

from __future__ import annotations

from collections.abc import Mapping
from hashlib import sha256
from dataclasses import fields, is_dataclass

from . import canonical
from .canonical import canonical_sha256
from .sources.trade_reader import ReplayTrade


SOURCE_CHAIN_SCHEMA_VERSION = "replay-source-chain.v1"


def source_event_payload(event: object) -> dict[str, object]:
    """Return the exact canonical event object committed by the replay actor."""

    to_dict = getattr(event, "to_dict", None)
    if callable(to_dict):
        payload = to_dict()
    elif is_dataclass(event) and not isinstance(event, type):
        payload = {
            field.name: getattr(event, field.name)
            for field in fields(event)
        }
    elif isinstance(event, Mapping):
        payload = dict(event)
    else:
        raise TypeError("replay source event must be a dataclass or object mapping")
    if not isinstance(payload, Mapping):
        raise TypeError("replay source event payload must be an object")
    return dict(payload)


def initial_source_chain_hash(data_epoch: str) -> str:
    return canonical_sha256(
        {
            "schema_version": SOURCE_CHAIN_SCHEMA_VERSION,
            "data_epoch": data_epoch,
            "source_sequence": 0,
        }
    )


def next_source_chain_hash(
    previous: str,
    event: object,
    source_sequence: int,
) -> str:
    # ReplayTrade has already canonicalized its amounts and identity. Emit
    # the v1 object in key order to avoid walking and sorting a fresh tree per
    # print. Preserve the general encoder for non-native integers and overflow.
    if (canonical.orjson is not None and type(event) is ReplayTrade
            and type(previous) is str and type(source_sequence) is int
            and type(event.agg_trade_id) is int and type(event.first_trade_id) is int
            and type(event.last_trade_id) is int and type(event.trade_time_ms) is int):
        try:
            wire = canonical.orjson.dumps({
                "event": {
                    "agg_trade_id": event.agg_trade_id,
                    "exchange": event.exchange,
                    "first_trade_id": event.first_trade_id,
                    "is_buyer_maker": event.is_buyer_maker,
                    "last_trade_id": event.last_trade_id,
                    "market_type": event.market_type,
                    "price": event.price,
                    "quantity": event.quantity,
                    "quote_quantity": event.quote_quantity,
                    "source": event.source,
                    "symbol": event.symbol,
                    "trade_time_ms": event.trade_time_ms,
                },
                "previous": previous,
                "schema_version": SOURCE_CHAIN_SCHEMA_VERSION,
                "source_sequence": source_sequence,
            })
        except canonical.orjson.JSONEncodeError:
            pass
        else:
            return "sha256:" + sha256(wire).hexdigest()
    material = {
        "schema_version": SOURCE_CHAIN_SCHEMA_VERSION,
        "previous": previous,
        "source_sequence": source_sequence,
        # ReplayTrade.to_dict already returns a new plain mapping. Generic
        # sources still need the detached mapping and its type validation.
        "event": event.to_dict() if type(event) is ReplayTrade else source_event_payload(event),
    }
    # The shared encoder already preserves the canonical primitive contract,
    # including the fallback for large integers and non-native values.
    return canonical_sha256(material)


__all__ = [
    "SOURCE_CHAIN_SCHEMA_VERSION",
    "initial_source_chain_hash",
    "next_source_chain_hash",
    "source_event_payload",
]
