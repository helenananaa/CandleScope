"""Admission of published numeric inputs to the reference BAR backtest."""
from __future__ import annotations

import sys
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from .errors import BacktestError
from .strategy.builtin import BUILTIN_RELEASE_REVISION

if TYPE_CHECKING:
    from app.numeric.projection import FrozenSignal


@dataclass(frozen=True, slots=True)
class ReleaseInputs:
    lookup: Callable[[str], dict]
    prepare: Callable[[str, dict, int, int], FrozenSignal]

    def resolve(self, payload, params) -> FrozenSignal:
        """Recheck both owners before dispatch, never from the evaluation loop."""
        from app.local_data.service import LocalDatasetError
        from app.numeric.contract import InputError as ExtensionError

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
            start, end = int(payload["start_time_ms"]), int(payload["end_time_ms"])
            signal = self.prepare(params.get("extension_snapshot"), market, start, end)
            if signal.timeline is None:
                from candlescope_plugin_sdk.unified.program import fields_for

                from app.data_engine.interval_policy import parse_interval_spec

                step = parse_interval_spec(str(manifest.get("interval") or ""))
                if (step is None or payload.get("interval") != manifest.get("interval")
                        or manifest.get("data_epoch") != payload.get("data_epoch")
                        or manifest.get("all_rows_final") is not True or manifest.get("excluded_range_count") != 0
                        or not manifest["first_open_ms"] <= start <= end < step.next_ms(manifest["last_open_ms"])
                        or signal.receipt["input"]["window"].get("anchorMs", start) != start
                        or ("volume" in fields_for(signal.receipt["input"]) and not manifest.get("volume_available"))):
                    raise BacktestError("DATA_QUALITY_FAILED", "candle window needs complete, final native bars")
            return signal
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


def value_for_bar(timeline, bar, watermark_ms, *, window=None):
    from app.numeric.contract import InputError as ExtensionError

    opening = bar.get("open_time_ms")
    if type(opening) is not int or opening > watermark_ms:
        raise BacktestError("DATA_QUALITY_FAILED", "invalid release signal bar clock")
    try:
        if window is not None:
            return window.observe(bar, watermark_ms)
        return timeline.at(opening, watermark_ms).value
    except ExtensionError as exc:
        raise BacktestError("DATA_QUALITY_FAILED", f"release signal: {exc}") from exc


def window_for(signal):
    from app.numeric.candles import EVALUATOR, CandleWindow

    if signal.receipt.get("evaluator") != EVALUATOR:
        return None
    return CandleWindow(signal)


def restore_window(window, payload, observed):
    from app.numeric.contract import InputError as ExtensionError

    if window is None:
        if "indicatorWindow" in payload:
            raise BacktestError("CHECKPOINT_CORRUPT", "unexpected indicator window")
        return
    try:
        window.restore(payload.get("indicatorWindow"), observed)
    except ExtensionError as exc:
        raise BacktestError("CHECKPOINT_CORRUPT", "invalid indicator window") from exc


class ProjectedInput:
    """Keep the v1 archived field and candle model receipts readable across upgrades."""

    source = "numeric"
    receipt_key = "release_input"
    checkpoint_key = "indicatorWindow"
    freeze = staticmethod(resolve)
    receipt = staticmethod(receipt)

    @staticmethod
    def open(frozen, parameters):
        if parameters.get("extension_snapshot") != frozen.snapshot_id:
            raise BacktestError("IDENTITY_MUTATION", "release signal or execution environment changed")
        return Projection(frozen)


class Projection:
    def __init__(self, frozen):
        self.timeline = frozen.timeline
        self.window = window_for(frozen)

    def fields(self, bar, watermark_ms):
        return {"signal": value_for_bar(self.timeline, bar, watermark_ms, window=self.window)}

    def resume(self, checkpoint, observed):
        restore_window(self.window, checkpoint, observed)

    def snapshot(self):
        return None if self.window is None else self.window.snapshot()
