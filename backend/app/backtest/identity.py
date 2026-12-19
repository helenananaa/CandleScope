from __future__ import annotations

import hashlib
import json
from typing import Mapping

from .models import RunIdentity


_canonical_encoder = json.JSONEncoder(sort_keys=True, separators=(",", ":"), default=str)


def canonical_json(value: object) -> str:
    return _canonical_encoder.encode(value)


def canonical_encoded(value: object) -> tuple[str, bytes]:
    """``canonical_json(value)`` and its UTF-8 bytes.

    Plain JSON trees with exact Decimals go through the native encoder when it
    is installed; anything it could spell differently uses the standard library.
    """
    from app.simulation.result_hashes import canonical_bytes

    raw = canonical_bytes(value)
    if raw is None:
        text = canonical_json(value)
        return text, text.encode("utf-8")
    return raw.decode("ascii"), raw


def sha256_hex(value: object) -> str:
    payload = value if isinstance(value, str) else canonical_json(value)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def config_hash(identity: RunIdentity) -> str:
    payload = {
            "strategy_revision_id": identity.strategy_revision_id,
            "dataset_id": identity.dataset_id,
            "data_epoch": identity.data_epoch,
            "snapshot_hash": identity.snapshot_hash,
            "fidelity_mode": identity.fidelity_mode,
            "source_event_kind": identity.source_event_kind,
            "start_time_ms": identity.start_time_ms,
            "end_time_ms": identity.end_time_ms,
            "warmup_bars": identity.warmup_bars,
            "parameters_json": identity.parameters_json,
            "account_model": identity.account_model,
            "execution_json": identity.execution_json,
            "engine_version": identity.engine_version,
    }
    from .chart_book import DUAL_MODES
    if identity.fidelity_mode in DUAL_MODES:
        payload.update(
            {
                "signal_clock": identity.signal_clock,
                "signal_interval": identity.signal_interval,
                "execution_clock": identity.execution_clock,
                "bar_builder": identity.bar_builder,
                "timezone": identity.timezone,
            }
        )
    return "sha256:" + sha256_hex(payload)


def parse_parameters(raw: str | Mapping[str, object]) -> str:
    if isinstance(raw, str):
        parsed = json.loads(raw)
    else:
        parsed = dict(raw)
    if not isinstance(parsed, dict):
        raise ValueError("parameters must be an object")
    return canonical_json(parsed)
