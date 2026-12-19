"""Credibility-aware BAR report builder. Never hides approximate labels."""

from __future__ import annotations

import copy
import json
from collections import deque
from collections.abc import Iterator
from decimal import Decimal
from typing import Any, Mapping, NamedTuple

from app.backtest.identity import sha256_hex
from app.backtest.metrics_v2 import (
    METRICS_VERSION,
    REPORT_SCHEMA_V2,
    build_metrics_v2,
    enrich_trades_v2,
)
from app.backtest.trade_explanation import (
    bind_trade_id,
    enrich_execution_evidence,
    trade_fingerprint,
)

REPORT_SCHEMA = "candlescope.backtest-report/1"

UNMODELED = (
    "intrabar path",
    "queue position",
    "liquidation",
    "funding",
    "volume participation",
)
TRADE_UNMODELED = (
    "queue position",
    "book depth",
    "hidden liquidity",
    "liquidation",
    "funding",
)
LABELS = {
    "BAR_APPROX": "APPROXIMATE",
    "TRADE_TAPE": "TRADE_SEQUENCE",
    "AGG_TRADE_TAPE": "AGGREGATED_TRADE_SEQUENCE",
    "AGG_TRADE_EXECUTION": "AGGREGATED_TRADE_SEQUENCE",
    "BOOK_ASSISTED": "BOOK_ASSISTED",
    "BOOK_DEPTH": "BOOK_DEPTH",
    "BOOK_SAMPLED": "BOOK_SAMPLED",
    "QUEUE_EXACT": "ORDER_LEVEL_REQUIRED",
}


_ATOMIC_VALUES = frozenset((str, int, bool, float, Decimal, type(None)))


def _flat_row(row: dict) -> bool:
    return all(type(k) is str and type(v) in _ATOMIC_VALUES for k, v in row.items())


def build_report(
    run: Mapping[str, Any], result: Mapping[str, Any] | None = None, *, _owned_seal: bool = False
) -> dict[str, Any]:
    report = build_report_content(run, result, _owned_seal=_owned_seal)
    report["hashes"]["report"] = _report_digest(report)
    return report


def build_report_content(
    run: Mapping[str, Any], result: Mapping[str, Any] | None = None, *, _owned_seal: bool = False
) -> dict[str, Any]:
    """Build detached content. The caller seals it before publishing."""
    fidelity = str(run.get("fidelity_mode") or "BAR_APPROX")
    source_kind = str(run.get("source_event_kind") or "BAR")
    payload = result or run.get("result") or {}
    try:
        config = json.loads(str(run.get("config_json") or "{}"))
    except (TypeError, ValueError, json.JSONDecodeError):
        config = {}
    explanation_enabled = bool(payload.get("trade_explanation_enabled"))
    pine_orders = payload.get("pine_orders")
    # Enrichment already creates detached nested trees for every returned row.
    def copy_row(item):
        row = dict(item)
        if explanation_enabled or _flat_row(row):
            return row
        return copy.deepcopy(row)
    fills = [copy_row(item) for item in payload.get("fills") or []]
    if pine_orders is not None:
        from .pine_order_metadata import enrich_fills
        fills = enrich_fills(fills, pine_orders.get("fill_allocations", []))
    orders = [copy_row(item) for item in payload.get("orders") or []]
    if pine_orders is not None:
        from .pine_order_metadata import enrich_orders
        orders = enrich_orders(orders, pine_orders.get("order_annotations", {}))
    rejected_orders = [
        copy_row(item) for item in payload.get("rejected") or []
    ]
    if explanation_enabled:
        raw_trace = payload.get("trade_explanation_trace")
        trace_rows = (
            [dict(item) for item in raw_trace if isinstance(item, Mapping)]
            if isinstance(raw_trace, list)
            else []
        )
        fills, orders, rejected_orders = enrich_execution_evidence(
            run=run,
            config=config,
            fills=fills,
            orders=orders,
            rejections=rejected_orders,
            trace_rows=trace_rows,
        )
    trades = build_round_trip_trades(fills)
    if explanation_enabled:
        symbol = str(config.get("symbol") or run.get("dataset_id") or "")
        for trade in trades:
            if trade.get("entry_decision_id") and trade.get("exit_decision_id"):
                trade["trade_fingerprint"] = trade_fingerprint(trade, symbol=symbol)
    winning = sum(Decimal(str(item["net_pnl"])) > 0 for item in trades)
    net_pnl = sum((Decimal(str(item["net_pnl"])) for item in trades), Decimal("0"))
    label = LABELS.get(fidelity) or str(payload.get("report_label") or "")
    account_model = str(
        run.get("account_model")
        or config.get("account_model")
        or "LINEAR_PERP_ONE_WAY_V1"
    )
    report_schema = (
        REPORT_SCHEMA_V2
        if config.get("metrics_version") == METRICS_VERSION
        else REPORT_SCHEMA
    )
    if report_schema == REPORT_SCHEMA_V2:
        trades = enrich_trades_v2(trades, payload.get("metrics_market_context") or {})
    report = {
        "schemaVersion": report_schema,
        "runId": run.get("run_id"),
        "state": run.get("state"),
        "fidelity_mode": fidelity,
        "source_event_kind": source_kind,
        "report_label": label,
        "identity": {
            **({"python_execution_protocol": config["python_execution_protocol"]}
               if config.get("python_execution_protocol") else {}),
            "strategy_revision_id": run.get("strategy_revision_id"),
            "dataset_id": run.get("dataset_id"),
            "data_epoch": run.get("data_epoch"),
            "snapshot_hash": run.get("snapshot_hash"),
            "config_hash": run.get("config_hash"),
            "engine_version": run.get("engine_version"),
        },
        "hashes": {
            "decision": payload.get("decision_hash"),
            "fill": payload.get("fill_hash"),
            "ledger": payload.get("ledger_hash"),
            "report": None,
        },
        "metrics": {
            "fill_count": len(fills),
            "ambiguity_count": int(payload.get("ambiguity_count") or 0),
            "rejected_order_count": len(payload.get("rejected") or []),
            "trade_count": len(trades),
            "winning_trade_count": winning,
            "win_rate": (
                "0" if not trades else str(Decimal(winning) / Decimal(len(trades)))
            ),
            "realized_net_pnl": str(net_pnl),
        },
        "data_quality": payload.get("data_quality") or {},
        "fill_model": payload.get("fill_model") or {},
        "account": (payload.get("ledger") or {}).get("account") or {},
        "ledger": payload.get("ledger") or {},
        "equity_curve": list(payload.get("equity_curve") or []),
        "orders": orders,
        "rejected_orders": rejected_orders,
        "unmodeled": list(UNMODELED if fidelity == "BAR_APPROX" else TRADE_UNMODELED),
        "suitable_for": (
            ["bar-close strategy comparison", "parameter smoke tests"]
            if fidelity == "BAR_APPROX"
            else (
                ["completed-bar signals", "aggregate-trade next-print execution"]
                if fidelity == "AGG_TRADE_EXECUTION"
                else ["print-sequence execution", "next-print market fills"]
            )
        ),
        "not_suitable_for": [
            "claiming unique intrabar order",
            "queue-exact fills",
            "perfect market replay",
            "live trading approval",
        ],
        "fills": fills,
        "trades": trades,
        "contract_coverage": payload.get("contract_coverage") or {},
    }
    if explanation_enabled:
        trace_meta = (
            copy.deepcopy(
                (payload.get("strategy_metadata") or {}).get(
                    "tradeExplanationTraceMeta", {}
                )
            )
            if isinstance(payload.get("strategy_metadata"), Mapping)
            else {}
        )
        trace_available = bool(payload.get("trade_explanation_trace"))
        report["trade_explanation"] = {
            "schema": "TRADE_EXPLANATION_V1",
            "canonicalization": "JCS_SHA256_V1",
            "providerTraceAvailable": trace_available,
            "completeness": (
                "UNAVAILABLE"
                if not trace_available
                else "COMPLETE" if trace_meta.get("complete") is True else "PARTIAL"
            ),
            "tradeAlignmentAvailable": all(
                isinstance(item.get("trade_fingerprint"), Mapping)
                and item["trade_fingerprint"].get("version") == "TRADE_FINGERPRINT_V2"
                and str(item["trade_fingerprint"].get("hash") or "").startswith(
                    "sha256:"
                )
                for item in trades
            ),
            "trace": trace_meta,
        }
        if isinstance(payload.get("comparison_context"), Mapping):
            report["comparison_context"] = copy.deepcopy(
                dict(payload["comparison_context"])
            )
    if account_model == "LINEAR_PERP_ONE_WAY_V2":
        report["identity"]["account_model"] = account_model
        report["unmodeled"] = [
            item
            for item in report["unmodeled"]
            if item not in {"liquidation", "funding"}
        ] + ["insurance fund", "auto-deleveraging"]
        report["account_model"] = "LINEAR_PERP_ONE_WAY_V2"
        report["funding_mode"] = config.get("funding_mode", "OFF")
        report["liquidation_model"] = "MARK_IMMEDIATE_NO_LIQUIDATION_FEE_V1"
    if account_model == "SPOT_CASH_V1":
        report["identity"]["account_model"] = account_model
        report["account_model"] = account_model
        report["funding_mode"] = "OFF"
        report["unmodeled"] = [item for item in report["unmodeled"] if item not in {"liquidation", "funding"}]
    if config.get("host_policy_revision"):
        report["identity"].update(
            {
                "host_policy_revision": config.get("host_policy_revision"),
                "sizing_policy": config.get("sizing_policy"),
                "risk_policy": config.get("risk_policy"),
            }
        )
        report["risk_policy"] = copy.deepcopy(payload.get("risk_policy") or {})
        report["metrics"]["risk_rejection_count"] = sum(
            item.get("reason") == "ORDER_REJECTED_RISK" or str(item.get("reason", "")).startswith("SPOT_INSUFFICIENT_")
            for item in payload.get("rejected") or []
        )
    if pine_orders is not None:
        report["pine_orders"] = copy.deepcopy(pine_orders)
    if payload.get("pine_risk_stops") is not None:
        report["pine_risk_stops"] = copy.deepcopy(payload["pine_risk_stops"])
    if config.get("pine_bar_path_contract"):
        report["identity"]["pine_bar_path_contract"] = config["pine_bar_path_contract"]
        report["cost_sensitivity"] = copy.deepcopy(payload.get("cost_sensitivity") or {})
        report["report_label"] += "_WITH_SYNTHETIC_OHLC_PATH"
        report["unmodeled"].append("physical intrabar tape and actual intrabar timestamps")
        report["suitable_for"] = ["historical OHLC path signals", "historical fill recalculation"]
        if config.get("pine_v2_bar_contract"):
            report["identity"]["pine_v2_bar_contract"] = config["pine_v2_bar_contract"]
    if config.get("pine_process_on_close"):
        from app.simulation.closing_tick import CONTRACT, REASON
        closing = {
            "contract": CONTRACT,
            "synthetic": True,
            "price": "REVEALED_BAR_CLOSE",
            "liquidity": "UNUSED_BAR_PARTICIPATION" if config.get("execution_model_revision") else "UNCAPPED",
            "fill_count": sum(item.get("reason") == REASON for item in fills),
            "close_auction_is_historical_fact": False,
        }
        if fidelity in {'BOOK_ASSISTED','BOOK_DEPTH','BOOK_SAMPLED'}:
            closing.update(price='VISIBLE_BOOK_AT_SIMULATED_CLOSE',liquidity='REMAINING_DECLARED_BOOK_CAPACITY')
        report["report_label"] += "_WITH_SIMULATED_CLOSE"
        report["identity"]["closing_tick_contract"] = CONTRACT
        report["fill_model"] = {**report["fill_model"], "closing_tick": closing}
        report["unmodeled"].append("close auction liquidity")
        report["suitable_for"] = ["completed-bar signals", "simulated closing-tick execution"]
        if config.get("pine_bar_path_contract"):
            report["suitable_for"] = ["historical OHLC path signals", "historical fill recalculation", "simulated closing-tick execution"]
    if config.get("execution_model_revision"):
        report["order_events"] = list(
            (payload.get("ledger") or {}).get("order_events") or []
        )
        report["cost_sensitivity"] = copy.deepcopy(
            payload.get("cost_sensitivity") or {}
        )
        report["identity"].update(
            {
                "execution_model_revision": config.get("execution_model_revision"),
                "fill_policy": config.get("fill_policy"),
                "bar_path_scenario": config.get("bar_path_scenario"),
                "order_end_policy": config.get("order_end_policy"),
            }
        )
        report["execution_assumptions"] = {
            "participation_rate": config.get("participation_rate"),
            "latency_ms": int(config.get("latency_ms") or 0),
            "latency_events": int(config.get("latency_events") or 0),
            "bar_path_scenario": config.get("bar_path_scenario"),
            "ohlc_path_is_historical_fact": False,
            "agg_trade_is_raw_trade": False,
            "queue_exact": False,
            **({"closing_tick": closing} if config.get("pine_process_on_close") else {}),
        }
        if fidelity == "BAR_APPROX":
            report["unmodeled"] = [
                item for item in report["unmodeled"] if item != "volume participation"
            ]
        traced = sum(bool(item.get("source_event_hash")) for item in fills)
        report["fill_trace"] = {
            "fill_count": len(fills),
            "authoritative_event_trace_count": sum(bool(item.get("source_event_hash")) and item.get("source_event_kind") != "SCRIPT_BAR_CLOSE" for item in fills),
            **({"simulated_event_trace_count": sum(item.get("source_event_kind") == "SCRIPT_BAR_CLOSE" for item in fills)}
               if config.get("pine_process_on_close") else {}),
            "complete": traced == len(fills),
        }
    strategy_metadata = payload.get("strategy_metadata")
    from .chart_book import DUAL_MODES,BOOK_MODES
    if fidelity in BOOK_MODES:
        report['unmodeled']=['exchange queue priority','hidden liquidity','unobserved book modifications']
        report['suitable_for']=['completed-bar and observed-print signals','conservative physical book execution']
        report['cost_sensitivity']=copy.deepcopy(payload.get('cost_sensitivity') or {})
    if fidelity in DUAL_MODES:
        report["identity"].update(
            {
                "signal_clock": config.get("signal_clock"),
                "signal_interval": config.get("signal_interval"),
                "execution_clock": config.get("execution_clock"),
                "bar_builder": config.get("bar_builder"),
                "timezone": config.get("timezone"),
            }
        )
        report["metrics"].update(
            {
                "signal_event_count": int(payload.get("signal_event_count") or 0),
                "execution_event_count": int(payload.get("execution_event_count") or 0),
            }
        )
    if isinstance(strategy_metadata, Mapping) and strategy_metadata:
        report["strategy"] = copy.deepcopy(dict(strategy_metadata))
    if report_schema == REPORT_SCHEMA_V2:
        report["identity"].update(
            {
                "report_schema": REPORT_SCHEMA_V2,
                "metrics_version": config.get("metrics_version"),
                "equity_sampling": config.get("equity_sampling"),
                "annualization_days": config.get("annualization_days"),
                "risk_free_rate_annual": config.get("risk_free_rate_annual"),
                "benchmark_model": config.get("benchmark_model"),
                "sample_role": config.get("sample_role"),
            }
        )
        report["performance"] = build_metrics_v2(
            run=run,
            config=config,
            payload=payload,
            trades=trades,
        )
        report["credibility"] = {
            "level": "RESEARCH_ONLY",
            "sample_role": config.get("sample_role"),
            "profit_guarantee": False,
            "open_positions_excluded_from_trade_metrics": True,
        }
    if _owned_seal:
        # These branches borrow caller state; constructed/enriched rows above
        # already own their trees. Preserve public detachment without copying
        # the entire newly built report a second time.
        borrowed = ("data_quality", "fill_model", "account", "ledger", "equity_curve",
                    "contract_coverage", "order_events")
        # Lifecycle rows appear both in the ledger and the top-level list.
        # Seed deepcopy's memo once per flat row, preserving that relationship
        # while leaving custom mappings and nested payloads to deepcopy.
        memo = {}
        for key in ("order_events", "equity_curve"):
            for row in report.get(key, ()):
                if type(row) is dict and _flat_row(row):
                    memo[id(row)] = row.copy()
        detached = copy.deepcopy({key: report[key] for key in borrowed if key in report}, memo)
        report.update(detached)
        return report
    return copy.deepcopy(report)


def seal_report(report: Mapping[str, Any]) -> dict[str, Any]:
    sealed = copy.deepcopy(dict(report))
    hashes = dict(sealed.get("hashes") or {})
    sealed["hashes"] = hashes
    hashes["report"] = _report_digest(sealed)
    return sealed


def _report_digest(report: Mapping[str, Any]) -> str:
    return "sha256:" + sha256_hex(report_hash_payload(report))


def report_hash_payload(report: Mapping[str, Any]) -> dict[str, Any]:
    hash_payload = dict(report)
    hashes = dict(hash_payload.get("hashes") or {})
    hashes["report"] = None
    hash_payload["hashes"] = hashes
    # A report hash is a reproducibility hash: rerunning the same immutable
    # inputs must produce it even though the control-plane run id is different.
    # The export manifest binds the concrete run id to this stable result hash.
    hash_payload.pop("runId", None)
    return hash_payload


def verify_report_hash(report: Mapping[str, Any]) -> bool:
    expected = str((report.get("hashes") or {}).get("report") or "")
    return bool(expected) and _report_digest(report) == expected


def export_bundle(
    run: Mapping[str, Any], result: Mapping[str, Any] | None = None,
    *, cost_sensitivity: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """The export bundle. ``cost_sensitivity`` is the matrix record of a report that holds
    only a reference to it (#935); older reports carry their matrix and get none."""
    if result is not None and result.get("schemaVersion") in {
        REPORT_SCHEMA,
        REPORT_SCHEMA_V2,
    }:
        report = copy.deepcopy(dict(result))
        if not verify_report_hash(report):
            raise ValueError("stored backtest report hash is invalid")
    else:
        report = build_report(run, result)
    if report.get("runId") != run.get("run_id"):
        raise ValueError("backtest report is not bound to the requested run")
    bundle = {
        "manifest": {
            "schemaVersion": "candlescope.backtest-export/1",
            "runId": report["runId"],
            "reportSchema": report["schemaVersion"],
            "reportHash": report["hashes"]["report"],
            "reportLabel": report["report_label"],
        },
        "report": report,
        "csv": _fills_csv(report["fills"]),
    }
    if report["schemaVersion"] == REPORT_SCHEMA_V2:
        bundle["manifest"]["artifacts"] = {
            "json": {"reportHash": report["hashes"]["report"]},
            "csv": {"reportHash": report["hashes"]["report"]},
        }
    if cost_sensitivity is not None:
        bundle["manifest"]["costSensitivity"] = {
            "state": cost_sensitivity["state"], "matrixHash": cost_sensitivity["matrixHash"]}
        bundle["cost_sensitivity"] = copy.deepcopy(dict(cost_sensitivity))
    return bundle


def _fills_csv(fills: list[Mapping[str, Any]]) -> str:
    traced = any(fill.get("source_event_hash") for fill in fills)
    if not traced:
        lines = [
            "order_id,sequence,event_time_ms,side,action,position_before,"
            "position_after,price,qty,fee,reason,contract_multiplier"
        ]
        for fill in fills:
            lines.append(
                ",".join(
                    [
                        str(fill.get("order_id") or ""),
                        str(fill.get("sequence") or ""),
                        str(fill.get("event_time_ms") or ""),
                        str(fill.get("side") or ""),
                        str(fill.get("action") or ""),
                        str(fill.get("position_before") or "0"),
                        str(fill.get("position_after") or "0"),
                        str(fill.get("price") or ""),
                        str(fill.get("qty") or ""),
                        str(fill.get("fee") or "0"),
                        str(fill.get("reason") or ""),
                        str(fill.get("contract_multiplier", "1")),
                    ]
                )
            )
        return "\n".join(lines) + "\n"
    lines = [
        "order_id,sequence,event_time_ms,side,action,position_before,"
        "position_after,price,qty,fee,reason,source_event_kind,source_sequence,"
        "source_event_time_ms,source_event_hash,contract_multiplier"
    ]
    for fill in fills:
        lines.append(
            ",".join(
                [
                    str(fill.get("order_id") or ""),
                    str(fill.get("sequence") or ""),
                    str(fill.get("event_time_ms") or ""),
                    str(fill.get("side") or ""),
                    str(fill.get("action") or ""),
                    str(fill.get("position_before") or "0"),
                    str(fill.get("position_after") or "0"),
                    str(fill.get("price") or ""),
                    str(fill.get("qty") or ""),
                    str(fill.get("fee") or "0"),
                    str(fill.get("reason") or ""),
                    str(fill.get("source_event_kind") or ""),
                    str(fill.get("source_sequence") or ""),
                    str(fill.get("source_event_time_ms") or ""),
                    str(fill.get("source_event_hash") or ""),
                    str(fill.get("contract_multiplier", "1")),
                ]
            )
        )
    return "\n".join(lines) + "\n"


class RoundTripMatch(NamedTuple):
    entry: Mapping[str, Any]
    exit_fill: Mapping[str, Any]
    quantity: Decimal
    price: Decimal
    gross: Decimal
    fees: Decimal


def iter_round_trip_matches(fills: list[Mapping[str, Any]]) -> Iterator[RoundTripMatch]:
    """Match once in fill order for both the stored report and the chart.

    Only the quantity and fee of an open lot shrink. Keep them separate
    from the entry fields so an earlier match never changes on a partial exit.
    """
    lots = deque()
    ordered = sorted(fills, key=lambda item: int(item.get("sequence") or 0))
    for fill in ordered:
        side = str(fill.get("side") or "").upper()
        if side not in {"BUY", "SELL"}:
            continue
        sign = Decimal("1") if side == "BUY" else Decimal("-1")
        qty = Decimal(str(fill.get("qty") or "0"))
        price = Decimal(str(fill.get("price") or "0"))
        multiplier = Decimal(str(fill.get("contract_multiplier", "1")))
        if not multiplier.is_finite() or multiplier <= 0:
            raise ValueError("invalid fill contract multiplier")
        fee = abs(Decimal(str(fill.get("fee") or "0")))
        if qty <= 0 or price <= 0:
            continue
        original_qty = qty
        while qty > 0 and lots:
            lot, lot_qty, lot_fee = lots[0]
            if lot["sign"] == sign:
                break
            closed = min(qty, lot_qty)
            entry_fee = lot_fee * closed / lot_qty
            exit_fee = fee * closed / original_qty
            gross = (price - lot["price"]) * closed * lot["sign"] * multiplier
            yield RoundTripMatch(lot, fill, closed, price, gross, entry_fee + exit_fee)
            qty -= closed
            left = lot_qty - closed
            left_fee = lot_fee - entry_fee
            if left == 0:
                lots.popleft()
            else:
                lots[0] = (lot, left, left_fee)
        if qty > 0:
            residual_fee = fee * qty / original_qty
            entry = {
                "sign": sign,
                "price": price,
                "order_id": str(fill.get("order_id") or ""),
                "sequence": int(fill.get("sequence") or 0),
                "event_time_ms": int(fill.get("event_time_ms") or 0),
                "fill_id": fill.get("fill_id"),
                "decision_id": fill.get("decision_id"),
                "decision_time_ms": fill.get("decision_time_ms"),
                "decision_ordinal_at_time": fill.get("decision_ordinal_at_time"),
                "decision_action_ordinal": fill.get("decision_action_ordinal"),
                "action": fill.get("action"),
                "explanation": fill.get("explanation"),
            }
            lots.append((entry, qty, residual_fee))


def build_round_trip_trades(fills: list[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """FIFO-close fills into auditable round trips without inventing executions."""
    trades: list[dict[str, Any]] = []
    for lot, fill, closed, price, gross, total_fee in iter_round_trip_matches(fills):
        trade_id = f"trade-{len(trades) + 1}"
        trade: dict[str, Any] = {
            "trade_id": trade_id,
            "side": "LONG" if lot["sign"] > 0 else "SHORT",
            "qty": str(closed),
            "entry_order_id": str(lot["order_id"]),
            "exit_order_id": str(fill.get("order_id") or ""),
            "entry_sequence": str(lot["sequence"]),
            "exit_sequence": str(fill.get("sequence") or "0"),
            "entry_time_ms": str(lot["event_time_ms"]),
            "exit_time_ms": str(fill.get("event_time_ms") or "0"),
            "entry_price": str(lot["price"]),
            "exit_price": str(price),
            "gross_pnl": str(gross),
            "fees": str(total_fee),
            "net_pnl": str(gross - total_fee),
            "duration_ms": str(
                max(
                    0,
                    int(fill.get("event_time_ms") or 0) - int(lot["event_time_ms"]),
                )
            ),
        }
        if lot.get("decision_id") or fill.get("decision_id"):
            trade.update(
                {
                    "entry_fill_id": lot.get("fill_id"),
                    "exit_fill_id": fill.get("fill_id"),
                    "entry_decision_id": lot.get("decision_id"),
                    "exit_decision_id": fill.get("decision_id"),
                    "entry_decision_time_ms": lot.get("decision_time_ms"),
                    "exit_decision_time_ms": fill.get("decision_time_ms"),
                    "entry_decision_ordinal_at_time": lot.get(
                        "decision_ordinal_at_time"
                    ),
                    "exit_decision_ordinal_at_time": fill.get(
                        "decision_ordinal_at_time"
                    ),
                    "entry_action": lot.get("action"),
                    "exit_action": fill.get("action"),
                    "entry_action_ordinal": lot.get("decision_action_ordinal"),
                    "exit_action_ordinal": fill.get("decision_action_ordinal"),
                    "entry_explanation": bind_trade_id(
                        lot.get("explanation"), trade_id
                    ),
                    "exit_explanation": bind_trade_id(
                        fill.get("explanation"), trade_id
                    ),
                }
            )
        trades.append(trade)
    return trades
