from __future__ import annotations

from typing import Any
from copy import deepcopy
import hashlib
from app.core.config import getenv
from . import qualified_json

from .serial_worker import SerialWorker

from .protocol import (
    ObservationFrame,
    StrategyProviderError,
    StrategyProviderSession,
    StrategyOutput,
    canonical_hash,
)


class StrategyHostAdapter:
    """Maps a backtest run to a strategy-provider session. No kernel fills."""

    def __init__(
        self,
        session: StrategyProviderSession,
        *,
        step_timeout_s: float = 2.0,
        inline: bool = False,
    ) -> None:
        self.session = session
        self.input_plan = {}
        self.step_timeout_s = step_timeout_s
        self._worker: SerialWorker | None = None
        self._closed = False
        self._inline = inline
        self._objects = inline and getenv("BACKTEST_DIRECT_OBJECTS_ENABLED", "1").strip() == "1"

    def close(self) -> None:
        self._closed = True
        if self._worker is not None:
            self._worker.close()

    def __del__(self) -> None:
        worker = getattr(self, "_worker", None)
        if worker is not None:
            worker.close(wait=False)

    def start(self, input_plan: dict[str, Any]) -> dict[str, Any]:
        described = self.session.describe()
        self.input_plan = deepcopy(input_plan)
        self.session.prepare(
            {"runId": self.session.run_id, "inputPlan": input_plan, **input_plan}
        )
        return described

    def observe(
        self,
        *,
        sequence: int,
        event_time_ms: int,
        watermark_ms: int,
        phase: str,
        market: dict[str, str],
        bar: dict[str, Any] | None,
        features: dict[str, Any] | None = None,
        trade: dict[str, Any] | None = None,
        account_view: dict[str, Any] | None = None,
    ) -> dict[str, Any] | StrategyOutput | None:
        return self.observe_frame(self.frame(
            sequence=sequence, event_time_ms=event_time_ms, watermark_ms=watermark_ms,
            phase=phase, market=market, bar=bar, features=features, trade=trade,
            account_view=account_view,
        ))

    def frame(
        self,
        *,
        sequence: int,
        event_time_ms: int,
        watermark_ms: int,
        phase: str,
        market: dict[str, str],
        bar: dict[str, Any] | None,
        features: dict[str, Any] | None = None,
        trade: dict[str, Any] | None = None,
        account_view: dict[str, Any] | None = None,
    ) -> ObservationFrame:
        if event_time_ms > watermark_ms:
            raise StrategyProviderError("LOOKAHEAD_VIOLATION", "host refused future bar")
        input_hash = None
        if not account_view and qualified_json._ENABLED and qualified_json.frame_digest is not None:
            input_hash = qualified_json.frame_digest(sequence, watermark_ms, bar, trade, features)
        if input_hash is None:
            encoded = None if account_view else qualified_json.try_bar_input_bytes(
                sequence, watermark_ms, bar, trade, features,
            )
            input_hash = ("sha256:" + hashlib.sha256(encoded).hexdigest() if encoded is not None
                          else canonical_hash({"sequence": sequence, "watermark": watermark_ms,
                                               "bar": bar, "trade": trade, "features": features,
                                               **({"account": account_view} if account_view else {})}))
        return ObservationFrame(
            run_id=self.session.run_id,
            sequence=sequence,
            event_time_ms=event_time_ms,
            watermark_ms=watermark_ms,
            phase=phase,
            market=market,
            input_hash=input_hash,
            bar=bar,
            trade=trade,
            features=features or {},
            account_view=account_view or {},
        )

    def observe_batch(
        self, frames: list[ObservationFrame]
    ) -> tuple[list[dict[str, Any] | StrategyOutput | None], StrategyProviderError | None]:
        """Consecutive frames in one provider exchange; see StrategyProviderSession.step_batch."""
        if self._closed:
            raise StrategyProviderError("PROVIDER_TIMEOUT", "adapter is closed")
        if self._worker is None and not self._inline:
            self._worker = SerialWorker(f"strategy-step-{self.session.run_id}")

        def invoke() -> Any:
            return self.session.step_batch(frames, step_timeout_s=self.step_timeout_s)

        try:
            if self._inline:
                outputs, error = invoke()
            else:
                assert self._worker is not None
                # The provider enforces each frame's deadline; this only bounds
                # the exchange as a whole.
                outputs, error = self._worker.call(invoke, self.step_timeout_s * len(frames))
        except TimeoutError:
            raise self._timed_out()
        return [output if self._objects or output is None else output.to_wire()
                for output in outputs], error

    def observe_frame(self, frame: ObservationFrame) -> dict[str, Any] | StrategyOutput | None:
        phase = frame.phase
        if self._closed:
            raise StrategyProviderError("PROVIDER_TIMEOUT", "adapter is closed")
        if self._worker is None and not self._inline:
            self._worker = SerialWorker(f"strategy-step-{self.session.run_id}")

        try:
            if self._inline:
                # The parent supervises the deadline of every provider call.
                if phase == "WARMUP":
                    self.session.warmup(frame)
                    return None
                output = self.session.step(frame)
            else:
                assert self._worker is not None

                def invoke() -> Any:
                    if phase == "WARMUP":
                        self.session.warmup(frame)
                        return None
                    return self.session.step(frame)

                output = self._worker.call(invoke, self.step_timeout_s)
        except TimeoutError:
            raise self._timed_out()
        return output if self._objects or output is None else output.to_wire()

    def _timed_out(self) -> StrategyProviderError:
        self._closed = True
        provider = self.session.provider
        abort = getattr(provider, "abort", None)
        if callable(abort):
            abort()
        # A provider that keeps its own deadline says what ran out, whichever timer fires first.
        return StrategyProviderError("PROVIDER_TIMEOUT", getattr(provider, "timeout_message", "provider step exceeded budget"))

    def reject_host_write(self, attempt: str) -> None:
        raise StrategyProviderError(
            "PROVIDER_UNAUTHORIZED_WRITE",
            f"provider cannot write {attempt}",
        )
