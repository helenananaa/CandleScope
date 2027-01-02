import asyncio
import json
import time

import pytest
from candlescope_plugin_sdk.unified.manifest import Manifest, ManifestError

from app.plugins.capabilities.series.contract import ExtensionError
from tests.test_unified_extensions import live_runtime, target, MARKET
from tests.test_market_socket import EXAMPLES, owner

pytestmark = pytest.mark.anyio


def row(stamp, value=0, revision=1):
    return {"eventTimeMs": stamp, "availableAtMs": stamp + revision - 1, "revision": revision,
            "values": {"count": value}}


def page(data, checkpoint="s1", cursor=None):
    return {"observations": data, "checkpoint": checkpoint, "nextCursor": cursor}


async def paged_runtime(invoke):
    host = live_runtime(invoke)
    item = next(iter(host._items.values()))
    item.configuration["paging"] = dict(pageSize=2, maxPages=3, lookbackMs=86400000, incremental=True)
    entry, = await host.catalog()
    return host, {**target(entry), "market": MARKET}


async def test_signed_sample_pages_backfill_and_incremental_refresh(tmp_path):
    async with owner(tmp_path, "paged-activity") as runtime:
        # The two reads can straddle UTC midnight or a scheduled release.
        runtime.providers.extensions._now_ms = lambda: 1_704_103_200_000
        await runtime.reconcile()
        assert not runtime.errors, runtime.errors
        host = runtime.providers.extensions
        entry = next(i for i in await host.catalog() if i["id"] == "activity")
        body = {**target(entry), "market": MARKET}
        data = (await host.query(body))["result"]
        assert len(data["observations"]) in (29, 30)
        assert data["paging"]["pages"] == 5 and not data["paging"]["incremental"]
        host._cache.clear()
        refresh = (await host.query(body))["result"]
        assert refresh["paging"]["incremental"] and refresh["paging"]["pages"] == 1
        assert refresh["observations"] == data["observations"]
        stamp = 19000 * 86400000
        window = (await host.query({**body, "range": {"startMs": stamp, "endMs": stamp + 8*86400000}}))["result"]
        assert [r["eventTimeMs"] for r in window["observations"]] == [stamp+i*86400000 for i in range(9)]
        assert window["paging"]["pages"] == 2 and not window["paging"]["incremental"]
        assert "checkpoint" not in json.dumps(window)
        runtime.store.uninstall(entry["pluginId"], expected_revision=runtime.store.snapshot()["revision"])
        await runtime.reconcile()
        assert not host._cache and not host._baselines and not host._reads and not host._running


@pytest.mark.parametrize("change", [{"pageSize": True}, {"maxPages": 17}, {"lookbackMs": 0}, {"incremental": 1}])
async def test_unbounded_declarations_fail_before_execution(change):
    raw = json.loads((EXAMPLES / "paged-activity" / "manifest.json").read_bytes())
    raw["contributions"][0]["configuration"]["paging"].update(change)
    with pytest.raises(ManifestError):
        Manifest.from_wire(raw)


async def test_live_delta_refresh_is_atomic_and_deduplicated():
    stamp = time.time_ns() // 1_000_000 - 1000
    received = []
    replies = [
        page([row(stamp), row(stamp+1, None)], cursor="two"),
        page([row(stamp+1, None), row(stamp+2, 5)]),
        page([row(stamp, 42, 2)], "s2", "two"), {"error": "RATE_LIMITED"},
        page([row(stamp, 43, 2)], "s3"),
        {"error": "CHECKPOINT_EXPIRED"}, page([row(stamp+3, 10)], "s4"),
    ]

    async def invoke(_, payload):
        received.append(dict(payload))
        return replies.pop(0)

    host, body = await paged_runtime(invoke)
    a, b = await asyncio.gather(host.query(body), host.query(body))
    assert a == b and len(received) == 2
    assert [r["values"]["count"] for r in a["result"]["observations"]] == [0, None, 5]
    host._cache.clear()
    with pytest.raises(ExtensionError, match="RATE_LIMITED"):
        await host.query(body)
    assert not host._cache
    current = await host.query(body)
    assert received[-1]["since"] == "s1"
    # Equal publication timestamps sort by period, then revision.
    assert [r["values"]["count"] for r in current["result"]["observations"]] == [0, 43, None, 5]
    host._cache.clear()
    rebuilt = await host.query(body)
    assert received[-2]["since"] == "s3" and received[-1]["since"] is None
    assert rebuilt["result"]["observations"] == [row(stamp+3, 10)]
    assert not rebuilt["result"]["paging"]["incremental"] and not replies


@pytest.mark.parametrize("bad", [
    page([row(4)], cursor="same"), page([row(6)], "s2"), page([row(4, 2)]), page([row(11)]),
    page([row(1), row(2), row(3)]), page([], cursor="more"), page([], checkpoint=""),
    {"observations": []}, {"error": "CHECKPOINT_EXPIRED"},
])
async def test_reject_partial_and_incoherent_windows(bad):
    responses = [page([row(4)], cursor="same"), bad]

    async def invoke(_, payload):
        return responses.pop(0)

    host, body = await paged_runtime(invoke)
    with pytest.raises(ExtensionError, match="INVALID_DATA"):
        await host.query({**body, "range": {"startMs": 1, "endMs": 10}})
    assert not host._cache and not host._baselines and not host._running


async def test_range_and_page_budget_are_bounded():
    calls = []
    async def invoke(_, payload):
        calls.append(payload)
        return page([row(4)], cursor=str(len(calls)))

    host, body = await paged_runtime(invoke)
    for interval in ((True, 2), (1, 86400002), (2, 1), (-1, 1), (10**14, 10**14)):
        with pytest.raises(ExtensionError, match="INVALID_RANGE"):
            await host.query({**body, "range": dict(zip(("startMs", "endMs"), interval))})
    assert not calls
    with pytest.raises(ExtensionError, match="PAGE_LIMIT"):
        await host.query({**body, "range": {"startMs": 1, "endMs": 10}})
    assert len(calls) == 3 and not host._cache


async def test_removal_on_second_page_cancels_all_waiters_and_discards_previous_page():
    blocked = asyncio.Event()
    async def invoke(_, payload):
        if payload["cursor"]:
            blocked.set()
            await asyncio.Event().wait()
        return page([row(payload["startMs"])], cursor="next")

    host, body = await paged_runtime(invoke)
    readers = [asyncio.create_task(host.query(body)) for _ in range(3)]
    await asyncio.wait_for(blocked.wait(), 3)
    await host.remove(body["pluginId"])
    results = await asyncio.gather(*readers, return_exceptions=True)
    assert all(isinstance(r, ExtensionError) and str(r) == "ACTIVATION_CHANGED" for r in results)
    assert not host._reads and not host._cache and not host._running and not host._baselines
