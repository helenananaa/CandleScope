"""Tape review sharing does not depend on earlier mutable account objects."""

import json
import sqlite3
from contextlib import closing
from copy import deepcopy

import pytest

from app.replay.canonical import canonical_json_bytes
from app.replay.training.errors import TrainingRunError
from app.replay.training.review_shared import TapeFrameWindow, restore_frame, share_frame


def _frame(index, mark):
    return {
        "run_id": "run", "cursor": {"sequence": index},
        "domain": {"ledger_count": index, "portfolio": {"equity": str(mark)}},
        "rules": {"effective_cursor": {"sequence": index}, "step": 1, "tier": "a" * 400},
        "tracks": [{"track_id": track, "position": {"mark": str(mark)},
                    "open_orders": [], "account": {"equity": str(mark)}, "stamp": index}
                   for track in ("a", "b")],
        "orders": [{"status": "done"}], "fills": [], "markers": [], "liquidations": [], "books": [],
        "_account_history_internal": None, "_book_history_internal": {},
        "_hedge_history_internal": {
            "binding": {"account": "hedge"}, "track_bindings": [{"a": 1}, {"b": 2}],
            "track_projections": [{"mark_price": str(mark)}],
        },
    }


def _db(db):
    db.execute("CREATE TABLE replay_review_timeline_event(run_id, timeline_sequence, projection_json)")


def _store(db, seq, raw):
    db.execute("INSERT INTO replay_review_timeline_event VALUES('run',?,?)", (seq, raw))


def test_shared_window_keeps_independent_verified_static_and_mark_sources():
    with closing(sqlite3.connect(":memory:")) as db:
        _db(db)
        window = TapeFrameWindow()
        values, stored = {}, {}
        for seq in range(1, 17):
            doc = _frame(seq, (seq + 1) // 2)
            values[seq] = deepcopy(doc)
            wire = canonical_json_bytes(doc)
            compact = window.encode(doc, wire, seq, share_mark=seq % 2 == 0)
            assert bool(compact) == (seq != 1)
            raw = compact or wire.decode()
            doc["orders"][0]["status"] = "after"
            doc["_hedge_history_internal"]["binding"]["account"] = "changed"
            _store(db, seq, raw)
            stored[seq] = json.loads(raw)
        for seq, doc in stored.items():
            assert restore_frame(db, "run", doc, sequence=seq) == values[seq]
            if seq > 1:
                ref = doc["_shared_frame"]
                assert ref["version"] == 2 and ref["sequence"] == 1
                if seq % 2 == 0:
                    assert ref["mark"]["sequence"] == seq - 1
        # The endpoint needs two direct sources, even at the end of the window.
        db.execute("DELETE FROM replay_review_timeline_event WHERE timeline_sequence BETWEEN 2 AND 14")
        assert restore_frame(db, "run", stored[16], sequence=16) == values[16]
        for bad in (1, 15):
            db.execute("SAVEPOINT broken")
            db.execute("UPDATE replay_review_timeline_event SET projection_json='{}' WHERE timeline_sequence=?", (bad,))
            with pytest.raises(TrainingRunError) as caught:
                restore_frame(db, "run", stored[16], sequence=16)
            assert caught.value.code == "REVIEW_PROJECTION_CORRUPT"
            db.execute("ROLLBACK TO broken")
            db.execute("RELEASE broken")
        for edit in ("sequence", "mark", "rules", "track", "run"):
            altered = deepcopy(stored[16])
            if edit == "sequence":
                altered["_shared_frame"]["sequence"] = 16
            elif edit == "mark":
                altered["_shared_frame"]["mark"]["sequence"] = 16
            elif edit == "rules":
                altered["rules"]["fee"] = "2"
            elif edit == "track":
                altered["tracks"][0]["track_id"] = "another"
            else:
                altered["run_id"] = "another"
            with pytest.raises(TrainingRunError):
                restore_frame(db, "run", altered, sequence=16)


@pytest.mark.parametrize("edit", ["type", "order", "binding", "portfolio", "track", "marker"])
def test_incompatible_frame_stays_complete(edit):
    window = TapeFrameWindow()
    doc = _frame(1, 100)
    assert window.encode(doc, canonical_json_bytes(doc), 1, share_mark=False) is None
    updated = _frame(2, 100)
    if edit == "type":
        updated["rules"]["step"] = True
    elif edit == "order":
        updated["orders"][0]["status"] = "changed"
    elif edit == "binding":
        updated["_hedge_history_internal"]["track_bindings"][0]["a"] = 4
    elif edit == "portfolio":
        updated["domain"]["portfolio"]["equity"] = "101"
    elif edit == "track":
        updated["tracks"][0]["account"]["equity"] = "101"
    else:
        updated["markers"].append({"text": "changed"})
    assert window.encode(updated, canonical_json_bytes(updated), 2, share_mark=True) is None


def test_v1_tape_frame_is_still_readable():
    first, second = _frame(1, 100), _frame(2, 100)
    raw = canonical_json_bytes(first).decode()
    with closing(sqlite3.connect(":memory:")) as db:
        _db(db)
        _store(db, 1, raw)
        compact = share_frame(second, canonical_json_bytes(second), first,
                              {"timeline_sequence": 1, "projection_json": raw})
        assert json.loads(compact)["_shared_frame"]["version"] == 1
        assert restore_frame(db, "run", json.loads(compact), sequence=2) == second
