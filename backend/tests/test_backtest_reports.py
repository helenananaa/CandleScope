from __future__ import annotations

import pytest

from app.backtest.reports import build_report, export_bundle


def test_bar_report_always_labels_approximate_and_lists_limits() -> None:
    report = build_report(
        {
            "run_id": "bt_1",
            "state": "COMPLETED",
            "fidelity_mode": "BAR_APPROX",
            "source_event_kind": "BAR",
            "strategy_revision_id": "rev",
            "dataset_id": "ds",
            "data_epoch": "sha256:aa",
            "snapshot_hash": "sha256:bb",
            "config_hash": "sha256:cc",
            "engine_version": "backtest.engine.control-plane.v1",
        },
        {"fills": [{"order_id": "ord-1", "sequence": 2, "price": "1", "qty": "1", "reason": "NEXT_BAR_OPEN"}],
         "ambiguity_count": 1,
         "report_hash": "sha256:dd"},
    )
    assert report["report_label"] == "APPROXIMATE"
    assert "strategy" not in report
    assert "queue-exact fills" in report["not_suitable_for"]
    bundle = export_bundle({"run_id": "bt_1", "fidelity_mode": "BAR_APPROX", "source_event_kind": "BAR"}, report)
    assert bundle["manifest"]["reportLabel"] == "APPROXIMATE"
    assert "ord-1" in bundle["csv"]


def test_export_rejects_report_bound_to_another_run() -> None:
    report = build_report(
        {"run_id": "bt_other", "fidelity_mode": "BAR_APPROX", "source_event_kind": "BAR"}
    )
    with pytest.raises(ValueError, match="not bound"):
        export_bundle(
            {"run_id": "bt_expected", "fidelity_mode": "BAR_APPROX"},
            report,
        )


def test_owned_report_detaches_flat_and_nested_history_and_preserves_aliases():
    run = {"run_id": "bt_history", "fidelity_mode": "BAR_APPROX",
           "config_json": '{"execution_model_revision":"EXECUTION_REALISM_V2"}'}
    events = [{"state": "OPEN", "ordinal": 1}, {"details": {"nested": ["original"]}}]
    curve = [{"sequence": 1, "equity": "1000"}]
    payload = {"ledger": {"order_events": events}, "equity_curve": curve}
    report = build_report(run, payload, _owned_seal=True)
    assert report == build_report(run, payload)
    assert report["order_events"][0] is report["ledger"]["order_events"][0]
    report["order_events"][0]["state"] = "changed"
    report["order_events"][1]["details"]["nested"].clear()
    report["equity_curve"][0]["equity"] = "0"
    assert events == [{"state": "OPEN", "ordinal": 1}, {"details": {"nested": ["original"]}}]
    assert curve[0]["equity"] == "1000"
