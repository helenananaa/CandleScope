"""Admission of published numeric inputs to the reference BAR backtest."""
from __future__ import annotations

import sys
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from app.local_data.service import LocalDatasetError
from app.plugins.capabilities.series.contract import ExtensionError

from .errors import BacktestError
from .strategy.builtin import BUILTIN_RELEASE_REVISION

if TYPE_CHECKING:
    from app.plugins.capabilities.series.signals import FrozenSignal


@dataclass(frozen=True, slots=True)
class ReleaseInputs:
    lookup: Callable[[str], dict]
    prepare: Callable[[str, dict, int, int], FrozenSignal]

    def resolve(self, payload, params) -> FrozenSignal:
        """Recheck both owners before dispatch, never from the evaluation loop."""
        if (payload.get("fidelity_mode") != "BAR_APPROX" or payload.get("signal_chart")
                or payload.get("strategy_source") or payload.get("external_connection_id")
                or (payload.get("strategy_execution_revision") or BUILTIN_RELEASE_REVISION) != BUILTIN_RELEASE_REVISION
                or (payload.get("output_mode") or "TARGET_POSITION") != "TARGET_POSITION"):
            raise BacktestError("FIDELITY_UNSUPPORTED", "release expressions require native, untransformed bars")
        try:
            manifest = self.lookup(str(payload["dataset_id"]))
        except LocalDatasetError as exc:
            raise BacktestError("DATA_QUALITY_FAILED", "release signal dataset unavailable") from exc
        market = {"exchange": manifest.get("exchange"), "marketType": manifest.get("market_type"),
                  "symbol": manifest.get("symbol")}
        # Imported OHLCV CSV records have no venue fields. The research
        # workspace gives this one source kind the local/spot route.
        if (manifest.get("source") == "local_dataset"
                and market["exchange"] is None and market["marketType"] is None):
            market.update(exchange="local", marketType="spot")
        if (market != {"exchange": payload.get("exchange"), "marketType": payload.get("market_type"),
                       "symbol": payload.get("symbol")} or manifest.get("identity") or manifest.get("series_identity")):
            raise BacktestError("DATA_QUALITY_FAILED", "release signal and dataset must use the same market")
        try:
            return self.prepare(params.get("extension_snapshot"), market,
                                int(payload["start_time_ms"]), int(payload["end_time_ms"]))
        except ExtensionError as exc:
            raise BacktestError("DATA_QUALITY_FAILED", f"release signal: {exc}") from exc


def receipt(signal: FrozenSignal) -> dict:
    return {"snapshotId": signal.snapshot_id, "projection": signal.receipt,
            "strategy": BUILTIN_RELEASE_REVISION, "seed": None,
            "environment": {"python": list(sys.version_info[:3]), "runtime": sys.implementation.name,
                            "platform": sys.platform, "floatBits": sys.float_info.mant_dig}}


def resolve(inputs, payload, parameters):
    if inputs is None:
        raise BacktestError("DATA_QUALITY_FAILED", "release signal: EVIDENCE_REQUIRED")
    return inputs.resolve(payload, parameters)


def value_for_bar(timeline, bar, watermark_ms):
    opening = bar.get("open_time_ms")
    if type(opening) is not int or opening > watermark_ms:
        raise BacktestError("DATA_QUALITY_FAILED", "invalid release signal bar clock")
    try:
        return timeline.at(opening, watermark_ms).value
    except ExtensionError as exc:
        raise BacktestError("DATA_QUALITY_FAILED", f"release signal: {exc}") from exc
