"""The cost-sensitivity matrix of a run, read from its own record or from an older report (#935).

New runs publish their result first. Their report holds ``REF`` in place of the matrix, so
the report hash does not depend on when, or whether, the matrix arrives. The matrix itself
lives in ``backtest_cost_sensitivity``, keyed by run and bound to that report hash. Reports
written before keep the matrix inline and are read exactly as before.
"""
from __future__ import annotations

import json
from typing import Any, Mapping

from .errors import BacktestError
from .identity import sha256_hex

MATRIX_SCHEMA = "candlescope.cost-sensitivity/1"
RECORD_SCHEMA = "candlescope.cost-sensitivity-record/1"
REF = {"schemaVersion": "candlescope.cost-sensitivity-ref/1", "record": RECORD_SCHEMA}
_RECORD_STATES = {"COMPUTING", "READY", "FAILED", "INTERRUPTED"}


def is_ref(section: object) -> bool:
    return section == REF


def matrix_digest(matrix: Mapping[str, Any]) -> str:
    return "sha256:" + sha256_hex({key: value for key, value in matrix.items() if key != "matrix_hash"})


def view_from_row(run_id: str, row: Mapping[str, Any], report_hash: str | None) -> dict[str, Any]:
    """The stored record, verified against its own hash and the stored report."""
    state = row["state"]
    if report_hash is None or row["report_hash"] != report_hash or state not in _RECORD_STATES:
        raise BacktestError("REPORT_CORRUPT", "cost sensitivity record does not match the stored report")
    matrix = None
    if state == "READY":
        try:
            matrix = json.loads(row["matrix_json"])
            digest = matrix_digest(matrix)
        except (TypeError, ValueError, AttributeError) as exc:
            raise BacktestError("REPORT_CORRUPT", "cost sensitivity matrix is unreadable") from exc
        if digest != row["matrix_hash"] or matrix.get("matrix_hash") != digest:
            raise BacktestError("REPORT_CORRUPT", "cost sensitivity matrix hash mismatch")
    error = None
    if state in {"FAILED", "INTERRUPTED"}:
        error = {"code": row["failure_code"], "message": row["failure_message"]}
    return _view(run_id, report_hash, state, "RECORD", matrix, error)


def view_from_report(run_id: str, report_hash: str, section: object) -> dict[str, Any]:
    """The same view for a report with no record: older reports, SKIP and runs with no matrix."""
    if is_ref(section):
        raise BacktestError("REPORT_CORRUPT", "cost sensitivity record is missing")
    if isinstance(section, Mapping) and section.get("status") == "SKIPPED_BY_REQUEST":
        return _view(run_id, report_hash, "SKIPPED", "REPORT", None, None)
    if isinstance(section, Mapping) and section.get("schemaVersion") == MATRIX_SCHEMA:
        return _view(run_id, report_hash, "READY", "REPORT", dict(section), None)
    return _view(run_id, report_hash, "NOT_APPLICABLE", "REPORT", None, None)


def _view(run_id, report_hash, state, storage, matrix, error):
    return {
        "schemaVersion": RECORD_SCHEMA,
        "runId": run_id,
        "reportHash": report_hash,
        "state": state,
        "storage": storage,
        "matrix": matrix,
        "matrixHash": None if matrix is None else matrix.get("matrix_hash"),
        "error": error,
    }
