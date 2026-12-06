"""Bounded creation intent in the same transaction domain as financial state.

The controller owns workers, source copies and prefix fences. This journal owns
the first cutoff and idempotency, and fences stale preparation before publication.
"""
from __future__ import annotations

from dataclasses import replace
from collections.abc import Mapping
import json
import uuid

from app.data_engine.storage.prefix_watches import PrefixReceipt
from .continuous_grid import bar_grid
from .continuous_store import _text, _counter, _wire, fail, MAX_DEFINITION_BYTES
from .continuous_waits import waiting_code, waiting_error

STEP = 60_000
MAX_INPUT_METADATA = 32_768
MAX_CREATION_DEFINITION_BYTES = 64 * 1024 * 1024
SUMMARY = "request_key,run_id,mode,from_ms,cutoff_ms,dataset_id,revision,phase,error_json"


def _grid(definition):
    """The bar grid of a market definition's series (B-333)."""
    series = definition.get("source_series")
    if not isinstance(series, list) or len(series) != 11 or type(series[3]) is not str:
        raise fail("CONTINUOUS_INPUT_INVALID","Reserve a preflighted market definition before fixing input")
    return bar_grid(series[3])


def create_schema(db):
    db.execute("""CREATE TABLE creation_requests (
        request_key TEXT PRIMARY KEY,run_id TEXT NOT NULL UNIQUE,mode TEXT NOT NULL,
        from_ms INTEGER NOT NULL,cutoff_ms INTEGER NOT NULL,dataset_id TEXT,
        definition_json TEXT,revision INTEGER NOT NULL,phase TEXT NOT NULL,
        watch_json TEXT,input_json TEXT,error_json TEXT)""")


def _summary(row):
    if row is None:raise fail("CONTINUOUS_CREATION_NOT_FOUND","Unknown continuing creation request")
    result={name:row[name] for name in SUMMARY.split(",")}
    result["error"]=json.loads(result.pop("error_json") or "null")
    return result


class ContinuousCreationJournal:
    def __init__(self,store):self.store=store

    def _notify(self,key,run_id):
        self.store.updates.notify(run_id)
        self.store.updates.notify("creation:"+key)

    def _row(self,key):
        if self.store.closed:raise fail("CONTINUOUS_STORE_CLOSED","Continuous strategy store is closed")
        return self.store.db.execute("SELECT * FROM creation_requests WHERE request_key=?",(key,)).fetchone()

    def _definition(self,row):
        if row["definition_json"] is not None:return json.loads(row["definition_json"])
        value=self.store.db.execute("SELECT definition_json FROM runs WHERE id=?",(row["run_id"],)).fetchone()
        if value is None:raise fail("CONTINUOUS_CHECKPOINT_CORRUPT","Committed creation lost its run definition")
        definition=json.loads(value[0]);definition.pop("initial_snapshot",None)
        return definition

    def _describe(self,row):
        return {**_summary(row),"definition":self._definition(row),
            "watch":json.loads(row["watch_json"] or "null"),"input":json.loads(row["input_json"] or "null")}

    def describe(self,key):
        with self.store.lock:return self._describe(self._row(key))

    def summary_for_run(self,run_id):
        """Creation progress without decoding its owned source/initial input."""
        _text(run_id,128)
        with self.store.lock:
            if self.store.closed:raise fail("CONTINUOUS_STORE_CLOSED","Continuous strategy store is closed")
            row=self.store.db.execute("SELECT "+SUMMARY+" FROM creation_requests WHERE run_id=?",(run_id,)).fetchone()
            return None if row is None else _summary(row)

    def summary(self,key):
        _text(key,128)
        with self.store.lock:
            if self.store.closed:raise fail("CONTINUOUS_STORE_CLOSED","Continuous strategy store is closed")
            return _summary(self.store.db.execute("SELECT "+SUMMARY+" FROM creation_requests WHERE request_key=?",(key,)).fetchone())

    def list_pending(self):
        with self.store.lock:
            if self.store.closed:raise fail("CONTINUOUS_STORE_CLOSED","Continuous strategy store is closed")
            return [_summary(row) for row in self.store.db.execute(
                "SELECT "+SUMMARY+" FROM creation_requests WHERE phase!='COMMITTED' ORDER BY request_key")]

    def _pending_count(self,exclude=None):
        return self.store.db.execute("SELECT count(*) FROM creation_requests WHERE phase NOT IN ('COMMITTED','CANCELLED') AND request_key IS NOT ?",
                                     (exclude,)).fetchone()[0]

    def reserve(self,key,*,definition,mode,cutoff_ms,from_ms=None):
        _text(key,128);_counter(cutoff_ms)
        if not isinstance(definition,Mapping) or "initial_snapshot" in definition or definition.get("source_kind")!="MARKET_BAR":
            raise fail("CONTINUOUS_INPUT_INVALID","Reserve a preflighted market definition before fixing input")
        grid=_grid(definition)
        if type(mode) is not str or mode not in {"HISTORY_LIVE","LIVE_ONLY"} or not grid.closes_bar(cutoff_ms):
            raise fail("CONTINUOUS_INPUT_INVALID","Creation requires the exact close of a bar of the run's interval")
        wire=_wire(definition,MAX_DEFINITION_BYTES)
        if mode=="HISTORY_LIVE":
            _counter(from_ms)
            if from_ms < STEP or not grid.aligned(from_ms):
                raise fail("CONTINUOUS_INPUT_INVALID","Creation history must be a bounded nonempty window of closed bars")
        elif from_ms is not None:
            raise fail("CONTINUOUS_INPUT_INVALID","Pure live creation cannot initialize chart history")
        with self.store._transaction():
            row=self._row(key)
            if row is not None:
                if (row["mode"]!=mode or (mode=="HISTORY_LIVE" and row["from_ms"]!=from_ms)
                        or _wire(self._definition(row),MAX_DEFINITION_BYTES)!=wire):
                    raise fail("CONTINUOUS_COMMIT_CONFLICT","Creation key already owns different code or conditions")
                return self._describe(row)  # Never move the first cutoff on retry.
            if mode=="HISTORY_LIVE" and not 1<=grid.count(from_ms,cutoff_ms)<=200_000:
                raise fail("CONTINUOUS_INPUT_INVALID","Creation history must be a bounded nonempty window of closed bars")
            if self.store.db.execute("SELECT count(*) FROM runs").fetchone()[0]+self._pending_count()>=self.store.max_runs:
                raise fail("BUDGET_EXCEEDED","Continuing creation capacity reached")
            if self.store.db.execute("SELECT count(*) FROM creation_requests").fetchone()[0]>=self.store.max_runs*4:
                raise fail("BUDGET_EXCEEDED","Continuing creation identity retention capacity reached")
            used=self.store.db.execute("SELECT COALESCE(SUM(LENGTH(CAST(definition_json AS BLOB))),0) FROM creation_requests").fetchone()[0]
            if used+len(wire.encode("utf-8"))>MAX_CREATION_DEFINITION_BYTES:
                raise fail("BUDGET_EXCEEDED","Continuing preparation definition budget reached")
            run_id="cs_"+uuid.uuid4().hex
            dataset_id="local-"+uuid.uuid4().hex if mode=="HISTORY_LIVE" else None
            self.store.db.execute("INSERT INTO creation_requests VALUES(?,?,?,?,?,?,?,1,'REQUESTED',NULL,NULL,NULL)",
                (key,run_id,mode,from_ms if mode=="HISTORY_LIVE" else cutoff_ms+1,cutoff_ms,dataset_id,wire))
            result=self._describe(self._row(key))
        self._notify(key,run_id)
        return result

    def _expected(self,key,revision):
        _counter(revision);row=self._row(key);_summary(row)
        if row["revision"]!=revision or row["phase"] in {"FAILED","COMMITTED","PAUSED","CANCELLED"}:
            raise fail("CONTINUOUS_COMMIT_CONFLICT","Creation preparation changed or is no longer open")
        return row

    @staticmethod
    def _point(row,definition,value):
        point=PrefixReceipt.from_dict(value)
        if (point.owner!="strategy:"+row["run_id"] or point.series!=tuple(definition.get("source_series",()))
                or point.from_ms!=row["from_ms"]):
            raise fail("CONTINUOUS_INPUT_INVALID","Creation source receipt belongs to a different run or window")
        return point

    def register_watch(self,key,*,revision,receipt):
        raw=_wire(receipt,MAX_INPUT_METADATA)
        with self.store._transaction():
            row=self._expected(key,revision)
            if row["phase"]!="REQUESTED":raise fail("CONTINUOUS_NOT_READY","Creation already owns a source watch")
            point=self._point(row,self._definition(row),json.loads(raw))
            if point.through_ms!=row["from_ms"]-1 or point.acquisition!=0:
                raise fail("CONTINUOUS_INPUT_INVALID","Creation requires its original unprocessed source watch")
            self.store.db.execute("UPDATE creation_requests SET watch_json=?,revision=revision+1,phase=? WHERE request_key=?",
                (raw,"READY" if row["mode"]=="LIVE_ONLY" else "WATCHED",key))
            result=self._describe(self._row(key))
        self._notify(key,row["run_id"])
        return result

    def freeze_input(self,key,*,revision,descriptor,proof):
        if not isinstance(descriptor,Mapping) or not isinstance(proof,Mapping):
            raise fail("CONTINUOUS_INPUT_INVALID","Frozen creation requires its descriptor and source proof")
        raw=_wire({"descriptor":descriptor,"proof":proof},MAX_INPUT_METADATA)
        with self.store._transaction():
            row=self._expected(key,revision)
            if row["phase"]!="WATCHED" or row["mode"]!="HISTORY_LIVE":
                raise fail("CONTINUOUS_NOT_READY","Only uninitialized history may publish a frozen input")
            definition=self._definition(row);point=self._point(row,definition,proof)
            original=PrefixReceipt.from_dict(json.loads(row["watch_json"]))
            if (point.incarnation!=original.incarnation or point.through_ms!=row["cutoff_ms"]
                    or point.acquisition<=original.acquisition or point.version<original.version
                    or descriptor.get("dataset_id")!=row["dataset_id"]
                    or descriptor.get("interval")!=definition["source_series"][3] or descriptor.get("from_ms")!=row["from_ms"]
                    or descriptor.get("through_ms")!=row["cutoff_ms"] or descriptor.get("source_version")!=point.version
                    or not isinstance(descriptor.get("data_epoch"),str) or not 1<=len(descriptor["data_epoch"])<=256):
                raise fail("CONTINUOUS_INPUT_INVALID","Frozen input must preserve the reserved source window and identity")
            self.store.db.execute("UPDATE creation_requests SET input_json=?,revision=revision+1,phase='READY' WHERE request_key=?",(raw,key))
            result=self._describe(self._row(key))
        self._notify(key,row["run_id"])
        return result

    def creation_context(self,key):
        with self.store.lock:
            row=self._row(key);result=self._describe(row)
            if row["phase"] not in {"READY","COMMITTED"}:
                raise fail("CONTINUOUS_NOT_READY","Creation has not fixed its input")
            proof=result["input"]["proof"] if result["input"] else result["watch"]
            point=PrefixReceipt.from_dict(proof)
            if result["input"]:result["definition"]["initial_snapshot"]=result["input"]["descriptor"]
            return {**result,"proof":point,"receipt":replace(point,through_ms=row["from_ms"]-1)}

    def fail(self,key,*,revision,code,message):
        error=_wire({"code":_text(code,64),"message":str(message)[:256]},1024)
        with self.store._transaction():
            row=self._row(key);summary=_summary(row);_counter(revision)
            # A waiting preparation can fail too: its connection was revoked.
            if row["revision"]!=revision or waiting_code(summary) is None:row=self._expected(key,revision)
            self.store.db.execute("UPDATE creation_requests SET phase='FAILED',revision=revision+1,error_json=? WHERE request_key=?",(error,key))
            result=self._describe(self._row(key))
        self._notify(key,row["run_id"])
        return result

    def retry_failed(self,key,*,revision,refresh_input=False):
        _counter(revision)
        if type(refresh_input) is not bool:raise fail("CONTINUOUS_INPUT_INVALID","Input refresh must be explicit")
        with self.store._transaction():
            row=self._row(key);_summary(row)
            if row["phase"]!="FAILED" or row["revision"]!=revision:
                raise fail("CONTINUOUS_COMMIT_CONFLICT","Creation failure changed or retry was not explicit")
            input_json=None if refresh_input else row["input_json"]
            phase="READY" if input_json or (row["mode"]=="LIVE_ONLY" and row["watch_json"]) else "WATCHED" if row["watch_json"] else "REQUESTED"
            self.store.db.execute("UPDATE creation_requests SET phase=?,input_json=?,revision=revision+1,error_json=NULL WHERE request_key=?",(phase,input_json,key))
            result=self._describe(self._row(key))
        self._notify(key,row["run_id"])
        return result

    def defer(self,key,*,revision,code,message,refresh_input=False):
        """Wait/reacquire only before an account exists, retaining first cutoff."""
        if type(refresh_input) is not bool:raise fail("CONTINUOUS_INPUT_INVALID","Input refresh must be explicit")
        error=_wire({"code":_text(code,64),"message":str(message)[:256]},1024)
        with self.store._transaction():
            row=self._expected(key,revision)
            phase="WATCHED" if refresh_input and row["mode"]=="HISTORY_LIVE" and row["watch_json"] else row["phase"]
            self.store.db.execute("UPDATE creation_requests SET phase=?,input_json=?,revision=revision+1,error_json=? WHERE request_key=?",
                (phase,None if refresh_input else row["input_json"],error,key))
            result=self._describe(self._row(key))
        self._notify(key,row["run_id"])
        return result

    def wait_preparation(self,key,*,revision,code):
        """Pause with the reason the preparation continues from by itself (``continuous_waits``)."""
        error=_wire(waiting_error(code),1024)
        with self.store._transaction():
            row=self._row(key);summary=_summary(row);_counter(revision)
            if row["revision"]!=revision or waiting_code(summary) is None:row=self._expected(key,revision)
            elif summary["error"]["code"]==code:return self._describe(row)
            self.store.db.execute("UPDATE creation_requests SET phase='PAUSED',revision=revision+1,error_json=? WHERE request_key=?",(error,key))
            result=self._describe(self._row(key))
        self._notify(key,row["run_id"])
        return result

    def pause_preparation(self,key,*,revision):
        with self.store._transaction():
            row=self._row(key);waits=waiting_code(_summary(row)) is not None;_counter(revision)
            if row["phase"]=="PAUSED" and row["revision"]==revision:
                if not waits:return self._describe(row)
            else:row=self._expected(key,revision)
            # The user's own pause has no reason to continue from.
            self.store.db.execute("UPDATE creation_requests SET phase='PAUSED',revision=revision+1,"
                "error_json=CASE WHEN ? THEN NULL ELSE error_json END WHERE request_key=?",(waits,key))
            result=self._describe(self._row(key))
        self._notify(key,row["run_id"])
        return result

    def resume_preparation(self,key,*,revision):
        with self.store._transaction():
            row=self._row(key);_summary(row);_counter(revision)
            if row["phase"]!="PAUSED" or row["revision"]!=revision:
                raise fail("CONTINUOUS_COMMIT_CONFLICT","Preparation pause changed")
            phase="READY" if row["input_json"] or (row["mode"]=="LIVE_ONLY" and row["watch_json"]) else "WATCHED" if row["watch_json"] else "REQUESTED"
            self.store.db.execute("UPDATE creation_requests SET phase=?,revision=revision+1,error_json=NULL WHERE request_key=?",(phase,key))
            result=self._describe(self._row(key))
        self._notify(key,row["run_id"])
        return result

    def cancel_preparation(self,key,*,revision):
        with self.store._transaction():
            row=self._row(key);waits=waiting_code(_summary(row)) is not None;_counter(revision)
            if row["phase"]=="CANCELLED" and row["revision"]==revision:return self._describe(row)
            if row["phase"]=="COMMITTED" or row["revision"]!=revision:
                raise fail("CONTINUOUS_COMMIT_CONFLICT","Cancel the committed account through its execution owner")
            # A cancelled preparation no longer continues: the reason it waited for is over.
            self.store.db.execute("UPDATE creation_requests SET phase='CANCELLED',revision=revision+1,"
                "error_json=CASE WHEN ? THEN NULL ELSE error_json END WHERE request_key=?",(waits,key))
            result=self._describe(self._row(key))
        self._notify(key,row["run_id"])
        return result

    def clear_cancelled_input(self,key,*,revision):
        with self.store._transaction():
            row=self._row(key);_summary(row);_counter(revision)
            if row["phase"]!="CANCELLED" or row["revision"]!=revision:
                raise fail("CONTINUOUS_COMMIT_CONFLICT","Cancelled preparation changed during cleanup")
            self.store.db.execute("UPDATE creation_requests SET watch_json=NULL,input_json=NULL,revision=revision+1 WHERE request_key=?",(key,))
            result=self._describe(self._row(key))
        self._notify(key,row["run_id"])
        return result

    def guard_creation(self,claim,*,run_id,definition,mode,data_revision,event_time_ms):
        """Read under the caller's financial transaction (or initial retry read)."""
        if not isinstance(claim,tuple) or len(claim)!=2:raise fail("CONTINUOUS_INPUT_INVALID","Creation requires a key and revision")
        key,revision=claim;_text(key,128);_counter(revision)
        context=self.creation_context(key)
        if (context["phase"]!="COMMITTED" and context["revision"]!=revision) or (
                context["run_id"]!=run_id or context["mode"]!=mode or event_time_ms!=context["from_ms"]-1
                or data_revision!=context["receipt"].incarnation
                or _wire(definition,MAX_DEFINITION_BYTES)!=_wire(context["definition"],MAX_DEFINITION_BYTES)):
            raise fail("CONTINUOUS_COMMIT_CONFLICT","Stale preparation cannot publish a different continuing account")
        return key

    def _commit_creation(self,key):
        # Same SQLite transaction as the first financial checkpoint. The run
        # now owns the sole source/code definition; retain only small intent metadata.
        self.store.db.execute("UPDATE creation_requests SET phase='COMMITTED',definition_json=NULL,revision=revision+1 WHERE request_key=? AND phase='READY'",(key,))

    def list_unstarted(self):
        """Durable launch intent after create committed but before Runtime start.

        Explicit pause records a new financial revision even at initial PAUSED,
        so it cannot be mistaken for this crash window on application restart.
        """
        with self.store.lock:
            if self.store.closed:raise fail("CONTINUOUS_STORE_CLOSED","Continuous strategy store is closed")
            return [row[0] for row in self.store.db.execute("SELECT r.id FROM creation_requests c JOIN runs r ON r.id=c.run_id "
                "WHERE c.phase='COMMITTED' AND r.phase='PAUSED' AND r.generation=1 AND r.revision=1 ORDER BY r.id")]

    def initial_start_pending(self,run_id):
        with self.store.lock:
            if self.store.closed:raise fail("CONTINUOUS_STORE_CLOSED","Continuous strategy store is closed")
            return self.store.db.execute("SELECT 1 FROM creation_requests c JOIN runs r ON r.id=c.run_id "
                "WHERE r.id=? AND c.phase='COMMITTED' AND r.phase='PAUSED' AND r.generation=1 AND r.revision=1",
                (run_id,)).fetchone() is not None

    def initial_start_state(self,run_id):
        """Observe the cursor and durable launch intent under one owner lock.

        Resume can change PAUSED/revision1 between separate reads. Combining
        that old row with the new intent state would falsely report completion.
        """
        with self.store.lock:
            row=self.store.summary(run_id)
            return row,row["phase"]=="PAUSED" and self.initial_start_pending(run_id)
