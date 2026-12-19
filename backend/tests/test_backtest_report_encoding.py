"""A large result must publish exactly the legacy canonical bytes and digests."""

import json
from decimal import Decimal

import pytest

from app.backtest import report_storage as storage
from app.backtest.errors import BacktestError
from app.backtest.identity import canonical_json
from app.backtest.reports import seal_report, verify_report_hash
from tests.test_backtest_policy_optimization import ready_repo


def draft(size=4097):
    repeated = [{"text": "中文 \U0001f4c8 []{} \"\\\n", "nested": [Decimal("2.30"), None, False]}] * size
    return {
        "runId": "r",
        "schemaVersion": "candlescope.backtest-report/2",
        "hashes": {"report": None, "fill": "x"},
        "fills": repeated,
        "orders": [{"seq": n, "number": 0.00005} for n in range(258)],
        "trades": [],
        "order_events": repeated[:259],
        "ledger": {"account": {"currency": "USD"}, "order_events": repeated[:259]},
        "ledger.order_events": ["distinct top-level field"],
        "equity_curve": [{"equity": "1.2000000001"}],
    }


def test_parts_are_encoded_once_and_digest_matches_independent_full_seal(monkeypatch):
    report = draft()
    reference = seal_report(report)
    expected = storage.encode_storage(reference, part_limit=16384, total_limit=2_000_000)
    full, encoded = storage.canonical_json, storage.canonical_encoded
    calls = []

    def check(value):
        if isinstance(value, dict):
            assert len(value.get("fills", ())) < 4096
        if isinstance(value, list):
            assert len(value) <= 256
            calls.append(len(value))

    def bounded(value):
        check(value)
        return full(value)

    def bounded_encoded(value):
        check(value)
        return encoded(value)

    monkeypatch.setattr(storage, "canonical_json", bounded)
    monkeypatch.setattr(storage, "canonical_encoded", bounded_encoded)
    actual = storage.seal_for_storage(report, part_limit=16384, total_limit=2_000_000, chunked=True)
    assert actual == expected
    assert calls.count(256) == 19
    assert report == reference and verify_report_hash(report)
    assert json.loads(actual[0])["report"]["ledger"]["order_events"] == []


@pytest.mark.parametrize("size", [4095, 4096, 4097])
def test_inline_limit_includes_escaped_bytes_and_final_digest(size):
    report = draft(size)
    reference = seal_report(report)
    raw = canonical_json(reference)
    limit = len(raw.encode("utf-8"))
    assert storage.seal_for_storage(report, part_limit=limit, total_limit=limit, chunked=True) == (raw, None)
    assert storage.seal_for_storage(report, part_limit=limit - 1, total_limit=limit * 2, chunked=True) == (
        storage.encode_storage(reference, part_limit=limit - 1, total_limit=limit * 2)
    )
    with pytest.raises(BacktestError, match="frozen byte ceiling"):
        storage.seal_for_storage(report, part_limit=limit - 1, total_limit=limit * 2, chunked=False)


def test_duplicate_chunks_count_against_the_total_and_full_reads_still_validate(tmp_path):
    report = draft()
    raw, chunks = storage.seal_for_storage(report, part_limit=16384, total_limit=2_000_000, chunked=True)
    manifest = json.loads(raw)
    refs = [ref for group in manifest["sections"].values() for ref in group]
    assert len(refs) > len(chunks)
    exact = len(raw.encode()) + sum(len(chunks[ref["hash"]].encode()) for ref in refs)
    assert storage.seal_for_storage(report, part_limit=16384, total_limit=exact, chunked=True) == (raw, chunks)
    with pytest.raises(BacktestError, match="summary exceeds"):
        storage.seal_for_storage(report, part_limit=16384, total_limit=exact - 1, chunked=True)
    with pytest.raises(BacktestError, match="storage byte limit"):
        storage.seal_for_storage(report, part_limit=16384, total_limit=20000, chunked=True)
    repo = ready_repo(tmp_path)
    try:
        repo.finalize_run(
            run_id="r", expected_generation=1, report_schema=report["schemaVersion"],
            report_json=raw, report_chunks=chunks, report_hash=report["hashes"]["report"],
            generated_at_ms=1, updated_at_ms=1, audit_action="complete", audit_actor="host",
            audit_details_json="{}",
        )
        decoded = repo.get_report_view("r", view="decoded")
        assert verify_report_hash(decoded)
        assert decoded == json.loads(repo.get_report("r")["report_json"]) == json.loads(canonical_json(report))
        repo.connection.execute("UPDATE backtest_report_parts SET payload_json='[]'")
        repo.connection.commit()
        with pytest.raises(BacktestError, match="REPORT_CORRUPT"):
            repo.get_report_view("r", view="decoded")
    finally:
        repo.close()


@pytest.mark.parametrize("accelerated", [False, True])
def test_verified_parts_reconstruct_exact_canonical_values(tmp_path, monkeypatch, accelerated):
    import sqlite3

    from app.backtest.identity import sha256_hex
    from app.backtest.strategy import qualified_json

    if not accelerated:
        monkeypatch.setattr(qualified_json, "_ENABLED", False)
    # The fast reader must never round an integer, normalize floats
    # differently, or change the canonical escaping of a report field.
    rows = [{"i": i, "side": "LONG", "fees": "0.0200"} for i in range(515)]
    rows[256] = {"i": 2**120 + 17, "note": "中文\u007f", "v": 0.00001}
    rows[513] = {"i": -(2**95 + 1), "note": "📊"}
    report = seal_report({
        "runId": "z", "hashes": {"report": None}, "fills": rows,
        "order_events": rows, "ledger": {"order_events": rows},
    })
    raw, chunks = storage.encode_storage(report, part_limit=24_576, total_limit=2_000_000)
    record = {"report_hash": report["hashes"]["report"], "run_id": "z", "report_json": raw}
    conn = sqlite3.connect(tmp_path / "report.db")
    try:
        conn.execute("CREATE TABLE backtest_report_parts(run_id TEXT, part_hash TEXT, payload_json TEXT)")
        storage.publish_parts(conn, "z", chunks)
        initial = storage.read_report(record, conn, view="decoded")
        assert initial == report and verify_report_hash(initial)
        assert type(initial["fills"][256]["i"]) is int
        initial["order_events"][0]["i"] = "changed"
        assert initial["ledger"]["order_events"][0]["i"] == 0
        assert storage.read_report(record, conn)["report_json"] == canonical_json(report)
        assert storage.read_report(record, conn, view="details", section="fills",
                                   offset=255, limit=3)["rows"] == rows[255:258]

        # Old noncanonical part whitespace can still describe the same
        # canonical report. Re-sealing metadata cannot hide changed values.
        manifest = json.loads(raw)
        ref = manifest["sections"]["fills"][0]

        def replace_part(value):
            digest = "sha256:" + sha256_hex(value)
            conn.execute("INSERT INTO backtest_report_parts VALUES(?,?,?)", ("z", digest, value))
            ref["hash"] = digest
            manifest.pop("manifestHash")
            manifest["manifestHash"] = "sha256:" + sha256_hex(manifest)
            record["report_json"] = canonical_json(manifest)

        replace_part(json.dumps(rows[:256], indent=1))
        assert storage.read_report(record, conn, view="decoded") == report
        replace_part(canonical_json([{"i": 0}] + rows[1:256]))
        with pytest.raises(BacktestError, match="expanded report hash mismatch"):
            storage.read_report(record, conn, view="decoded")
        replace_part(canonical_json(rows[:255]))
        with pytest.raises(BacktestError, match="report part length mismatch"):
            storage.read_report(record, conn, view="decoded")
    finally:
        conn.close()


def test_large_read_hashes_only_one_part_at_a_time(tmp_path, monkeypatch):
    import sqlite3

    from app.backtest import reports

    report = seal_report(draft())
    raw, chunks = storage.encode_storage(report, part_limit=16384, total_limit=2_000_000)
    record = {"report_hash": report["hashes"]["report"], "run_id": "r", "report_json": raw}
    seen = []

    def record_hash(value):
        seen.append(len(value["fills"]))
        return original(value)

    original = reports.report_hash_payload
    monkeypatch.setattr(reports, "report_hash_payload", record_hash)
    conn = sqlite3.connect(tmp_path / "read.db")
    try:
        conn.execute("CREATE TABLE backtest_report_parts(run_id TEXT, part_hash TEXT, payload_json TEXT)")
        storage.publish_parts(conn, "r", chunks)
        assert storage.read_report(record, conn, view="decoded") == json.loads(canonical_json(report))
        assert seen == [0]
    finally:
        conn.close()


@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("rows", [0, 1, 512, 513, 1025])
def test_chart_and_report_encoding_preserve_hash_and_http_bytes(monkeypatch, enabled, rows):
    from fastapi.responses import JSONResponse

    from app.backtest.identity import sha256_hex
    from app.backtest.result_encoding import chart_digest, result_body
    from app.backtest.strategy import qualified_json

    if not enabled:
        monkeypatch.setattr(qualified_json, "_ENABLED", False)
    chart = {
        "run_id": "r",
        "bars": [{"time": n, "low": 1e-7, "open": -0.0, "volume": 1.205} for n in range(rows)],
        "fills": [{"z": None, "a": "1.2300", "id": i, "executed": True} for i in range(rows)],
        "rejected_orders": [],
        "equity_curve": [{"equity": "12000.0000000", "note": "\n\"📊\u007f"}],
        "symbol": "交易",
        "truncated": False,
    }
    if rows > 512:
        chart["fills"][512]["id"] = 2**93 + 15
    assert chart_digest(chart) == "sha256:" + sha256_hex(canonical_json(chart))
    chart["chart_hash"] = chart_digest(chart)
    assert result_body(chart) == JSONResponse(chart).body
    # Sorted keys for the digest must not reorder any wire object.
    assert list(json.loads(result_body(chart))) == list(chart)
    report = json.loads(canonical_json(draft(rows)))
    assert result_body(report) == JSONResponse(report).body
