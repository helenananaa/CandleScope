from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
from functools import wraps
from pathlib import Path
from typing import Any, Callable, TypeVar, cast

from app.core.committed_updates import committed_updates_for

from .schema import apply_schema
from .run_updates import run_updates_for

F = TypeVar("F", bound=Callable[..., Any])

_INTERRUPT_COST_SENSITIVITY = (
    "UPDATE backtest_cost_sensitivity SET state = 'INTERRUPTED', failure_code = 'WORKER_INTERRUPTED', "
    "failure_message = 'the worker stopped before the cost sensitivity matrix was stored', updated_at_ms = ? "
    "WHERE run_id = ? AND state = 'COMPUTING'"
)
# Appended to a matrix record update: a NULL generation means any.
_AT_GENERATION = (
    " AND (? IS NULL OR EXISTS (SELECT 1 FROM backtest_runs AS runs"
    " WHERE runs.run_id = backtest_cost_sensitivity.run_id AND runs.generation = ?))"
)


def _locked(method: F) -> F:
    @wraps(method)
    def wrapped(self: BacktestRepository, *args: Any, **kwargs: Any) -> Any:
        with self._lock:
            for attempt in range(8):
                try:
                    return method(self, *args, **kwargs)
                except sqlite3.OperationalError as exc:
                    if "locked" not in str(exc).lower() or attempt == 7:
                        raise
                    if self._connection is not None:
                        self._connection.rollback()
                    time.sleep(0.01 * (attempt + 1))
            raise AssertionError("unreachable SQLite retry loop")

    return cast(F, wrapped)


def _study_change(method: F) -> F:
    """Wake a study's watchers after the method commits (ADR-BACKTEST-015 P5c3).

    The first argument names the study: its id, a fold or trial id under it
    (``st_x:fold:1:candidate:2``), or a row carrying ``study_id``. A wakeup carries no
    data and may be spurious; watchers read the committed study.
    """
    @wraps(method)
    def wrapped(self: BacktestRepository, key: Any, *args: Any, **kwargs: Any) -> Any:
        result = method(self, key, *args, **kwargs)
        self.study_updates.notify(str(key["study_id"]) if isinstance(key, dict) else str(key).split(":fold:", 1)[0])
        return result

    return cast(F, wrapped)


class BacktestRepository:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._connection: sqlite3.Connection | None = None
        self._lock = threading.RLock()
        self.run_updates = run_updates_for(self.path)
        # Study changes, written by the worker's reconcile loop, wake robustness experiment streams.
        self.study_updates = committed_updates_for(self.path, "backtest-studies")

    @_locked
    def open(self, *, now_ms: int) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.path, check_same_thread=False)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA busy_timeout=5000")
        connection.execute("PRAGMA foreign_keys=ON")
        apply_schema(connection, now_ms=now_ms)
        connection.commit()
        self._connection = connection

    @_locked
    def close(self) -> None:
        if self._connection is not None:
            self._connection.close()
            self._connection = None

    @property
    def connection(self) -> sqlite3.Connection:
        if self._connection is None:
            raise RuntimeError("backtest repository is not open")
        return self._connection

    @_locked
    def get_run_by_id(self, run_id: str) -> dict[str, Any] | None:
        row = self.connection.execute(
            "SELECT * FROM backtest_runs WHERE run_id = ?",
            (run_id,),
        ).fetchone()
        return dict(row) if row is not None else None

    @_locked
    def get_run_strategy_reference(self, run_id: str) -> dict[str, Any] | None:
        row = self.connection.execute(
            "SELECT run_id,state,strategy_revision_id,config_json,config_hash "
            "FROM backtest_runs WHERE run_id = ?", (run_id,),
        ).fetchone()
        return dict(row) if row is not None else None

    @_locked
    def get_run_by_idempotency(self, key: str) -> dict[str, Any] | None:
        row = self.connection.execute(
            "SELECT * FROM backtest_runs WHERE idempotency_key = ?",
            (key,),
        ).fetchone()
        return dict(row) if row is not None else None

    @_locked
    def list_runs(self) -> list[dict[str, Any]]:
        rows = self.connection.execute(
            "SELECT * FROM backtest_runs ORDER BY created_at_ms DESC"
        ).fetchall()
        return [dict(row) for row in rows]

    @_locked
    def insert_research_launch_context(self, payload: dict[str, Any]) -> None:
        self.connection.execute(
            """
            INSERT INTO backtest_research_launch_contexts(
                context_id, schema_version, payload_json, payload_hash, created_at_ms
            ) VALUES (
                :context_id, :schema_version, :payload_json, :payload_hash, :created_at_ms
            )
            """,
            payload,
        )
        self.connection.commit()

    @_locked
    def get_research_launch_context(self, context_id: str) -> dict[str, Any] | None:
        row = self.connection.execute(
            "SELECT * FROM backtest_research_launch_contexts WHERE context_id = ?",
            (context_id,),
        ).fetchone()
        return dict(row) if row is not None else None

    # -- strategy experiments (ADR-BACKTEST-015 P5b) -----------------------------

    @_locked
    def insert_strategy_experiment(self, row: dict[str, Any], members: list[dict[str, Any]],
                                   study_id: str | None = None) -> None:
        try:
            self.connection.execute(
                "INSERT INTO backtest_strategy_experiments(experiment_id, idempotency_key, request_hash, name, kind, "
                "strategy_json, cancelled_at_ms, created_at_ms, updated_at_ms) VALUES (:experiment_id, :idempotency_key, "
                ":request_hash, :name, :kind, :strategy_json, NULL, :created_at_ms, :created_at_ms)", row)
            self.connection.executemany(
                "INSERT INTO backtest_strategy_experiment_members(experiment_id, ordinal, input_json, kind, request_json) "
                "VALUES (:experiment_id, :ordinal, :input_json, :kind, :request_json)", members)
            if study_id is not None:
                self.connection.execute(
                    "INSERT INTO backtest_strategy_experiment_studies(experiment_id, study_id) VALUES (?, ?)",
                    (row["experiment_id"], study_id))
            self.connection.commit()
        except BaseException:
            self.connection.rollback()
            raise

    @_locked
    def strategy_experiment_for_study(self, study_id: str) -> str | None:
        row = self.connection.execute(
            "SELECT experiment_id FROM backtest_strategy_experiment_studies WHERE study_id = ?", (study_id,)).fetchone()
        return None if row is None else str(row[0])

    @_locked
    def strategy_experiment_by_key(self, idempotency_key: str) -> dict[str, Any] | None:
        row = self.connection.execute(
            "SELECT experiment_id, request_hash FROM backtest_strategy_experiments WHERE idempotency_key = ?",
            (idempotency_key,)).fetchone()
        return dict(row) if row is not None else None

    @_locked
    def get_strategy_experiment(self, experiment_id: str) -> tuple[dict[str, Any], list[dict[str, Any]]] | None:
        row = self.connection.execute(
            "SELECT e.*, s.study_id FROM backtest_strategy_experiments e "
            "LEFT JOIN backtest_strategy_experiment_studies s ON s.experiment_id = e.experiment_id "
            "WHERE e.experiment_id = ?", (experiment_id,)).fetchone()
        if row is None:
            return None
        members = self.connection.execute(
            "SELECT * FROM backtest_strategy_experiment_members WHERE experiment_id = ? ORDER BY ordinal",
            (experiment_id,)).fetchall()
        return dict(row), [dict(member) for member in members]

    @_locked
    def list_strategy_experiments(self, limit: int) -> list[str]:
        rows = self.connection.execute(
            "SELECT experiment_id FROM backtest_strategy_experiments ORDER BY created_at_ms DESC, experiment_id LIMIT ?",
            (limit,)).fetchall()
        return [str(row[0]) for row in rows]

    @_locked
    def set_strategy_experiment_member(self, experiment_id: str, ordinal: int, *, attempt: int,
                                       preparation_id: str | None, run_id: str | None, error_json: str | None,
                                       now_ms: int) -> None:
        self.connection.execute(
            "UPDATE backtest_strategy_experiment_members SET attempt = ?, preparation_id = ?, run_id = ?, error_json = ? "
            "WHERE experiment_id = ? AND ordinal = ?", (attempt, preparation_id, run_id, error_json, experiment_id, ordinal))
        self.connection.execute("UPDATE backtest_strategy_experiments SET updated_at_ms = ? WHERE experiment_id = ?",
                                (now_ms, experiment_id))
        self.connection.commit()

    @_locked
    def cancel_strategy_experiment(self, experiment_id: str, now_ms: int) -> None:
        self.connection.execute(
            "UPDATE backtest_strategy_experiments SET cancelled_at_ms = COALESCE(cancelled_at_ms, ?), updated_at_ms = ? "
            "WHERE experiment_id = ?", (now_ms, now_ms, experiment_id))
        self.connection.commit()

    # -- strategy references (ADR-BACKTEST-015 P3c) -----------------------------

    @_locked
    def get_strategy_reference(self, kind: str, key: str) -> dict[str, Any] | None:
        row = self.connection.execute(
            "SELECT ref_key, value_json, updated_at_ms FROM backtest_strategy_references WHERE kind = ? AND ref_key = ?",
            (kind, key)).fetchone()
        return dict(row) if row is not None else None

    @_locked
    def list_strategy_references(self, kind: str, prefix: str, limit: int) -> list[dict[str, Any]]:
        rows = self.connection.execute(
            "SELECT ref_key, value_json, updated_at_ms FROM backtest_strategy_references "
            "WHERE kind = ? AND substr(ref_key, 1, ?) = ? ORDER BY updated_at_ms DESC, ref_key LIMIT ?",
            (kind, len(prefix), prefix, limit)).fetchall()
        return [dict(row) for row in rows]

    @_locked
    def put_strategy_references(self, kind: str, entries: list[tuple[str, str]], *, now_ms: int, capacity: int,
                                prune: bool, keep_existing: bool) -> list[str]:
        """One transaction. ``keep_existing`` (an import) never overwrites; at ``capacity`` a
        pruned kind drops its oldest entries and any other kind refuses."""
        from .errors import BacktestError

        written = []
        try:
            for key, value in entries:
                exists = self.connection.execute(
                    "SELECT 1 FROM backtest_strategy_references WHERE kind = ? AND ref_key = ?", (kind, key)).fetchone()
                if exists and keep_existing:
                    continue
                if not exists:
                    count = int(self.connection.execute(
                        "SELECT COUNT(*) FROM backtest_strategy_references WHERE kind = ?", (kind,)).fetchone()[0])
                    if count >= capacity:
                        if not prune:
                            raise BacktestError("REFERENCE_CAPACITY_EXCEEDED", f"the {kind} reference limit is reached")
                        self.connection.execute(
                            "DELETE FROM backtest_strategy_references WHERE kind = ? AND ref_key IN (SELECT ref_key "
                            "FROM backtest_strategy_references WHERE kind = ? ORDER BY updated_at_ms, ref_key LIMIT ?)",
                            (kind, kind, count - capacity + 1))
                self.connection.execute(
                    "INSERT INTO backtest_strategy_references(kind, ref_key, value_json, updated_at_ms) VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(kind, ref_key) DO UPDATE SET value_json = excluded.value_json, "
                    "updated_at_ms = excluded.updated_at_ms", (kind, key, value, now_ms))
                written.append(key)
            self.connection.commit()
        except BaseException:
            self.connection.rollback()
            raise
        return written

    @_locked
    def delete_strategy_reference(self, kind: str, key: str) -> bool:
        cursor = self.connection.execute(
            "DELETE FROM backtest_strategy_references WHERE kind = ? AND ref_key = ?", (kind, key))
        self.connection.commit()
        return cursor.rowcount == 1

    @_locked
    def delete_pending_continuous_reference(self, scope: str, archive: str, request_key: str) -> int:
        # Match and delete in one statement so a newer selection or committed run survives.
        cursor = self.connection.execute(
            "DELETE FROM backtest_strategy_references WHERE kind = 'continuous-run' "
            "AND ref_key IN (?, ?) AND json_extract(value_json, '$.requestKey') = ? "
            "AND json_type(value_json, '$.runId') = 'null'",
            (scope, archive, request_key))
        self.connection.commit()
        return cursor.rowcount

    # -- strategy versions (ADR-BACKTEST-015 P3b) -------------------------------

    @_locked
    def record_strategy_version(self, version_hash: str, value: dict[str, Any], *, run_id: str | None,
                                family: str | None, now_ms: int) -> str:
        """Store a version once and link a run to it; a run keeps the version it was first linked to."""
        try:
            self.connection.execute(
                "INSERT OR IGNORE INTO backtest_strategy_versions(version_hash, language, source_text, libraries_json, "
                "runtime_json, created_at_ms) VALUES (?, ?, ?, ?, ?, ?)",
                (version_hash, value["language"], value["source"],
                 json.dumps(value["libraries"], sort_keys=True, separators=(",", ":")),
                 json.dumps(value["runtime"], sort_keys=True, separators=(",", ":")), now_ms))
            if run_id is not None:
                self.connection.execute(
                    "INSERT OR IGNORE INTO backtest_strategy_version_runs(run_id, version_hash, family, linked_at_ms) "
                    "VALUES (?, ?, ?, ?)", (run_id, version_hash, family, now_ms))
            self.connection.commit()
        except BaseException:
            self.connection.rollback()
            raise
        if run_id is None:
            return version_hash
        return str(self.connection.execute(
            "SELECT version_hash FROM backtest_strategy_version_runs WHERE run_id = ?", (run_id,)).fetchone()[0])

    @_locked
    def strategy_version_for_run(self, run_id: str) -> str | None:
        row = self.connection.execute(
            "SELECT version_hash FROM backtest_strategy_version_runs WHERE run_id = ?", (run_id,)).fetchone()
        return None if row is None else str(row[0])

    @_locked
    def get_strategy_version(self, version_hash: str) -> dict[str, Any] | None:
        row = self.connection.execute(
            "SELECT * FROM backtest_strategy_versions WHERE version_hash = ?", (version_hash,)).fetchone()
        return dict(row) if row is not None else None

    @_locked
    def strategy_version_runs(self, version_hash: str, limit: int) -> list[dict[str, Any]]:
        rows = self.connection.execute(
            "SELECT run_id, family, linked_at_ms FROM backtest_strategy_version_runs WHERE version_hash = ? "
            "ORDER BY linked_at_ms DESC, run_id LIMIT ?", (version_hash, limit)).fetchall()
        return [dict(row) for row in rows]

    @_locked
    def strategy_version_names(self, version_hash: str) -> list[str]:
        return [str(row[0]) for row in self.connection.execute(
            "SELECT name FROM backtest_strategy_version_names WHERE version_hash = ? ORDER BY name", (version_hash,))]

    @_locked
    def name_strategy_version(self, name: str, version_hash: str, *, now_ms: int) -> None:
        self.connection.execute(
            "INSERT INTO backtest_strategy_version_names(name, version_hash, named_at_ms) VALUES (?, ?, ?) "
            "ON CONFLICT(name) DO UPDATE SET version_hash = excluded.version_hash, named_at_ms = excluded.named_at_ms",
            (name, version_hash, now_ms))
        self.connection.commit()

    @_locked
    def list_strategy_version_names(self) -> list[dict[str, Any]]:
        return [dict(row) for row in self.connection.execute(
            "SELECT name, version_hash, named_at_ms FROM backtest_strategy_version_names ORDER BY name")]

    @_locked
    def delete_strategy_version_name(self, name: str) -> bool:
        cursor = self.connection.execute("DELETE FROM backtest_strategy_version_names WHERE name = ?", (name,))
        self.connection.commit()
        return cursor.rowcount == 1

    # -- strategy drafts (ADR-BACKTEST-015 P3a) ---------------------------------

    @_locked
    def get_strategy_draft(self, draft_id: str) -> dict[str, Any] | None:
        row = self.connection.execute(
            "SELECT * FROM backtest_strategy_drafts WHERE draft_id = ?", (draft_id,)
        ).fetchone()
        return dict(row) if row is not None else None

    @_locked
    def list_strategy_drafts(self, limit: int) -> list[dict[str, Any]]:
        rows = self.connection.execute(
            "SELECT * FROM backtest_strategy_drafts ORDER BY updated_at_ms DESC, draft_id LIMIT ?", (limit,)
        ).fetchall()
        return [dict(row) for row in rows]

    @_locked
    def count_strategy_drafts(self) -> int:
        return int(self.connection.execute("SELECT COUNT(*) FROM backtest_strategy_drafts").fetchone()[0])

    @_locked
    def compare_and_set_strategy_draft(self, record: dict[str, Any], expected_revision: int | None) -> bool:
        """Write ``record`` only if the stored revision is ``expected_revision`` (None: absent)."""
        if expected_revision is None:
            cursor = self.connection.execute(
                "INSERT OR IGNORE INTO backtest_strategy_drafts(draft_id, revision, display_name, language, "
                "source_text, cursor_json, created_at_ms, updated_at_ms) VALUES (:draft_id, :revision, "
                ":display_name, :language, :source_text, :cursor_json, :created_at_ms, :updated_at_ms)", record)
        else:
            cursor = self.connection.execute(
                "UPDATE backtest_strategy_drafts SET revision = :revision, display_name = :display_name, "
                "language = :language, source_text = :source_text, cursor_json = :cursor_json, "
                "updated_at_ms = :updated_at_ms WHERE draft_id = :draft_id AND revision = :expected",
                {**record, "expected": expected_revision})
        self.connection.commit()
        return cursor.rowcount == 1

    @_locked
    def delete_strategy_draft(self, draft_id: str) -> bool:
        cursor = self.connection.execute("DELETE FROM backtest_strategy_drafts WHERE draft_id = ?", (draft_id,))
        self.connection.commit()
        return cursor.rowcount == 1

    @_locked
    def import_strategy_drafts(self, records: list[dict[str, Any]], *, capacity: int) -> dict[str, list[str]]:
        """One transaction: add absent drafts and replace older ones; a newer stored copy is kept."""
        from .errors import BacktestError

        imported, kept = [], []
        try:
            for record in records:
                stored = self.connection.execute(
                    "SELECT revision FROM backtest_strategy_drafts WHERE draft_id = ?", (record["draft_id"],)
                ).fetchone()
                if stored is not None and int(stored[0]) >= int(record["revision"]):
                    kept.append(record["draft_id"])
                    continue
                if stored is None and int(self.connection.execute(
                        "SELECT COUNT(*) FROM backtest_strategy_drafts").fetchone()[0]) >= capacity:
                    raise BacktestError("DRAFT_CAPACITY_EXCEEDED", "the strategy draft limit is reached")
                self.connection.execute(
                    "INSERT OR REPLACE INTO backtest_strategy_drafts(draft_id, revision, display_name, language, "
                    "source_text, cursor_json, created_at_ms, updated_at_ms) VALUES (:draft_id, :revision, "
                    ":display_name, :language, :source_text, :cursor_json, :created_at_ms, :updated_at_ms)", record)
                imported.append(record["draft_id"])
            self.connection.commit()
        except BaseException:
            self.connection.rollback()
            raise
        return {"imported": imported, "kept": kept}

    @_locked
    def insert_strategy_revision(self, payload: dict[str, Any]) -> None:
        stored = {key: value for key, value in payload.items() if key != "diagnostics"}
        columns = ", ".join(stored)
        placeholders = ", ".join(f":{name}" for name in stored)
        self.connection.execute(
            f"INSERT INTO backtest_strategy_revisions({columns}) VALUES ({placeholders})",
            stored,
        )
        self.connection.commit()

    @_locked
    def get_or_insert_strategy_revision(
        self, payload: dict[str, Any]
    ) -> tuple[dict[str, Any], bool]:
        """Atomically reuse an active immutable compile identity or insert it."""

        existing = self.connection.execute(
            """
            SELECT * FROM backtest_strategy_revisions
            WHERE language = ? AND source_hash = ? AND dependency_hash = ?
              AND runtime_revision = ? AND archived_at_ms IS NULL
            ORDER BY created_at_ms, revision_id
            LIMIT 1
            """,
            (
                payload["language"],
                payload["source_hash"],
                payload["dependency_hash"],
                payload["runtime_revision"],
            ),
        ).fetchone()
        if existing is not None:
            return dict(existing), False
        stored = {key: value for key, value in payload.items() if key != "diagnostics"}
        columns = ", ".join(stored)
        placeholders = ", ".join(f":{name}" for name in stored)
        self.connection.execute(
            f"INSERT INTO backtest_strategy_revisions({columns}) VALUES ({placeholders})",
            stored,
        )
        self.connection.commit()
        return dict(stored), True

    @_locked
    def get_strategy_revision(self, revision_id: str) -> dict[str, Any] | None:
        row = self.connection.execute(
            "SELECT * FROM backtest_strategy_revisions WHERE revision_id = ?",
            (revision_id,),
        ).fetchone()
        return dict(row) if row is not None else None

    @_locked
    def list_strategy_revisions(
        self, *, include_archived: bool = False
    ) -> list[dict[str, Any]]:
        where = "" if include_archived else " WHERE archived_at_ms IS NULL"
        rows = self.connection.execute(
            "SELECT * FROM backtest_strategy_revisions"
            + where
            + " ORDER BY created_at_ms DESC"
        ).fetchall()
        return [dict(row) for row in rows]

    @_locked
    def archive_strategy_revision(self, revision_id: str, archived_at_ms: int) -> bool:
        cursor = self.connection.execute(
            "UPDATE backtest_strategy_revisions SET archived_at_ms = ? WHERE revision_id = ? AND archived_at_ms IS NULL",
            (archived_at_ms, revision_id),
        )
        self.connection.commit()
        return cursor.rowcount == 1

    @_locked
    def insert_strategy_bundle(self, payload: dict[str, Any]) -> None:
        columns = ", ".join(payload)
        placeholders = ", ".join(f":{name}" for name in payload)
        self.connection.execute(
            f"INSERT INTO backtest_strategy_bundles({columns}) VALUES ({placeholders})",
            payload,
        )
        self.connection.commit()

    def _located_bundle(self, row: sqlite3.Row | None) -> dict[str, Any] | None:
        """A frozen bundle lives in this database's folder, wherever that folder is now.

        ``store_path`` records an absolute path. After the data folder moves it
        would name a missing directory, and after a copy the original profile's
        bundle. A bundle kept in the standard layout is read from this folder.
        """
        if row is None:
            return None
        bundle = dict(row)
        recorded = Path(str(bundle["store_path"]))
        if recorded.name == bundle["bundle_id"] and recorded.parent.name == "python-strategy-bundles":
            current = self.path.parent / "python-strategy-bundles" / str(bundle["bundle_id"])
            if recorded != current:
                bundle["store_path"] = str(current)
        return bundle

    @_locked
    def get_strategy_bundle(self, bundle_id: str) -> dict[str, Any] | None:
        row = self.connection.execute(
            "SELECT * FROM backtest_strategy_bundles WHERE bundle_id = ?",
            (bundle_id,),
        ).fetchone()
        return self._located_bundle(row)

    @_locked
    def get_strategy_bundle_by_hash(self, bundle_hash: str) -> dict[str, Any] | None:
        row = self.connection.execute(
            "SELECT * FROM backtest_strategy_bundles WHERE bundle_hash = ?",
            (bundle_hash,),
        ).fetchone()
        return self._located_bundle(row)

    @_locked
    def count_strategy_bundles(self) -> int:
        row = self.connection.execute(
            "SELECT COUNT(*) FROM backtest_strategy_bundles"
        ).fetchone()
        return int(row[0])

    @_locked
    def insert_strategy_smoke(self, payload: dict[str, Any]) -> None:
        columns = ", ".join(payload)
        placeholders = ", ".join(f":{name}" for name in payload)
        self.connection.execute(
            f"INSERT INTO backtest_strategy_smokes({columns}) VALUES ({placeholders}) "
            "ON CONFLICT(receipt_hash) DO NOTHING",
            payload,
        )
        self.connection.commit()

    @_locked
    def latest_strategy_smoke(self, revision_id: str) -> dict[str, Any] | None:
        row = self.connection.execute(
            "SELECT * FROM backtest_strategy_smokes WHERE revision_id = ? AND status = 'PASSED' ORDER BY created_at_ms DESC LIMIT 1",
            (revision_id,),
        ).fetchone()
        return dict(row) if row is not None else None

    @_locked
    def strategy_smoke_for_snapshot(
        self, revision_id: str, dataset_id: str, snapshot_hash: str
    ) -> dict[str, Any] | None:
        row = self.connection.execute(
            "SELECT * FROM backtest_strategy_smokes "
            "WHERE revision_id = ? AND dataset_id = ? AND snapshot_hash = ? "
            "AND status = 'PASSED' ORDER BY created_at_ms DESC LIMIT 1",
            (revision_id, dataset_id, snapshot_hash),
        ).fetchone()
        return dict(row) if row is not None else None

    @_locked
    def list_signal_trace(
        self, run_id: str, *, after: int, limit: int
    ) -> list[dict[str, Any]]:
        rows = self.connection.execute(
            "SELECT ordinal, event_time_ms, payload_json, row_hash FROM backtest_signal_trace WHERE run_id = ? AND ordinal > ? ORDER BY ordinal LIMIT ?",
            (run_id, after, limit),
        ).fetchall()
        return [
            {**dict(row), "payload": json.loads(str(row["payload_json"]))}
            for row in rows
        ]

    @_locked
    def get_reports_for_compare(
        self, left_run_id: str, right_run_id: str
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        self.connection.execute("SAVEPOINT report_compare")
        try:
            rows = [self.get_report(run_id) for run_id in {left_run_id, right_run_id}]
            found = {str(row["run_id"]): json.loads(str(row["report_json"])) for row in rows if row is not None}
            return found.get(left_run_id), found.get(right_run_id)
        finally:
            self.connection.execute("RELEASE report_compare")

    @_locked
    def delete_review_bridge(self, bridge_id: str) -> None:
        self.connection.execute(
            "DELETE FROM backtest_review_bridges WHERE bridge_id = ?", (bridge_id,)
        )
        self.connection.commit()

    @_locked
    def insert_review_bridge(self, payload: dict[str, Any]) -> None:
        columns = ", ".join(payload)
        placeholders = ", ".join(f":{name}" for name in payload)
        self.connection.execute(
            f"INSERT INTO backtest_review_bridges({columns}) VALUES ({placeholders})",
            payload,
        )
        self.connection.commit()

    @_locked
    def bind_review_bridge_training_run(
        self, bridge_id: str, training_run_id: str
    ) -> None:
        cursor = self.connection.execute(
            """
            UPDATE backtest_review_bridges
            SET training_run_id = ?
            WHERE bridge_id = ? AND state = 'BLINDED' AND training_run_id IS NULL
            """,
            (training_run_id, bridge_id),
        )
        if cursor.rowcount != 1:
            self.connection.rollback()
            raise RuntimeError("review bridge TrainingRun binding is immutable")
        self.connection.commit()

    @_locked
    def get_review_bridge(self, bridge_id: str) -> dict[str, Any] | None:
        row = self.connection.execute(
            "SELECT * FROM backtest_review_bridges WHERE bridge_id = ?", (bridge_id,)
        ).fetchone()
        return None if row is None else dict(row)

    @_locked
    def reveal_review_bridge(self, bridge_id: str, reveal_json: str) -> None:
        cursor = self.connection.execute(
            """
            UPDATE backtest_review_bridges
            SET state = 'REVEALED', reveal_json = ?
            WHERE bridge_id = ? AND state = 'BLINDED'
              AND training_run_id IS NOT NULL AND reveal_json IS NULL
            """,
            (reveal_json, bridge_id),
        )
        if cursor.rowcount != 1:
            self.connection.rollback()
            raise RuntimeError(
                "review bridge reveal is one-shot and requires a bound TrainingRun"
            )
        self.connection.commit()

    @_locked
    def insert_run(self, payload: dict[str, Any]) -> bool:
        cursor = self.connection.execute(
            """
            INSERT OR IGNORE INTO backtest_runs(
                run_id, study_id, idempotency_key, state, fidelity_mode,
                source_event_kind, strategy_revision_id, dataset_id, data_epoch,
                snapshot_hash, config_json, config_hash, engine_version,
                generation, failure_code, created_at_ms, updated_at_ms
            ) VALUES (
                :run_id, :study_id, :idempotency_key, :state, :fidelity_mode,
                :source_event_kind, :strategy_revision_id, :dataset_id, :data_epoch,
                :snapshot_hash, :config_json, :config_hash, :engine_version,
                :generation, :failure_code, :created_at_ms, :updated_at_ms
            )
            """,
            payload,
        )
        self.connection.commit()
        if cursor.rowcount == 1:
            self.run_updates.notify_queue()
        return cursor.rowcount == 1

    @_locked
    def insert_run_budgeted(
        self,
        payload: dict[str, Any],
        *,
        max_active: int,
        max_queued: int,
    ) -> str:
        connection = self.connection
        try:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                "SELECT run_id FROM backtest_runs WHERE idempotency_key = ?",
                (payload["idempotency_key"],),
            ).fetchone()
            if existing is not None:
                connection.commit()
                return "EXISTING"
            active = int(
                connection.execute(
                    """
                    SELECT COUNT(*) FROM backtest_runs
                    WHERE state IN ('PREPARING','RUNNING','COMPLETING','PAUSING','CANCELLING')
                    """
                ).fetchone()[0]
            )
            if active >= max_active:
                connection.commit()
                return "ACTIVE_LIMIT"
            queued = int(
                connection.execute(
                    "SELECT COUNT(*) FROM backtest_runs WHERE state = 'QUEUED'"
                ).fetchone()[0]
            )
            if queued >= max_queued:
                connection.commit()
                return "QUEUE_LIMIT"
            columns = ", ".join(payload)
            placeholders = ", ".join(f":{name}" for name in payload)
            connection.execute(
                f"INSERT INTO backtest_runs({columns}) VALUES ({placeholders})",
                payload,
            )
            connection.commit()
            self.run_updates.notify_queue()
            return "INSERTED"
        except Exception:
            connection.rollback()
            raise

    @_locked
    def update_run_state(
        self,
        run_id: str,
        *,
        state: str,
        updated_at_ms: int,
        failure_code: str | None = None,
        generation: int | None = None,
    ) -> None:
        fields = ["state = ?", "updated_at_ms = ?", "failure_code = ?"]
        values: list[object] = [state, updated_at_ms, failure_code]
        if generation is not None:
            fields.append("generation = ?")
            values.append(generation)
        values.append(run_id)
        self.connection.execute(
            f"UPDATE backtest_runs SET {', '.join(fields)} WHERE run_id = ?",
            values,
        )
        self.connection.commit()
        self.run_updates.notify(run_id)
        if state == "QUEUED":
            self.run_updates.notify_queue()

    @_locked
    def compare_and_set_run_state(
        self,
        run_id: str,
        *,
        expected_state: str,
        expected_generation: int | None = None,
        state: str,
        updated_at_ms: int,
        failure_code: str | None = None,
        generation: int | None = None,
    ) -> bool:
        fields = ["state = ?", "updated_at_ms = ?", "failure_code = ?"]
        values: list[object] = [state, updated_at_ms, failure_code]
        if generation is not None:
            fields.append("generation = ?")
            values.append(generation)
        where = "run_id = ? AND state = ?"
        values.extend((run_id, expected_state))
        if expected_generation is not None:
            where += " AND generation = ?"
            values.append(expected_generation)
        cursor = self.connection.execute(
            f"UPDATE backtest_runs SET {', '.join(fields)} WHERE {where}",
            values,
        )
        self.connection.commit()
        if cursor.rowcount == 1:
            self.run_updates.notify(run_id)
            if state == "QUEUED":
                self.run_updates.notify_queue()
        return cursor.rowcount == 1

    @_locked
    def fail_run(
        self, run_id: str, *, expected_state: str, expected_generation: int | None,
        updated_at_ms: int, code: str, message: str, preserve_checkpoint: bool,
    ) -> bool:
        """Commit the fenced failure and its diagnostic before notifying readers."""
        connection = self.connection
        try:
            connection.execute("BEGIN IMMEDIATE")
            record = connection.execute(
                "SELECT state, generation FROM backtest_runs WHERE run_id = ?", (run_id,),
            ).fetchone()
            if (record is None or record["state"] != expected_state
                or (expected_generation is not None and record["generation"] != expected_generation)):
                connection.rollback()
                return False
            checkpoint = connection.execute(
                "SELECT sequence, state_hash FROM backtest_checkpoints WHERE run_id = ? ORDER BY sequence DESC LIMIT 1",
                (run_id,),
            ).fetchone()
            details = json.dumps({
                "code": code, "message": message[:4096], "generation": record["generation"],
                "checkpointPreserved": preserve_checkpoint and checkpoint is not None,
                "checkpointSequence": None if checkpoint is None else checkpoint["sequence"],
                "checkpointHash": None if checkpoint is None else checkpoint["state_hash"],
            }, sort_keys=True, separators=(",", ":"))
            ordinal = connection.execute(
                "SELECT COALESCE(MAX(ordinal), 0) + 1 FROM backtest_audit WHERE run_id = ?", (run_id,),
            ).fetchone()[0]
            digest = "sha256:" + hashlib.sha256(f"{run_id}:{ordinal}:fail:{details}".encode()).hexdigest()
            connection.execute(
                "INSERT INTO backtest_audit(run_id, ordinal, action, actor, details_json, chain_hash) VALUES (?, ?, 'fail', 'host', ?, ?)",
                (run_id, ordinal, details, digest),
            )
            connection.execute(
                "UPDATE backtest_runs SET state = 'FAILED', updated_at_ms = ?, failure_code = ? WHERE run_id = ?",
                (updated_at_ms, code, run_id),
            )
            if not preserve_checkpoint:
                connection.execute("DELETE FROM backtest_checkpoint_chunks WHERE run_id = ?", (run_id,))
                connection.execute("DELETE FROM backtest_checkpoints WHERE run_id = ?", (run_id,))
            connection.commit()
            self.run_updates.notify(run_id)
            return True
        except BaseException:
            connection.rollback()
            raise

    @_locked
    def read_run_progress(self, run_id: str) -> dict[str, Any] | None:
        """Read one committed status view without expanding checkpoints or result rows."""
        connection = self.connection
        connection.execute("SAVEPOINT run_progress")
        try:
            row = connection.execute(
                "SELECT run_id, state, fidelity_mode, source_event_kind, strategy_revision_id, dataset_id, data_epoch, "
                "snapshot_hash, config_hash, engine_version, generation, failure_code, created_at_ms, updated_at_ms "
                "FROM backtest_runs WHERE run_id = ?", (run_id,),
            ).fetchone()
            if row is None:
                return None
            run = dict(row)
            checkpoint = connection.execute(
                "SELECT sequence, generation, state_hash, created_at_ms FROM backtest_checkpoints "
                "WHERE run_id = ? ORDER BY sequence DESC LIMIT 1", (run_id,),
            ).fetchone()
            failure = None
            if run["state"] == "FAILED":
                audit = connection.execute(
                    "SELECT details_json FROM backtest_audit WHERE run_id = ? AND action = 'fail' ORDER BY ordinal DESC LIMIT 1",
                    (run_id,),
                ).fetchone()
                details = json.loads(audit["details_json"]) if audit is not None else {}
                matching = details.get("code") == run["failure_code"] and details.get("generation", run["generation"]) == run["generation"]
                failure = {"code": run["failure_code"] or "RUN_FAILED",
                           "message": str((details.get("message") if matching else None) or run["failure_code"] or "Run failed")[:4096]}
            report = connection.execute(
                "SELECT report_hash, generated_at_ms FROM backtest_reports WHERE run_id = ?", (run_id,),
            ).fetchone() if run["state"] == "COMPLETED" else None
            return {"run": run, "checkpoint": None if checkpoint is None else dict(checkpoint),
                    "failure": failure, "result": None if report is None else dict(report)}
        finally:
            connection.execute("RELEASE run_progress")

    @_locked
    def insert_study(self, payload: dict[str, Any]) -> None:
        self.connection.execute(
            """
            INSERT INTO backtest_studies(
                study_id, name, hypothesis, strategy_revision_id,
                config_json, config_hash, state, created_at_ms
            ) VALUES (
                :study_id, :name, :hypothesis, :strategy_revision_id,
                :config_json, :config_hash, :state, :created_at_ms
            )
            """,
            payload,
        )
        self.connection.commit()

    @_locked
    def get_study(self, study_id: str) -> dict[str, Any] | None:
        row = self.connection.execute(
            "SELECT * FROM backtest_studies WHERE study_id = ?",
            (study_id,),
        ).fetchone()
        return dict(row) if row is not None else None

    @_locked
    def list_studies(self, *, state: str | None = None) -> list[dict[str, Any]]:
        if state is None:
            rows = self.connection.execute(
                "SELECT * FROM backtest_studies ORDER BY created_at_ms DESC"
            ).fetchall()
        else:
            rows = self.connection.execute(
                "SELECT * FROM backtest_studies WHERE state = ? ORDER BY created_at_ms ASC",
                (state,),
            ).fetchall()
        return [dict(row) for row in rows]

    @_study_change
    @_locked
    def claim_study_start(self, study_id: str, *, max_running: int) -> str:
        connection = self.connection
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT state FROM backtest_studies WHERE study_id = ?",
                (study_id,),
            ).fetchone()
            if row is None:
                connection.commit()
                return "UNKNOWN"
            state = str(row["state"])
            if state != "CREATED":
                connection.commit()
                return state
            running = int(
                connection.execute(
                    "SELECT COUNT(*) FROM backtest_studies WHERE state = 'RUNNING'"
                ).fetchone()[0]
            )
            if running >= max_running:
                connection.commit()
                return "BUDGET_EXCEEDED"
            connection.execute(
                "UPDATE backtest_studies SET state = 'RUNNING' WHERE study_id = ? AND state = 'CREATED'",
                (study_id,),
            )
            connection.commit()
            return "STARTED"
        except Exception:
            connection.rollback()
            raise

    @_locked
    def upsert_lease(
        self, run_id: str, owner: str, generation: int, expires_at_ms: int
    ) -> None:
        self.connection.execute(
            """
            INSERT INTO backtest_job_leases(run_id, owner, generation, expires_at_ms)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(run_id) DO UPDATE SET
                owner = excluded.owner,
                generation = excluded.generation,
                expires_at_ms = excluded.expires_at_ms
            """,
            (run_id, owner, generation, expires_at_ms),
        )
        self.connection.commit()

    @_locked
    def renew_lease(
        self,
        run_id: str,
        *,
        owner: str,
        generation: int,
        expires_at_ms: int,
    ) -> bool:
        cursor = self.connection.execute(
            """
            UPDATE backtest_job_leases
            SET expires_at_ms = ?
            WHERE run_id = ? AND owner = ? AND generation = ?
            """,
            (expires_at_ms, run_id, owner, generation),
        )
        self.connection.commit()
        return cursor.rowcount == 1

    @_locked
    def get_lease(self, run_id: str) -> dict[str, Any] | None:
        row = self.connection.execute(
            "SELECT * FROM backtest_job_leases WHERE run_id = ?",
            (run_id,),
        ).fetchone()
        return dict(row) if row is not None else None

    @_locked
    def save_checkpoint(self, payload: dict[str, Any]) -> bool:
        """Publish one verified checkpoint and retain only the newest complete one."""
        connection = self.connection
        try:
            connection.execute("BEGIN IMMEDIATE")
            owner = connection.execute(
                "SELECT state, generation FROM backtest_runs WHERE run_id = ?",
                (payload["run_id"],),
            ).fetchone()
            if (
                owner is None
                or str(owner["state"]) != "RUNNING"
                or int(owner["generation"]) != int(payload["generation"])
            ):
                connection.rollback()
                return False
            from .checkpoint_history import publish_chunks
            newest = connection.execute(
                "SELECT MAX(sequence) FROM backtest_checkpoints WHERE run_id=?", (payload["run_id"],)
            ).fetchone()[0]
            if newest is not None and int(newest) > int(payload["sequence"]):
                connection.rollback()
                return False
            publish_chunks(connection, payload)
            connection.execute(
                """
                INSERT INTO backtest_checkpoints(
                    run_id, sequence, generation, payload_json, state_hash, created_at_ms
                ) VALUES (
                    :run_id, :sequence, :generation, :payload_json, :state_hash, :created_at_ms
                )
                ON CONFLICT(run_id, sequence) DO UPDATE SET
                    generation = excluded.generation,
                    payload_json = excluded.payload_json,
                    state_hash = excluded.state_hash,
                    created_at_ms = excluded.created_at_ms
                """,
                payload,
            )
            connection.execute(
                "DELETE FROM backtest_checkpoints WHERE run_id = ? AND sequence < ?",
                (payload["run_id"], payload["sequence"]),
            )
            connection.commit()
            self.run_updates.notify(str(payload["run_id"]))
            return True
        except Exception:
            connection.rollback()
            raise

    @_locked
    def latest_checkpoint(self, run_id: str) -> dict[str, Any] | None:
        connection = self.connection
        connection.execute("SAVEPOINT checkpoint_read")
        try:
            row = connection.execute(
                """
                SELECT * FROM backtest_checkpoints
                WHERE run_id = ? ORDER BY sequence DESC LIMIT 1
                """,
                (run_id,),
            ).fetchone()
            if row is None:
                return None
            from .checkpoint_history import expand_checkpoint
            return expand_checkpoint(dict(row), connection)
        finally:
            connection.execute("RELEASE checkpoint_read")

    @_locked
    def delete_checkpoints(self, run_id: str) -> None:
        self.connection.execute("DELETE FROM backtest_checkpoint_chunks WHERE run_id = ?", (run_id,))
        self.connection.execute(
            "DELETE FROM backtest_checkpoints WHERE run_id = ?",
            (run_id,),
        )
        self.connection.commit()

    @_locked
    def recover_expired_leases(self, now_ms: int, *, recover_orphans: bool) -> tuple[list[str], list[tuple[str, int]]]:
        connection = self.connection
        recovered = []
        with connection:
            # Fence the old generation before another worker can claim the run.
            connection.execute("BEGIN IMMEDIATE")
            expired = connection.execute(
                """SELECT runs.run_id, runs.state, runs.generation, leases.generation AS lease_generation
                   FROM backtest_job_leases AS leases JOIN backtest_runs AS runs ON runs.run_id = leases.run_id
                   WHERE leases.expires_at_ms < ?""",
                (now_ms,),
            ).fetchall()
            if recover_orphans:
                expired.extend(connection.execute(
                    """SELECT run_id, state, generation, NULL AS lease_generation FROM backtest_runs
                       WHERE state IN ('PREPARING', 'RUNNING', 'COMPLETING') AND NOT EXISTS (
                           SELECT 1 FROM backtest_job_leases WHERE run_id = backtest_runs.run_id
                       )""",
                ).fetchall())
            for row in expired:
                generation = row["generation"]
                if (row["state"] in {"QUEUED", "PREPARING", "RUNNING", "COMPLETING"}
                        and row["lease_generation"] in (None, generation)):
                    connection.execute(
                        """UPDATE backtest_runs SET state = 'QUEUED', updated_at_ms = ?,
                           failure_code = NULL, generation = generation + 1 WHERE run_id = ?""",
                        (now_ms, row["run_id"]),
                    )
                    recovered.append((row["run_id"], generation))
            # A matrix whose worker lost its lease, or that no lease holds at startup,
            # will never finish. Its inputs died with the worker, so it is not resumed.
            interrupted = [str(item[0]) for item in connection.execute(
                """SELECT matrix.run_id FROM backtest_job_leases AS leases
                   JOIN backtest_cost_sensitivity AS matrix ON matrix.run_id = leases.run_id
                   WHERE leases.expires_at_ms < ? AND matrix.state = 'COMPUTING'""",
                (now_ms,),
            ).fetchall()]
            if recover_orphans:
                interrupted.extend(str(item[0]) for item in connection.execute(
                    """SELECT run_id FROM backtest_cost_sensitivity AS matrix WHERE state = 'COMPUTING'
                       AND NOT EXISTS (SELECT 1 FROM backtest_job_leases WHERE run_id = matrix.run_id)""",
                ).fetchall())
            for run_id in interrupted:
                connection.execute(_INTERRUPT_COST_SENSITIVITY, (now_ms, run_id))
            connection.execute("DELETE FROM backtest_job_leases WHERE expires_at_ms < ?", (now_ms,))
        for run_id, _ in recovered:
            self.run_updates.notify(run_id)
        for run_id in interrupted:
            self.run_updates.notify(run_id)
        if recovered:
            self.run_updates.notify_queue()
        return [row["run_id"] for row in expired], recovered

    @_locked
    def claim_next_queued(
        self,
        *,
        owner: str,
        now_ms: int,
        lease_ms: int,
        excluded_run_ids: tuple[str, ...] = (),
    ) -> dict[str, Any] | None:
        """Atomically lease the oldest queued run to one local worker."""
        connection = self.connection
        try:
            connection.execute("BEGIN IMMEDIATE")
            excluded = " AND runs.run_id NOT IN (SELECT value FROM json_each(?))" if excluded_run_ids else ""
            excluded_parameters = (json.dumps(excluded_run_ids),) if excluded_run_ids else ()
            row = connection.execute(
                """
                SELECT runs.*
                FROM backtest_runs AS runs
                LEFT JOIN backtest_job_leases AS leases
                  ON leases.run_id = runs.run_id
                WHERE runs.state = 'QUEUED' AND leases.run_id IS NULL
                """ + excluded + """
                ORDER BY runs.created_at_ms ASC, runs.run_id ASC
                LIMIT 1
                """, excluded_parameters,
            ).fetchone()
            if row is None:
                connection.commit()
                return None
            connection.execute(
                """
                INSERT INTO backtest_job_leases(run_id, owner, generation, expires_at_ms)
                VALUES (?, ?, ?, ?)
                """,
                (
                    row["run_id"],
                    owner,
                    int(row["generation"]),
                    now_ms + lease_ms,
                ),
            )
            connection.commit()
            return dict(row)
        except Exception:
            connection.rollback()
            raise

    @_locked
    def queued_provider_connections(self) -> list[tuple[str, str]]:
        rows = self.connection.execute(
            """SELECT run_id, json_extract(CASE WHEN json_valid(config_json) THEN config_json ELSE '{}' END, '$.external_connection_id')
               FROM backtest_runs WHERE state = 'QUEUED'
               AND json_extract(CASE WHEN json_valid(config_json) THEN config_json ELSE '{}' END, '$.external_connection_id') IS NOT NULL"""
        ).fetchall()
        return [(str(row[0]), str(row[1])) for row in rows]

    @_locked
    def active_provider_runs(self, connection_id: str) -> list[str]:
        return [str(row[0]) for row in self.connection.execute(
            """SELECT run_id FROM backtest_runs WHERE state IN ('QUEUED', 'PREPARING', 'RUNNING', 'PAUSED', 'CANCELLING')
               AND json_extract(CASE WHEN json_valid(config_json) THEN config_json ELSE '{}' END, '$.external_connection_id') = ?""", (connection_id,),
        )]

    @_locked
    def release_lease(self, run_id: str, *, owner: str, now_ms: int) -> None:
        released = self.connection.execute(
            "DELETE FROM backtest_job_leases WHERE run_id = ? AND owner = ?",
            (run_id, owner),
        ).rowcount
        # The lease holder has returned, so a matrix still COMPUTING can no longer finish.
        settled = released and self.connection.execute(_INTERRUPT_COST_SENSITIVITY, (now_ms, run_id)).rowcount
        self.connection.commit()
        if settled:
            self.run_updates.notify(run_id)

    @_locked
    def insert_trial(self, payload: dict[str, Any]) -> None:
        self.connection.execute(
            """
            INSERT INTO backtest_trials(
                trial_id, study_id, ordinal, split_id, params_json,
                params_hash, run_id, state
            ) VALUES (
                :trial_id, :study_id, :ordinal, :split_id, :params_json,
                :params_hash, :run_id, :state
            )
            """,
            payload,
        )
        self.connection.commit()

    @_study_change
    @_locked
    def insert_study_fold(self, payload: dict[str, Any]) -> None:
        self.connection.execute(
            """
            INSERT OR IGNORE INTO backtest_study_folds(
                fold_id, study_id, ordinal, train_start_ms, train_end_ms,
                test_start_ms, test_end_ms, purge_ms, embargo_ms, state,
                selected_receipt_hash, test_run_id
            ) VALUES (
                :fold_id, :study_id, :ordinal, :train_start_ms, :train_end_ms,
                :test_start_ms, :test_end_ms, :purge_ms, :embargo_ms, :state,
                NULL, NULL
            )
            """,
            payload,
        )
        self.connection.commit()

    @_locked
    def list_study_folds(self, study_id: str) -> list[dict[str, Any]]:
        rows = self.connection.execute(
            "SELECT * FROM backtest_study_folds WHERE study_id = ? ORDER BY ordinal",
            (study_id,),
        ).fetchall()
        return [dict(row) for row in rows]

    @_study_change
    @_locked
    def update_study_fold_state(self, fold_id: str, state: str) -> None:
        self.connection.execute(
            "UPDATE backtest_study_folds SET state = ? WHERE fold_id = ?",
            (state, fold_id),
        )
        self.connection.commit()

    @_locked
    def insert_train_trial(self, payload: dict[str, Any]) -> None:
        self.connection.execute(
            """
            INSERT OR IGNORE INTO backtest_train_trials(
                train_trial_id, study_id, fold_id, ordinal, candidate_ordinal,
                params_json, params_hash, run_id, state, objective_value,
                eligible, violations_json, warnings_json
            ) VALUES (
                :train_trial_id, :study_id, :fold_id, :ordinal, :candidate_ordinal,
                :params_json, :params_hash, NULL, :state, NULL, NULL, NULL, NULL
            )
            """,
            payload,
        )
        self.connection.commit()

    @_locked
    def list_train_trials(
        self, study_id: str, *, fold_id: str | None = None
    ) -> list[dict[str, Any]]:
        if fold_id is None:
            rows = self.connection.execute(
                "SELECT * FROM backtest_train_trials WHERE study_id = ? ORDER BY ordinal",
                (study_id,),
            ).fetchall()
        else:
            rows = self.connection.execute(
                """
                SELECT * FROM backtest_train_trials
                WHERE study_id = ? AND fold_id = ? ORDER BY candidate_ordinal
                """,
                (study_id, fold_id),
            ).fetchall()
        return [dict(row) for row in rows]

    @_study_change
    @_locked
    def attach_train_run(self, train_trial_id: str, *, run_id: str) -> bool:
        cursor = self.connection.execute(
            """
            UPDATE backtest_train_trials SET run_id = ?, state = 'QUEUED'
            WHERE train_trial_id = ? AND run_id IS NULL AND state = 'PLANNED'
            """,
            (run_id, train_trial_id),
        )
        self.connection.commit()
        return cursor.rowcount == 1

    @_locked
    def update_train_trial_for_run(self, run_id: str, *, state: str) -> None:
        self.connection.execute(
            "UPDATE backtest_train_trials SET state = ? WHERE run_id = ?",
            (state, run_id),
        )
        self.connection.commit()

    @_locked
    def save_train_evaluation(
        self,
        train_trial_id: str,
        *,
        objective_value: str | None,
        eligible: bool,
        violations_json: str,
        warnings_json: str,
    ) -> None:
        self.connection.execute(
            """
            UPDATE backtest_train_trials
            SET objective_value = ?, eligible = ?, violations_json = ?, warnings_json = ?
            WHERE train_trial_id = ?
            """,
            (
                objective_value,
                int(eligible),
                violations_json,
                warnings_json,
                train_trial_id,
            ),
        )
        self.connection.commit()

    @_study_change
    @_locked
    def insert_selection_receipt(
        self,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        connection = self.connection
        try:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                "SELECT * FROM backtest_selection_receipts WHERE fold_id = ?",
                (payload["fold_id"],),
            ).fetchone()
            if existing is not None:
                connection.commit()
                return dict(existing)
            content_match = connection.execute(
                "SELECT * FROM backtest_selection_receipts WHERE receipt_hash = ?",
                (payload["receipt_hash"],),
            ).fetchone()
            if content_match is not None:
                if (
                    str(content_match["payload_json"]) != str(payload["payload_json"])
                    or str(content_match["selected_params_json"])
                    != str(payload["selected_params_json"])
                    or str(content_match["selected_params_hash"])
                    != str(payload["selected_params_hash"])
                ):
                    raise RuntimeError(
                        "selection receipt hash collides with different immutable content"
                    )
                connection.execute(
                    """
                    UPDATE backtest_study_folds
                    SET selected_receipt_hash = ?, state = 'SELECTED'
                    WHERE fold_id = ? AND selected_receipt_hash IS NULL
                    """,
                    (payload["receipt_hash"], payload["fold_id"]),
                )
                connection.commit()
                return dict(content_match)
            connection.execute(
                """
                INSERT INTO backtest_selection_receipts(
                    receipt_hash, study_id, fold_id, payload_json,
                    selected_train_trial_id, selected_params_json,
                    selected_params_hash, created_at_ms
                ) VALUES (
                    :receipt_hash, :study_id, :fold_id, :payload_json,
                    :selected_train_trial_id, :selected_params_json,
                    :selected_params_hash, :created_at_ms
                )
                """,
                payload,
            )
            connection.execute(
                """
                UPDATE backtest_study_folds
                SET selected_receipt_hash = ?, state = 'SELECTED'
                WHERE fold_id = ? AND selected_receipt_hash IS NULL
                """,
                (payload["receipt_hash"], payload["fold_id"]),
            )
            connection.commit()
            return dict(
                connection.execute(
                    "SELECT * FROM backtest_selection_receipts WHERE fold_id = ?",
                    (payload["fold_id"],),
                ).fetchone()
            )
        except Exception:
            connection.rollback()
            raise

    @_locked
    def get_selection_receipt(self, fold_id: str) -> dict[str, Any] | None:
        row = self.connection.execute(
            "SELECT * FROM backtest_selection_receipts WHERE fold_id = ?",
            (fold_id,),
        ).fetchone()
        if row is None:
            row = self.connection.execute(
                """
                SELECT receipts.*
                FROM backtest_study_folds AS folds
                JOIN backtest_selection_receipts AS receipts
                  ON receipts.receipt_hash = folds.selected_receipt_hash
                WHERE folds.fold_id = ?
                """,
                (fold_id,),
            ).fetchone()
        return None if row is None else dict(row)

    @_study_change
    @_locked
    def attach_fold_test_run(self, fold_id: str, *, run_id: str) -> bool:
        cursor = self.connection.execute(
            """
            UPDATE backtest_study_folds SET test_run_id = ?, state = 'TEST_QUEUED'
            WHERE fold_id = ? AND test_run_id IS NULL AND selected_receipt_hash IS NOT NULL
            """,
            (run_id, fold_id),
        )
        self.connection.commit()
        return cursor.rowcount == 1

    @_study_change
    @_locked
    def insert_holdout(self, payload: dict[str, Any]) -> None:
        self.connection.execute(
            """
            INSERT OR IGNORE INTO backtest_study_holdouts(
                study_id, start_ms, end_ms, state, reveal_receipt_hash,
                receipt_json, params_json, run_id, revealed_at_ms
            ) VALUES (:study_id, :start_ms, :end_ms, 'SEALED', NULL, NULL, NULL, NULL, NULL)
            """,
            payload,
        )
        self.connection.commit()

    @_locked
    def get_holdout(self, study_id: str) -> dict[str, Any] | None:
        row = self.connection.execute(
            "SELECT * FROM backtest_study_holdouts WHERE study_id = ?",
            (study_id,),
        ).fetchone()
        return None if row is None else dict(row)

    @_study_change
    @_locked
    def reveal_holdout(
        self,
        study_id: str,
        *,
        receipt_hash: str,
        receipt_json: str,
        params_json: str,
        revealed_at_ms: int,
    ) -> dict[str, Any]:
        connection = self.connection
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM backtest_study_holdouts WHERE study_id = ?",
                (study_id,),
            ).fetchone()
            if row is None:
                raise RuntimeError("holdout does not exist")
            if row["reveal_receipt_hash"] is None:
                connection.execute(
                    """
                    UPDATE backtest_study_holdouts
                    SET state = 'REVEALED', reveal_receipt_hash = ?, receipt_json = ?,
                        params_json = ?, revealed_at_ms = ?
                    WHERE study_id = ? AND reveal_receipt_hash IS NULL
                    """,
                    (receipt_hash, receipt_json, params_json, revealed_at_ms, study_id),
                )
            connection.commit()
            return dict(
                connection.execute(
                    "SELECT * FROM backtest_study_holdouts WHERE study_id = ?",
                    (study_id,),
                ).fetchone()
            )
        except Exception:
            connection.rollback()
            raise

    @_study_change
    @_locked
    def attach_holdout_run(self, study_id: str, *, run_id: str) -> bool:
        cursor = self.connection.execute(
            """
            UPDATE backtest_study_holdouts SET run_id = ?, state = 'QUEUED'
            WHERE study_id = ? AND run_id IS NULL AND reveal_receipt_hash IS NOT NULL
            """,
            (run_id, study_id),
        )
        self.connection.commit()
        return cursor.rowcount == 1

    @_study_change
    @_locked
    def update_holdout_state(self, study_id: str, state: str) -> None:
        self.connection.execute(
            "UPDATE backtest_study_holdouts SET state = ? WHERE study_id = ?",
            (state, study_id),
        )
        self.connection.commit()

    @_study_change
    @_locked
    def save_oos_report(
        self,
        study_id: str,
        *,
        report_schema: str,
        report_json: str,
        report_hash: str,
        generated_at_ms: int,
    ) -> None:
        self.connection.execute(
            """
            INSERT INTO backtest_study_oos_reports(
                study_id, report_schema, report_json, report_hash, generated_at_ms
            ) VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(study_id) DO NOTHING
            """,
            (study_id, report_schema, report_json, report_hash, generated_at_ms),
        )
        self.connection.commit()

    @_locked
    def get_oos_report(self, study_id: str) -> dict[str, Any] | None:
        row = self.connection.execute(
            "SELECT * FROM backtest_study_oos_reports WHERE study_id = ?",
            (study_id,),
        ).fetchone()
        return None if row is None else dict(row)

    @_locked
    def list_trials(self, study_id: str) -> list[dict[str, Any]]:
        rows = self.connection.execute(
            "SELECT * FROM backtest_trials WHERE study_id = ? ORDER BY ordinal ASC",
            (study_id,),
        ).fetchall()
        return [dict(row) for row in rows]

    @_locked
    def attach_trial_run(self, trial_id: str, *, run_id: str) -> bool:
        cursor = self.connection.execute(
            """
            UPDATE backtest_trials
            SET run_id = ?, state = 'QUEUED'
            WHERE trial_id = ? AND run_id IS NULL AND state = 'PLANNED'
            """,
            (run_id, trial_id),
        )
        self.connection.commit()
        return cursor.rowcount == 1

    @_locked
    def update_trial_for_run(self, run_id: str, *, state: str) -> None:
        self.connection.execute(
            "UPDATE backtest_trials SET state = ? WHERE run_id = ?",
            (state, run_id),
        )
        self.connection.commit()

    @_locked
    def cancel_planned_trials(self, study_id: str) -> None:
        self.connection.execute(
            """
            UPDATE backtest_trials SET state = 'CANCELLED'
            WHERE study_id = ? AND state = 'PLANNED' AND run_id IS NULL
            """,
            (study_id,),
        )
        self.connection.commit()

    @_study_change
    @_locked
    def finish_study_if_terminal(self, study_id: str) -> None:
        row = self.connection.execute(
            """
            SELECT COUNT(*) AS total,
                   SUM(CASE WHEN state IN ('COMPLETED', 'FAILED', 'CANCELLED') THEN 1 ELSE 0 END)
                       AS terminal
            FROM backtest_trials WHERE study_id = ?
            """,
            (study_id,),
        ).fetchone()
        study = self.get_study(study_id)
        if (
            study is not None
            and study["state"] == "RUNNING"
            and int(row["total"]) > 0
            and int(row["terminal"] or 0) == int(row["total"])
        ):
            states = {
                str(item["state"])
                for item in self.connection.execute(
                    "SELECT state FROM backtest_trials WHERE study_id = ?",
                    (study_id,),
                ).fetchall()
            }
            final_state = "FAILED" if "FAILED" in states else "COMPLETED"
            self.connection.execute(
                "UPDATE backtest_studies SET state = ? WHERE study_id = ?",
                (final_state, study_id),
            )
            self.connection.commit()

    @_study_change
    @_locked
    def update_study_state(self, study_id: str, state: str) -> None:
        self.connection.execute(
            "UPDATE backtest_studies SET state = ? WHERE study_id = ?",
            (state, study_id),
        )
        self.connection.commit()

    @_study_change
    @_locked
    def fail_study(self, study_id: str, *, code: str, message: str, now_ms: int) -> None:
        """Mark a study FAILED and keep why, for the experiment that shows it."""
        try:
            self.connection.execute("UPDATE backtest_studies SET state = 'FAILED' WHERE study_id = ?", (study_id,))
            self.connection.execute(
                "INSERT INTO backtest_study_failures(study_id, code, message, failed_at_ms) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(study_id) DO UPDATE SET code = excluded.code, message = excluded.message, "
                "failed_at_ms = excluded.failed_at_ms", (study_id, code[:64], message[:512], now_ms))
            self.connection.commit()
        except BaseException:
            self.connection.rollback()
            raise

    @_locked
    def study_failure(self, study_id: str) -> dict[str, Any] | None:
        row = self.connection.execute(
            "SELECT code, message, failed_at_ms FROM backtest_study_failures WHERE study_id = ?", (study_id,)).fetchone()
        return dict(row) if row is not None else None

    @_locked
    def save_report(
        self,
        run_id: str,
        report_schema: str,
        report_json: str,
        report_hash: str | None,
        generated_at_ms: int,
    ) -> None:
        self.connection.execute(
            """
            INSERT INTO backtest_reports(
                run_id, report_schema, report_json, report_hash, generated_at_ms
            ) VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(run_id) DO UPDATE SET
                report_schema = excluded.report_schema,
                report_json = excluded.report_json,
                report_hash = excluded.report_hash,
                generated_at_ms = excluded.generated_at_ms
            """,
            (run_id, report_schema, report_json, report_hash, generated_at_ms),
        )
        # This compatibility writer receives a complete inline report.
        self.connection.execute("DELETE FROM backtest_report_parts WHERE run_id=?", (run_id,))
        self.connection.commit()

    @_locked
    def finalize_run(
        self,
        *,
        run_id: str,
        expected_generation: int,
        report_schema: str,
        report_json: str,
        report_hash: str,
        generated_at_ms: int,
        audit_action: str,
        audit_actor: str,
        audit_details_json: str,
        updated_at_ms: int,
        signal_trace_rows: list[dict[str, Any]] | None = None,
        chart_cache: dict[str, Any] | None = None,
        report_chunks: dict[str, str] | None = None,
        cost_sensitivity_pending: bool = False,
    ) -> None:
        """Atomically persist the immutable report, completion audit, and state.

        With ``cost_sensitivity_pending`` the run's matrix record starts as
        COMPUTING in the same commit, so a completed run always has a known
        matrix state.
        """
        connection = self.connection
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT state, generation FROM backtest_runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            if (
                row is None
                or str(row["state"]) != "COMPLETING"
                or int(row["generation"]) != expected_generation
            ):
                raise RuntimeError(
                    "run generation must still own COMPLETING before finalization"
                )
            ordinal_row = connection.execute(
                """
                SELECT COALESCE(MAX(ordinal), 0) + 1 AS next_ordinal
                FROM backtest_audit WHERE run_id = ?
                """,
                (run_id,),
            ).fetchone()
            ordinal = int(ordinal_row["next_ordinal"])
            chain_hash = (
                "sha256:"
                + hashlib.sha256(
                    f"{run_id}:{ordinal}:{audit_action}:{audit_details_json}".encode(
                        "utf-8"
                    )
                ).hexdigest()
            )
            from .report_storage import publish_parts
            publish_parts(connection, run_id, report_chunks)
            connection.execute(
                """
                INSERT INTO backtest_reports(
                    run_id, report_schema, report_json, report_hash, generated_at_ms
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(run_id) DO UPDATE SET
                    report_schema = excluded.report_schema,
                    report_json = excluded.report_json,
                    report_hash = excluded.report_hash,
                    generated_at_ms = excluded.generated_at_ms
                """,
                (run_id, report_schema, report_json, report_hash, generated_at_ms),
            )
            for trace_row in signal_trace_rows or []:
                connection.execute(
                    "INSERT INTO backtest_signal_trace(run_id, ordinal, event_time_ms, payload_json, row_hash) VALUES (?, ?, ?, ?, ?)",
                    (
                        run_id,
                        trace_row["ordinal"],
                        trace_row.get("event_time_ms"),
                        trace_row["payload_json"],
                        trace_row["row_hash"],
                    ),
                )
            if chart_cache is not None:
                connection.execute(
                    """
                    INSERT INTO backtest_chart_cache(
                        run_id, cache_schema, interval, bars_json,
                        bar_count, bars_hash, generated_at_ms
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(run_id) DO UPDATE SET
                        cache_schema = excluded.cache_schema,
                        interval = excluded.interval,
                        bars_json = excluded.bars_json,
                        bar_count = excluded.bar_count,
                        bars_hash = excluded.bars_hash,
                        generated_at_ms = excluded.generated_at_ms
                    """,
                    (
                        run_id,
                        chart_cache["cache_schema"],
                        chart_cache["interval"],
                        chart_cache["bars_json"],
                        chart_cache["bar_count"],
                        chart_cache["bars_hash"],
                        chart_cache["generated_at_ms"],
                    ),
                )
            connection.execute(
                """
                INSERT INTO backtest_audit(
                    run_id, ordinal, action, actor, details_json, chain_hash
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    ordinal,
                    audit_action,
                    audit_actor,
                    audit_details_json,
                    chain_hash,
                ),
            )
            connection.execute(
                """
                UPDATE backtest_runs
                SET state = 'COMPLETED', updated_at_ms = ?, failure_code = NULL
                WHERE run_id = ? AND state = 'COMPLETING' AND generation = ?
                """,
                (updated_at_ms, run_id, expected_generation),
            )
            connection.execute(
                "DELETE FROM backtest_checkpoints WHERE run_id = ?",
                (run_id,),
            )
            connection.execute("DELETE FROM backtest_checkpoint_chunks WHERE run_id = ?", (run_id,))
            if cost_sensitivity_pending:
                connection.execute(
                    "INSERT INTO backtest_cost_sensitivity(run_id, report_hash, state, updated_at_ms) "
                    "VALUES (?, ?, 'COMPUTING', ?)",
                    (run_id, report_hash, updated_at_ms),
                )
            connection.commit()
            self.run_updates.notify(run_id)
        except Exception:
            connection.rollback()
            raise

    @_locked
    def end_cost_sensitivity(
        self,
        run_id: str,
        *,
        state: str,
        updated_at_ms: int,
        matrix_json: str | None = None,
        matrix_hash: str | None = None,
        code: str | None = None,
        message: str | None = None,
        generation: int | None = None,
    ) -> bool:
        """Settle a COMPUTING matrix record. Returns False when it was already settled.

        A READY matrix also replaces INTERRUPTED: only the worker that published the run
        computes it, so a worker whose lease expired while it was still alive (a laptop
        asleep, for example) keeps the matrix it finished. With ``generation`` the write
        applies only while the run is still at that generation, so a supervisor cleaning
        up after a superseded worker cannot settle a newer worker's matrix.
        """
        cursor = self.connection.execute(
            """UPDATE backtest_cost_sensitivity SET state = ?, matrix_json = ?, matrix_hash = ?,
                   failure_code = ?, failure_message = ?, updated_at_ms = ?
               WHERE run_id = ? AND (state = 'COMPUTING' OR (state = 'INTERRUPTED' AND ? = 'READY'))"""
            + _AT_GENERATION,
            (state, matrix_json, matrix_hash, code, message, updated_at_ms, run_id, state, generation, generation),
        )
        self.connection.commit()
        if cursor.rowcount != 1:
            return False
        self.run_updates.notify(run_id)
        return True

    @_locked
    def interrupt_cost_sensitivity(self, run_id: str, *, now_ms: int, generation: int | None = None) -> bool:
        changed = self.connection.execute(
            _INTERRUPT_COST_SENSITIVITY + _AT_GENERATION, (now_ms, run_id, generation, generation)).rowcount
        self.connection.commit()
        if changed:
            self.run_updates.notify(run_id)
        return bool(changed)

    @_locked
    def get_cost_sensitivity(self, run_id: str) -> tuple[dict[str, Any] | None, str | None]:
        """The matrix record and the stored report hash, read together."""
        connection = self.connection
        connection.execute("SAVEPOINT cost_sensitivity_read")
        try:
            row = connection.execute(
                "SELECT * FROM backtest_cost_sensitivity WHERE run_id = ?", (run_id,)
            ).fetchone()
            report = connection.execute(
                "SELECT report_hash FROM backtest_reports WHERE run_id = ?", (run_id,)
            ).fetchone()
            return (None if row is None else dict(row)), (None if report is None else report[0])
        finally:
            connection.execute("RELEASE cost_sensitivity_read")

    @_locked
    def cost_sensitivity_status(self, run_id: str) -> tuple[str, str | None] | None:
        row = self.connection.execute(
            "SELECT state, failure_code FROM backtest_cost_sensitivity WHERE run_id = ?", (run_id,)
        ).fetchone()
        return None if row is None else (str(row[0]), row[1])

    @_locked
    def get_report(self, run_id: str) -> dict[str, Any] | None:
        return self.get_report_view(run_id, view="full")

    @_locked
    def get_report_view(self, run_id: str, *, view="summary", section=None, offset=0, limit=100):
        connection = self.connection
        connection.execute("SAVEPOINT report_read")
        try:
            row = connection.execute("SELECT * FROM backtest_reports WHERE run_id=?", (run_id,)).fetchone()
            if row is None:
                return None
            from .report_storage import read_report
            return read_report(dict(row), connection, view=view, section=section, offset=offset, limit=limit)
        finally:
            connection.execute("RELEASE report_read")

    @_locked
    def result_replay_notes(
        self, run_id: str, snapshot_hash: str, report_hash: str, cursor: int,
    ) -> list[dict[str, Any]]:
        rows = self.connection.execute(
            """
            WITH visible AS (
                SELECT note_id AS id, revision, cursor, time_ms, body, saved_at_ms,
                       ROW_NUMBER() OVER (PARTITION BY note_id ORDER BY revision DESC) AS rank
                FROM backtest_result_replay_note_revisions
                WHERE run_id = ? AND snapshot_hash = ? AND report_hash = ? AND cursor <= ?
            )
            SELECT id, revision, cursor, time_ms, body, saved_at_ms
            FROM visible WHERE rank = 1 ORDER BY cursor, id
            """,
            (run_id, snapshot_hash, report_hash, cursor),
        ).fetchall()
        return [dict(row) for row in rows]

    @_locked
    def save_result_replay_note(
        self, run_id: str, snapshot_hash: str, report_hash: str, note_id: str, *,
        expected_revision: int, cursor: int, time_ms: int | None, body: str, saved_at_ms: int,
    ) -> None:
        from .errors import BacktestError

        scope = (run_id, snapshot_hash, report_hash)
        note = (*scope, note_id)
        revision = expected_revision + 1
        connection = self.connection
        with connection:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                """
                SELECT revision, cursor, body FROM backtest_result_replay_note_revisions
                WHERE run_id = ? AND snapshot_hash = ? AND report_hash = ? AND note_id = ?
                ORDER BY revision DESC
                """,
                note,
            ).fetchall()
            if any(
                row["revision"] == revision and row["cursor"] == cursor and row["body"] == body
                for row in existing
            ):
                return
            if expected_revision != len(existing) or (existing and cursor < existing[0]["cursor"]):
                raise BacktestError("RESULT_REPLAY_NOTE_CONFLICT", "Result replay note revision changed")
            if revision == 1:
                note_count = connection.execute(
                    """
                    SELECT COUNT(*) FROM backtest_result_replay_note_revisions
                    WHERE run_id = ? AND snapshot_hash = ? AND report_hash = ? AND revision = 1
                    """,
                    scope,
                ).fetchone()[0]
                if note_count >= 100:
                    raise BacktestError("RESULT_REPLAY_NOTE_LIMIT", "Result replay note limit reached")
            if revision > 20:
                raise BacktestError("RESULT_REPLAY_NOTE_LIMIT", "Result replay note revision limit reached")
            connection.execute(
                """
                INSERT INTO backtest_result_replay_note_revisions (
                    run_id, snapshot_hash, report_hash, note_id, revision, cursor, time_ms, body, saved_at_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (*note, revision, cursor, time_ms, body, saved_at_ms),
            )

    @_locked
    def get_chart_cache(self, run_id: str) -> dict[str, Any] | None:
        row = self.connection.execute(
            "SELECT * FROM backtest_chart_cache WHERE run_id = ?", (run_id,)
        ).fetchone()
        return None if row is None else dict(row)

    @_locked
    def append_next_audit(
        self,
        run_id: str,
        action: str,
        actor: str,
        details_json: str,
        chain_hash: Callable[[int], str],
    ) -> int:
        """Append the run's next audit entry and return its ordinal.

        Each worker slot has its own service and connection, so the API's
        "create" entry and a slot that has just claimed the run can write at
        once. The ordinal is read and inserted under one write lock; reading it
        first in a separate call let both writers pick the same ordinal.
        """
        connection = self.connection
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT COALESCE(MAX(ordinal), 0) AS max_ordinal FROM backtest_audit WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            ordinal = int(row["max_ordinal"]) + 1
            connection.execute(
                """
                INSERT INTO backtest_audit(
                    run_id, ordinal, action, actor, details_json, chain_hash
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (run_id, ordinal, action, actor, details_json, chain_hash(ordinal)),
            )
            connection.commit()
            return ordinal
        except Exception:
            connection.rollback()
            raise

    @_locked
    def list_audit(self, run_id: str) -> list[dict[str, Any]]:
        rows = self.connection.execute(
            "SELECT * FROM backtest_audit WHERE run_id = ? ORDER BY ordinal ASC",
            (run_id,),
        ).fetchall()
        return [dict(row) for row in rows]
