"""Private entry point. One isolated profile and one signed build per invocation."""
from __future__ import annotations

import asyncio
import sys
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace

if __name__ == "__main__":
    # -I excludes the current directory, Python environment and user site.
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from plugin_sdk_isolation import BACKEND_ROOT, pin_in_repo_plugin_sdk

    pin_in_repo_plugin_sdk(BACKEND_ROOT)

from app.data_sources import credentials
from app.data_sources.registry import plugin_sources
from app.host_credentials import CredentialVaultError
from app.plugins.capabilities.gateway.network import PinnedHttpResponse
from app.plugins.capabilities.series.contract import ExtensionError
from app.plugins.lifecycle import PackageStore, grants
from app.plugins.lifecycle.capabilities import UnifiedCapabilities
from app.plugins.lifecycle.local_publishers import LocalPublishers
from app.plugins.lifecycle.runtime import UnifiedRuntime
from app.plugins.security.audit import AuditLog
from app.plugins.security import delete_appcontainer_profile, sandbox_profile_name
from scripts.plugin_lab_scenario import DataClock, LabError, check, endpoint, require, scenario, wire


class MemoryVault:
    def __init__(self):
        self.records = {}

    def store(self, record, secret):
        if record in self.records:
            raise CredentialVaultError("CREDENTIAL_STORE_FAILED")
        self.records[record] = secret

    def read(self, record):
        if record not in self.records:
            raise CredentialVaultError("CREDENTIAL_NOT_FOUND")
        return self.records[record]

    def delete(self, record):
        self.records.pop(record, None)


class Peer:
    def __init__(self):
        self.transport = self
        self.frames = asyncio.Queue()
        self.closed = False
        self.sends = 0

    async def send(self, data):
        self.sends += 1

    def abort(self):
        self.closed = True

    def __aiter__(self):
        return self

    async def __anext__(self):
        return await self.frames.get()


class Fixtures:
    """Replace transports only. Real scopes, leases and request validation still run."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.http_count = self.sockets = self.sends = 0
        self.peer = self.target = self.miss = None
        self.connected = asyncio.Event()

    def request(self, request, *, max_response_bytes, **kwargs):
        expected = self.responses[0] if self.responses else None
        if expected is None or request.method != "GET" or endpoint(expected["url"], "https") != (
            request.host, request.port, request.target
        ):
            self.miss = "HTTP_MOCK_MISS"
            raise ConnectionError("Unmatched HTTP fixture")
        self.responses.pop(0)
        self.http_count += 1
        body = wire(expected["body"])
        if len(body) > max_response_bytes:
            self.miss = "HTTP_MOCK_SIZE"
            raise ConnectionError("Response exceeds the declared limit")
        return PinnedHttpResponse(expected["status"], (("content-type", "application/json"),), body)

    async def connect(self, target, address, limit):
        if self.peer or self.target != (target.host, target.port, target.target):
            self.miss = "WSS_MOCK_MISS"
            self.connected.set()
            raise ConnectionError("Unmatched WebSocket fixture")
        self.sockets += 1
        self.peer = Peer()
        self.connected.set()
        return self.peer

    def install(self, runtime):
        runtime._capabilities = UnifiedCapabilities(
            AuditLog(runtime.store.root.parent / "audit-v2" / "events"),
            current=runtime._capability_current, alive=runtime._capability_alive, snapshot=runtime.store.snapshot,
            network_resolver=lambda host, port: ("93.184.216.34",), network_transport=self,
        )
        runtime.capabilities.market.connect = self.connect

    async def stream(self, step, exchanges):
        from app.data_engine.ingestion import IngestionConfig, MarketDataIngress
        from app.data_engine.ingestion.models import StreamDescriptor, StreamType

        require(step["exchange"] in exchanges, "STREAM_SCOPE")
        self.target = endpoint(step["url"], "wss")
        self.connected.clear()
        # The lab has only the signed provider and synthetic frames. Exchange
        # capture and CCXT reconciliation belong to the desktop's native feeds.
        ingress = MarketDataIngress(IngestionConfig(
            proxy_mode="none", ccxt_fork_kline_enabled=False, ccxt_unified_stream_enabled=False,
            market_source_capture_enabled=False,
        ))
        rows = []
        done = asyncio.Event()

        async def collect(event):
            data = event.data
            rows.append({k: data[k] for k in ("open", "high", "low", "close", "volume", "finality") if k in data})
            if len(rows) >= step["count"]:
                done.set()

        try:
            descriptor = StreamDescriptor(step["symbol"], StreamType.KLINE,
                                          interval=step["interval"], exchange=step["exchange"])
            pipeline = await ingress.add_stream(descriptor)
            pipeline.delivery.on_market_event(collect)
            await self.connected.wait()
            require(self.peer is not None, "WSS_MOCK_MISS")
            for frame in step["frames"]:
                self.peer.frames.put_nowait(wire(frame).decode())
            await done.wait()
        finally:
            await ingress.stop()
            if self.peer:
                self.sends += self.peer.sends
            self.peer = self.target = None
        require(len(rows) == step["count"], "STREAM_COUNT")
        return {"events": rows}


async def read(host, step):
    entry = next((item for item in await host.catalog() if item["id"] == step["id"]), None)
    if entry is None:
        raise ExtensionError("INVALID_TARGET")
    target = {k: entry[k] for k in ("id", "pluginId", "instanceId", "credentialRevision")}
    return (await host.query({**target, "mode": "live", **step["input"]}))["result"]


async def exercise(runtime, plan, doc, clock, mocks, context):
    owner = runtime.providers.extensions
    exchanges = {item.configuration["exchange"] for item in plan.contributions
                 if item.kind == "market-data-provider/2" and "network.wss/1" in plan.permissions}
    trace = context["trace"]
    for index, step in enumerate(doc["steps"]):
        context.update(stage="step", step=index, op=step["op"])
        start = time.monotonic()
        result = error = None
        try:
            async with asyncio.timeout(12):
                if step["op"] == "advance":
                    clock.advance(step["ms"])
                    result = {"nowMs": clock.now_ms()}
                elif step["op"] == "read":
                    result = await read(owner, step)
                else:
                    result = await mocks.stream(step, exchanges)
        except ExtensionError as exc:
            error = str(exc)
        except TimeoutError:
            error = "TIMEOUT"
        if mocks.miss:
            raise LabError(mocks.miss)
        measured = check(step, result, error)
        trace.append({"step": index, "op": step["op"], "nowMs": clock.now_ms(),
                      "elapsedMs": round((time.monotonic() - start) * 1000, 2),
                      "http": mocks.http_count, "sockets": mocks.sockets, "sends": mocks.sends, **measured})
    require(not mocks.responses, "UNUSED_HTTP_FIXTURE")
    require(not owner._running and not owner._reads and not runtime.capabilities.market.links, "RESOURCE_LEAK")


async def run(root, package, expected, context):
    doc = scenario(sys.stdin.buffer.read(512 * 1024 + 1))
    clock = DataClock(doc["nowMs"])
    context["stage"] = "verify"
    store_path = root / "store"
    store = PackageStore(store_path, local_publishers=LocalPublishers(store_path, vault=MemoryVault()))
    staged, _ = store.stage_restoring(package, for_review=True)
    require(staged.sha256 == expected and staged.publisher_id == "lab.author", "CANDIDATE_CHANGED")
    from scripts.plugin_lab import validate_candidate
    validate_candidate(staged.manifest)
    context["stage"] = "syntax"
    with zipfile.ZipFile(package) as archive:
        for entry in staged.manifest.entries:
            if entry.runtime != "python-module":
                continue
            try:
                # No imports or evaluation. Diagnostics deliberately omit the
                # source line, which could contain a literal token.
                compile(archive.read(entry.path), "<entry>", "exec", dont_inherit=True)
            except SyntaxError as exc:
                raise LabError("SYNTAX_ERROR", entry=entry.id, line=exc.lineno, column=exc.offset) from None
    review = store.review(staged.sha256)
    context["stage"] = "activate"
    store.activate(staged.sha256, expected_revision=review["registryRevision"],
                   acknowledgement=grants.acknowledgement(staged.manifest, staged.sha256),
                   local_decision=review["localReview"]["decision"], fingerprint=staged.signer_id)
    mock_vault = MemoryVault()
    keys = credentials.DataSourceCredentials(root / "sources", vault_factory=lambda path: mock_vault,
                                             environment=lambda key: "", platform_supported=True)
    keys.load()
    credentials.activate(keys)
    runtime = UnifiedRuntime(SimpleNamespace(state=SimpleNamespace()), store, series_clock=clock)
    mocks = Fixtures(doc.get("http", ()))
    mocks.install(runtime)
    try:
        context["stage"] = "startup"
        await runtime.start()
        require(not runtime.errors and bool(runtime.running), "ISOLATED_START_FAILED")
        if doc.get("mockCredentials"):
            for source in plugin_sources(staged.manifest.id):
                for field in source.fields:
                    keys.save(source.id, field.id, "SYNTHETIC_LAB_PLACEHOLDER")
        await exercise(runtime, staged.manifest, doc, clock, mocks, context)
        context.update(stage="shutdown")
    finally:
        try:
            await runtime.stop()
        finally:
            credentials.activate(None)
            if sys.platform == "win32":
                # The CLI created this one-time signing identity and artifact.
                # Never operate on an installed user's plugin profile.
                profile = sandbox_profile_name(staged.manifest.id, staged.sha256,
                                               int(staged.manifest.version.split(".")[0]))
                await asyncio.to_thread(delete_appcontainer_profile, profile)
    require(not runtime.running, "RESOURCE_LEAK")


def main():
    context = {"stage": "setup", "trace": []}
    try:
        root = Path.cwd()
        from app.exchanges.registry import offline_exchange_registry
        with offline_exchange_registry():
            asyncio.run(run(root, Path(sys.argv[1]), sys.argv[2], context))
        return {"status": "passed", "trace": context["trace"]}
    except LabError as exc:
        return {"status": "failed", **context, "error": exc.code, **exc.details}
    except Exception as exc:
        # Never serialize untrusted exception messages, URLs or local paths.
        return {"status": "failed", **context, "error": type(exc).__name__}


if __name__ == "__main__":
    print(wire(main()).decode(), flush=True)
