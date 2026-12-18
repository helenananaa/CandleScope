"""Real Pine retained projections: reading output must never replay a warmup.

The unified Pine package runs as the desktop app starts it (tests/unified_pine_owner.py),
and ScriptRuntimeHost serves the outputs. This does not wire chart HTTP/WS ownership.
"""
import asyncio
from dataclasses import replace

import pytest
from candlescope_plugin_sdk import Bar, ExecuteBatchRequest, MarketContext

from app.plugins.lifecycle.pine import PINE_ID
from app.plugins.lifecycle.script_runtime import MAX_OUTPUT_STREAMS
from app.plugins.lifecycle.store import LifecycleError
from tests.unified_pine_owner import UnifiedPine

SOURCE = '''//@version=6
indicator("owned counter")
varip int ticks = 0
ticks += 1
plot(ticks, title="counter")
plot(ticks % 2 == 0 ? close : na, title="old point", offset=-2)
plotshape(ticks % 2 == 0, style=shape.circle, offset=-2)
bgcolor(ticks % 2 == 0 ? color.green : na, offset=-2)
'''
CONTEXT = MarketContext(exchange='binance', market_type='spot', symbol='BTCUSDT', interval='1m')


def bars(count, *, forming=False, close=102):
    return tuple(Bar(time=1700000040 + i*60, open=100, high=104, low=99, close=close, volume=10,
        is_closed=not(forming and i == count-1)) for i in range(count))


def request(rows, stream='chart-a'):
    return ExecuteBatchRequest(source=SOURCE, context=CONTEXT, bars=rows,
        options={'pineSessionId': stream}, output_stream=stream, bars_stream=stream)


def counter(output):
    return output.series[0].points[-1].value


def forming(count, close):
    rows = bars(count, forming=True)
    return (*rows[:-1], replace(rows[-1], close=close))


@pytest.mark.anyio
async def test_owned_read_preserves_opaque_500_bar_state_instead_of_200_bar_replay(tmp_path):
    # No provider/math mock: the bundled unified Pine package runs its qualified core.
    async with UnifiedPine(tmp_path/'live') as live, UnifiedPine(tmp_path/'history') as historical:
        host = live.host
        assert await host.read_output(PINE_ID, 'chart-a') is None
        assert host.requests == 0
        seeded = await host.execute_batch(PINE_ID, request(bars(500)))
        assert seeded.ok, seeded.diagnostics
        assert counter(seeded.output) == 500
        held = await host.read_output(PINE_ID, 'chart-a')
        assert held.output is seeded.output  # one SDK replica, no full-history clone
        count = host.requests
        for _ in range(5):
            assert (await host.read_output(PINE_ID, 'chart-a', expected=held.reference)).output is seeded.output
        assert host.requests == count

        first = await host.execute_batch(PINE_ID, request(bars(501, forming=True)))
        assert first.ok and not first.meta['sessionReset']
        assert counter(first.output) == 501
        current = await host.read_output(PINE_ID, 'chart-a')
        assert current.reference != held.reference
        assert await host.read_output(PINE_ID, 'chart-a', expected=held.reference) is None
        standalone = await historical.host.execute_batch(PINE_ID, replace(request(bars(501, forming=True)[-201:]),
            options={}, output_stream=None, bars_stream=None))
        assert standalone.ok and counter(standalone.output) == 201
        # Narrow chart views must read this projection, not publish the valid
        # but mathematically different standalone historical response above.
        assert counter(current.output) == 501
        assert host.requests == count + 1

        second = await host.execute_batch(PINE_ID, request(forming(501, 103)))
        assert second.ok and not second.meta['sessionReset']
        assert counter(second.output) == 502
        assert (await host.read_output(PINE_ID, 'chart-a')).output == second.output


@pytest.mark.anyio
async def test_projection_reference_fences_streams_restarts_and_runtime_instances(tmp_path):
    profile = tmp_path/'live'
    async with UnifiedPine(profile) as live:
        host = live.host
        await host.execute_batch(PINE_ID, request(bars(20)))
        old = await host.read_output(PINE_ID, 'chart-a')
        await host.execute_batch(PINE_ID, request(bars(7), 'chart-b'))
        other = await host.read_output(PINE_ID, 'chart-b')
        assert counter(other.output) == 7 and counter(old.output) == 20
        assert await host.read_output(PINE_ID, 'chart-b', expected=old.reference) is None
        assert await host.read_output(PINE_ID, 'chart-a',
            expected=replace(old.reference, owner_epoch='another-backend')) is None

        first_tick = await host.execute_batch(PINE_ID, request(forming(21, 101)))
        second_tick = await host.execute_batch(PINE_ID, request(forming(21, 102)))
        assert first_tick.ok and second_tick.ok
        assert (counter(first_tick.output), counter(second_tick.output)) == (21, 22)
        observed = await host.read_output(PINE_ID, 'chart-a')
        # Disabling and enabling the package replaces the sidecar: its outputs are gone,
        # a read sends nothing, and the next calculation recovers the durable session.
        await live.reactivate()
        assert live.starts == 2
        requests = host.requests
        assert await host.read_output(PINE_ID, 'chart-a') is None
        assert host.requests == requests
        resumed = await host.execute_batch(PINE_ID, request(forming(21, 103)))
        assert resumed.ok and resumed.meta['sessionRecovered'] and not resumed.meta['sessionReset']
        assert counter(resumed.output) == 23
        assert await host.read_output(PINE_ID, 'chart-a', expected=observed.reference) is None
        new = await host.read_output(PINE_ID, 'chart-a')
        assert new.reference.owner_epoch != old.reference.owner_epoch
        assert new.reference.generation != old.reference.generation
        assert await host.read_output(PINE_ID, 'chart-a', expected=old.reference) is None
        async with UnifiedPine(tmp_path/'other-profile') as replacement:
            await replacement.host.execute_batch(PINE_ID, request(bars(20)))
            assert await replacement.host.read_output(PINE_ID, 'chart-a', expected=new.reference) is None

    # A stopped runtime serves nothing; the next app start on this profile is a new
    # instance whose session recovers from the profile's own journal.
    assert await host.read_output(PINE_ID, 'chart-a') is None
    with pytest.raises(LifecycleError, match='Enable or restore'):
        await host.execute_batch(PINE_ID, request(forming(21, 104)))
    async with UnifiedPine(profile) as restarted:
        assert await restarted.host.read_output(PINE_ID, 'chart-a', expected=new.reference) is None
        recovered = await restarted.host.execute_batch(PINE_ID, request(forming(21, 104)))
        assert recovered.ok and recovered.meta['sessionRecovered'] and counter(recovered.output) == 24
        current = await restarted.host.read_output(PINE_ID, 'chart-a')
        assert current.reference.owner_epoch != new.reference.owner_epoch


@pytest.mark.anyio
async def test_projection_eviction_and_reads_during_a_calculation_send_no_ipc(tmp_path):
    async with UnifiedPine(tmp_path/'live') as live:
        host = live.host
        for i in range(MAX_OUTPUT_STREAMS + 1):
            assert (await host.execute_batch(PINE_ID, request(bars(i+2), f'chart-{i}'))).ok
        before = host.requests
        assert await host.read_output(PINE_ID, 'chart-0') is None
        assert host.requests == before
        # A read never queues behind the calculation that holds the Pine exchange.
        async with host.locks[PINE_ID]:
            held = await asyncio.wait_for(host.read_output(PINE_ID, 'chart-1'), 1)
        assert held is not None and counter(held.output) == 3
        assert host.requests == before


@pytest.mark.anyio
async def test_disabled_package_serves_no_retained_output_and_refuses_calculation(tmp_path):
    async with UnifiedPine(tmp_path/'host') as pine:
        host = pine.host
        result = await host.execute_batch(PINE_ID, request(bars(20)))
        held = await host.read_output(PINE_ID, 'chart-a')
        assert held.output is result.output
        assert await host.read_output(PINE_ID, 'chart-a', expected=held.reference) == held
        assert await host.read_output('candlescope.unregistered', 'chart-a') is None
        snapshot = pine.store.snapshot()
        pine.store.disable(PINE_ID, expected_revision=snapshot['revision'])
        await pine.runtime.reconcile()
        assert await host.read_output(PINE_ID, 'chart-a') is None
        before = host.requests
        with pytest.raises(LifecycleError, match='Enable or restore'):
            await host.execute_batch(PINE_ID, request(bars(20)))
        assert host.requests == before
