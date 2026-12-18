"""ScriptRuntimeHost keeps a live stream's bases between calls (ADR-PLUGIN-001 P2, #152).

The sidecar is the real exchange handler of the unified Pine entry, run in process
over a plugin that plots each close. The 1.0.0 to 1.1.0 entry
(tests/fixtures/unified_pine_1_1_0/unified_entry.py, unchanged) stands for a
rolled-back archive: it still claims patches in describe but drops bar bases.
Only the sidecar process and the Pine engine are replaced; with the qualified
archive, tests/test_chart_calculation_increments.py checks the same paths.
"""
from __future__ import annotations

import asyncio
import importlib.util
import operator
import sys
from dataclasses import replace
from itertools import count
from pathlib import Path
from types import SimpleNamespace

import pytest
from candlescope_plugin_sdk import (
    KNOWN_FEATURES_V1,
    MAX_BARS_STREAMS,
    Bar,
    BaseRuntimePlugin,
    ExecuteBatchRequest,
    ExecuteBatchResult,
    LanguageDescriptor,
    LinePoint,
    LineSeries,
    ListSplice,
    MarketContext,
    RecordPatch,
    RenderOutput,
    RenderPatch,
    RuntimeDescriptor,
)

from app.plugins.host.errors import PlatformHostRemoteError, PlatformHostTransportError
from app.plugins.lifecycle.script_bundle import PINE_ID
from app.plugins.lifecycle.script_runtime import ScriptRuntimeHost
from app.plugins.lifecycle.store import LifecycleError

# Backend CI installs only the SDK; the qualification run has the bridge installed.
if importlib.util.find_spec("candlescope_plugin_pine_compat") is None:
    sys.path.append(
        str(Path(__file__).resolve().parents[2] / "packages/candlescope-plugin-pine-compat/src")
    )
import candlescope_plugin_pine_compat.unified_entry as current_entry  # noqa: E402


def _released_entry():
    path = Path(__file__).parent / "fixtures/unified_pine_1_1_0/unified_entry.py"
    name = "candlescope_plugin_pine_compat._unified_entry_1_1_0"
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


released_entry = _released_entry()
CONTEXT = MarketContext(exchange="binance", market_type="spot", symbol="BTCUSDT", interval="1m")


class Closes(BaseRuntimePlugin):
    """Plots each close; patches the changed tail when asked against its last output."""

    def __init__(self):
        self.windows = []
        self.outputs = {}
        self.revisions = count(1)

    def describe(self):
        return RuntimeDescriptor(
            id="closes", name="Closes", version="1", package="closes",
            languages=(LanguageDescriptor(id="pine", name="Pine"),),
            features=KNOWN_FEATURES_V1, required_host_features=(),
        )

    def analyze(self, request):
        raise NotImplementedError

    def execute_batch(self, request):
        self.windows.append(request.bars)
        points = tuple(LinePoint(bar.time, bar.close) for bar in request.bars)
        output = RenderOutput(series=(LineSeries("close", "close", points),))
        stream = request.output_stream
        if stream is None:
            return ExecuteBatchResult(ok=True, output=output)
        revision = f"r{next(self.revisions)}"
        held = self.outputs.pop(stream, None)
        self.outputs[stream] = (revision, output)
        if held is None or held[0] != request.output_base:
            return ExecuteBatchResult(ok=True, output=output, output_revision=revision)
        old = held[1].series[0].points
        keep = next(
            (i for i, (a, b) in enumerate(zip(old, points)) if a != b), min(len(old), len(points))
        )
        splice = ListSplice(("data",), keep, tuple(point.to_wire() for point in points[keep:]))
        return ExecuteBatchResult(
            ok=True,
            output_patch=RenderPatch(held[0], series=(RecordPatch(base=0, splices=(splice,)),)),
            output_revision=revision,
        )

    def release_stream(self, stream):
        self.outputs.pop(stream, None)


class Sidecar:
    """One activation's transport, serving exchanges with a unified entry in process."""

    def __init__(self, scratch, entry):
        self.scratch, self.entry = scratch, entry
        self.engine = Closes()
        if entry is current_entry:
            self.dispatcher = current_entry.RuntimeDispatcher(self.engine)
            self.handle = lambda name: entry._file_operation(self.dispatcher, name, scratch)
        else:
            self.handle = lambda name: entry._file_operation(self.engine, name, scratch)
        self.process = SimpleNamespace(returncode=None)
        self.fatal_error = None
        self.fail_next = None

    async def request(self, method, params, *, generation, timeout, send_cancel_on_cancel):
        assert method == "pine.exchange" and send_cancel_on_cancel is False
        if self.fail_next is not None:
            error, self.fail_next = self.fail_next, None
            raise error
        try:
            return self.handle(params["exchangeId"])
        except Exception as exc:  # noqa: BLE001 -- the entry's main loop answers with a frame
            error = (current_entry.rpc_error if self.entry is current_entry else _released_error)(exc)
            raise PlatformHostRemoteError(
                code="PLUGIN_PLATFORM_RPC_ERROR", message=error.message, plugin_id=PINE_ID,
                entrypoint_id="pine", details={"rpcCode": error.rpc_code, "remoteCode": error.code},
            ) from exc


def _released_error(exc):
    return SimpleNamespace(rpc_code=-32000, message=str(exc), code="PINE_REQUEST_FAILED")


class Runtime:
    """The parts of UnifiedRuntime that pin_script reads, with one Pine activation."""

    def __init__(self, tmp_path):
        self.tmp_path = tmp_path
        self.packages = {PINE_ID: {"coreReady": True}}
        self.running = {}
        self.activations = count(1)

    def _current(self, run):
        return self.running.get((PINE_ID, "pine")) is run

    def activate(self, entry=current_entry):
        generation = next(self.activations)
        root = self.tmp_path / f"activation-{generation}"
        root.mkdir()
        scratch = root / ".pine-exchange"
        run = SimpleNamespace(
            identity=SimpleNamespace(plugin_id=PINE_ID, generation=generation),
            entry=SimpleNamespace(kind="sidecar", runtime="python-module"),
            instance=f"instance-{generation}",
            executor=SimpleNamespace(
                context=SimpleNamespace(trust="full-trust", root=root),
                transport=Sidecar(scratch, entry),
            ),
        )
        self.running[(PINE_ID, "pine")] = run
        return run.executor.transport


class Counting(ScriptRuntimeHost):
    def __init__(self, runtime):
        super().__init__(runtime)
        self.sent = []

    async def _send(self, run, operation, payload):
        if operation == "calculate":
            self.sent.append(
                {
                    "bars": len(payload["bars"]),
                    "barsBase": payload.get("barsPatch", {}).get("base"),
                    "outputBase": payload.get("outputPatch", {}).get("base"),
                }
            )
        return await super()._send(run, operation, payload)


def bars(count_, *, forming=None):
    rows = [
        Bar(time=1_700_000_040 + i * 60, open=100, high=120, low=80, close=100 + i % 7,
            volume=1, is_closed=True)
        for i in range(count_)
    ]
    if forming is not None:
        rows[-1] = replace(rows[-1], close=forming, is_closed=False)
    return tuple(rows)


def live(rows, stream="chart-a"):
    return ExecuteBatchRequest(
        "plot(close)", CONTEXT, rows, options={"pineSessionId": stream},
        output_stream=stream, bars_stream=stream,
    )


def closes(result):
    return [(point.time, point.value) for point in result.output.series[0].points]


def expected(rows):
    return [(bar.time, bar.close) for bar in rows]


@pytest.fixture
def host(tmp_path):
    runtime = Runtime(tmp_path)
    return Counting(runtime), runtime


@pytest.mark.anyio
async def test_forming_updates_send_only_their_bar_and_apply_output_patches(host):
    host, runtime = host
    sidecar = runtime.activate()
    seed = bars(500)
    first = (*seed, bars(501, forming=101.5)[-1])
    second = (*seed, replace(first[-1], close=97.25))
    results = [await host.execute_batch(PINE_ID, live(rows)) for rows in (seed, first, second)]
    for rows, result in zip((seed, first, second), results):
        assert result.ok and closes(result) == expected(rows)
        assert result.output_revision is None and result.bars_revision is None
    assert [item["bars"] for item in host.sent] == [500, 1, 1]
    assert host.sent[0]["barsBase"] is None and host.sent[0]["outputBase"] is None
    assert all(item["barsBase"] and item["outputBase"] for item in host.sent[1:])
    # The engine always ran the complete window, rebuilt from the very Bar
    # objects it held, so Pine can reuse its normalized prefix.
    windows = sidecar.engine.windows
    assert [len(window) for window in windows] == [500, 501, 501]
    assert windows[2][:500] == seed and all(map(operator.is_, windows[2][:500], windows[0]))
    retained = await host.read_output(PINE_ID, "chart-a")
    assert retained.output is results[-1].output


@pytest.mark.anyio
async def test_a_released_archive_that_never_acknowledges_bars_gets_every_bar(host):
    host, runtime = host
    sidecar = runtime.activate(released_entry)
    seed = bars(300)
    first = (*seed, bars(301, forming=101.5)[-1])
    second = (*seed, replace(first[-1], close=97.25))
    for rows in (seed, first, second):
        result = await host.execute_batch(PINE_ID, live(rows))
        assert result.ok and closes(result) == expected(rows)
    assert [item["bars"] for item in host.sent] == [300, 301, 301]
    assert not any(item["barsBase"] for item in host.sent)
    # It drops the output base too, so every answer is a whole output.
    assert [len(window) for window in sidecar.engine.windows] == [300, 301, 301]


@pytest.mark.anyio
async def test_a_new_activation_starts_from_every_bar_and_a_whole_output(host):
    host, runtime = host
    runtime.activate()
    seed = bars(200)
    await host.execute_batch(PINE_ID, live(seed))
    # Rolled back to the released archive, then forward again: each activation
    # first receives the complete window, whatever the host held before.
    for entry in (released_entry, current_entry):
        runtime.activate(entry)
        sent = len(host.sent)
        forming = (*seed, bars(201, forming=99.0)[-1])
        result = await host.execute_batch(PINE_ID, live(forming))
        assert closes(result) == expected(forming)
        assert host.sent[sent] == {"bars": 201, "barsBase": None, "outputBase": None}
    again = (*seed, replace(forming[-1], close=98.0))
    result = await host.execute_batch(PINE_ID, live(again))
    assert closes(result) == expected(again)
    assert host.sent[-1]["bars"] == 1 and host.sent[-1]["barsBase"]


@pytest.mark.anyio
async def test_a_forgotten_bars_base_is_resent_whole_once(host):
    host, runtime = host
    sidecar = runtime.activate()
    seed = bars(100)
    await host.execute_batch(PINE_ID, live(seed))
    sidecar.dispatcher._bars.clear()
    forming = (*seed, bars(101, forming=99.0)[-1])
    result = await host.execute_batch(PINE_ID, live(forming))
    assert closes(result) == expected(forming)
    assert [item["bars"] for item in host.sent[1:]] == [1, 101]
    assert host.sent[2]["barsBase"] is None
    # The engine ran once: the refused request executed nothing.
    assert [len(window) for window in sidecar.engine.windows] == [100, 101]


@pytest.mark.anyio
async def test_a_failed_exchange_or_release_drops_both_bases(host):
    host, runtime = host
    sidecar = runtime.activate()
    seed = bars(100)
    await host.execute_batch(PINE_ID, live(seed))
    sidecar.fail_next = PlatformHostTransportError(code="TEST", message="lost reply")
    forming = (*seed, bars(101, forming=99.0)[-1])
    with pytest.raises(PlatformHostTransportError):
        await host.execute_batch(PINE_ID, live(forming))
    assert await host.read_output(PINE_ID, "chart-a") is None
    result = await host.execute_batch(PINE_ID, live(forming))
    assert closes(result) == expected(forming)
    assert host.sent[-1] == {"bars": 101, "barsBase": None, "outputBase": None}

    await host.release_stream(PINE_ID, "chart-a")
    assert await host.read_output(PINE_ID, "chart-a") is None
    result = await host.execute_batch(PINE_ID, live(forming))
    assert host.sent[-1] == {"bars": 101, "barsBase": None, "outputBase": None}
    assert closes(result) == expected(forming)


@pytest.mark.anyio
async def test_a_patch_against_an_output_the_host_does_not_hold_fails(host, monkeypatch):
    host, runtime = host
    sidecar = runtime.activate()
    seed = bars(50)
    await host.execute_batch(PINE_ID, live(seed))
    dispatcher, plain = sidecar.dispatcher, sidecar.dispatcher.dispatch

    def another_base(method, params):
        # The SDK dispatcher refuses a patch with another base itself; bypass
        # it so that the host's own check is the one tested.
        if method != "executeBatch":
            return plain(method, params)
        request = dispatcher._full_window(ExecuteBatchRequest.from_wire(params))
        result = dispatcher._plugin.execute_batch(request)
        return replace(result, output_patch=replace(result.output_patch, base="another")).to_wire()

    monkeypatch.setattr(dispatcher, "dispatch", another_base)
    forming = (*seed, bars(51, forming=99.0)[-1])
    with pytest.raises(LifecycleError, match="output patch"):
        await host.execute_batch(PINE_ID, live(forming))
    monkeypatch.undo()
    assert await host.read_output(PINE_ID, "chart-a") is None
    result = await host.execute_batch(PINE_ID, live(forming))
    assert closes(result) == expected(forming)
    assert host.sent[-1] == {"bars": 51, "barsBase": None, "outputBase": None}


@pytest.mark.anyio
async def test_host_and_sidecar_drop_the_same_least_recent_bars_base(host):
    host, runtime = host
    runtime.activate()
    streams = [f"chart-{i}" for i in range(MAX_BARS_STREAMS + 1)]
    seed = bars(20)
    for stream in streams:
        await host.execute_batch(PINE_ID, live(seed, stream))
    forming = (*seed, bars(21, forming=99.0)[-1])
    sent = len(host.sent)
    for stream in (streams[-1], streams[0]):
        result = await host.execute_batch(PINE_ID, live(forming, stream))
        assert closes(result) == expected(forming)
    # Both sides dropped the oldest stream's base: it is sent whole, never
    # refused and sent again; the newest still sends one bar.
    assert [(item["bars"], bool(item["barsBase"])) for item in host.sent[sent:]] == [(1, True), (21, False)]


@pytest.mark.anyio
async def test_a_cancelled_waiter_leaves_the_bases_the_sidecar_holds(host):
    host, runtime = host
    sidecar = runtime.activate()
    seed = bars(30)
    await host.execute_batch(PINE_ID, live(seed))
    entered, release = asyncio.Event(), asyncio.Event()
    request = sidecar.request

    async def slow(*args, **kwargs):
        entered.set()
        await release.wait()
        return await request(*args, **kwargs)

    sidecar.request = slow
    forming = (*seed, bars(31, forming=99.0)[-1])
    waiter = asyncio.create_task(host.execute_batch(PINE_ID, live(forming)))
    await entered.wait()
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    release.set()
    async with host.locks[PINE_ID]:
        pass
    sidecar.request = request
    again = (*seed, replace(forming[-1], close=98.0))
    result = await host.execute_batch(PINE_ID, live(again))
    assert closes(result) == expected(again)
    assert host.sent[-1]["bars"] == 1 and host.sent[-1]["barsBase"]


@pytest.mark.anyio
async def test_a_complete_output_request_keeps_the_bars_base(host):
    host, runtime = host
    sidecar = runtime.activate()
    seed = bars(40)
    await host.execute_batch(PINE_ID, live(seed))
    forming = (*seed, bars(41, forming=99.0)[-1])
    result = await host.execute_batch(PINE_ID, live(forming), complete_output=True)
    assert closes(result) == expected(forming)
    # Only the output base is dropped: the bars stay shortened, the session is the same.
    assert host.sent[-1]["bars"] == 1 and host.sent[-1]["barsBase"] and host.sent[-1]["outputBase"] is None
    again = (*seed, replace(forming[-1], close=98.0))
    result = await host.execute_batch(PINE_ID, live(again))
    assert closes(result) == expected(again)
    assert host.sent[-1]["outputBase"]
    assert len(sidecar.engine.windows) == 3


@pytest.mark.anyio
async def test_a_result_of_an_activation_retired_during_its_decoding_is_not_kept(host):
    host, runtime = host
    runtime.activate()
    seed = bars(40)
    await host.execute_batch(PINE_ID, live(seed))

    class Retiring(Counting):
        async def _send(self, run, operation, payload):
            result = await super()._send(run, operation, payload)
            # Pine is disabled or rolled back after the reply was read.
            runtime.activate()
            return result

    retiring = Retiring(runtime)
    retiring.outputs, retiring.windows = host.outputs, host.windows
    with pytest.raises(LifecycleError, match="changed during execution"):
        await retiring.execute_batch(PINE_ID, live((*seed, bars(41, forming=99.0)[-1])))
    assert await host.read_output(PINE_ID, "chart-a") is None
    assert not host.windows[PINE_ID]
