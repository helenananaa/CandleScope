"""Versioned report storage; the public report and its digest stay unchanged."""
import hashlib
import json
import sqlite3

from .errors import BacktestError
from .identity import canonical_json, sha256_hex
from .strategy.qualified_json import try_report_part

STORAGE = "backtest.report-parts/1"
SECTIONS = ("fills", "orders", "trades", "rejected_orders", "order_events", "equity_curve", "ledger.order_events")


def at(report, path):
    current = report
    for key in path.split("."):
        if not isinstance(current, dict) or key not in current:
            return None
        current = current[key]
    return current


def assign(report, path, value):
    keys = path.split(".")
    current = report
    for key in keys[:-1]:
        current[key] = dict(current[key])
        current = current[key]
    current[keys[-1]] = value


def _parts(report, part_limit, total_limit, *, inline_possible=False):
    head, sections, chunks = dict(report), {}, {}
    total = part_count = 0

    def chunk(rows, refs):
        nonlocal total, part_count
        raw = canonical_json(rows)
        encoded = raw.encode("utf-8")
        size = len(encoded)
        if size > part_limit:
            if len(rows) < 2:
                raise BacktestError("BUDGET_EXCEEDED", "one report row exceeds the part byte limit")
            middle = len(rows) // 2
            chunk(rows[:middle], refs)
            chunk(rows[middle:], refs)
            return
        total += size
        part_count += 1
        # Joined arrays save a byte at each boundary. Defer the exact storage
        # check while a legal inline report could still fit.
        if total > total_limit + (part_count if inline_possible else 0):
            raise BacktestError("BUDGET_EXCEEDED", "report exceeds configured storage byte limit")
        digest = "sha256:" + hashlib.sha256(encoded).hexdigest()
        chunks[digest] = raw
        refs.append({"hash": digest, "count": len(rows)})

    for name in SECTIONS:
        rows = at(report, name)
        if not isinstance(rows, list) or not rows:
            continue
        refs = []
        for start in range(0, len(rows), 256):
            chunk(rows[start:start+256], refs)
        sections[name] = refs
        assign(head, name, [])
    return head, sections, chunks, total


def _manifest(head, sections, chunks, total, *, part_limit, total_limit):
    if total > total_limit:
        raise BacktestError("BUDGET_EXCEEDED", "report exceeds configured storage byte limit")
    manifest = {"storageSchema": STORAGE, "report": head, "sections": sections}
    manifest["manifestHash"] = "sha256:" + sha256_hex(manifest)
    raw = canonical_json(manifest)
    size = len(raw.encode("utf-8"))
    if size > part_limit or total + size > total_limit:
        raise BacktestError("BUDGET_EXCEEDED", "report summary exceeds configured byte limit")
    return raw, chunks


def encode_storage(report, *, part_limit, total_limit):
    parts = _parts(report, part_limit, total_limit)
    return _manifest(*parts, part_limit=part_limit, total_limit=total_limit)


def _canonical_pieces(head, sections, part, *, ledger=False):
    """Splice only the known list fields, preserving canonical JSON order."""
    yield "{"
    for i, key in enumerate(sorted(head)):
        if i:
            yield ","
        yield canonical_json(key)
        yield ":"
        if not ledger and key == "ledger" and "ledger.order_events" in sections:
            yield from _canonical_pieces(head[key], sections, part, ledger=True)
            continue
        name = "ledger." + key if ledger else key
        if name not in sections or (not ledger and "." in key):
            yield canonical_json(head[key])
            continue
        yield "["
        for j, ref in enumerate(sections[name]):
            if j:
                yield ","
            yield part(name, ref)[1:-1]
        yield "]"
    yield "}"


def _parts_digest(head, sections, part):
    from .reports import report_hash_payload

    digest = hashlib.sha256()
    for piece in _canonical_pieces(report_hash_payload(head), sections, part):
        digest.update(piece.encode("utf-8"))
    return "sha256:" + digest.hexdigest()


def seal_for_storage(report, *, part_limit, total_limit, chunked):
    """Seal a detached draft and return its existing inline or v1 storage format."""
    from .reports import _report_digest

    # Small reports need no manifest, per-part hashes or Python key traversal.
    if not chunked or not any(
        isinstance(rows := at(report, key), list) and len(rows) >= 4096 for key in SECTIONS
    ):
        report["hashes"]["report"] = _report_digest(report)
        raw = canonical_json(report)
        if len(raw.encode("utf-8")) <= part_limit:
            return raw, None
        if not chunked:
            raise BacktestError("BUDGET_EXCEEDED", "backtest report exceeds frozen byte ceiling")
        return encode_storage(report, part_limit=part_limit, total_limit=total_limit)

    parts = _parts(report, part_limit, total_limit, inline_possible=True)
    head, sections, chunks, total = parts

    def part(_name, ref):
        return chunks[ref["hash"]]

    # head and report share the owned hashes dictionary, never the caller's.
    report["hashes"]["report"] = _parts_digest(head, sections, part)
    # Replacing [] with k encoded arrays adds sum(bytes) - (k-1) - 2 bytes.
    extra = total - sum(len(refs) + 1 for refs in sections.values())
    if extra <= part_limit and len(canonical_json(head).encode("utf-8")) + extra <= part_limit:
        return "".join(_canonical_pieces(head, sections, part)), None
    return _manifest(*parts, part_limit=part_limit, total_limit=total_limit)


def manifest_from(row):
    value = json.loads(row["report_json"])
    if "storageSchema" not in value:
        return None, value
    if value["storageSchema"] != STORAGE:
        raise ValueError("unsupported report storage")
    digest = value.pop("manifestHash", None)
    if digest != "sha256:" + sha256_hex(value):
        raise ValueError("report manifest hash mismatch")
    if value["report"]["hashes"]["report"] != row["report_hash"]:
        raise ValueError("report identity hash mismatch")
    if value["report"]["runId"] != row["run_id"]:
        raise ValueError("report run identity mismatch")
    for name, refs in value["sections"].items():
        if name not in SECTIONS or at(value["report"], name) != [] or type(refs) is not list:
            raise ValueError("invalid report section")
        for ref in refs:
            if type(ref["count"]) is not int or not 1 <= ref["count"] <= 256 or type(ref["hash"]) is not str:
                raise ValueError("invalid report part reference")
    return value, value["report"]


def _part_text(connection, run_id, ref):
    stored = connection.execute("SELECT payload_json FROM backtest_report_parts WHERE run_id=? AND part_hash=?",
                                (run_id, ref["hash"])).fetchone()
    if stored is None or "sha256:" + sha256_hex(stored[0]) != ref["hash"]:
        raise ValueError("report part missing or corrupt")
    return stored[0]


def _checked_rows(rows, ref):
    if type(rows) is not list or len(rows) != ref["count"]:
        raise ValueError("report part length mismatch")
    return rows


def load_part(connection, run_id, ref):
    return _checked_rows(json.loads(_part_text(connection, run_id, ref)), ref)


def _expand_verified(connection, run_id, head, sections):
    # Each part is hashed at rest, decoded and included in canonical field
    # order. Only a single part needs temporary encoded storage at a time.
    expanded = {name: [] for name in sections}

    def part(name, ref):
        text = _part_text(connection, run_id, ref)
        rows = try_report_part(text)
        if rows is None:
            rows = json.loads(text)
            text = canonical_json(rows)
        expanded[name].extend(_checked_rows(rows, ref))
        return text

    if _parts_digest(head, sections, part) != head["hashes"]["report"]:
        raise ValueError("expanded report hash mismatch")
    for name, rows in expanded.items():
        assign(head, name, rows)


def read_report(row, connection, *, view="full", section=None, offset=0, limit=100):
    try:
        manifest, report = manifest_from(row)
        sections = manifest["sections"] if manifest else {}
        if view in ("full", "decoded"):
            if manifest is None:
                return report if view == "decoded" else row
            _expand_verified(connection, row["run_id"], report, sections)
            if view == "decoded":
                return report
            return {**row, "report_json": canonical_json(report)}
        if manifest is None:
            from .reports import verify_report_hash
            if not verify_report_hash(report) or report["hashes"]["report"] != row["report_hash"]:
                raise ValueError("inline report hash mismatch")
        counts = {name: sum(ref["count"] for ref in sections[name]) if name in sections
                  else len(at(report, name) or []) for name in SECTIONS}
        if view == "summary":
            head = dict(report)
            for name in SECTIONS:
                if at(head, name) is not None:
                    assign(head, name, [])
            return {"schemaVersion": "backtest.report-summary/1", "runId": row["run_id"],
                    "reportHash": row["report_hash"], "summary": head, "detailCounts": counts}
        if section not in SECTIONS or type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 500:
            raise BacktestError("SCHEMA_UNKNOWN_FIELD", "invalid report page request")
        rows, cursor = [], 0
        if section in sections:
            for ref in sections[section]:
                end = cursor + ref["count"]
                if end > offset and cursor < offset + limit:
                    part = load_part(connection, row["run_id"], ref)
                    rows.extend(part[max(0, offset-cursor):min(len(part), offset+limit-cursor)])
                cursor = end
                if cursor >= offset+limit:
                    break
        else:
            rows = (at(report, section) or [])[offset:offset+limit]
        return {"schemaVersion": "backtest.report-page/1", "runId": row["run_id"], "reportHash": row["report_hash"],
                "section": section, "offset": offset, "total": counts[section], "rows": rows,
                "nextOffset": offset+len(rows) if offset+len(rows) < counts[section] else None}
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise BacktestError("REPORT_CORRUPT", str(exc)) from exc


def publish_parts(connection, run_id, chunks):
    connection.execute("DELETE FROM backtest_report_parts WHERE run_id=?", (run_id,))
    for digest, raw in (chunks or {}).items():
        if "sha256:" + sha256_hex(raw) != digest:
            raise ValueError("report part hash mismatch")
        connection.execute("INSERT INTO backtest_report_parts VALUES (?, ?, ?)", (run_id, digest, raw))


def materialize_reports(connection):
    for row in connection.execute("SELECT * FROM backtest_reports").fetchall():
        full = read_report(dict(row), connection)
        connection.execute("UPDATE backtest_reports SET report_json=? WHERE run_id=?", (full["report_json"], full["run_id"]))
    connection.execute("DROP TABLE backtest_report_parts")


def rollback_reports(database):
    connection = sqlite3.connect(database)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("BEGIN IMMEDIATE")
        if connection.execute("SELECT schema_version FROM backtest_schema_meta").fetchone()[0] != 9:
            raise RuntimeError("report rollback requires schema version 9")
        materialize_reports(connection)
        connection.execute("UPDATE backtest_schema_meta SET schema_version=8")
        connection.commit()
        return {"schemaVersion": 8, "reportsMaterialized": True}
    except BaseException:
        connection.rollback()
        raise
    finally:
        connection.close()
