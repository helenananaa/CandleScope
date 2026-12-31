"""Fail-closed validation for persisted alert rules."""
from __future__ import annotations

import math
import re
from collections.abc import Mapping
from typing import Any

from app.alerts.indicator_requests import (
    INDICATOR_FIELD_PREFIX,
    MAX_RULE_INDICATOR_OUTPUTS,
    is_indicator_field,
    parse_indicator_field,
    rule_outputs,
)
from app.data_engine.series_identity import KlineSeriesIdentity, requested_series_identity


ALERT_EXPRESSION_MAX_DEPTH = 32
ALERT_EXPRESSION_MAX_NODES = 256
VALID_COMPARATORS = {
    "crossesAbove",
    "crossesBelow",
    ">",
    "<",
    ">=",
    "<=",
    "==",
    "!=",
    "between",
    "outsideRange",
    "percentChangeAbove",
    "percentChangeBelow",
}
VALID_VALUE_FIELDS = {
    "open",
    "high",
    "low",
    "close",
    "last",
    "volume",
    "rsi",
    "macdHist",
    "ma20",
    "pineAlert",
}
VALID_AFTER_TRIGGER = {"auto_disable", "keep", "pause"}


def normalize_after_trigger(value: Any) -> str:
    normalized = str(value or "auto_disable").strip().lower().replace("-", "_")
    if normalized not in VALID_AFTER_TRIGGER:
        raise ValueError(
            "Alert afterTrigger must be one of: "
            + ", ".join(sorted(VALID_AFTER_TRIGGER))
        )
    return normalized


def is_extension_field(field: str) -> bool:
    return re.fullmatch(r"ext:[0-9a-f]{64}", field) is not None


def extension_fields(expression) -> list[str]:
    return sorted(field for field in referenced_alert_fields(expression) if is_extension_field(field))


def _validate_value_field(field: str, path: str, *, allow_pine_alert: bool) -> None:
    if is_extension_field(field):
        return
    if field in VALID_VALUE_FIELDS and (field != "pineAlert" or allow_pine_alert):
        return
    if field.startswith(INDICATOR_FIELD_PREFIX):
        try:
            parse_indicator_field(field)
        except ValueError as exc:
            raise ValueError(f"Unsupported alert indicator at {path}: {exc}") from None
        return
    raise ValueError(f"Unsupported alert value field at {path}: {field or '<empty>'}")


def validate_alert_expression(expression: Any, *, allow_pine_alert: bool = True) -> None:
    """Validate the recursive expression contract shared with the frontend."""
    count = 0

    def visit(node: Any, *, path: str, depth: int) -> None:
        nonlocal count
        if depth > ALERT_EXPRESSION_MAX_DEPTH:
            raise ValueError(
                f"Alert expression exceeds {ALERT_EXPRESSION_MAX_DEPTH} levels at {path}"
            )
        count += 1
        if count > ALERT_EXPRESSION_MAX_NODES:
            raise ValueError(
                f"Alert expression exceeds {ALERT_EXPRESSION_MAX_NODES} nodes"
            )
        if not isinstance(node, dict) or not node:
            raise ValueError(f"Alert expression node must be a non-empty object at {path}")

        raw_op = node.get("op")
        if raw_op in {"AND", "OR"}:
            children = node.get("children")
            if not isinstance(children, list) or not children:
                raise ValueError(f"Alert {raw_op} group requires children at {path}")
            for index, child in enumerate(children):
                visit(child, path=f"{path}.children[{index}]", depth=depth + 1)
            return
        if raw_op == "NOT":
            children = node.get("children")
            if not isinstance(children, list) or len(children) != 1:
                raise ValueError(f"Alert NOT group requires exactly one child at {path}")
            visit(children[0], path=f"{path}.children[0]", depth=depth + 1)
            return
        if raw_op is not None:
            raise ValueError(f"Unsupported alert operator at {path}: {raw_op}")

        left = str(node.get("left") or "").strip()
        _validate_value_field(left, f"{path}.left", allow_pine_alert=allow_pine_alert)
        comparator = str(node.get("comparator") or node.get("operator") or "").strip()
        if comparator not in VALID_COMPARATORS:
            raise ValueError(
                f"Unsupported alert comparator at {path}.comparator: {comparator or '<empty>'}"
            )
        right = node.get("right")
        if not isinstance(right, dict):
            raise ValueError(f"Alert right-hand value must be an object at {path}.right")

        right_type = str(right.get("type") or "").strip()
        if comparator in {"between", "outsideRange"}:
            if right_type != "range":
                raise ValueError(f"Alert range comparator requires a range at {path}.right")
            minimum = _finite_number(right.get("min"), f"{path}.right.min")
            maximum = _finite_number(right.get("max"), f"{path}.right.max")
            if minimum > maximum:
                raise ValueError(f"Alert range minimum exceeds maximum at {path}.right")
            return
        if comparator in {"percentChangeAbove", "percentChangeBelow"}:
            if right_type != "percent":
                raise ValueError(f"Alert percent comparator requires a percent at {path}.right")
            _finite_number(right.get("value"), f"{path}.right.value")
            return
        if right_type == "number":
            _finite_number(right.get("value"), f"{path}.right.value")
            return
        if right_type in {"field", "indicator"}:
            field = str(right.get("value") or right.get("field") or "").strip()
            _validate_value_field(field, f"{path}.right.value", allow_pine_alert=allow_pine_alert)
            return
        raise ValueError(f"Unsupported alert right-hand type at {path}.right: {right_type or '<empty>'}")

    visit(expression, path="expression", depth=0)
    fields = referenced_alert_fields(expression)
    extras = extension_fields(expression)
    if len(rule_outputs(fields)) + len(extras) > MAX_RULE_INDICATOR_OUTPUTS:
        raise ValueError(f"An alert can reference at most {MAX_RULE_INDICATOR_OUTPUTS} indicator outputs")
    if extras and "pineAlert" in fields:
        raise ValueError("Pine alert events cannot supply extension fields")


def referenced_alert_fields(expression: Any) -> set[str]:
    """Return value fields used by a previously validated expression."""
    fields: set[str] = set()

    def visit(node: Any) -> None:
        if not isinstance(node, dict):
            return
        if node.get("op") in {"AND", "OR", "NOT"}:
            for child in node.get("children") or []:
                visit(child)
            return
        left = str(node.get("left") or "").strip()
        if left in VALID_VALUE_FIELDS or left.startswith(INDICATOR_FIELD_PREFIX) or is_extension_field(left):
            fields.add(left)
        right = node.get("right")
        if isinstance(right, dict) and right.get("type") in {"field", "indicator"}:
            field = str(right.get("value") or right.get("field") or "").strip()
            if field in VALID_VALUE_FIELDS or field.startswith(INDICATOR_FIELD_PREFIX) or is_extension_field(field):
                fields.add(field)

    visit(expression)
    return fields


def alert_target_series_identity(target: Mapping[str, Any]) -> KlineSeriesIdentity | None:
    """The series an alert target names beyond its route; ``None`` for the exchange's own.

    A target carries the series as an optional snake_case ``identity`` object,
    like chart-context requests (ADR-DATA-002). A target without one, which is
    every target saved before identities existed, and a target naming the
    exchange's own series both resolve to ``None``. An identity that cannot be
    read is refused, never read as the exchange's own series.
    """

    exchange = str(target.get("exchange") or "binance").strip().lower() or "binance"
    try:
        return requested_series_identity(exchange, target.get("identity"))
    except ValueError as exc:
        raise ValueError(f"Alert target identity is invalid: {exc}") from None


def _series_label(identity: KlineSeriesIdentity) -> str:
    return f"{identity.provider_id}/{identity.venue}, {identity.volume_semantics} volume"


def validate_alert_target_series(target: Mapping[str, Any], expression: Any) -> None:
    """Refuse a series the alert cannot watch, instead of watching the exchange's own.

    An alert watches its series live and seeds from its history. Another
    series is often served at fewer intervals than the exchange's own, or by a
    history-only source, so the target must pass the realtime planner
    ``ensure_stream`` runs and the history check queries make; otherwise the
    saved rule would never see a bar. Indicator conditions run on live
    numeric subscriptions, which serve only the exchange's own series so far;
    price and Pine conditions follow any series.
    """

    identity = alert_target_series_identity(target)
    if identity is None:
        return
    from app.data_engine.data_manager.stream_policy import StreamEnsurePlanner
    from app.exchanges.history_identity import supports_history_identity

    exchange = str(target.get("exchange") or "binance").strip().lower() or "binance"
    market_type = str(target.get("marketType") or "spot").strip().lower() or "spot"
    symbol = str(target.get("symbol") or "").strip().upper()
    interval = str(target.get("interval") or "").strip()
    where = f"at {interval} on {exchange} {market_type}"
    try:
        StreamEnsurePlanner().plan(symbol, interval, exchange=exchange, market_type=market_type,
                                   series_identity=identity)
    except ValueError as exc:
        raise ValueError(
            f"Alert target series ({_series_label(identity)}) cannot be watched live {where}: {exc}"
        ) from None
    if not supports_history_identity(exchange=exchange, market_type=market_type, interval=interval,
                                     identity=identity):
        raise ValueError(
            f"Alert target series ({_series_label(identity)}) has no history {where}. "
            "Choose an interval the chart opens this series at."
        )
    indicators = sorted(field for field in referenced_alert_fields(expression)
                        if is_indicator_field(field) or is_extension_field(field))
    if indicators:
        raise ValueError(
            f"Alert indicator conditions are not available for this series yet ({_series_label(identity)}): "
            f"{', '.join(indicators)}. Use price conditions, or alert on the exchange's own series."
        )


def _finite_number(value: Any, path: str) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Alert value must be finite at {path}") from exc
    if not math.isfinite(parsed):
        raise ValueError(f"Alert value must be finite at {path}")
    return parsed
