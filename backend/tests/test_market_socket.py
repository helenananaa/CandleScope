"""P9 controlled provider streams. No public market traffic."""
from __future__ import annotations

import asyncio
import json
import time
import shutil
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from app.data_engine.bar_aggregator import BarAggregator, BarEventType
from app.data_engine.ingestion import IngestionConfig, MarketDataIngress
from app.data_engine.ingestion.models import StreamDescriptor, StreamType
from app.exchanges import get_exchange_registry
from app.plugins.lifecycle import build_package
from app.plugins.lifecycle.runtime import UnifiedRuntime
from scripts.plugin_signing import SigningKey
from tests.test_local_publishers import independent, request, stage, _Vault
from tests.test_unified_providers import EXAMPLES, SDK

pytestmark = pytest.mark.anyio


class Peer:
    def __init__(self):
        self.transport = self
        self.closed = False
        self.sent = asyncio.Queue()
        self.received = asyncio.Queue()

    async def send(self, data):
        self.sent.put_nowait(json.loads(data))

    def abort(self):
        self.closed = True

    def __aiter__(self):
        return self

    async def __anext__(self):
        data = await self.received.get()
        if data is None:
            raise ConnectionError("upstream disconnected")
        return data


@asynccontextmanager
async def owner(tmp_path, template="live-feed"):
    source = tmp_path / "source"
    shutil.copytree(EXAMPLES / template, source, ignore=shutil.ignore_patterns("README*"))
    shutil.copytree(SDK, source / "candlescope_plugin_sdk", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    key = SigningKey.generate()
    path = tmp_path / "feed.cspkg"
    build_package(source, path, signer=key.bundle_signer("demo.feed"))
    store = independent(tmp_path / "store", _Vault())
    runtime = UnifiedRuntime(SimpleNamespace(state=SimpleNamespace()), store)
    try:
        await runtime.start()
        review = stage(store, path)
        store.activate(review["packageSha256"], **request(review, key))
        yield runtime
    finally:
        await runtime.stop()


async def test_signed_live_market_enters_normal_chart_pipeline_and_reconnects(tmp_path):
    peers = asyncio.Queue()
    requests = []
    async def connect(target, address, limit):
        assert (target.host, target.port, address, limit) == ("feed.example.com", 443, "1.1.1.1", 8192)
        peer = Peer()
        peers.put_nowait(peer)
        return peer

    async with owner(tmp_path) as runtime:
        gateway = runtime.capabilities.market
        gateway.connect = connect
        gateway.resolver = lambda *_: ("1.1.1.1",)
        runtime.capabilities.network.resolver = lambda *q: requests.append(q)
        await runtime.reconcile()
        assert not runtime.errors, runtime.errors
        ingress = MarketDataIngress(IngestionConfig(
            proxy_mode="none", ws_reconnect_delay_initial=0.02, ws_reconnect_delay_max=0.05,
        ))
        aggregator = BarAggregator()
        bars, events = [], []
        changed = asyncio.Event()

        async def on_bar(item):
            bars.append((item.bar.close, item.event_type))
            if item.bar.close != 103 or item.event_type == BarEventType.CLOSED:
                changed.set()

        async def on_event(item):
            events.append((item.data["close"], item.data["finality"]))
            await aggregator.on_market_event(item)

        async def send(peer, sequence, price, final=False):
            changed.clear()
            peer.received.put_nowait(json.dumps({
                "symbol": "BTCUSDT", "openMs": now, "timeMs": now + (59999 if final else sequence),
                "o": 100, "c": price, "h": price, "l": 99, "v": sequence,
                "sequence": sequence, "final": final,
            }))
            await asyncio.wait_for(changed.wait(), 6)

        try:
            descriptor = StreamDescriptor("BTCUSDT", StreamType.KLINE, interval="1m", exchange="lab-feed")
            aggregator.add_target("BTCUSDT", "1m", exchange="lab-feed", market_type="spot")
            aggregator.publisher.on_bar_event(on_bar)
            await aggregator.start()
            pipeline = await ingress.add_stream(descriptor)
            pipeline.delivery.on_market_event(on_event)
            now = int(time.time() // 60) * 60000
            first = await asyncio.wait_for(peers.get(), 6)
            sub = await asyncio.wait_for(first.sent.get(), 4)
            assert sub == {"subscribe": "kline", "symbol": "BTCUSDT", "interval": "1m", "snapshot": False}
            await send(first, 1, 101)
            await send(first, 2, 102)
            first.received.put_nowait(None)
            other = await asyncio.wait_for(peers.get(), 6)
            assert (await asyncio.wait_for(other.sent.get(), 4))["snapshot"]
            assert first.closed
            first.received.put_nowait("obsolete frame")
            await send(other, 3, 103, final=True)
            assert events == [(101, "forming"), (102, "forming"), (103, "final")]
            assert [v for v, _ in bars[:2]] == [101, 102]
            assert [v for v, kind in bars if kind == BarEventType.CLOSED] == [103]
            assert not requests and len(gateway.links) == 1
            book = await ingress.add_stream(StreamDescriptor("BTCUSDT", StreamType.FULL_DEPTH, exchange="lab-feed"))
            snapshots = asyncio.Queue()

            async def depth(event):
                snapshots.put_nowait(event.data["kind"])

            book.delivery.on_market_event(depth)
            book_peer = await asyncio.wait_for(peers.get(), 5)
            assert (await asyncio.wait_for(book_peer.sent.get(), 5))["subscribe"] == "full_depth"

            def push(peer, fields):
                stamp = int(time.time() * 1000)
                peer.received.put_nowait(json.dumps({"symbol": "BTCUSDT", "timeMs": stamp, "book": {
                    "bids": [[100.0, 2.0]], "asks": [[101.0, 1.0]],
                    "eventTimeMs": stamp, "updateIntervalMs": 100, **fields,
                }}))

            push(book_peer, {"kind": "snapshot", "lastUpdateId": 100})
            assert await asyncio.wait_for(snapshots.get(), 5) == "snapshot"
            push(book_peer, {"kind": "delta", "firstUpdateId": 103, "finalUpdateId": 104,
                             "previousFinalUpdateId": 102})
            resynced = await asyncio.wait_for(peers.get(), 5)
            assert (await asyncio.wait_for(resynced.sent.get(), 5))["snapshot"] and book_peer.closed
            push(resynced, {"kind": "snapshot", "lastUpdateId": 105})
            assert await asyncio.wait_for(snapshots.get(), 5) == "snapshot"
            runtime.store.disable("example.live-feed", expected_revision=runtime.store.snapshot()["revision"])
            await runtime.reconcile()
            assert other.closed and resynced.closed and not gateway.links and not gateway.calls
        finally:
            await ingress.stop()
            await aggregator.stop()
            registry = get_exchange_registry()
            if registry.has("lab-feed"):
                registry.unregister("lab-feed")
