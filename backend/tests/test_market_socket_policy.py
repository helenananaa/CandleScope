"""WSS admission, resource limits, cancellation and a real TLS handshake."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace

import pytest
from candlescope_plugin_sdk.platform_v2.models import RequestContext
from candlescope_plugin_sdk.unified.manifest import Manifest, ManifestError
from candlescope_plugin_sdk.unified.wss import MarketSocket
from app.plugins.capabilities.gateway.market_socket import MarketGateway, StreamWindow, connect_pinned, endpoint
from app.plugins.security.errors import PlatformSecurityError
from tests.test_market_socket import EXAMPLES, Peer

URL = "wss://feed.example.com/v1/public"
MANIFEST = EXAMPLES / "live-feed" / "manifest.json"


def settings():
    return json.loads(MANIFEST.read_bytes())["permissions"][0]["scope"]


@pytest.mark.parametrize("change", [
    {"domains": ["*.example.com"]}, {"domains": ["127.0.0.1"]}, {"ports": [True]}, {"ports": [0]},
    {"maxMessageBytes": 0}, {"queueSize": 65}, {"maxConnections": 100}, {"sendsPerMinute": -1},
    {"contribution": "symbols"}, {"credentials": ["other"]}, {"opensPerMinute": 61},
])
def test_exact_scope(change):
    raw = json.loads(MANIFEST.read_bytes())
    raw["permissions"][0]["scope"].update(change)
    with pytest.raises(ManifestError):
        Manifest.from_wire(raw)


@pytest.mark.parametrize("url", [
    "ws://feed.example.com", "https://feed.example.com", "wss://feed.example.com:0",
    "wss://feed.example.com:444", "wss://feed.example.com@other.example.com",
    "wss://other.feed.example.com", "wss://feed.example.com/#fragment", "wss://127.0.0.1",
])
def test_exact_targets(url):
    with pytest.raises(PlatformSecurityError):
        endpoint(url, settings())


class Rig:
    def __init__(self):
        self.time = 0
        self.allowed = True
        self.addresses = ("1.1.1.1",)
        self.peer = Peer()
        self.calls = 0
        self.service = MarketGateway(resolver=lambda *_: self.addresses, connect=self.connect, clock=lambda: self.time)
        self.lease = SimpleNamespace(scope=settings(), handle_fingerprint="first", instance_id="i", plugin_id="lab.feed")
        self.ctx = RequestContext("market-data", False, 1, "test")
        self.socket = MarketSocket("a", self.ctx)
        self.window = StreamWindow()

    async def connect(self, target, address, limit):
        self.calls += 1
        return self.peer

    async def active(self):
        return self.allowed

    async def run(self, call, phase="stream.poll"):
        async def invoke(_):
            self.service.begin(self.ctx, self.active)
            try:
                return await self.service.dispatch(call, self.lease)
            finally:
                self.service.finish(self.ctx)
        return await self.window.invoke(invoke, {"operation": phase})

    async def open(self):
        return (await self.run(self.socket.open(URL), "stream.open"))["connection"]


@pytest.mark.anyio
async def test_dns_recheck_quota_and_context():
    a = Rig()
    with pytest.raises(PlatformSecurityError):
        await a.service.dispatch(a.socket.open(URL), a.lease)
    a.addresses = ("1.1.1.1", "10.0.0.1")
    with pytest.raises(RuntimeError, match="PLUGIN_NETWORK_PRIVATE_ADDRESS_DENIED"):
        await a.open()
    assert not a.service.links and not a.calls
    a.window = StreamWindow()
    a.addresses = ("1.1.1.1",)
    a.allowed = False
    with pytest.raises(RuntimeError, match="WSS_REVOKED"):
        await a.open()
    assert not a.service.links and not a.calls
    a.allowed = True
    a.window = StreamWindow()
    a.lease.scope.update(maxConnections=1, sendsPerMinute=1)
    handle = await a.open()
    original = a.window
    a.window = StreamWindow()
    with pytest.raises(PlatformSecurityError):
        await a.open()
    with pytest.raises(PlatformSecurityError):
        await a.run(a.socket.read(handle))
    a.window = original
    try:
        assert await a.run(a.socket.read(handle, wait_ms=1)) == {"messages": []}
        await a.run(a.socket.send(handle, "{}"))
        with pytest.raises(PlatformSecurityError) as err:
            await a.run(a.socket.send(handle, "{}"))
        assert err.value.code == "WSS_RATE_LIMIT"
        a.time += 61
        await a.run(a.socket.send(handle, "{}"))
        with pytest.raises(PlatformSecurityError):
            await a.run(a.socket.send(handle, "x" * 8193))
        with pytest.raises(PlatformSecurityError):
            await a.run(a.socket.send(handle, "{}"), "stream.close")
        a.peer.received.put_nowait("one")
        a.peer.received.put_nowait("two")
        assert (await a.run(a.socket.read(handle, limit=2, wait_ms=100)))["messages"] == ["one", "two"]
        await a.run(a.socket.close(handle), "stream.close")
        assert a.peer.closed
    finally:
        original.release()


@pytest.mark.anyio
@pytest.mark.parametrize("reason", ["overflow", "oversized", "disconnect", "revoke", "abandon"])
async def test_lost_feed_invalidates_unread_frames_and_pending_readers(reason):
    a = Rig()
    a.lease.scope.update(queueSize=1)
    handle = await a.open()
    task = asyncio.create_task(a.run(a.socket.read(handle, wait_ms=5000)))
    await asyncio.sleep(0)
    if reason == "overflow":
        for frame in ("one", "two"):
            a.peer.received.put_nowait(frame)
    elif reason == "oversized":
        a.peer.received.put_nowait("x" * 8193)
    elif reason == "disconnect":
        a.peer.received.put_nowait(None)
    elif reason == "abandon":
        a.window.release()
    else:
        a.service.revoke((a.lease,))
    with pytest.raises(RuntimeError, match="WSS_"):
        await asyncio.wait_for(task, 1)
    assert not a.service.links and not a.service.calls and a.peer.closed
    assert not a.window.link.pending


@pytest.mark.anyio
async def test_cancel_unfinished_handshake_releases_slot():
    a = Rig()
    started = asyncio.Event()

    async def wait(*_):
        started.set()
        await asyncio.Event().wait()

    a.service.connect = wait
    task = asyncio.create_task(a.open())
    await asyncio.wait_for(started.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not a.service.links and not a.service.calls


@pytest.mark.anyio
async def test_real_tls_transport_keeps_authorized_hostname_and_refuses_redirect(tmp_path):
    # Only this transport test uses a local peer. The public DNS gate above
    # must reject loopback before the production dialer can be invoked.
    import ssl
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from websockets.asyncio.server import serve
    from websockets.exceptions import InvalidStatus

    key = ec.generate_private_key(ec.SECP256R1())
    host = "feed.example.com"
    subject = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, host)])
    now = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(minutes=2))
            .not_valid_after(now + timedelta(minutes=5)).add_extension(
                x509.SubjectAlternativeName([x509.DNSName(host)]), critical=False).sign(key, hashes.SHA256()))
    crt, pem = tmp_path / "cert.pem", tmp_path / "key.pem"
    crt.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    pem.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                      serialization.NoEncryption()))
    server_tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_tls.load_cert_chain(crt, pem)
    client = ssl.create_default_context(cafile=str(crt))
    seen = []

    async def echo(ws):
        await ws.send(await ws.recv())

    async def check(ws, request):
        seen.append((request.headers["Host"], request.path))
        if request.path == "/redirect":
            response = ws.respond(302, "redirect")
            response.headers["Location"] = f"wss://{host}:{port}/echo"
            return response

    async with serve(echo, "127.0.0.1", 0, ssl=server_tls, process_request=check) as server:
        port = server.sockets[0].getsockname()[1]

        async def dial(path):
            target = endpoint(f"wss://{host}:{port}/{path}", {**settings(), "ports": [port]})
            return await connect_pinned(target, "127.0.0.1", 1024, tls=client)

        ws = await dial("echo")
        try:
            await ws.send("sample")
            assert await ws.recv() == "sample"
        finally:
            await ws.close()
        with pytest.raises(InvalidStatus):
            await dial("redirect")
        assert seen == [(f"{host}:{port}", "/echo"), (f"{host}:{port}", "/redirect")]
