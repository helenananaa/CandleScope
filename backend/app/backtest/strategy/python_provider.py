"""Host-facing StrategyProvider that talks to the isolated Python runner."""

from __future__ import annotations

from app.core.config import getenv as app_getenv

from pathlib import Path
from functools import lru_cache
from typing import Any, Mapping

from app.backtest.strategy.protocol import (
    ObservationFrame,
    ProviderCapabilities,
    StrategyOutput,
    StrategyProviderError,
    canonical_hash,
)
from app.backtest.strategy.python_runner import IsolatedPythonRunner, PythonRunnerError
from app.backtest.strategy.python_author_v1 import canonical_sha256


def _author_observation(frame: ObservationFrame) -> dict[str, Any]:
    bar = dict(frame.bar or {})
    return {
        "schemaVersion": "candlescope.python-strategy-observation/1",
        "runId": frame.run_id,
        "revisionId": str((frame.features or {}).get("revision_id") or "python-source"),
        "generation": 1,
        "sequence": frame.sequence,
        "eventTimeMs": frame.event_time_ms,
        "watermarkMs": frame.watermark_ms,
        "phase": frame.phase,
        "market": dict(frame.market),
        "bar": {
            "openTimeMs": int(bar.get("open_time_ms") or bar.get("openTimeMs") or 0),
            "closeTimeMs": int(bar.get("close_time_ms") or bar.get("closeTimeMs") or 0),
            "open": str(bar.get("open") or "0"),
            "high": str(bar.get("high") or "0"),
            "low": str(bar.get("low") or "0"),
            "close": str(bar.get("close") or "0"),
            "volume": str(bar.get("volume") or "0"),
        },
        "features": {str(key): str(value) for key, value in dict(frame.features).items()},
        "accountView": {
            str(key): str(value) for key, value in dict(frame.account_view).items()
        },
        "inputHash": frame.input_hash,
    }


@lru_cache(maxsize=256)
def _target_state_hash(quantity: str) -> str:
    return canonical_hash({"quantity": quantity, "targetExposure": quantity})


def _to_host_output(sequence: int, payload: Mapping[str, Any] | None) -> StrategyOutput | None:
    if not payload:
        return None
    kind = str(payload.get("kind") or "")
    body = dict(payload.get("payload") or {})
    if kind == "TARGET_POSITION" and "targetExposure" not in body and "quantity" in body:
        body["targetExposure"] = body["quantity"]
    if kind == "ORDER_INTENT" and "qty" not in body and "quantity" in body:
        body["qty"] = body["quantity"]
    quantity = body.get("quantity")
    state_hash = (_target_state_hash(quantity)
                  if kind == "TARGET_POSITION" and type(quantity) is str and len(quantity) <= 128
                  and body.keys() == {"quantity", "targetExposure"} and body["targetExposure"] == quantity
                  else canonical_hash(body))
    return StrategyOutput(
        sequence=sequence,
        kind=kind,
        payload=body,
        state_hash=state_hash,
        output_hash=str(payload.get("outputHash") or state_hash),
    )


class PythonHostProvider:
    def __init__(
        self,
        bundle_dir: Path,
        *,
        entrypoint: str = "strategy:Strategy",
        parameters: Mapping[str, Any] | None = None,
        mode: str | None = None,
        trusted_confirmed: bool | None = None,
        bound_transcript: bool | None = None,
        editor_authorized: bool = False,
    ) -> None:
        if mode is None:
            mode = "TRUSTED_LOCAL"
            if app_getenv("BACKTEST_PYTHON_TRUSTED_LOCAL_ENABLED", "0").strip() != "1":
                mode = "SANDBOXED_LOCAL"
            trusted_confirmed = mode == "TRUSTED_LOCAL"
        from app.backtest.strategy.python_scale import scale_v1_enabled

        if bound_transcript is None:
            bound_transcript = scale_v1_enabled()

        self.runner = IsolatedPythonRunner(
            bundle_dir,
            entrypoint=entrypoint,
            mode=mode,
            trusted_confirmed=bool(trusted_confirmed),
            editor_authorized=editor_authorized,
            step_timeout_s=5.0,
            bound_transcript=bound_transcript,
        )
        self.entrypoint = entrypoint
        self.parameters = dict(parameters or {})
        self.bundle_dir = Path(bundle_dir)

    def describe(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            input_modes=("BAR_CLOSE",),
            output_modes=("SIGNAL", "TARGET_POSITION", "ORDER_INTENT"),
            signal_clock="BAR_CLOSE",
            required_features=("open", "high", "low", "close", "volume"),
        )

    def prepare(self, context: dict[str, Any]) -> None:
        self.runner.start()
        try:
            self.runner.call(
                "prepare",
                {
                    "bundleDir": str(self.bundle_dir),
                    "entrypoint": self.entrypoint,
                    "runId": str(context.get("run_id") or "bt_python"),
                    "revisionId": str(context.get("revision_id") or "python-source"),
                    "parameters": dict(context.get("parameters") or self.parameters),
                },
            )
        except PythonRunnerError as exc:
            raise StrategyProviderError(exc.code, str(exc)) from exc

    def warmup(self, frame: ObservationFrame) -> StrategyOutput | None:
        try:
            direct = getattr(self.runner, "observe_frame", None)
            if direct is not None:
                direct(frame, warmup=True)
                return None
            self.runner.call("warmup", {"observation": _author_observation(frame)})
        except PythonRunnerError as exc:
            raise StrategyProviderError(exc.code, str(exc)) from exc
        return None

    def step(self, frame: ObservationFrame) -> StrategyOutput | None:
        try:
            direct = getattr(self.runner, "observe_frame", None)
            if direct is not None:
                return direct(frame)
            payload = self.runner.call("step", {"observation": _author_observation(frame)})
        except PythonRunnerError as exc:
            raise StrategyProviderError(exc.code, str(exc)) from exc
        return _to_host_output(frame.sequence, payload)

    def step_batch(
        self, frames: list[ObservationFrame], *, step_timeout_s: float
    ) -> tuple[list[StrategyOutput | None], StrategyProviderError | None]:
        """See StrategyProviderSession.step_batch; the worker stays isolated."""
        batch = getattr(self.runner, "step_batch", None)
        if batch is None:
            outputs: list[StrategyOutput | None] = []
            for frame in frames:
                try:
                    output = (self.warmup if frame.phase == "WARMUP" else self.step)(frame)
                except StrategyProviderError as exc:
                    return outputs, exc
                outputs.append(output)
                if output is not None:
                    break
            return outputs, None
        try:
            results, error = batch([
                ("warmup" if frame.phase == "WARMUP" else "step",
                 {"observation": _author_observation(frame)})
                for frame in frames
            ], step_timeout_s=step_timeout_s)
        except PythonRunnerError as exc:
            raise StrategyProviderError(exc.code, str(exc)) from exc
        outputs = [
            None if frame.phase == "WARMUP" else _to_host_output(frame.sequence, result)
            for frame, result in zip(frames, results)
        ]
        return outputs, None if error is None else StrategyProviderError(error.code, str(error))

    def on_execution_report(self, report: dict[str, Any]) -> None:
        try:
            from .local_python import LocalPythonRunner
            if type(self.runner) is LocalPythonRunner:
                self.runner.on_execution_report(report)
            else:
                self.runner.call("on_execution_report", {"report": report})
        except PythonRunnerError as exc:
            raise StrategyProviderError(exc.code, str(exc)) from exc

    def snapshot(self) -> dict[str, Any]:
        try:
            payload = self.runner.call("snapshot") or {}
        except PythonRunnerError as exc:
            raise StrategyProviderError(exc.code, str(exc)) from exc
        state = payload.get("payload")
        return dict(state if isinstance(state, dict) else payload)

    def restore(self, payload: dict[str, Any]) -> None:
        # Checkpoints saved before the unwrap fix stored the SDK envelope only for an empty
        # state. A strategy's own non-empty state never matches it and passes through as it is.
        if payload == {"payload": {}, "hash": canonical_sha256({})}:
            payload = {}
        try:
            self.runner.call("restore", {"payload": payload})
        except PythonRunnerError as exc:
            raise StrategyProviderError(exc.code, str(exc)) from exc

    def abort(self) -> None:
        self.runner.close()

    def close(self) -> str:
        try:
            self.runner.call("close")
        except PythonRunnerError:
            pass
        receipt = self.runner.close()
        return str(receipt.get("transcriptHash") or "")
