from __future__ import annotations

import hashlib
import json
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_serializer, model_validator

from app.data_engine.interval_policy import IntervalAlignment, parse_interval_spec
from app.data_engine.series_identity import (
    KlineSeriesIdentity,
    identity_from_mapping,
    requested_series_identity,
)

# Limit physical input rows, including any lower-interval dependencies.
STRATEGY_BAR_INPUT_LIMIT = 200_000


def canonical(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def fingerprint(value: object) -> str:
    return hashlib.sha256(canonical(value).encode()).hexdigest()


class PreparationError(ValueError):
    def __init__(self, code: str, message: str, *, retryable: bool = False, retry_at_ms: int | None = None):
        self.code, self.retryable = code, retryable
        self.retry_at_ms = retry_at_ms
        super().__init__(message)


def check_strategy_bar_count(count: int) -> None:
    if count > STRATEGY_BAR_INPUT_LIMIT:
        raise PreparationError("STRATEGY_INPUT_LIMIT",
            f"Strategy BAR input requires {count} rows (limit {STRATEGY_BAR_INPUT_LIMIT}). "
            "Shorten the date range or choose a coarser native interval.")


class Requirement(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    exchange: str = Field(min_length=1, max_length=40, pattern=r"^[a-z0-9_-]+$")
    market_type: str = Field(min_length=1, max_length=40, pattern=r"^[a-z0-9_-]+(?:\.[a-z0-9_-]+)?$")
    symbol: str = Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9_:/.-]+$")
    role: Literal["BARS", "TRADES", "FUNDING", "MARK_PRICE", "INSTRUMENT_RULES"] = "BARS"
    interval: str = "1m"
    # Half-open boundaries. Warmup is resolved before submission; never move
    # these endpoints as retries cross the current time.
    start_ms: int = Field(ge=0)
    end_ms: int = Field(gt=0)
    # ADR-DATA-002 D1: the series beyond its route. Absent for the exchange's own
    # series (an explicit default is stored as absent), and left out of every
    # dump then, so existing fingerprints and series keys do not change.
    identity: dict[str, str] | None = None

    @model_validator(mode="before")
    @classmethod
    def normalize_identity(cls, values):
        if isinstance(values, dict) and values.get("identity") is not None:
            identity = requested_series_identity(
                str(values.get("exchange") or "").strip().lower(), values["identity"])
            values = {**values, "identity": identity.to_dict() if identity is not None else None}
        return values

    @model_serializer(mode="wrap")
    def _omit_default_identity(self, handler):
        data = handler(self)
        if isinstance(data, dict) and data.get("identity") is None:
            data.pop("identity", None)
        return data

    def series_identity(self) -> KlineSeriesIdentity | None:
        return identity_from_mapping(self.exchange, self.identity) if self.identity is not None else None

    def bar_spec(self):
        spec = parse_interval_spec(self.interval)
        if spec is None or spec.nominal_ms < 60_000 or spec.timezone:
            raise PreparationError("INPUT_UNSUPPORTED", "Unsupported BAR source interval")
        return spec

    def bar_count(self) -> int:
        spec = self.bar_spec()
        if spec.alignment is not IntervalAlignment.CALENDAR_MONTH:
            return (self.end_ms - self.start_ms) // spec.nominal_ms
        from datetime import datetime, timezone
        start, end = (datetime.fromtimestamp(ms / 1000, timezone.utc) for ms in (self.start_ms, self.end_ms))
        return ((end.year - start.year) * 12 + end.month - start.month) // spec.count

    @model_validator(mode="after")
    def valid_range(self):
        if self.end_ms <= self.start_ms:
            raise ValueError("end_ms must be later than start_ms")
        if self.end_ms - self.start_ms > 366 * 86_400_000 and self.role != "BARS":
            raise ValueError("a requirement may span at most 366 days")
        return self


class PreparationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    idempotency_key: str = Field(min_length=8, max_length=128)
    consumer: Literal["REPLAY", "STRATEGY", "PREFETCH"]
    requirements: list[Requirement] = Field(min_length=1, max_length=32)
    # Frozen input to the consumer adapter, not arbitrary executable code.
    intent: dict = Field(default_factory=dict)
    max_bytes: int = Field(default=512 * 1024 * 1024, ge=1024, le=16 * 1024**3)
    progressive: bool = False

    @model_validator(mode="after")
    def bounded_intent(self):
        if (self.consumer != "STRATEGY" or "native_strategy" not in self.intent) and any(
                item.end_ms - item.start_ms > 366 * 86_400_000 for item in self.requirements):
            raise ValueError("a requirement may span at most 366 days")
        if len(canonical(self.intent)) > 256_000:
            raise ValueError("intent exceeds 256 KB")
        return self

    @property
    def replay_context(self) -> bool:
        return (self.consumer == "PREFETCH" and not self.progressive
                and self.intent == {"purpose": "replay_display_history"}
                and all(item.role == "BARS" for item in self.requirements))

    def identity(self) -> str:
        return fingerprint(self.model_dump(exclude={"idempotency_key"}))


def split_requirement(requirement: Requirement) -> list[Requirement]:
    """Canonical day boundaries allow partially overlapping consumers to reuse work.

    Boundary fragments stay exact: never fetch a whole day beyond user intent.
    """
    result = []
    start = requirement.start_ms
    step = 86_400_000
    anchor = 0
    if requirement.role == "BARS" and requirement.interval != "1m":
        spec = requirement.bar_spec()
        if spec.alignment is IntervalAlignment.CALENDAR_MONTH:
            return [requirement]
        # Stable blocks of 1,000 native candles, including Monday-anchored weeks.
        step = 1000 * spec.nominal_ms
        anchor = spec.floor_ms(0)
    while start < requirement.end_ms:
        end = min(requirement.end_ms, anchor + ((start - anchor) // step + 1) * step)
        result.append(requirement.model_copy(update={"start_ms": start, "end_ms": end}))
        start = end
    return result
