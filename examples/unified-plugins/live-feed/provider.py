"""Public sample. Replace the simulated upstream mapping for an actual vendor."""
import json
import uuid
from pathlib import Path

from candlescope_plugin_sdk.unified.manifest import Manifest
from candlescope_plugin_sdk.unified.platform import serve_unified_platform_plugin
from candlescope_plugin_sdk.unified.wss import MarketSocket
from candlescope_plugin_sdk.platform_v2.errors import PlatformContractError
from candlescope_plugin_sdk.platform_v2.models import (
    BackendEntrypoint, Contribution, PermissionRequest, PermissionSet,
    PluginIdentity, PluginManifest, descriptor_from_manifest,
)
from candlescope_plugin_sdk.platform_v2.provider import (
    PROVIDER_STREAM_BATCH_V1, PROVIDER_STREAM_CLOSE_V1, PROVIDER_STREAM_OPEN_V1,
    PROVIDER_SYMBOLS_PAGE_V2, ProviderSymbolsRequest, ProviderStreamOpenRequest,
    ProviderStreamCloseRequest, ProviderStreamPollRequest, parse_provider_operation,
)
from candlescope_plugin_sdk.platform_v2.rpc import RpcFailure
from candlescope_plugin_sdk.platform_v2.runtime import BasePlatformPlugin, HostCallInvocation

QUALITY = {"quality": "synthetic", "finality": "explicit", "timestamp": "provider"}


class Feed(BasePlatformPlugin):
    def __init__(self):
        m = Manifest.from_json(Path("manifest.json").read_bytes())
        self.package = PluginManifest(
            plugin=PluginIdentity(m.id, m.name, m.version, "sample", "MIT", "unified/2"),
            backend_entrypoints=(BackendEntrypoint("provider", "feed", "service", ("onMarketSubscription",)),),
            contributions=tuple(Contribution(c.id, c.kind, m.name, c.entry_id, c.configuration)
                                for c in m.contributions),
            permissions=PermissionSet(required=(PermissionRequest("network.wss", m.permission_scope("network.wss/1")),)),
            probes=(),
        )
        self.pending = {}
        self.streams = {}

    def manifest(self):
        return self.package

    def describe(self):
        return descriptor_from_manifest(self.package, entrypoint_id="provider")

    def activate(self, request):
        self.generation = request.generation
        self.handle = next(g.handle for g in request.capabilities if g.permission_id == "network.wss")

    def deactivate(self, reason):
        self.streams.clear()
        self.pending.clear()

    def cancel(self, token):
        self.pending.pop(token, None)

    def _call(self, request, operation, action, connection=None):
        token = uuid.uuid4().hex
        self.pending[token] = (request, operation, connection)
        return HostCallInvocation(call=action, token=token)

    def invoke(self, request):
        op = parse_provider_operation(request.input)
        if isinstance(op, ProviderSymbolsRequest) and request.contribution_id == "symbols":
            rows = [{"symbol": "BTCUSDT", "baseAsset": "BTC", "quoteAsset": "USDT",
                     "status": "active", "exchange": "lab-feed", "marketType": "spot",
                     "productType": "spot", "priceTickSize": "0.01", "quantityStep": "0.001"}]
            if op.cursor or op.quote_asset not in (None, "USDT") or (op.search and op.search.upper() not in "BTCUSDT"):
                rows = []
            return {"schemaVersion": PROVIDER_SYMBOLS_PAGE_V2, "exchange": "lab-feed",
                    "marketType": "spot", "symbols": rows, "nextCursor": None, "exhausted": True,
                    "sourceQuality": QUALITY}
        if request.contribution_id != "market-data":
            raise PlatformContractError("INVALID_CONTRACT", "unknown provider")
        socket = MarketSocket(self.handle, request.request_context)
        if isinstance(op, ProviderStreamOpenRequest):
            return self._call(request, op, socket.open("wss://feed.example.com/v1/public"))
        if isinstance(op, ProviderStreamCloseRequest):
            stream = self.streams.pop(op.provider_stream_id, None)
            if stream:
                return self._call(request, op, socket.close(stream[0]))
            return self._closed(op, False)
        if isinstance(op, ProviderStreamPollRequest):
            connection, _ = self.streams[op.provider_stream_id]
            return self._call(request, op, socket.read(connection, limit=min(16, op.batch_limit), wait_ms=op.wait_ms))
        raise PlatformContractError("INVALID_CONTRACT", "unsupported market operation")

    @staticmethod
    def _closed(op, closed):
        return {"schemaVersion": PROVIDER_STREAM_CLOSE_V1, "providerStreamId": op.provider_stream_id,
                "closed": closed}

    def complete_host_call(self, token, response):
        request, op, connection = self.pending.pop(token)
        if isinstance(response, RpcFailure):
            raise PlatformContractError(response.error.code, "market feed unavailable")
        if isinstance(op, ProviderStreamCloseRequest):
            return self._closed(op, True)
        socket = MarketSocket(self.handle, request.request_context)
        if isinstance(op, ProviderStreamOpenRequest):
            if connection is None:
                connection = response.result["connection"]
                message = json.dumps({"subscribe": op.descriptor.channel, "symbol": op.descriptor.symbol,
                                      "interval": op.descriptor.interval, "snapshot": op.resync})
                return self._call(request, op, socket.send(connection, message), connection)
            stream = "feed-" + uuid.uuid4().hex
            self.streams[stream] = (connection, op.descriptor)
            return {"schemaVersion": PROVIDER_STREAM_OPEN_V1, "providerStreamId": stream,
                    "hostStreamId": op.host_stream_id, "generation": self.generation,
                    "nextSequence": 1, "sourceQuality": QUALITY}
        _, descriptor = self.streams[op.provider_stream_id]
        first = op.after_sequence + 1
        events = []
        for message in response.result["messages"]:
            row = json.loads(message)
            if row["symbol"] != descriptor.symbol:
                raise PlatformContractError("INVALID_CONTRACT", "symbol mismatch")
            if descriptor.channel == "kline":
                event = "bar.closed" if row["final"] else "bar.updated"
                bar = {"openTimeMs": row["openMs"], "closeTimeMs": row["openMs"] + 59999,
                       "open": row["o"], "high": row["h"], "low": row["l"], "close": row["c"],
                       "volume": row["v"], "eventTimeMs": row["timeMs"], "sequence": row["sequence"],
                       "finality": "final" if row["final"] else "forming"}
            else:
                event = "orderbook.snapshot" if "lastUpdateId" in row["book"] else "orderbook.delta"
                bar = row["book"]
            events.append({"sequence": first + len(events), "eventType": event,
                           "descriptor": descriptor.to_wire(), "eventTimeMs": row["timeMs"], "payload": bar})
        return {"schemaVersion": PROVIDER_STREAM_BATCH_V1, "providerStreamId": op.provider_stream_id,
                "generation": self.generation, "firstSequence": first, "nextSequence": first + len(events),
                "heartbeat": not events, "events": events, "sourceQuality": QUALITY}


if __name__ == "__main__":
    raise SystemExit(serve_unified_platform_plugin(Feed()))
