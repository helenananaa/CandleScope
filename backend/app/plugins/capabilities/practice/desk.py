"""One short-lived authorization per local publisher activation.

The unified owner serializes live decisions, while its registry lock fences
concurrent installs. The isolated ledger never sends a request to a plugin.
"""
from __future__ import annotations

import asyncio
import logging
import secrets
import time
from decimal import localcontext

from candlescope_plugin_sdk.platform_v2 import canonical_sha256

from app.trading_accounts.models import TradingAccountError, dec_str

from . import accounts
from .contract import (
    ARM_MS, DAILY_CAP, DAY_MS, EXERCISE, HOST_CAP, MIN_NOTIONAL, READ_MS, REVIEW_MS,
    SESSION, TARGET, TRADING, Access, Lease, Refused, reference, require, shape,
)
from .journal import Journal

NATIVE = ("inspect", "confirm", "decline")
MAX_WAITERS = 8
logger = logging.getLogger(__name__)


class PracticeDesk:
    def __init__(self, runtime, native_key):
        self.runtime = runtime
        self._native_key = native_key
        self.clock = lambda: time.time_ns() // 1_000_000
        self.monotonic = time.monotonic
        self.grants: dict[str, Access] = {}
        self.journal: Journal | None = None
        self.waiters = 0
        self.failure = False
        self.stop_requests = 0

    def forget(self, pid):
        self.grants.pop(pid, None)

    def close(self):
        self.grants.clear()
        if self.journal:
            self.journal.book.close()
            self.journal = None

    def _ledger(self):
        store = self.runtime.store
        path = store.root / "rehearsal" / "practice.sqlite3"
        for suffix in ("", "-wal", "-shm", "-journal"):
            entry = path.with_name(path.name + suffix)
            store._check_path(entry)
            if entry.exists():
                require(entry.is_file() and entry.stat().st_nlink == 1, "PRACTICE_STORAGE")
        if self.journal is None:
            self.journal = Journal(path)
        else:
            require(path.is_file() and self.journal.matches(path), "PRACTICE_STORAGE")
        return self.journal

    async def dispatch(self, body, *, native_key=None, background=False):
        require(isinstance(body, dict) and isinstance(body.get("action"), str))
        action = body["action"]
        if native_key is not None or action in NATIVE:
            require(action in NATIVE and isinstance(native_key, str) and native_key.isascii()
                    and secrets.compare_digest(native_key, self._native_key), "PRACTICE_NATIVE_REQUIRED")
        require(not background or action == "status")
        if action == "stop":
            shape(body, {"controlRevision"}, other={"controlRevision"})
            require(type(body["controlRevision"]) is int and body["controlRevision"] > 0)
        require(self.waiters < MAX_WAITERS + int(action == "stop"), "BUSY")
        self.waiters += 1
        if action == "stop":
            # A stop waiting on the ledger may still abort a tentative fill.
            self.stop_requests += 1
        try:
            async with self.runtime.lock:
                require(self.runtime.ready and not self.runtime.safe_mode
                        and self.runtime.store.local_publishers is not None, "PRACTICE_DISABLED")
                # Cancelling an HTTP waiter cannot free a lifecycle lock while a
                # background ledger transaction still owns that activation.
                job = asyncio.create_task(asyncio.to_thread(self._dispatch, body))
                try:
                    return await asyncio.shield(job)
                except asyncio.CancelledError:
                    await asyncio.gather(job, return_exceptions=True)
                    raise
        finally:
            if action == "stop":
                self.stop_requests -= 1
            self.waiters -= 1

    def _dispatch(self, body):
        try:
            if body["action"] == "stop":
                # A broken publisher registry or archived ordinary account must
                # never prevent an emergency pause of this independent ledger.
                for grant in self.grants.values():
                    grant.disarm()
                book = self._ledger()
                with book.store.transaction() as db:
                    book.state(db)
                    book.stop(db, self.clock(), True)
                    state = book.state(db)
                    return {"stopped": True, "controlRevision": state["controlRevision"]}
            with self.runtime.store.locked_snapshot() as registry, localcontext() as ctx:
                ctx.prec = 48
                book = self._ledger()
                now, mono = self.clock(), self.monotonic()
                cards = accounts.active_cards(self.runtime, registry)
                self._expire(cards, now, mono)
                with book.store.transaction() as db:
                    book.state(db)
                    book.expire(db, now, {g.pending[0] for g in self.grants.values() if g.pending})
                    result = self._operate(db, registry, cards, body, now, mono)
                return result
        except Refused as exc:
            if str(exc) in ("PRACTICE_STORAGE", "PRACTICE_OWNER_CHANGED"):
                self.grants.clear()
                self.failure = True
            raise
        except TradingAccountError as exc:
            raise Refused(exc.code) from None
        except Exception as exc:
            # Uncertain persistence cannot leave a still-armed session.
            logger.error("Practice ledger unavailable (%s). Exercise stopped.", type(exc).__name__)
            self.grants.clear()
            self.failure = True
            raise Refused("PRACTICE_STORAGE") from None

    def _expire(self, cards, now, mono):
        for pid, grant in list(self.grants.items()):
            if pid not in cards or grant.actor != cards[pid].actor or not grant.read.valid(now, mono):
                self.forget(pid)
            elif grant.arm and not grant.arm.valid(now, mono):
                grant.disarm()
            elif grant.pending and mono >= grant.pending[2]:
                grant.pending = None

    def _status(self, db, cards):
        j = self.journal
        state = j.state(db)
        granted = [(p, g) for p, g in self.grants.items() if g.account != EXERCISE]
        native = None
        if granted:
            native, eligible = accounts.native_state(accounts.native_accounts(self.runtime))
            for pid, grant in granted:
                if not native or grant.account not in eligible or native["epoch"] != grant.epoch:
                    self.forget(pid)
            if not any(g.account != EXERCISE for g in self.grants.values()):
                native = None
        # The background status endpoint never publishes balances, selectors
        # or reusable grants. It only signals when the open UI must refresh.
        return {
            "change": canonical_sha256({
                "cards": [c.actor for c in cards.values()], "owner": j.owner,
                "grants": [g.wire() for g in self.grants.values()],
                "revision": state["controlRevision"], "cursor": j.store.state_cursor(),
                "failed": self.failure, "native": native, "day": self.clock() // DAY_MS,
            }),
            "stopped": state["stopped"] or self.failure, "controlRevision": state["controlRevision"],
        }

    def _operate(self, db, registry, cards, body, now, mono):
        j = self.journal
        action = body["action"]
        if action == "status":
            shape(body, set())
            return self._status(db, cards)
        if action == "open":
            shape(body, set())
            return {
                **self._status(db, cards), "nowMs": now, "restartRequired": self.failure,
                "accounts": accounts.choices(accounts.native_accounts(self.runtime)),
                "cards": [
                    {"actor": c.actor, "title": c.title, "sections": c.sections, "ticket": c.ticket,
                     "grant": self.grants[c.pid].wire() if c.pid in self.grants else None}
                    for c in cards.values()
                ],
                "limits": {"perOrder": dec_str(HOST_CAP), "minimum": dec_str(MIN_NOTIONAL),
                           "daily": dec_str(DAILY_CAP), "remaining": dec_str(j.remaining(db, now)),
                           "readMs": READ_MS, "armMs": ARM_MS, "reviewMs": REVIEW_MS},
            }
        if action == "history":
            shape(body, {"before"}, other={"before"})
            require(type(body["before"]) is int and 0 <= body["before"] < 2**53)
            return j.history(db, body["before"])
        if action == "resume":
            shape(body, {"controlRevision"}, other={"controlRevision"})
            # Stale windows may still stop trading. Resuming requires the
            # exact control state and never restores an existing arm.
            control = j.state(db)
            require(not self.failure and control["stopped"] and type(body["controlRevision"]) is int
                    and body["controlRevision"] == control["controlRevision"], "PRACTICE_STALE")
            for grant in self.grants.values():
                grant.disarm()
            j.stop(db, now, False)
            return self._status(db, cards)
        if action in NATIVE or action == "discard":
            return self._decision(db, registry, cards, body, now, mono)

        pid = body.get("pluginId")
        require(isinstance(pid, str))
        card = cards.get(pid)
        require(card and all(body.get(k) == card.actor[k] for k in TARGET), "ACTIVATION_CHANGED")
        grant = self.grants.get(pid)
        if action == "grant":
            shape(body, TARGET | {"account", "sections", "previous"}, other={"sections", "previous"})
            fields = body["sections"]
            require(isinstance(fields, list) and fields and fields == [k for k in card.sections if k in fields],
                    "PRACTICE_SCOPE")
            require(body["previous"] == (grant.read.token if grant else None), "PRACTICE_GRANT")
            epoch = accounts.account_epoch(j.book, accounts.native_accounts(self.runtime), body["account"])
            grant = Access(card.actor, body["account"], epoch, fields, Lease.issue(now, mono, READ_MS))
            j.discard(db, now, pid, "revoked")
            j.note(db, now, "granted", pid)
            self.grants[pid] = grant
            return grant.wire()
        require(grant and grant.read.token == body.get("grantId"), "PRACTICE_GRANT")
        if action == "revoke":
            shape(body, SESSION)
            self.forget(pid)
            j.discard(db, now, pid, "revoked")
            j.note(db, now, "revoked", pid)
            return {"revoked": True}
        if action == "read":
            shape(body, SESSION)
            result = accounts.read(j.book, accounts.native_accounts(self.runtime), grant, now)
            require(grant.read.valid(self.clock(), self.monotonic())
                    and accounts.card_from(self.runtime, pid, registry) == card, "PRACTICE_GRANT")
            return result

        require(grant.account == EXERCISE and card.ticket and {"funds", "positions"} <= set(grant.sections),
                "PRACTICE_READ_ONLY")
        state = j.state(db)
        require(not self.failure and not state["stopped"], "PRACTICE_STOPPED")
        if action == "arm":
            shape(body, SESSION | {"ticketId", "controlRevision"}, other={"controlRevision"})
            require(body["ticketId"] == card.actor["ticketId"] and not grant.arm
                    and type(body["controlRevision"]) is int and body["controlRevision"] == state["controlRevision"],
                    "PRACTICE_STALE")
            grant.arm = Lease.issue(now, mono, min(ARM_MS, grant.read.end - now))
            j.note(db, now, "armed", pid)
            return grant.wire()
        require(grant.arm and grant.arm.token == body.get("armId"), "PRACTICE_DISARMED")
        if action == "disarm":
            shape(body, TRADING)
            grant.disarm()
            j.discard(db, now, pid, "revoked")
            j.note(db, now, "disarmed", pid)
            return grant.wire()
        require(action == "prepare")
        shape(body, TRADING | {"ticketId", "base", "side", "quantity", "price", "sequence"},
              other={"sequence", "price", "quantity"})
        cursor = j.store.state_cursor()
        require(body["ticketId"] == card.actor["ticketId"] and grant.epoch == cursor["epoch"]
                and type(body["sequence"]) is int and body["sequence"] == cursor["sequence"], "PRACTICE_STALE")
        data = j.preview(db, now, card, grant, body)
        grant.pending = (data["reviewId"], data["digest"], mono + (data["expiresMs"] - now) / 1000)
        return data

    def _decision(self, db, registry, cards, body, now, mono):
        j = self.journal
        key, digest = reference(body)
        row, data = j.lookup(db, key, digest)
        if row["event"] == "filled" and body["action"] == "confirm":
            return {"status": "filled", "reviewId": key,
                    "orderId": row["order_id"], "filledAtMs": row["finished_ms"]}
        require(row["event"] == "pending", "PRACTICE_EXPIRED" if row["event"] == "expired" else "PRACTICE_STALE")
        pid = row["plugin"]
        grant = self.grants.get(pid)
        card = cards.get(pid)
        require(grant and grant.pending and grant.pending[:2] == (key, digest) and card, "PRACTICE_STALE")
        if body["action"] in ("discard", "decline"):
            grant.pending = None
            j.discard(db, now, pid)
            return {"status": "cancelled", "reviewId": key}
        require(grant.arm and grant.account == EXERCISE and not self.failure, "PRACTICE_DISARMED")
        j.check(db, now, card, data)
        if body["action"] == "inspect":
            return {**data, "digest": digest}

        def verify():
            require(not self.stop_requests, "PRACTICE_STOPPED")
            require(accounts.card_from(self.runtime, pid, registry) == card, "ACTIVATION_CHANGED")
            wall, elapsed = self.clock(), self.monotonic()
            require(grant.arm.valid(wall, elapsed) and grant.read.valid(wall, elapsed)
                    and data["createdMs"] <= wall < data["expiresMs"] and elapsed < grant.pending[2],
                    "PRACTICE_EXPIRED")

        result = j.fill(db, now, card, data, verify)
        for active in self.grants.values():
            active.pending = None
        return result
