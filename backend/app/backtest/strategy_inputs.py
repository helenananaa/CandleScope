"""Domain boundary between a strategy revision, an immutable input and a BAR run.

Adapters belong to the trusted strategy registry. Run payloads can choose a registered
revision, never an executable adapter. Only frozen values travel to a local worker.
"""
from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Protocol

from .errors import BacktestError


class Evaluation(Protocol):
    def fields(self, bar: dict, watermark_ms: int) -> dict: ...
    def resume(self, checkpoint: Mapping, observed: int) -> None: ...
    def snapshot(self) -> dict | None: ...


class InputAdapter(Protocol):
    source: str
    receipt_key: str
    checkpoint_key: str

    def freeze(self, source, config, parameters): ...
    def receipt(self, frozen) -> dict: ...
    def open(self, frozen, parameters) -> Evaluation: ...


class StrategyInputs:
    """The owner resolves under the current policy. Workers only recheck the exact receipt."""

    def __init__(self, registry):
        self.registry = registry
        self.sources = {}

    def adapter(self, revision):
        return self.registry.fixed_input(revision)

    def _freeze(self, adapter, payload, parameters):
        return adapter.freeze(self.sources.get(adapter.source), payload, parameters)

    def admit(self, adapter, payload, parameters, execution):
        frozen = self._freeze(adapter, payload, parameters)
        execution[adapter.receipt_key] = adapter.receipt(frozen)

    def persist(self, stored, execution, parameters_json):
        # Never trust a claimed receipt supplied by the requester.
        for key in self.registry.receipt_fields:
            stored.pop(key, None)
            if key in execution:
                stored[key] = execution[key]
                stored["parameters"] = json.loads(parameters_json)

    def start(self, revision, config, *, worker, supplied=None):
        adapter = self.adapter(revision)
        present = self.registry.receipt_fields.intersection(config)
        if adapter is None:
            if supplied is not None or present:
                raise BacktestError("IDENTITY_MUTATION", "unexpected fixed strategy input")
            return None
        if present != {adapter.receipt_key} or (not worker and supplied is not None):
            raise BacktestError("IDENTITY_MUTATION", "fixed input binding changed")
        params = config["parameters"]
        frozen = supplied if worker else self._freeze(adapter, config, params)
        if frozen is None or config[adapter.receipt_key] != adapter.receipt(frozen):
            raise BacktestError("IDENTITY_MUTATION", "strategy input or execution environment changed")
        return BoundInput(frozen, adapter.open(frozen, params), adapter.checkpoint_key)

    def resume(self, active, checkpoint, observed):
        reserved = self.registry.checkpoint_fields.intersection(checkpoint)
        if reserved - ({active.key} if active else set()):
            raise BacktestError("CHECKPOINT_CORRUPT", "unexpected strategy input checkpoint")
        if active:
            active.evaluation.resume(checkpoint, observed)


class BoundInput:
    def __init__(self, frozen, evaluation, key):
        self.frozen = frozen
        self.evaluation = evaluation
        self.key = key

    def augment(self, fields, bar, watermark_ms):
        additions = self.evaluation.fields(bar, watermark_ms)
        if fields.keys() & additions.keys():
            raise BacktestError("IDENTITY_MUTATION", "strategy input cannot overwrite a native feature")
        return {**fields, **additions}

    def checkpoint(self, payload):
        snapshot = self.evaluation.snapshot()
        if snapshot is not None:
            if self.key in payload:
                raise BacktestError("CHECKPOINT_CORRUPT", "duplicate input checkpoint")
            payload[self.key] = snapshot
