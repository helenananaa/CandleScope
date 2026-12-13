"""Rule reconciliation cannot orphan a subscription while startup awaits I/O."""
import asyncio
import pytest

from app.alerts.facade import AlertFacade
from app.alerts.runtime import AlertRuntimeEngine
from tests.test_alerts_runtime import FakeDataManager


def test_parallel_reconciliation_owns_one_numeric_subscription(tmp_path):
    async def run():
        entered, resume = asyncio.Event(), asyncio.Event()
        class Held(FakeDataManager):
            async def subscribe_indicator(self, *args, **kwargs):
                entered.set()
                await resume.wait()
                return await super().subscribe_indicator(*args, **kwargs)
        dm = Held()
        facade = AlertFacade(store_path=tmp_path / 'rules.json')
        rule = facade.save_rule(dict(name='concurrent', target=dict(symbol='BTCUSDT', interval='1m'),
            expression=dict(left='rsi', comparator='>', right=dict(type='number', value=0))))
        runtime = AlertRuntimeEngine(facade=facade, data_manager=dm)
        runtime._started = True
        first = asyncio.create_task(runtime.sync_rule(rule))
        await asyncio.wait_for(entered.wait(), 2)
        second = asyncio.create_task(runtime.sync_rule(rule))
        await asyncio.sleep(.02)
        resume.set()
        await asyncio.wait_for(asyncio.gather(first, second), 5)
        assert len(dm.subscriptions) == len(runtime._subscriptions) == 1
        await runtime.stop()
        assert len(dm.release_calls) == 1
    asyncio.run(run())


def test_stop_waits_for_inflight_subscription_and_releases_it(tmp_path):
    async def run():
        entered, resume = asyncio.Event(), asyncio.Event()
        class Held(FakeDataManager):
            async def subscribe_indicator(self, *args, **kwargs):
                entered.set()
                await resume.wait()
                return await super().subscribe_indicator(*args, **kwargs)
        dm = Held()
        facade = AlertFacade(store_path=tmp_path / 'rules.json')
        rule = facade.save_rule(dict(name='stopping', target=dict(symbol='BTCUSDT', interval='1m'),
            expression=dict(left='rsi', comparator='>', right=dict(type='number', value=0))))
        runtime = AlertRuntimeEngine(facade=facade, data_manager=dm)
        runtime._started = True
        start = asyncio.create_task(runtime.sync_rule(rule))
        await asyncio.wait_for(entered.wait(), 2)
        stop = asyncio.create_task(runtime.stop())
        await asyncio.sleep(.02)
        resume.set()
        await asyncio.wait_for(asyncio.gather(start, stop), 5)
        assert not runtime._subscriptions
        assert len(dm.subscriptions) == len(dm.release_calls) == 1
    asyncio.run(run())


@pytest.mark.parametrize('mutation', ['disable', 'delete'])
def test_waiting_old_sync_cannot_reinstall_mutated_rule(tmp_path, mutation):
    async def run():
        entered, resume = asyncio.Event(), asyncio.Event()
        class Held(FakeDataManager):
            async def subscribe_indicator(self, *args, **kwargs):
                entered.set()
                await resume.wait()
                return await super().subscribe_indicator(*args, **kwargs)
        dm = Held()
        facade = AlertFacade(store_path=tmp_path / 'rules.json')
        rule = facade.save_rule(dict(name='mutating', target=dict(symbol='BTCUSDT', interval='1m'),
            expression=dict(left='rsi', comparator='>', right=dict(type='number', value=0))))
        runtime = AlertRuntimeEngine(facade=facade, data_manager=dm)
        runtime._started = True
        first = asyncio.create_task(runtime.sync_rule(rule))
        await asyncio.wait_for(entered.wait(), 2)
        second = asyncio.create_task(runtime.sync_rule(rule))
        await asyncio.sleep(.02)
        if mutation == 'disable':
            facade.set_enabled(rule['id'], False)
        else:
            facade.delete_rule(rule['id'])
        resume.set()
        await asyncio.wait_for(asyncio.gather(first, second), 5)
        assert not runtime._subscriptions
        assert len(dm.subscriptions) == len(dm.release_calls) == 1
        await runtime.stop()
    asyncio.run(run())


class PriceBus(FakeDataManager):
    def __init__(self):
        from app.data_engine.data_manager.event_bus import DataEventBus
        super().__init__()
        self.bus = DataEventBus()

    def subscribe(self, *, callback, event_types, on_recovery, preserve_updates=False, **target):
        from app.data_engine.data_manager.models import SeriesKey
        return self.bus.subscribe(callback, SeriesKey(**target), event_types,
                                  on_recovery=on_recovery, preserve_updates=preserve_updates)

    def unsubscribe(self, handle):
        self.bus.unsubscribe(handle)


@pytest.mark.anyio
async def test_reconcile_after_one_shot_commit_does_not_cancel_delivery(tmp_path, monkeypatch):
    from tests.test_alerts_outbox import _settings, _rule_payload, SequenceSender, WebhookDeliveryResult
    from tests.test_alerts_runtime import _bar_event

    dm = PriceBus()
    sender = SequenceSender([WebhookDeliveryResult(True, False, 'ok', 204)])
    facade = AlertFacade(store_path=tmp_path / 'rules.json', webhook_settings=_settings(tmp_path),
                         webhook_sender=sender)
    payload = _rule_payload()
    payload['actions'].append(dict(type='in_app', enabled=True, config={}))
    saved = facade.save_rule(dict(payload, maxTriggers=1, afterTrigger='auto_disable'))
    client = facade.notification_broker.subscribe()
    runtime = AlertRuntimeEngine(facade=facade, data_manager=dm)
    committed, resume = asyncio.Event(), asyncio.Event()
    dispatch = facade.dispatcher.dispatch

    async def held(*args, **kwargs):
        committed.set()
        await resume.wait()
        return await dispatch(*args, **kwargs)

    monkeypatch.setattr(facade.dispatcher, 'dispatch', held)
    await runtime.start()
    try:
        await dm.bus.emit(_bar_event(110))
        await asyncio.wait_for(committed.wait(), 3)
        assert not facade.get_rule(saved['id'])['enabled']
        await runtime.sync_rules()
        assert dm.bus.get_subscriber_count() == 0
        resume.set()
        await dm.bus.close()
        assert client.queue.qsize() == 1
        assert runtime.snapshot()["triggersEmitted"] == 1
        assert await facade.outbox_worker.run_once() == 1
        assert len(sender.entries) == 1
        assert facade.list_history()[0]['dispatch'][0]['status'] == 'delivered'
    finally:
        resume.set()
        await runtime.stop()
        await dm.bus.close()


@pytest.mark.anyio
async def test_busy_price_callback_preserves_intermediate_crossing(tmp_path, monkeypatch):
    from dataclasses import replace
    from app.data_engine.data_manager.models import DataEventType
    from tests.test_alerts_runtime import _bar_event, _rule_payload

    dm = PriceBus()
    facade = AlertFacade(store_path=tmp_path / 'rules.json')
    facade.save_rule(_rule_payload(triggerOn='bar_update'))
    runtime = AlertRuntimeEngine(facade=facade, data_manager=dm)
    started, resume, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()
    evaluate = runtime.evaluate_event

    async def held(rule_id, event, **kwargs):
        if not started.is_set():
            started.set()
            await resume.wait()
        await evaluate(rule_id, event, **kwargs)
        if event.timestamp_ms == 2002:
            finished.set()

    monkeypatch.setattr(runtime, 'evaluate_event', held)
    await runtime.start()
    try:
        for index, close in enumerate([99, 101, 98]):
            event = _bar_event(close, timestamp_ms=2000 + index)
            await dm.bus.emit(replace(event, event_type=DataEventType.BAR_UPDATED,
                                      bar=replace(event.bar, is_closed=False)))
            if index == 0:
                await asyncio.wait_for(started.wait(), 3)
        resume.set()
        await asyncio.wait_for(finished.wait(), 3)
        assert [row['values']['close'] for row in facade.list_history()] == [101]
    finally:
        resume.set()
        await runtime.stop()
        await dm.bus.close()
