from __future__ import annotations

import asyncio
import base64
import json
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any

import pytest
from candlescope_plugin_sdk.platform_v2 import HostCallRequest, RequestContext

from app.plugins.capabilities.gateway.network import (
    ConnectionControl,
    HostHttpGateway,
    PinnedHttpRequest,
    PinnedHttpResponse,
)
from app.plugins.security.audit import AuditLog
from app.plugins.security.capabilities import CapabilityLease
from app.plugins.security.errors import PlatformSecurityError


PLUGIN_ID = "candlescope.integration-gateway"
PUBLIC_IP = "93.184.216.34"


def _lease(
    permission_id: str,
    scope: dict[str, Any],
    *,
    plugin_id: str = PLUGIN_ID,
    fingerprint: str | None = None,
) -> CapabilityLease:
    return CapabilityLease(
        fingerprint or f"lease-{permission_id}-{plugin_id}",
        plugin_id,
        "main",
        f"instance-{plugin_id}",
        1,
        permission_id,
        scope,
        (),
        1,
        "sha256:" + "1" * 64,
        "manifest:candlescope",
        1,
        1.0,
        10_000.0,
    )


def _call(
    method: str,
    params: dict[str, Any],
    *,
    contribution_id: str,
    trace_id: str,
) -> HostCallRequest:
    return HostCallRequest(
        "capability-handle",
        method,
        params,
        RequestContext(contribution_id, True, 1, trace_id),
    )


def _network_scope(**overrides: Any) -> dict[str, Any]:
    return {
        "schemes": ["https"],
        "domains": ["example.com"],
        "ports": [443],
        "methods": ["GET"],
        "maxRequestBytes": 0,
        "maxResponseBytes": 1024,
        "maxRedirects": 1,
        "maxConcurrent": 2,
        "ratePerMinute": 30,
        **overrides,
    }


def _network_call(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    trace_id: str = "network-trace",
) -> HostCallRequest:
    return _call(
        "network.http.request",
        {
            "method": "GET",
            "url": url,
            "headers": headers or {"accept": "text/plain"},
            "bodyBase64": "",
        },
        contribution_id="fetch-public",
        trace_id=trace_id,
    )


class _RecordingTransport:
    def __init__(self, responses: list[PinnedHttpResponse]) -> None:
        self.responses = deque(responses)
        self.requests: list[tuple[PinnedHttpRequest, str]] = []

    def request(
        self,
        request: PinnedHttpRequest,
        *,
        resolved_ip: str,
        timeout_seconds: float,
        max_response_bytes: int,
        control: ConnectionControl,
    ) -> PinnedHttpResponse:
        del timeout_seconds, control
        self.requests.append((request, resolved_ip))
        response = self.responses.popleft()
        if len(response.body) > max_response_bytes:
            raise AssertionError("test transport response exceeds the Host limit")
        return response


def _audit_bytes(audit: AuditLog) -> bytes:
    return b"".join(path.read_bytes() for path in audit.directory.glob("*.json"))


@pytest.mark.anyio
async def test_network_gateway_pins_public_dns_filters_output_and_redacts_audit(
    tmp_path: Path,
) -> None:
    secret_query = "do-not-log-query"
    secret_body = b"do-not-log-response"
    audit = AuditLog(tmp_path / "audit" / "events")
    transport = _RecordingTransport(
        [
            PinnedHttpResponse(
                200,
                (
                    ("content-type", "text/plain"),
                    ("set-cookie", "do-not-return-cookie"),
                ),
                secret_body,
            )
        ]
    )
    gateway = HostHttpGateway(
        audit,
        resolver=lambda host, port: (PUBLIC_IP,),
        transport=transport,
    )
    result = await gateway.request(
        _network_call(f"https://example.com/private?token={secret_query}"),
        _lease("network.connect", _network_scope()),
    )

    assert result == {
        "status": 200,
        "headers": {"content-type": "text/plain"},
        "bodyBase64": base64.b64encode(secret_body).decode("ascii"),
        "redirects": 0,
    }
    request, resolved_ip = transport.requests[0]
    assert resolved_ip == PUBLIC_IP
    assert request.host == "example.com"
    assert request.target.endswith(secret_query)
    audit_bytes = _audit_bytes(audit)
    assert secret_query.encode() not in audit_bytes
    assert secret_body not in audit_bytes
    assert b"set-cookie" not in audit_bytes
    event = audit.read_all()[-1]
    assert event.data == {
        "durationMicros": event.data["durationMicros"],
        "method": "GET",
        "origin": "https://example.com:443",
        "redirects": 0,
        "requestBytes": 0,
        "responseBytes": len(secret_body),
        "status": 200,
    }


@pytest.mark.anyio
async def test_network_gateway_denies_bare_private_mixed_and_redirected_targets(
    tmp_path: Path,
) -> None:
    audit = AuditLog(tmp_path / "audit" / "events")
    transport = _RecordingTransport([])
    lease = _lease("network.connect", _network_scope())

    gateway = HostHttpGateway(
        audit,
        resolver=lambda host, port: ("127.0.0.1",),
        transport=transport,
    )
    with pytest.raises(PlatformSecurityError) as private:
        await gateway.request(_network_call("https://example.com/private"), lease)
    assert private.value.code == "PLUGIN_NETWORK_PRIVATE_ADDRESS_DENIED"

    mixed = HostHttpGateway(
        audit,
        resolver=lambda host, port: (PUBLIC_IP, "169.254.169.254"),
        transport=transport,
    )
    with pytest.raises(PlatformSecurityError) as rebinding:
        await mixed.request(_network_call("https://example.com/rebinding"), lease)
    assert rebinding.value.code == "PLUGIN_NETWORK_PRIVATE_ADDRESS_DENIED"

    with pytest.raises(PlatformSecurityError) as bare:
        await gateway.request(_network_call("https://127.0.0.1/metadata"), lease)
    assert bare.value.code == "PLUGIN_NETWORK_BARE_IP_DENIED"

    redirect_transport = _RecordingTransport(
        [
            PinnedHttpResponse(
                302,
                (("location", "https://other.example/secret"),),
                b"",
            )
        ]
    )
    redirect = HostHttpGateway(
        audit,
        resolver=lambda host, port: (PUBLIC_IP,),
        transport=redirect_transport,
    )
    with pytest.raises(PlatformSecurityError) as escaped:
        await redirect.request(_network_call("https://example.com/start"), lease)
    assert escaped.value.code == "PLUGIN_NETWORK_SCOPE_DENIED"
    assert len(redirect_transport.requests) == 1


class _BlockingTransport:
    def __init__(self) -> None:
        self.started = threading.Event()

    def request(
        self,
        request: PinnedHttpRequest,
        *,
        resolved_ip: str,
        timeout_seconds: float,
        max_response_bytes: int,
        control: ConnectionControl,
    ) -> PinnedHttpResponse:
        del request, resolved_ip, timeout_seconds, max_response_bytes
        self.started.set()
        while not control.cancelled:
            time.sleep(0.005)
        raise OSError("cancelled by test revocation")


class _BlockingResolver:
    def __init__(self) -> None:
        self.started = threading.Event()
        self.release = threading.Event()

    def __call__(self, host: str, port: int) -> tuple[str, ...]:
        del host, port
        self.started.set()
        self.release.wait(2.0)
        return (PUBLIC_IP,)


@pytest.mark.anyio
async def test_network_revocation_closes_an_inflight_transport(tmp_path: Path) -> None:
    audit = AuditLog(tmp_path / "audit" / "events")
    transport = _BlockingTransport()
    gateway = HostHttpGateway(
        audit,
        resolver=lambda host, port: (PUBLIC_IP,),
        transport=transport,
    )
    lease = _lease("network.connect", _network_scope())
    task = asyncio.create_task(
        gateway.request(_network_call("https://example.com/slow"), lease)
    )
    assert await asyncio.to_thread(transport.started.wait, 2.0)
    gateway.revoke_leases((lease,), "permission-revoked")
    with pytest.raises(PlatformSecurityError) as revoked:
        await asyncio.wait_for(task, timeout=2.0)
    assert revoked.value.code == "PLUGIN_NETWORK_REVOKED"
    assert audit.read_all()[-1].outcome == "denied"

    resolver = _BlockingResolver()
    dns_gateway = HostHttpGateway(
        audit,
        resolver=resolver,
        transport=_RecordingTransport(
            [PinnedHttpResponse(200, (("content-type", "text/plain"),), b"late")]
        ),
    )
    dns_lease = _lease(
        "network.connect",
        _network_scope(),
        fingerprint="lease-network-blocked-dns",
    )
    dns_task = asyncio.create_task(
        dns_gateway.request(_network_call("https://example.com/dns"), dns_lease)
    )
    assert await asyncio.to_thread(resolver.started.wait, 2.0)
    dns_gateway.revoke_leases((dns_lease,), "permission-revoked")
    try:
        with pytest.raises(PlatformSecurityError) as dns_revoked:
            await asyncio.wait_for(dns_task, timeout=2.0)
        assert dns_revoked.value.code == "PLUGIN_NETWORK_REVOKED"
    finally:
        resolver.release.set()
