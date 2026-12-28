"""Live Pine updates send only what changed (ADR-PLUGIN-001 P2, #152).

Actual HTTP/WS ASGI, DataManager and the bundled unified Pine package through
ScriptRuntimeHost, as app.main wires them (tests/test_chart_calculation_transports.py,
tests/unified_pine_owner.py). A long plot(close) history gets forming updates; the
second one must reach the sidecar as one bar, come back as an output patch and
reach the browser as that bar's range, and the retained output must equal a full
recompute point for point. A rolled-back archive with the 1.0.0 to 1.1.0 entry
(tests/fixtures/unified_pine_1_1_0) drops bar patches; it must keep getting every
bar and the same results.
"""
import json
import shutil
import zipfile
from dataclasses import replace
from pathlib import Path

import pytest
from tests.plugin_signing_testkit import sign_fixture
from candlescope_plugin_sdk import Bar, ExecuteBatchRequest, MarketContext

from app.api.v1 import stream_indicator_payloads as payloads
from app.data_engine.data_manager.models import BarData, DataEvent, DataEventType, SeriesKey
from app.indicator.runtime_service import IndicatorRuntimeRequest
from app.plugins.lifecycle.bundle import build_package
from app.plugins.lifecycle.pine import PINE_ID
from tests import test_chart_calculation_transports as transport
from tests.test_chart_calculation_transports import storage, wire  # noqa: F401
from tests.unified_pine_owner import UnifiedPine, qualified_descriptor

SCRIPT = '//@version=6\nindicator("Long close")\nplot(close, "close")\nplot(ta.sma(close, 50), "sma")\n'
HISTORY = 3_000
START = transport.bars(1)[0].time
CONTEXT = MarketContext(exchange='binance', market_type='spot', symbol='BTCUSDT', interval='1m')
RELEASED_ENTRY = Path(__file__).parent / 'fixtures/unified_pine_1_1_0/unified_entry.py'


def history(count, forming=None):
    """``count`` varied closed bars, then a forming bar closing at ``forming``."""
    rows = []
    for index in range(count + (forming is not None)):
        close = forming if index == count else 100 + index * 37 % 101 / 10
        opening = 100 + index * 53 % 97 / 10
        rows.append(Bar(time=START + index * 60, open=opening, high=max(opening, close) + 1,
                        low=min(opening, close) - 1, close=close, volume=10, is_closed=index < count))
    return rows


def tick(wire, rows):
    """Publish a forming bar as the exchange stream does: a BarData event."""
    async def emit():
        wire.source.rows = rows
        bar = rows[-1]
        event_bar = BarData(**{name: getattr(bar, name) for name in
                               ('time', 'open', 'high', 'low', 'close', 'volume', 'is_closed')})
        await wire.source.emit(DataEvent(DataEventType.BAR_UPDATED, SeriesKey('BTCUSDT', '1m'), bar=event_bar))
    wire.client.portal.call(emit)


def frame_points(payload, name):
    line = next(line for line in payload['lines'] if line.get('title', line.get('name')) == name)
    return [(point['time'], point.get('value')) for point in line['data']]


def series(output):
    return {item.title: [(point.time, point.value) for point in item.points] for item in output.series}


def full_recompute(host_call, rows):
    """One complete window without a stream: no session, no bases."""
    result = host_call(ExecuteBatchRequest(SCRIPT, CONTEXT, tuple(rows)))
    assert result.ok, result.diagnostics
    return series(result.output)


def retained(wire):
    (stream,) = [stream for runtime, stream in wire.host.outputs if runtime == PINE_ID]
    snapshot = wire.client.portal.call(wire.host.read_output, PINE_ID, stream)
    return series(snapshot.output)


def test_second_forming_update_of_a_long_chart_calculation_sends_only_its_bar(wire):
    wire.source.rows = history(HISTORY)
    initial = wire.client.post('/indicators/calculations',
                               json=transport.open_request(script=SCRIPT, end=START + (HISTORY - 1) * 60)).json()
    assert initial['ok'], initial
    forming = START + HISTORY * 60
    with wire.client.websocket_connect('/ws') as ws:
        transport.subscribe(ws, transport.ref(initial), script=SCRIPT)
        assert transport.receive(ws, 'indicator.subscribed')['ok']
        transport.receive(ws, 'indicator.snapshot')
        tick(wire, history(HISTORY, forming=101.5))
        transport.receive(ws, 'indicator.replace_range', 'indicator.snapshot')
        sent = len(wire.host.calculations)
        tick(wire, history(HISTORY, forming=97.25))
        second = transport.receive(ws, 'indicator.replace_range', 'indicator.snapshot')
        exchanges = wire.host.calculations[sent:]
        ws.send_json({'action': 'unsubscribe', 'clientId': 'chart-a'})
        transport.receive(ws, 'indicator.unsubscribed')

    # The sidecar received only the changed bar and answered with a patch.
    assert len(exchanges) == 1, exchanges
    assert exchanges[0]['bars'] == 1 and exchanges[0]['barsBase'] and exchanges[0]['outputBase']
    assert exchanges[0]['outputPatch'] is True
    # The browser received only that bar's range.
    assert second['type'] == 'indicator.replace_range', second['type']
    assert second['range'] == {'start': forming, 'end': forming}
    assert frame_points(second, 'close') == [(forming, 97.25)]
    # Point for point, the patched projection is the full recompute.
    rows = history(HISTORY, forming=97.25)
    expected = full_recompute(lambda request: wire.client.portal.call(wire.host.execute_batch, PINE_ID, request), rows)
    assert retained(wire) == expected
    assert frame_points(second, 'sma') == [point for point in expected['sma'] if point[0] == forming]
    assert wire.client.delete('/indicators/calculations/' + transport.ref(initial)['domainId']).json()['state'] == 'closed'


def test_second_forming_update_of_a_long_snapshot_subscription_sends_only_its_bar(wire):
    # The snapshot transport sends its whole history window with every update and
    # no initial frame: the first forming update opens the Pine session.
    wire.source.rows = history(HISTORY)
    message = transport.open_request(script=SCRIPT, historyLimit=HISTORY)
    for key in ('schemaVersion', 'start', 'end'):
        del message[key]
    forming = START + HISTORY * 60
    window = history(HISTORY, forming=97.25)[-HISTORY:]
    with wire.client.websocket_connect('/ws') as ws:
        ws.send_json({**message, 'action': 'subscribe'})
        assert transport.receive(ws, 'indicator.subscribed')['ok']
        tick(wire, history(HISTORY, forming=101.5))
        transport.receive(ws, 'indicator.replace_range', 'indicator.snapshot')
        first = wire.host.calculations[-1]
        sent = len(wire.host.calculations)
        tick(wire, history(HISTORY, forming=97.25))
        second = transport.receive(ws, 'indicator.replace_range', 'indicator.snapshot')
        exchanges = wire.host.calculations[sent:]
        held = retained(wire)
        expected = full_recompute(lambda request: wire.client.portal.call(
            wire.host.execute_batch, PINE_ID, request), window)
        ws.send_json({'action': 'unsubscribe', 'clientId': 'chart-a'})
        transport.receive(ws, 'indicator.unsubscribed')

    assert first['bars'] == HISTORY and first['barsBase'] is None
    assert len(exchanges) == 1, exchanges
    assert exchanges[0]['bars'] == 1 and exchanges[0]['barsBase'] and exchanges[0]['outputPatch'] is True
    assert second['type'] == 'indicator.replace_range', second['type']
    assert second['range'] == {'start': forming, 'end': forming}
    assert frame_points(second, 'close') == [(forming, 97.25)]
    assert held == expected


def test_a_resubscribed_snapshot_client_first_gets_a_whole_output(wire):
    # Unsubscribing keeps the Pine session for a reconnect with the same client.
    # That client may have missed the session's last output, so its first update
    # is a whole output; the session and the shortened bars stay.
    wire.source.rows = history(HISTORY)
    message = transport.open_request(script=SCRIPT, historyLimit=HISTORY)
    for key in ('schemaVersion', 'start', 'end'):
        del message[key]

    def subscription(*closes):
        updates = []
        with wire.client.websocket_connect('/ws') as ws:
            ws.send_json({**message, 'action': 'subscribe'})
            assert transport.receive(ws, 'indicator.subscribed')['ok']
            for close in closes:
                tick(wire, history(HISTORY, forming=close))
                frame = transport.receive(ws, 'indicator.replace_range', 'indicator.snapshot')
                updates.append((frame, wire.host.calculations[-1]))
            ws.send_json({'action': 'unsubscribe', 'clientId': 'chart-a'})
            transport.receive(ws, 'indicator.unsubscribed')
        return updates

    first = subscription(101.5, 97.25)
    (whole, exchange), (after, _) = subscription(99.0, 98.0)
    assert first[1][0]['type'] == 'indicator.replace_range'
    assert whole['type'] == 'indicator.snapshot'
    assert whole['meta']['sessionReset'] is False
    points = frame_points(whole, 'close')
    assert len(points) == HISTORY and points[-1] == (START + HISTORY * 60, 99.0)
    assert exchange['bars'] == 1 and exchange['barsBase'] and exchange['outputBase'] is None
    assert exchange['outputPatch'] is False
    assert after['type'] == 'indicator.replace_range'


def test_after_an_http_rebuild_of_an_attached_chart_the_socket_gets_a_whole_output(wire):
    # A range read can rebuild the calculation of an attached chart, for example
    # after its runtime output was lost. That output goes to the HTTP reader,
    # not the socket, so the next live update is a whole snapshot of the new
    # generation; the sidecar still gets only the changed bar.
    wire.source.rows = history(HISTORY)
    initial = wire.client.post('/indicators/calculations',
                               json=transport.open_request(script=SCRIPT, end=START + (HISTORY - 1) * 60)).json()
    assert initial['ok'], initial
    forming = START + HISTORY * 60
    with wire.client.websocket_connect('/ws') as ws:
        transport.subscribe(ws, transport.ref(initial), script=SCRIPT)
        assert transport.receive(ws, 'indicator.subscribed')['ok']
        transport.receive(ws, 'indicator.snapshot')
        tick(wire, history(HISTORY, forming=101.5))
        shown = transport.receive(ws, 'indicator.replace_range', 'indicator.snapshot')
        rebuilt = transport.view(wire, transport.ref(shown), start=forming, end=forming, rebuild=True)
        assert rebuilt['ok'] and rebuilt['calculation']['generation'] == shown['calculation']['generation'] + 1
        sent = len(wire.host.calculations)
        tick(wire, history(HISTORY, forming=97.25))
        after = transport.receive(ws, 'indicator.replace_range', 'indicator.snapshot')
        exchanges = wire.host.calculations[sent:]
        held = retained(wire)
        tick(wire, history(HISTORY, forming=98.0))
        then = transport.receive(ws, 'indicator.replace_range', 'indicator.snapshot')
        ws.send_json({'action': 'unsubscribe', 'clientId': 'chart-a'})
        transport.receive(ws, 'indicator.unsubscribed')

    assert after['type'] == 'indicator.snapshot', after['type']
    assert after['calculation']['generation'] == rebuilt['calculation']['generation']
    assert after['range'] == {'start': START, 'end': forming}
    assert frame_points(after, 'close') == held['close'] and held['close'][-1] == (forming, 97.25)
    assert len(exchanges) == 1 and exchanges[0]['bars'] == 1 and exchanges[0]['outputPatch'] is True
    assert then['type'] == 'indicator.replace_range' and frame_points(then, 'close') == [(forming, 98.0)]
    assert wire.client.delete('/indicators/calculations/' + transport.ref(initial)['domainId']).json()['state'] == 'closed'


def test_a_snapshot_client_gets_a_whole_output_after_an_update_it_did_not_get(wire, monkeypatch):
    # The runtime kept the output of a live calculation whose frame could not be
    # built, and the socket got a failure instead: the next update is whole.
    wire.source.rows = history(HISTORY)
    message = transport.open_request(script=SCRIPT, historyLimit=HISTORY)
    for key in ('schemaVersion', 'start', 'end'):
        del message[key]
    original = payloads._plugin_snapshot_or_patch_from_result

    def broken(*args, **kwargs):
        monkeypatch.setattr(payloads, '_plugin_snapshot_or_patch_from_result', original)
        raise RuntimeError('frame conversion failed')

    frames = ('indicator.replace_range', 'indicator.snapshot', 'indicator.patch')
    with wire.client.websocket_connect('/ws') as ws:
        ws.send_json({**message, 'action': 'subscribe'})
        assert transport.receive(ws, 'indicator.subscribed')['ok']
        for close in (101.5, 97.25):
            tick(wire, history(HISTORY, forming=close))
            assert transport.receive(ws, *frames)['ok'] is not False
        monkeypatch.setattr(payloads, '_plugin_snapshot_or_patch_from_result', broken)
        tick(wire, history(HISTORY, forming=98.0))
        failed = transport.receive(ws, *frames)
        tick(wire, history(HISTORY, forming=98.5))
        whole = transport.receive(ws, *frames)
        exchange = wire.host.calculations[-1]
        held = retained(wire)
        ws.send_json({'action': 'unsubscribe', 'clientId': 'chart-a'})
        transport.receive(ws, 'indicator.unsubscribed')

    assert failed['ok'] is False
    assert whole['type'] == 'indicator.snapshot', whole['type']
    assert exchange['outputBase'] is None and exchange['outputPatch'] is False
    assert frame_points(whole, 'close') == held['close'] and held['close'][-1] == (START + HISTORY * 60, 98.5)


def test_a_snapshot_client_gets_a_whole_output_after_a_correction(wire):
    # A correction recalculates the session for the history cache and tells the
    # browser to read the changed history again; that output never goes out on
    # the socket, so the next live update is whole.
    def amended(rows):
        rows = list(rows)
        rows[10] = replace(rows[10], close=150.0, high=151.0)
        return rows

    # The correction reads one closed bar more than the window.
    count = HISTORY + 1
    wire.source.rows = history(count)
    message = transport.open_request(script=SCRIPT, historyLimit=HISTORY)
    for key in ('schemaVersion', 'start', 'end'):
        del message[key]

    async def amend():
        old = wire.source.rows[10]
        wire.source.rows = amended(history(count))
        await wire.source.emit(DataEvent(DataEventType.BAR_AMENDED, SeriesKey('BTCUSDT', '1m'),
                                         bar=wire.source.rows[10], previous_bar=old))

    with wire.client.websocket_connect('/ws') as ws:
        ws.send_json({**message, 'action': 'subscribe'})
        assert transport.receive(ws, 'indicator.subscribed')['ok']
        for close in (101.5, 97.25):
            tick(wire, history(count, forming=close))
            transport.receive(ws, 'indicator.replace_range', 'indicator.snapshot')
        wire.client.portal.call(amend)
        transport.receive(ws, 'indicator.recomputed')
        tick(wire, amended(history(count, forming=98.0)))
        whole = transport.receive(ws, 'indicator.replace_range', 'indicator.snapshot')
        exchange = wire.host.calculations[-1]
        held = retained(wire)
        tick(wire, amended(history(count, forming=98.5)))
        after = transport.receive(ws, 'indicator.replace_range', 'indicator.snapshot')
        ws.send_json({'action': 'unsubscribe', 'clientId': 'chart-a'})
        transport.receive(ws, 'indicator.unsubscribed')

    assert whole['type'] == 'indicator.snapshot', whole['type']
    assert exchange['outputBase'] is None and exchange['outputPatch'] is False
    # The browser gets the session's whole output, with the amended bar.
    points = frame_points(whole, 'close')
    assert points == held['close'] and len(points) >= HISTORY
    assert dict(points)[START + 10 * 60] == 150.0 and points[-1] == (START + count * 60, 98.0)
    assert after['type'] == 'indicator.replace_range'


def released_archive(tmp_path):
    """The qualified archive with the entry CandleScope 1.0.0 to 1.1.0 shipped."""
    descriptor = qualified_descriptor()
    archive = descriptor.parent / json.loads(descriptor.read_text())['filename']
    source = tmp_path / 'released-source'
    with zipfile.ZipFile(archive) as package:
        for name in package.namelist():
            if name != 'bundle.json' and not name.endswith('/'):
                target = source / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(package.read(name))
    entry = source / 'candlescope_plugin_pine_compat/unified_entry.py'
    assert entry.is_file()
    shutil.copyfile(RELEASED_ENTRY, entry)
    path = tmp_path / 'released.cspkg'
    return path, build_package(source, path, signer=sign_fixture).sha256


def live(rows, stream='chart-a'):
    return IndicatorRuntimeRequest(
        language='pine', source=SCRIPT, exchange='binance', market_type='spot', symbol='BTCUSDT',
        interval='1m', bars=tuple(rows), options={'pineSessionId': stream}).to_sdk_request()


@pytest.mark.anyio
async def test_rollback_to_a_released_archive_gets_every_bar_and_the_same_results(tmp_path):
    released, released_sha256 = released_archive(tmp_path)
    steps = [history(HISTORY), history(HISTORY, 101.5), history(HISTORY, 97.25),
             history(HISTORY + 1), history(HISTORY + 1, 99.5), history(HISTORY + 1, 98.75)]

    async with UnifiedPine(tmp_path / 'profile') as pine:
        host = pine.host
        current = pine.run.identity.package_sha256

        async def run(rows):
            result = await host.execute_batch(PINE_ID, live(rows))
            assert result.ok, result.diagnostics
            full = await host.execute_batch(PINE_ID, ExecuteBatchRequest(SCRIPT, CONTEXT, tuple(rows)))
            assert series(result.output) == series(full.output)
            return host.calculations[-2]

        async def switch(digest):
            pine.store.activate(digest, expected_revision=pine.store.snapshot()['revision'],
                                acknowledgement=f'full-trust:{digest}')
            await pine.runtime.reconcile()
            assert not pine.runtime.errors, pine.runtime.errors
            assert pine.run.identity.package_sha256 == digest

        patched = [await run(rows) for rows in steps[:3]]
        assert [item['bars'] for item in patched] == [HISTORY, 1, 1]
        assert all(item['outputPatch'] for item in patched[1:])

        # The user rolls back mid-stream. That archive still describes patch
        # support but drops bar bases: it must receive every bar each time.
        assert pine.store.stage(released).sha256 == released_sha256
        await switch(released_sha256)
        rolled = [await run(rows) for rows in steps[2:]]
        assert [item['bars'] for item in rolled] == [len(rows) for rows in steps[2:]]
        assert not any(item['barsBase'] or item['outputPatch'] for item in rolled)

        # Forward again: the new activation starts from every bar, then patches.
        await switch(current)
        forward = [await run(rows) for rows in steps[4:]]
        assert [item['bars'] for item in forward] == [len(steps[4]), 1]
        assert forward[0]['barsBase'] is None and forward[0]['outputBase'] is None
        assert forward[1]['outputPatch'] is True
