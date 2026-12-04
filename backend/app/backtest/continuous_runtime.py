"""Bounded backend owners for existing continuing strategy runs.

Every actor owns one serial thread, market demand and a coalesced wake event.
It subscribes before reading; events carry no strategy input/result snapshots.
App lifecycle/control wiring and public creation are separate from this owner.
"""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
from functools import partial
import logging
import threading

from app.core.async_cleanup import finish_cleanup
from app.core.bounded_executor import BoundedExecutor,ExecutorBusyError
from app.core.executors import run_storage
from app.data_engine.data_manager.models import DataEventType,SeriesKey
from app.data_engine.series_identity import KlineSeriesIdentity
from .continuous_bar_host import ContinuousBarHost,ContinuousExecutionStopping
from .continuous_bar_source import ContinuousMarketBarSource
from .continuous_source_identity import affects_protected_prefix
from .continuous_waits import CONNECTIONS_OFF,CONNECTION_REVOKED,MODEL_CODES,NO_FREE_SLOT,failed_error,waiting_code,waiting_error
from .errors import BacktestError

logger=logging.getLogger(__name__)
WAKE_EVENTS={DataEventType.BAR_CLOSED,DataEventType.BAR_AMENDED,DataEventType.BACKFILL_COMPLETED,
    DataEventType.SOURCE_GAP,DataEventType.SOURCE_GAP_RESOLVED,DataEventType.STREAM_STARTED,
    DataEventType.STREAM_STOPPED,DataEventType.STREAM_ERROR}


async def _patient_storage(work):
    """What waits isn't failed or forgotten because the shared storage executor is full for a moment."""
    for _attempt in range(20):
        try:return await run_storage(work)
        except ExecutorBusyError:await asyncio.sleep(.25)
    return await run_storage(work)


class _Actor:
    def __init__(self, owner, run_id, definition, *, retry_failed):
        series=definition.get("source_series")
        if (definition.get("source_kind") != "MARKET_BAR" or not isinstance(series,list)
                or len(series)!=11 or any(not isinstance(value,str) or not value for value in series)):
            raise BacktestError("CONTINUOUS_INPUT_INVALID","A persistent complete market series identity is required")
        self.key=SeriesKey.create(series[2],series[3],exchange=series[0],market_type=series[1],
            identity=KlineSeriesIdentity(*series[4:]))
        self.owner,self.run_id=owner,run_id
        self.source=ContinuousMarketBarSource(owner.manager,owner.local_datasets,self.key,
            clock_ms=owner.clock_ms,auto_backfill=True)
        self.executor=BoundedExecutor("continuous-strategy",max_workers=1,max_pending=0)
        self.host=None
        self.retry_failed=retry_failed
        self.stopping=False
        self.wake=asyncio.Event()
        self.close_wakeup: asyncio.TimerHandle | None = None
        self.subscription=None
        self.demand_attempted=False
        self.stream_lost=False
        self.stream_unavailable=False
        self.interrupted=threading.Event()
        self.task=None

    @property
    def consumer_id(self):
        return "strategy:continuous:"+self.run_id

    async def _work(self, function):
        future=asyncio.wrap_future(self.executor.submit(function))
        try:
            return await asyncio.shield(future)
        except asyncio.CancelledError as cancelled:
            self.request_stop()
            try:
                await finish_cleanup(future)
            except BaseException:
                pass
            raise cancelled

    def request_stop(self):
        self.stopping=True
        self.source.request_stop()
        if self.close_wakeup is not None:
            self.close_wakeup.cancel()
            self.close_wakeup = None
        if self.host is not None:self.host.request_stop()
        self.wake.set()

    def _wake_after_close(self, boundary_ms: int):
        if self.stopping:
            return
        delay_ms = boundary_ms - self.owner.clock_ms()
        if delay_ms <= 0:
            self.wake.set()
        elif delay_ms <= self.source.grid.step_ms and self.close_wakeup is None:
            self.close_wakeup = asyncio.get_running_loop().call_later(
                delay_ms / 1000, self._close_boundary_reached, boundary_ms,
            )

    def _close_boundary_reached(self, boundary_ms: int):
        self.close_wakeup = None
        self._wake_after_close(boundary_ms)

    async def subscribe(self):
        async def changed(event):
            if event.event_type in {DataEventType.STREAM_STOPPED,DataEventType.STREAM_ERROR}:
                self.stream_unavailable=True
                self.interrupted.set()
            elif event.event_type==DataEventType.STREAM_STARTED:
                self.stream_unavailable=False
            elif event.event_type==DataEventType.SOURCE_GAP:
                self.interrupted.set()
            elif event.event_type in {DataEventType.BAR_AMENDED, DataEventType.BACKFILL_COMPLETED}:
                if await run_storage(self.mark_revised_prefix):
                    self.request_stop()
            elif event.event_type == DataEventType.BAR_CLOSED and event.bar is not None and event.bar.is_closed:
                # A source close can precede our bar boundary. Wake again when
                # the closed input becomes eligible, without moving the fence.
                boundary_ms = event.bar.time * 1000 + self.source.grid.step_ms
                if self.source.grid.aligned(boundary_ms):
                    self._wake_after_close(boundary_ms)
            self.wake.set()
        async def lost(_error):
            self.stream_lost=True
            self.interrupted.set()
            self.wake.set()
        if self.subscription is not None:
            await self.owner.manager.unsubscribe_async(self.subscription)
        self.subscription=await self.owner.manager.subscribe_async(changed,symbol=self.key.symbol,
            interval=self.key.interval,exchange=self.key.exchange,market_type=self.key.market_type,
            series_identity=self.key.identity,event_types=WAKE_EVENTS,continuity="gap_aware",on_recovery=lost)
        self.stream_lost=False

    def mark_revised_prefix(self):
        """Publish staleness from the durable watch while the strategy worker is busy."""
        host = self.host
        point = host.source_receipt if host is not None else None
        if self.stopping or point is None:
            return False
        watch = self.owner.manager.bars.prefixes.inspect(point.owner)
        if (watch is None or watch["incarnation"] != point.incarnation or watch["version"] <= point.version
                or not affects_protected_prefix(point, host.definition, watch["dirty_from_ms"], watch["dirty_through_ms"])):
            return False
        row = self.owner.store.summary(self.run_id)
        if (row["phase"] not in {"CATCHING_UP", "LIVE"} or row["data_revision"] != point.incarnation
                or row["event_time_ms"] != point.through_ms or row["generation"] != host.row["generation"]):
            return False
        try:
            self.owner.store.stop(self.run_id, generation=row["generation"], revision=row["revision"],
                phase="REPAIR_REQUIRED", error={"code":"CONTINUOUS_HISTORY_REVISED",
                    "message":"Processed input changed; committed result retained"})
        except BacktestError as failure:
            if failure.code not in {"CONTINUOUS_COMMIT_CONFLICT", "CONTINUOUS_NOT_READY"}:
                raise
            return False
        return True

    async def setup(self):
        await self.subscribe()
        self.demand_attempted=True
        await self.owner.manager.bars.ensure_stream(self.key.symbol,self.key.interval,
            exchange=self.key.exchange,market_type=self.key.market_type,series_identity=self.key.identity,
            consumer_id=self.consumer_id,focus_scope="background")
        if self.owner.closed or self.stopping:raise ContinuousExecutionStopping()
        self.wake.set()

    def check_input_control(self):
        if self.interrupted.is_set():
            raise BacktestError("CONTINUOUS_SOURCE_GAP","Market source changed availability during execution")

    def fail_owned(self, failure):
        if self.host is not None:
            self.host.fail_input(failure)
            if self.host.resources_closed:self.host=None
        else:
            try:
                row=self.owner.store.summary(self.run_id)
                if row["phase"] in {"PAUSED","LIVE","CATCHING_UP","FAILED"}:
                    self.owner.store.stop(self.run_id,generation=row["generation"],revision=row["revision"],phase="FAILED",
                        error={"code":str(getattr(failure,"code","CONTINUOUS_RESTORE_FAILED"))[:64],"message":str(failure)[:256]})
            except Exception:
                logger.exception("Could not record continuous restore failure; original recovery data retained")

    def _closed_boundary(self):
        return self.source.grid.closed_through(self.owner.clock_ms())

    def step(self, gaps, stream_unavailable):
        if self.stopping:raise ContinuousExecutionStopping()
        try:
            if self.host is not None and self.host.closed:
                self.host.close()
                self.host=None
            if self.host is None:
                self.host=ContinuousBarHost.resume(self.owner.store,self.run_id,self.owner.provider_factory,
                    retry_failed=self.retry_failed)
                self.retry_failed=False
                self.host.input_control=self.check_input_control
            # Bridge a stop that raced host construction/restore.
            if self.stopping:self.host.request_stop()
            through=self._closed_boundary()
            point=self.host.source_receipt
            if stream_unavailable or any(start<=through and end>=point.from_ms for start,end in gaps):
                raise BacktestError("CONTINUOUS_SOURCE_GAP","DataManager is repairing a retained source gap")
            batch=self.source.acquire(self.host,revealed_through_ms=through)
            batch.apply(self.host,self.owner.manager,current_source_boundary=self._closed_boundary)
            more = (bool(batch.events) and not batch.caught_up) or through < self._closed_boundary()
            return more,False
        except ContinuousExecutionStopping:
            raise
        except Exception as failure:
            self.owner.record_failure(self.run_id,failure)
            self.fail_owned(failure)
            phase=self.owner.store.summary(self.run_id)["phase"]
            return False,phase!="CATCHING_UP"

    def close_worker(self):
        try:
            if self.host is not None:self.host.close()
        finally:
            self.source.close()

    async def cleanup(self):
        self.request_stop()
        await self._work(self.close_worker)
        if self.subscription is not None:
            await self.owner.manager.unsubscribe_async(self.subscription)
            self.subscription=None
        if self.demand_attempted:
            await self.owner.manager.release_stream(self.key.symbol,self.key.interval,
                exchange=self.key.exchange,market_type=self.key.market_type,series_identity=self.key.identity,
                consumer_id=self.consumer_id,focus_scope="background")
            self.demand_attempted=False
        self.executor.shutdown(wait=True)

    async def serve(self):
        try:
            while not self.stopping:
                await self.wake.wait()
                self.wake.clear()  # Clear before acquiring the committed state.
                if self.stopping:break
                if self.stream_lost:await self.subscribe()
                # Registry inspection stays on its owning event loop.
                gaps=tuple((gap.start_ms,gap.end_ms) for gap in self.owner.manager.source_gaps.pending(self.key))
                self.interrupted.clear()
                more,terminal=await self._work(partial(self.step,gaps,self.stream_unavailable))
                if terminal:break
                if more:self.wake.set()
        except ContinuousExecutionStopping:
            pass
        except Exception as failure:
            self.owner.record_failure(self.run_id,failure)
            await self._work(partial(self.fail_owned,failure))
        finally:
            try:
                await finish_cleanup(self.cleanup())
            except Exception as failure:
                self.owner.record_failure(self.run_id,failure)
                raise  # Retain this actor/lease for an explicit cleanup retry.
            else:
                if self.owner.actors.get(self.run_id) is self:self.owner.actors.pop(self.run_id)
                self.owner.slot_freed()


class ModelWaits:
    """Wakes what waits for its external model program or a slot, at most one continuation each.

    Everything here runs on the owner's event loop. A model program's connection is
    reported from any thread and only wakes; the continuation reads the committed state.
    """
    def __init__(self,factory,continue_one):
        self.factory,self.continue_one=factory,continue_one
        self.watched={}
        self.slots=set()
        self.tasks={}
        self.again=set()
        self.held={}
        self.closed=False

    async def reason(self,definition):
        """Why the model can't be called now; None when it can. Raises what makes it never callable."""
        if not self.serves(definition):return None
        try:return await _patient_storage(partial(self.factory.waiting,definition))
        except (BacktestError,ExecutorBusyError):raise
        except Exception:
            # The start itself then reports what is wrong.
            logger.exception("Could not read what an external model's run waits for")
            return None

    def serves(self,definition):
        """Whether this run calls an external model."""
        external=getattr(self.factory,"external_model",None)
        return external is not None and external(definition)

    def watch(self,key,definition):
        """Register before reading the reason, so a connection in between still wakes."""
        if self.closed or key in self.watched or not self.serves(definition):return
        loop=asyncio.get_running_loop()
        try:release=self.factory.listen(definition,lambda:loop.call_soon_threadsafe(self.wake,key))
        except Exception:
            logger.exception("Could not watch an external model's connection")
            return
        if release is not None:self.watched[key]=release

    def wait_for_slot(self,key):
        if not self.closed:self.slots.add(key)

    def slot_freed(self):
        for key in tuple(self.slots):self.wake(key)

    def waits(self,key):
        return key in self.watched or key in self.slots

    def forget(self,key):
        self.slots.discard(key)
        release=self.watched.pop(key,None)
        if release is not None:release()

    @contextmanager
    def hold(self,key):
        """No continuation starts while the user's own control of ``key`` is applied."""
        self.held[key]=self.held.get(key,0)+1
        try:yield
        finally:
            self.held[key]-=1
            if not self.held[key]:
                self.held.pop(key)
                if self.waits(key):self.wake(key)

    def wake(self,key):
        if self.closed or key in self.held:return
        if key in self.tasks:
            # It may have read the old state: look once more after it.
            self.again.add(key)
            return
        self._own(key,self._continue(key))

    def _own(self,key,continuation):
        task=self.tasks[key]=asyncio.create_task(continuation)
        def done(value):
            if self.tasks.get(key) is value:self.tasks.pop(key)
            if not value.cancelled():value.exception()
            if key in self.again:
                self.again.discard(key)
                if self.waits(key):self.wake(key)
        task.add_done_callback(done)
        return task

    async def now(self,key,continuation):
        """Run this continuation as the only one of ``key``; a wake meanwhile looks once more after it."""
        while key in self.tasks:await self.settled(key)
        return await asyncio.shield(self._own(key,continuation()))

    async def _continue(self,key):
        while not self.closed and key not in self.held:
            try:return await self.continue_one(key)
            except ExecutorBusyError:
                # No other wake may follow a model's connection: try again until it is read.
                self.wait_for_slot(key)
                await asyncio.sleep(.5)
            except Exception:
                if not self.closed:logger.exception("Could not continue a waiting forward run")
                return

    async def settled(self,key):
        task=self.tasks.get(key)
        if task is not None:await asyncio.gather(asyncio.shield(task),return_exceptions=True)

    def request_stop(self):
        self.closed=True
        for key in (*self.watched,*self.slots):self.forget(key)

    async def drain(self):
        await asyncio.gather(*tuple(self.tasks.values()),return_exceptions=True)


class ContinuousStrategyRuntime:
    def __init__(self, store, manager, local_datasets, provider_factory, *, clock_ms, max_active_runs=2):
        if type(max_active_runs) is not int or not 1<=max_active_runs<=16:
            raise ValueError("continuous strategy capacity must be between 1 and 16")
        self.store,self.manager,self.local_datasets,self.provider_factory=store,manager,local_datasets,provider_factory
        self.clock_ms,self.max_active_runs=clock_ms,max_active_runs
        self.closed=False
        self.actors={}
        self.starts={}
        self.waits=ModelWaits(provider_factory,self._continue)
        self.slot_waits=[self.waits]  # The controller's waiting preparations join.
        self.reserved=frozenset  # Slots the controller promised to preparations and repairs.
        self.last_failures={}
        self._failure_lock=threading.Lock()

    def record_failure(self,run_id,failure):
        # Only bounded diagnostics cross the worker boundary; no state payloads.
        with self._failure_lock:
            self.last_failures[run_id]={"code":str(getattr(failure,"code",type(failure).__name__))[:64],"message":str(failure)[:256]}
            while len(self.last_failures)>64:self.last_failures.pop(next(iter(self.last_failures)))

    def slot_freed(self):
        for waits in self.slot_waits:waits.slot_freed()

    async def start_existing(self,run_id,*,retry_failed=False,expected_identity=None):
        if self.closed:raise BacktestError("CONTINUOUS_NOT_READY","Continuous runtime is closed")
        if run_id in self.starts:return await asyncio.shield(self.starts[run_id])
        if run_id in self.actors:
            if self.actors[run_id].stopping:raise BacktestError("CONTINUOUS_NOT_READY","Previous execution is draining")
            return await run_storage(self.store.summary,run_id)
        if len(set(self.actors)|set(self.starts))>=self.max_active_runs:
            raise BacktestError("BUDGET_EXCEEDED","Continuous strategy execution capacity reached")
        task=asyncio.create_task(self._start(run_id,retry_failed=retry_failed,expected_identity=expected_identity))
        self.starts[run_id]=task
        def finished(done):
            # A setup cancelled before its first coroutine step has no finally.
            if self.starts.get(run_id) is done:self.starts.pop(run_id)
            if not done.cancelled():done.exception()
            if run_id not in self.actors:self.slot_freed()  # A start that ended without running.
        task.add_done_callback(finished)
        # Request/view cancellation does not own an already authorized backend run.
        return await asyncio.shield(task)

    async def _start(self,run_id,*,retry_failed,expected_identity=None):
        actor=None
        try:
            description=await run_storage(self.store.describe,run_id)
            if expected_identity is not None and (description["run"]["generation"],description["run"]["revision"])!=expected_identity:
                raise BacktestError("CONTINUOUS_COMMIT_CONFLICT","Execution intent changed before automatic restoration")
            phase=description["run"]["phase"]
            if phase not in {"PAUSED","CATCHING_UP","LIVE"} and not (phase=="FAILED" and retry_failed is True):
                raise BacktestError("CONTINUOUS_NOT_READY","Run requires explicit failure or repair resolution")
            if self.closed:raise ContinuousExecutionStopping()
            # Before any stream or slot: a run whose model can't be called doesn't start.
            held=await self._held(description,retry_failed=retry_failed)
            if held is not None:return held
            if self.closed:raise ContinuousExecutionStopping()
            actor=_Actor(self,run_id,description["definition"],retry_failed=retry_failed)
            self.actors[run_id]=actor
            await actor.setup()
            if self.waits.serves(description["definition"]):
                # The stream may have taken a while: the model must still be there before the first call.
                held=await self._held(await _patient_storage(partial(self.store.describe,run_id)),retry_failed=retry_failed)
                if held is not None:
                    await finish_cleanup(actor.cleanup())
                    self.actors.pop(run_id)
                    return held
                if self.closed:raise ContinuousExecutionStopping()
            actor.task=asyncio.create_task(actor.serve())
            actor.task.add_done_callback(lambda done:None if done.cancelled() else done.exception())
            return await run_storage(self.store.summary,run_id)
        except BaseException:
            if actor is not None:
                if actor.task is not None:
                    actor.request_stop()
                    await finish_cleanup(asyncio.gather(actor.task,return_exceptions=True))
                else:
                    await finish_cleanup(actor.cleanup())
                if self.actors.get(run_id) is actor:self.actors.pop(run_id)
            raise
        finally:
            self.starts.pop(run_id,None)

    async def _held(self,description,*,retry_failed=False):
        """The row of a run that doesn't start now: its model can't be called, or never again."""
        row,definition=description["run"],description["definition"]
        run_id=row["id"]
        self.waits.watch(run_id,definition)
        try:
            try:code=await self.waits.reason(definition)
            except BacktestError as failure:
                self.waits.forget(run_id)
                # Its binding no longer holds: it fails by name, also without a free slot.
                self.record_failure(run_id,failure)
                return await _patient_storage(partial(self.store.stop,run_id,generation=row["generation"],
                    revision=row["revision"],phase="FAILED",error=failed_error(failure)))
            if code in MODEL_CODES:
                row=await _patient_storage(partial(self.store.wait,run_id,generation=row["generation"],
                    revision=row["revision"],code=code,retry_failed=retry_failed))
                self.waits.slots.discard(run_id)
                # Connections stay off until the next start: there is nothing to watch.
                if code==CONNECTIONS_OFF:self.waits.forget(run_id)
                return row
            self.waits.forget(run_id)
            if code==CONNECTION_REVOKED:
                # A revocation cut off before it cancelled this run is finished here.
                return await _patient_storage(partial(self.store.stop,run_id,generation=row["generation"],
                    revision=row["revision"],phase="CANCELLED",error=waiting_error(code)))
            return None
        except BaseException:
            self.waits.forget(run_id)
            raise

    def _slot_free(self,run_id):
        return len((set(self.actors)|set(self.starts)|self.reserved())-{run_id})<self.max_active_runs

    async def _continue(self,run_id,*,restored=None):
        """Start a waiting run again, or record why it still waits; ``restored`` is the identity of one to start."""
        if run_id in self.starts:await asyncio.gather(asyncio.shield(self.starts[run_id]),return_exceptions=True)
        description=await _patient_storage(partial(self.store.describe,run_id))
        row=description["run"]
        if waiting_code(row) is None and (row["generation"],row["revision"])!=restored:
            if run_id not in self.starts:self.waits.forget(run_id)
            return row
        identity={"generation":row["generation"],"revision":row["revision"]}
        try:
            held=await self._held(description)
            if held is not None:return held
            # Before the checks: a slot freed or the user's control ending after them still wakes.
            self.waits.wait_for_slot(run_id)
            if self.closed or run_id in self.waits.held:return row
            if not self._slot_free(run_id):
                return await _patient_storage(partial(self.store.wait,run_id,**identity,code=NO_FREE_SLOT))
            return await self.start_existing(run_id,expected_identity=(row["generation"],row["revision"]))
        except ExecutorBusyError:raise
        except Exception as failure:
            current=await run_storage(self.store.summary,run_id)
            # Shutdown keeps the wait; a newer commit already decided this run.
            if (self.closed or isinstance(failure,ContinuousExecutionStopping)
                    or (current["generation"],current["revision"])!=(row["generation"],row["revision"])):return current
            self.record_failure(run_id,failure)
            self.waits.forget(run_id)
            return await run_storage(partial(self.store.stop,run_id,**identity,phase="FAILED",error=failed_error(failure)))

    async def resume(self,run_id,*,retry_failed=False):
        """The user's own resume; a model that connects meanwhile is looked at after it."""
        with self.waits.hold(run_id):
            await self.waits.settled(run_id)
            return await self.start_existing(run_id,retry_failed=retry_failed)

    async def pause(self,run_id):
        with self.waits.hold(run_id):return await self._pause(run_id)

    async def _pause(self,run_id):
        if self.closed:raise BacktestError("CONTINUOUS_NOT_READY","Continuous runtime is closed")
        await self.waits.settled(run_id)
        if run_id in self.starts:await asyncio.shield(self.starts[run_id])
        actor=self.actors.get(run_id)
        if actor is not None:
            actor.request_stop()
            await finish_cleanup(asyncio.shield(actor.task))
        row=await run_storage(self.store.summary,run_id)
        if row["phase"]=="REPAIR_REQUIRED":return row
        if (row["phase"]=="PAUSED" and waiting_code(row) is None
                and not await run_storage(self.store.creations.initial_start_pending,run_id)):return row
        # A waiting run becomes the user's own pause: it no longer continues by itself.
        row=await run_storage(self.store.stop,run_id,generation=row["generation"],revision=row["revision"])
        self.waits.forget(run_id)
        return row

    async def _restore(self,row):
        identity=(row["generation"],row["revision"])
        try:return await self.start_existing(row["id"],expected_identity=identity)
        except BacktestError as failure:
            if failure.code!="BUDGET_EXCEEDED":raise
            description=await run_storage(self.store.describe,row["id"])
            if not self.waits.serves(description["definition"]):raise
            # Over the limit, an external model's run waits too instead of being left without an owner.
            return await self.waits.now(row["id"],partial(self._continue,row["id"],restored=identity))

    async def restore_active(self):
        """Restore durable execution intent, leaving explicitly stopped runs alone."""
        if self.closed:raise BacktestError("CONTINUOUS_NOT_READY","Continuous runtime is closed")
        result={"started":[],"not_admitted":{},"waiting":{},"cancelled":[]}
        for row in await run_storage(self.store.restore_candidates):
            try:
                current=await (self.waits.now(row["id"],partial(self._continue,row["id"]))
                    if waiting_code(row) is not None else self._restore(row))
                code=waiting_code(current)
                if row["id"] in self.actors:result["started"].append(row["id"])
                elif code is not None:result["waiting"][row["id"]]=code
                elif current["phase"]=="CANCELLED":result["cancelled"].append(row["id"])
                elif current["phase"]=="FAILED":result["not_admitted"][row["id"]]=current["error"]
                else:result["started"].append(row["id"])
            except BacktestError as failure:
                result["not_admitted"][row["id"]]={"code":failure.code,"message":str(failure)[:256]}
            except Exception as failure:
                if self.closed:raise  # Shutdown stops streams too; the run keeps its phase for the next start.
                result["not_admitted"][row["id"]]=await self._fail_restore(row,failure)
        return result

    async def _fail_restore(self,row,failure):
        """One run that can't start leaves the others; it stops visibly, and the user's retry continues it."""
        self.record_failure(row["id"],failure)
        error={"code":str(getattr(failure,"code","CONTINUOUS_START_FAILED"))[:64],"message":str(failure)[:256]}
        try:
            await run_storage(partial(self.store.stop,row["id"],generation=row["generation"],revision=row["revision"],
                phase="FAILED",error=error))
        except Exception:
            # A newer commit, such as the user's own pause, already decided this run.
            logger.exception("Could not record why a forward run was not restored")
        return error

    async def cancel(self,run_id):
        """Explicit terminal stop preserves every committed financial result."""
        with self.waits.hold(run_id):return await self._cancel(run_id)

    async def _cancel(self,run_id):
        if self.closed:raise BacktestError("CONTINUOUS_NOT_READY","Continuous runtime is closed")
        await self.waits.settled(run_id)
        if run_id in self.starts:await asyncio.shield(self.starts[run_id])
        actor=self.actors.get(run_id)
        if actor is not None:
            actor.request_stop()
            await finish_cleanup(asyncio.shield(actor.task))
        row=await run_storage(self.store.summary,run_id)
        if row["phase"]!="CANCELLED":
            row=await run_storage(self.store.stop,run_id,generation=row["generation"],revision=row["revision"],phase="CANCELLED")
        self.waits.forget(run_id)
        return row

    def _request_shutdown(self):
        self.closed=True
        self.waits.request_stop()
        for actor in tuple(self.actors.values()):actor.request_stop()
        for task in tuple(self.starts.values()):task.cancel()

    async def shutdown(self):
        self._request_shutdown()
        async def drain():
            await asyncio.gather(*tuple(self.starts.values()),return_exceptions=True)
            await self.waits.drain()
            errors=[]
            for actor in tuple(self.actors.values()):
                if self.actors.get(actor.run_id) is not actor:continue
                try:
                    if actor.task is None or actor.task.done():
                        await actor.cleanup()
                        if self.actors.get(actor.run_id) is actor:self.actors.pop(actor.run_id)
                    else:
                        await asyncio.shield(actor.task)
                except Exception as failure:
                    self.record_failure(actor.run_id,failure)
                    errors.append(actor.run_id)
            if errors:
                raise BacktestError("CONTINUOUS_SHUTDOWN_FAILED","Owned cleanup is incomplete for "+",".join(errors))
        await finish_cleanup(drain())

    async def close(self):
        """Close an owned store only after the complete physical shutdown."""
        self._request_shutdown()
        async def close_owned():
            await self.shutdown()
            await run_storage(self.store.close)
        await finish_cleanup(close_owned())

    def diagnostics(self):
        with self._failure_lock:
            return {"closed":self.closed,"active":len(self.actors),"starting":len(self.starts),
                "waiting":len(self.waits.watched),"capacity":self.max_active_runs,"failures":dict(self.last_failures)}
