"""Frozen host input. The SDK owns the pure, portable publication index."""
from __future__ import annotations

from dataclasses import dataclass

from candlescope_plugin_sdk.unified.alignment import Reading, Timeline

__all__ = ["FrozenSignal", "Reading", "Timeline"]


@dataclass(frozen=True, slots=True)
class FrozenSignal:
    """Only this offline index and its receipt enter the trusted backtest host."""

    snapshot_id: str
    receipt: dict
    timeline: Timeline | None
