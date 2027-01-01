"""WSS handles tied to one supervised provider stream, never a free-running socket."""
from __future__ import annotations

import asyncio
import ipaddress
import secrets
import time
from collections import deque
from contextvars import ContextVar
from urllib.parse import urlsplit

from candlescope_plugin_sdk.unified.wss import WSS_CAPABILITY

from app.plugins.security.capabilities import CapabilityMethodPolicy
from app.plugins.security.errors import PlatformSecurityError, security_error

from .network import _target, resolve_public_addresses


# Only the provider session creates a window. A sidecar cannot supply this
# association (even if it reuses providerStreamId after reconnecting).
_current = ContextVar("plugin_market_stream", default=None)


def fail(code):
    raise security_error(code, "market feed unavailable", details={"resync": True})


def endpoint(url, scope):
    if (not isinstance(url, str) or not url.startswith("wss://") or not url.isascii()
            or "#" in url or "\\" in url or "\x7f" in url):
        fail("WSS_TARGET_DENIED")
    target = _target("https" + url[3:])
    if (target.host not in scope["domains"] or target.port not in scope["ports"]
            or urlsplit(url).netloc not in (target.host, f"{target.host}:{target.port}")):
        fail("WSS_TARGET_DENIED")
    return target


async def connect_pinned(target, address, limit, *, tls=True):
    from websockets.asyncio.client import connect

    class Direct(connect):
        def process_redirect(self, exc):
            # Never forward this grant to a Location in a handshake.
            return exc

    return await Direct(
        "wss" + target.url[5:], host=address, port=target.port, server_hostname=target.host,
        ssl=tls, proxy=None, compression=None, max_size=limit, max_queue=2, open_timeout=6,
        close_timeout=1, ping_interval=20, ping_timeout=15,
    )


class StreamWindow:
    """Lifecycle owned by ProviderStreamSession, including failed opens and abandon."""

    def __init__(self):
        self.link = None
        self.closed = False

    async def invoke(self, call, payload):
        token = _current.set((self, payload["operation"]))
        try:
            try:
                data = await call(payload)
            except Exception:
                if self.link and self.link.failure and payload["operation"] != "stream.close":
                    raise RuntimeError(self.link.failure) from None
                raise
            if self.link and payload["operation"] == "stream.poll" and self.link.failure:
                # A plugin cannot turn a broken delta sequence into an empty poll.
                raise RuntimeError(self.link.failure)
            return data
        finally:
            _current.reset(token)

    def release(self):
        self.closed = True
        if self.link:
            self.link.drop("WSS_CLOSED")


class _Link:
    def __init__(self, owner, lease):
        self.owner = owner
        self.lease = lease
        self.handle = secrets.token_hex(16)
        self.socket = self.reader = self.failure = None
        self.pending = deque()
        self.changed = asyncio.Event()

    def drop(self, reason):
        if self.failure:
            return
        self.failure = reason
        self.pending.clear()
        self.changed.set()
        self.owner.links.pop(self.handle, None)
        if self.reader and self.reader is not asyncio.current_task():
            self.reader.cancel()
        if self.socket is not None:
            # Shutdown must work even if the peer withholds a closing handshake.
            self.socket.transport.abort()

    async def pump(self):
        scope = self.lease.scope
        try:
            async for data in self.socket:
                if not isinstance(data, str) or len(data.encode()) > scope["maxMessageBytes"]:
                    self.drop("WSS_INVALID_MESSAGE")
                    return
                if len(self.pending) >= scope["queueSize"]:
                    self.drop("WSS_OVERFLOW")
                    return
                self.pending.append(data)
                self.changed.set()
        except asyncio.CancelledError:
            raise
        except Exception:
            # Do not expose peer-controlled URLs, payloads or close reasons.
            self.drop("WSS_DISCONNECTED")
        finally:
            self.drop("WSS_DISCONNECTED")

    async def read(self, limit, wait):
        if not self.pending and wait:
            self.changed.clear()
            try:
                async with asyncio.timeout(wait / 1000):
                    await self.changed.wait()
            except TimeoutError:
                pass
        if self.failure:
            fail(self.failure)
        # Allow for JSON escaping in the broker's 256 KiB response budget.
        size, batch = 0, []
        while self.pending and len(batch) < limit:
            size += len(self.pending[0].encode())
            if size > 32 * 1024:
                break
            batch.append(self.pending.popleft())
        return {"messages": batch}


class MarketGateway:
    def __init__(self, *, resolver=None, connect=connect_pinned, clock=time.monotonic, audit=None):
        self.resolver = resolver or resolve_public_addresses
        self.connect = connect
        self.clock = clock
        self.audit = audit
        self.links: dict[str, _Link] = {}
        self.calls = {}
        self.recent = {}

    def policies(self, period):
        for operation in ("open", "send", "read", "close"):
            yield CapabilityMethodPolicy(
                "network.wss." + operation, WSS_CAPABILITY, handler_with_lease=self.dispatch,
                max_calls_per_minute=10_000, max_calls_per_activation=period,
            )

    def begin(self, context, active):
        stream = _current.get()
        if stream:
            self.calls[context] = (*stream, active)

    def finish(self, context):
        self.calls.pop(context, None)

    def revoke(self, leases):
        ids = {item.handle_fingerprint for item in leases}
        for link in list(self.links.values()):
            if link.lease.handle_fingerprint in ids:
                link.drop("WSS_REVOKED")

    def end(self, instance):
        for link in list(self.links.values()):
            if link.lease.instance_id == instance:
                link.drop("WSS_REVOKED")

    def close(self):
        for link in list(self.links.values()):
            link.drop("WSS_REVOKED")
        self.calls.clear()
        self.recent.clear()

    def _charge(self, lease, key):
        now = self.clock()
        for bucket, times in list(self.recent.items()):
            if not times or times[-1] <= now - 60:
                del self.recent[bucket]
        bucket = lease.plugin_id, key
        times = self.recent.setdefault(bucket, deque())
        while times and times[0] <= now - 60:
            times.popleft()
        if len(times) >= lease.scope[key]:
            fail("WSS_RATE_LIMIT")
        times.append(now)

    async def dispatch(self, call, lease):
        context, params = call.request_context, call.params
        bound = self.calls.get(context)
        if not bound or context.contribution_id != lease.scope["contribution"]:
            fail("WSS_STREAM_REQUIRED")
        window, phase, active = bound
        op = call.method.rsplit(".", 1)[-1]
        fields = {"open": {"url"}, "send": {"connection", "message"},
                  "read": {"connection", "limit", "waitMs"}, "close": {"connection"}}
        if op not in fields or set(params) != fields[op] or window.closed:
            fail("WSS_INVALID_REQUEST")
        link = window.link
        if op == "open":
            if link or phase != "stream.open":
                fail("WSS_STREAM_REQUIRED")
            return await self._open(lease, params["url"], window, active, context)
        if (not link or link.lease.handle_fingerprint != lease.handle_fingerprint
                or link.handle != params["connection"]):
            fail("WSS_HANDLE_INVALID")
        if op == "close":
            link.drop("WSS_CLOSED")
            return {"closed": True}
        if link.failure:
            fail(link.failure)
        if phase == "stream.close" or link.socket is None:
            fail("WSS_STREAM_REQUIRED")
        if op == "send":
            data = params["message"]
            if not isinstance(data, str) or not 1 <= len(data.encode()) <= lease.scope["maxMessageBytes"]:
                fail("WSS_INVALID_MESSAGE")
            self._charge(lease, "sendsPerMinute")
            try:
                async with asyncio.timeout(3):
                    await link.socket.send(data)
            except asyncio.CancelledError:
                link.drop("WSS_CANCELLED")
                raise
            except Exception:
                link.drop("WSS_DISCONNECTED")
                fail("WSS_DISCONNECTED")
            return {"sent": True}
        limit, wait = params["limit"], params["waitMs"]
        if phase != "stream.poll" or type(limit) is not int or type(wait) is not int or not (
            1 <= limit <= 64 and 0 <= wait <= 5000
        ):
            fail("WSS_INVALID_REQUEST")
        return await link.read(limit, wait)

    async def _open(self, lease, url, window, active, context):
        target = endpoint(url, lease.scope)
        count = sum(item.lease.plugin_id == lease.plugin_id for item in self.links.values())
        if count >= lease.scope["maxConnections"] or len(self.links) >= 32:
            fail("WSS_CAPACITY")
        self._charge(lease, "opensPerMinute")
        link = window.link = _Link(self, lease)
        self.links[link.handle] = link
        try:
            async with asyncio.timeout(8):
                answers = await asyncio.to_thread(self.resolver, target.host, target.port)
                if not answers:
                    fail("WSS_DNS_EMPTY")
                addresses = [ipaddress.ip_address(addr) for addr in answers]
                if any(not a.is_global or a.is_multicast or a.is_unspecified for a in addresses):
                    fail("PLUGIN_NETWORK_PRIVATE_ADDRESS_DENIED")
                if not await active() or link.failure:
                    fail("WSS_REVOKED")
                if self.audit:
                    self.audit.append(category="network", action="network.wss.open", outcome="allowed",
                                      trace_id=context.trace_id, plugin_id=lease.plugin_id,
                                      data={"domain": target.host, "port": target.port,
                                            "contributionId": context.contribution_id})
                link.socket = await self.connect(target, str(addresses[0]), lease.scope["maxMessageBytes"])
                if link.failure:
                    link.socket.transport.abort()
                    fail("WSS_REVOKED")
                if not await active() or link.failure:
                    fail("WSS_REVOKED")
                link.reader = asyncio.create_task(link.pump(), name="plugin-market-feed")
                return {"connection": link.handle}
        except PlatformSecurityError as exc:
            link.drop(exc.code)
            raise
        except asyncio.CancelledError:
            link.drop("WSS_CANCELLED")
            raise
        except Exception:
            link.drop("WSS_CONNECT_FAILED")
            raise security_error("WSS_CONNECT_FAILED", "market connection failed") from None
