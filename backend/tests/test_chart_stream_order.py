"""Exercise the real chart writer and correction router without a Pine process."""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.api.v1 import chart_calculation, chart_calculation_stream
from app.data_engine.data_manager.models import BarData, DataEventType
from app.indicator.calculation_contract import reference_for
from app.indicator.range_result_service import IndicatorRangeResultService


def _bar(t):
    return BarData(time=t, open=t, high=t, low=t, close=t, volume=1, is_closed=True)


async def _subscribe(monkeypatch, during_query=(), latest_close=180):
    domain = "a" * 32
    meta = dict(exchange="binance", market_type="spot", symbol="BTCUSDT", interval="1m",
                kind="script", language="pine", indicatorId="test")
    callbacks, tasks, clients, advances = [], {}, {}, []
    dm = SimpleNamespace(ensure_stream=AsyncMock(), query_latest=object(),
                         subscribe=lambda **opts: callbacks.append(opts["callback"]))
    source = SimpleNamespace(delivery_watermark=lambda: None, needs_rebuild=lambda: False,
                             end_ms=lambda t: t * 1000 + 59999, acquire=AsyncMock())
    monkeypatch.setattr(chart_calculation, "ChartSource", lambda *_: source)
    chart = chart_calculation.ChartCalculation(domain, dm=dm, meta=meta,
                                                range_service=IndicatorRangeResultService())
    cursor = SimpleNamespace(closed_through=180, observed_through=180, generation=1, sequence=1,
                             input_revision=chart._input_token(chart._revision()))
    owner = SimpleNamespace(plan=SimpleNamespace(owner_id=domain, start=120),
                            cursor=cursor, requires_rebuild=False)
    chart.binding = SimpleNamespace(owner=owner)
    chart.matches = lambda _: None

    @asynccontextmanager
    async def borrow(domain_id):
        assert domain_id == domain
        yield chart

    async def snapshot(*args, **kwargs):
        return {"calculation": reference_for(owner).model_dump(), "dataRevision": chart._revision()}

    async def query(start, end, **kwargs):
        return [_bar(t) for t in range(start, end + 1, 60)]

    async def advance(rows, revision, **kwargs):
        advances.append(rows[-1].time)
        cursor.sequence += 1
        cursor.input_revision = chart._input_token(revision)
        cursor.closed_through = cursor.observed_through = rows[-1].time
        return await snapshot()

    chart._query, chart._advance, chart._snapshot = query, advance, snapshot

    async def emit(t):
        await callbacks[0](SimpleNamespace(event_type=DataEventType.BAR_CLOSED, bar=_bar(t), detail={}))

    async def latest(*args, **kwargs):
        for t in during_query:
            await emit(t)
        return SimpleNamespace(bars=[_bar(t) for t in during_query or (latest_close,)])

    monkeypatch.setattr(chart_calculation_stream, "run_storage", latest)
    wait = AsyncMock(return_value=SimpleNamespace(verified_contiguous=False, retryable=True))
    await chart_calculation_stream.handle_chart_calculation_subscribe(
        dm=dm, service=SimpleNamespace(calculations=SimpleNamespace(borrow=borrow, hold=borrow)),
        meta=meta, reference=reference_for(owner), client_id="client", stream_consumer_id="writer",
        client_meta=clients, custom_handles={}, custom_tasks=tasks, correction_state={},
        send_json=AsyncMock(), queue=None, queue_critical=AsyncMock(), unsubscribe_client=AsyncMock(),
        coordinator=SimpleNamespace(wait_for_request=wait),
    )

    async def drain():
        if "client" in tasks:
            await asyncio.wait_for(tasks["client"], timeout=2)

    async def repair(end_ms):
        await callbacks[1](SimpleNamespace(
            key=SimpleNamespace(**meta), event_type=DataEventType.BACKFILL_COMPLETED, bar=None,
            detail=dict(request_id="parent", request_start_ms=60000, request_end_ms=end_ms,
                        bars_count=1, earliest=60, latest=60)))
        await drain()

    return SimpleNamespace(advances=advances, emit=emit, drain=drain, repair=repair, wait=wait,
                           entry=clients["client"])


@pytest.mark.asyncio
async def test_pending_closes_during_attach_keep_writer_and_order(monkeypatch):
    session = await _subscribe(monkeypatch, (240, 300))
    await session.drain()
    assert session.advances == [240, 300]
    assert not session.entry.get("_disposed")
    await session.emit(360)
    await session.drain()
    assert session.advances == [240, 300, 360]
    await session.entry["_releaseRuntimeInputs"]()


@pytest.mark.asyncio
@pytest.mark.parametrize("parent_end", [119999, 120000])
async def test_partial_repair_only_blocks_chart_from_input_origin(monkeypatch, parent_end):
    session = await _subscribe(monkeypatch)
    await session.repair(parent_end)
    await session.emit(240)
    await session.drain()
    if parent_end < 120000:
        assert session.advances == [240]
        session.wait.assert_not_awaited()
    else:
        session.wait.assert_awaited_with("parent")
        assert session.advances == []
    await session.entry["_releaseRuntimeInputs"]()


@pytest.mark.asyncio
async def test_no_pending_observation_catches_up_the_closed_prefix(monkeypatch):
    session = await _subscribe(monkeypatch, latest_close=300)
    assert session.advances == [300]
    await session.emit(360)
    await session.drain()
    assert session.advances == [300, 360]
    await session.entry["_releaseRuntimeInputs"]()
