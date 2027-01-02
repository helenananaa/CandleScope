"""Practice records share the matching engine's SQLite commit or rollback."""
from __future__ import annotations

import json
import secrets
import sqlite3
from contextlib import closing
from decimal import Decimal

from candlescope_plugin_sdk.platform_v2 import canonical_sha256

from app.trading_accounts.models import dec_str
from app.trading_accounts.rehearsal import Rehearsal, TERMS

from .contract import Access, Card, DAILY_CAP, DAY_MS, REVIEW_MS, money, require


class Journal:
    def __init__(self, path):
        self.owner = secrets.token_hex(16)
        # Only an entirely new exercise directory may acquire new funds. A
        # missing ledger or missing control state must never reset the pause.
        create = not path.parent.exists()
        if not create:
            require(path.is_file() and path.stat().st_size > 0, "PRACTICE_STORAGE")
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as prior:
                require(prior.execute("SELECT 1 FROM exercise_control WHERE id=1").fetchone()
                        and prior.execute("SELECT count(*) FROM accounts").fetchone()[0] == 1
                        and prior.execute("SELECT 1 FROM ledger_state_revision WHERE id=1").fetchone(),
                        "PRACTICE_STORAGE")
                prior.execute("SELECT seq FROM exercise_records LIMIT 1")
        self.book = Rehearsal(path, create=create)
        try:
            self._identity = path.stat()
            with self.store.transaction() as db:
                db.execute("""CREATE TABLE IF NOT EXISTS exercise_control (
                    id INTEGER PRIMARY KEY CHECK (id=1), owner TEXT NOT NULL,
                    stopped INTEGER NOT NULL CHECK(stopped IN (0,1)), revision INTEGER NOT NULL,
                    last_fill_ms INTEGER NOT NULL)""")
                db.execute("""CREATE TABLE IF NOT EXISTS exercise_records (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT, created_ms INTEGER NOT NULL,
                    plugin TEXT, event TEXT NOT NULL, review_id TEXT UNIQUE,
                    digest TEXT, terms TEXT, notional TEXT, expires_ms INTEGER,
                    finished_ms INTEGER, order_id TEXT UNIQUE)""")
                db.execute("CREATE INDEX IF NOT EXISTS exercise_status ON exercise_records(event,finished_ms)")
                db.execute("INSERT INTO exercise_control VALUES (1,?,0,1,0) "
                           "ON CONFLICT(id) DO UPDATE SET owner=excluded.owner,revision=revision+1", (self.owner,))
                # There is never a replay queue. An uncommitted confirmation died with its owner.
                db.execute("UPDATE exercise_records SET event='interrupted' WHERE event='pending'")
        except BaseException:
            self.book.close()
            raise

    @property
    def store(self):
        return self.book.store

    def matches(self, path):
        current = path.stat()
        return (current.st_dev, current.st_ino) == (self._identity.st_dev, self._identity.st_ino)

    def state(self, db):
        row = db.execute("SELECT * FROM exercise_control WHERE id=1").fetchone()
        require(row and row["owner"] == self.owner, "PRACTICE_OWNER_CHANGED")
        return {"stopped": bool(row["stopped"]), "controlRevision": row["revision"],
                "lastFillMs": row["last_fill_ms"]}

    @staticmethod
    def note(db, now, event, pid=None):
        db.execute("INSERT INTO exercise_records(created_ms,plugin,event) VALUES (?,?,?)", (now, pid, event))

    def stop(self, db, now, stopped):
        db.execute("UPDATE exercise_control SET stopped=?, revision=revision+1 WHERE id=1", (int(stopped),))
        if stopped:
            db.execute("UPDATE exercise_records SET event='stopped',finished_ms=? WHERE event='pending'", (now,))
        self.note(db, now, "stopped" if stopped else "resumed")

    @staticmethod
    def discard(db, now, pid, reason="cancelled"):
        db.execute("UPDATE exercise_records SET event=?,finished_ms=? WHERE event='pending' AND plugin=?",
                   (reason, now, pid))

    @staticmethod
    def expire(db, now, pending):
        for row in db.execute("SELECT plugin,review_id,created_ms,expires_ms FROM exercise_records "
                              "WHERE event='pending'").fetchall():
            if not row["created_ms"] <= now < row["expires_ms"]:
                Journal.discard(db, now, row["plugin"], "expired")
            elif row["review_id"] not in pending:
                Journal.discard(db, now, row["plugin"], "revoked")

    @staticmethod
    def remaining(db, now):
        day = now // DAY_MS * DAY_MS
        rows = db.execute("SELECT notional FROM exercise_records WHERE event='filled' "
                          "AND finished_ms>=? AND finished_ms<?", (day, day + DAY_MS))
        return DAILY_CAP - sum((Decimal(r["notional"]) for r in rows), Decimal(0))

    def _match(self, db, card, review_id, now, base, side, quantity, price):
        qty, px = money(quantity), money(price)
        card.validate(base, side, qty, px)
        state = self.state(db)
        require(not state["stopped"], "PRACTICE_STOPPED")
        require(now >= state["lastFillMs"], "PRACTICE_CLOCK")
        left = self.remaining(db, now)
        require(qty * px <= left, "PRACTICE_DAILY_LIMIT")
        return {
            **self.book.match(db, client_id="ord_" + review_id[:20], base=base,
                              side=side, quantity=qty, price=px, now_ms=now),
            "feeRate": TERMS["takerFeeRate"], "remainingAfter": dec_str(left - qty * px),
        }

    def preview(self, db, now, card: Card, grant: Access, body):
        review_id = secrets.token_hex(16)
        assert grant.arm is not None
        deadline = min(now + REVIEW_MS, (now // DAY_MS + 1) * DAY_MS, grant.read.end, grant.arm.end)
        cursor = self.store.state_cursor()
        # Use the real order path for the quote, including fee, margin and position checks.
        db.execute("SAVEPOINT quote")
        try:
            terms = self._match(db, card, review_id, now, body["base"], body["side"],
                                body["quantity"], body["price"])
        finally:
            db.execute("ROLLBACK TO quote")
            db.execute("RELEASE quote")
        data = {
            "schema": "candlescope.practice-review/1", "reviewId": review_id,
            "actor": card.actor, "accountId": self.book.account_id, "cursor": cursor,
            "createdMs": now, "expiresMs": deadline, "quote": "USDT", "terms": terms,
        }
        digest = canonical_sha256(data)
        self.discard(db, now, card.pid, "replaced")
        db.execute("""INSERT INTO exercise_records
            (created_ms, plugin, event, review_id, digest, terms, notional, expires_ms)
            VALUES (?,?,'pending',?,?,?,?,?)""",
            (now, card.pid, review_id, digest, json.dumps(data), terms["notional"], deadline))
        return {**data, "digest": digest}

    @staticmethod
    def lookup(db, review_id, digest):
        row = db.execute("SELECT * FROM exercise_records WHERE review_id=?", (review_id,)).fetchone()
        require(row and row["digest"] == digest, "PRACTICE_STALE")
        data = json.loads(row["terms"])
        require(canonical_sha256(data) == digest and data["reviewId"] == review_id,
                "PRACTICE_MISMATCH")
        return row, data

    def check(self, db, now, card: Card, data):
        require(data["actor"] == card.actor and data["accountId"] == self.book.account_id
                and data["cursor"] == self.store.state_cursor(), "PRACTICE_STALE")
        require(data["createdMs"] <= now < data["expiresMs"], "PRACTICE_EXPIRED")
        require(not self.state(db)["stopped"], "PRACTICE_STOPPED")

    def fill(self, db, now, card, data, verify):
        self.check(db, now, card, data)
        r, agreed = data["reviewId"], data["terms"]
        actual = self._match(db, card, r, now, agreed["base"], agreed["side"],
                             agreed["quantity"], agreed["price"])
        require(actual == agreed, "PRACTICE_MISMATCH")
        # A failing guard, audit write or COMMIT rolls the native cursor, order and fill back together.
        verify()
        order_id = "ord_" + r[:20]
        updated = db.execute("UPDATE exercise_records SET event='filled',finished_ms=?,order_id=? "
                             "WHERE review_id=? AND event='pending'", (now, order_id, r))
        require(updated.rowcount == 1, "PRACTICE_STALE")
        db.execute("UPDATE exercise_control SET last_fill_ms=? WHERE id=1", (now,))
        db.execute("UPDATE exercise_records SET event='stale',finished_ms=? WHERE event='pending'", (now,))
        return {"status": "filled", "reviewId": r, "orderId": order_id, "filledAtMs": now}

    @staticmethod
    def history(db, before):
        rows = db.execute("SELECT * FROM exercise_records WHERE seq<? ORDER BY seq DESC LIMIT 21",
                          (before or 2**53,)).fetchall()
        items = []
        for r in rows[:20]:
            review = None
            if r["review_id"]:
                _, review = Journal.lookup(db, r["review_id"], r["digest"])
                review = {**review, "digest": r["digest"]}
            items.append({
                "number": r["seq"], "createdMs": r["created_ms"], "finishedMs": r["finished_ms"],
                "pluginId": r["plugin"], "event": r["event"], "orderId": r["order_id"], "review": review,
            })
        return {"records": items, "next": items[-1]["number"] if len(rows) > 20 else None}
