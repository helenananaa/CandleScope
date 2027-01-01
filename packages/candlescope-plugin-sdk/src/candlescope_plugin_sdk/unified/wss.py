"""Public, text-only market feeds through the supervised provider stream."""
from __future__ import annotations

import re
from dataclasses import dataclass

from ..platform_v2.models import HostCallRequest, RequestContext
from .manifest import ManifestError

WSS_PERMISSION = "network.wss/1"
WSS_CAPABILITY = "network.wss"
_LIMITS = {
    "maxConnections": 8, "maxMessageBytes": 16384, "queueSize": 64,
    "opensPerMinute": 60, "sendsPerMinute": 600,
}
_DNS = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{0,61}[a-z0-9]")


def validate_wss(scope, contributions, entries, trust):
    if not isinstance(scope, dict) or set(scope) != {"domains", "ports", "contribution", *_LIMITS}:
        raise ManifestError("network.wss/1 needs an explicit market feed scope")
    provider = next((c for c in contributions if c.id == scope["contribution"]
                     and c.kind == "market-data-provider/2"), None)
    if (trust != "restricted" or not provider
            or not any(e.id == provider.entry_id and e.kind == "sidecar" for e in entries)
            or not any(isinstance(ch, dict) and ch.get("realtime") is True for ch in
                       (provider.configuration.get("channels") if isinstance(provider.configuration.get("channels"), list) else ()))):
        raise ManifestError("network.wss/1 is restricted to a realtime market provider")
    domains, ports = scope["domains"], scope["ports"]
    if (not isinstance(domains, list) or not 1 <= len(domains) <= 16
            or not all(isinstance(d, str) and len(d) <= 253 and _DNS.fullmatch(d) for d in domains)
            or len(set(domains)) != len(domains)):
        raise ManifestError("network.wss/1 requires exact lowercase DNS names")
    if (not isinstance(ports, list) or not 1 <= len(ports) <= 8
            or not all(type(p) is int and 1 <= p <= 65535 for p in ports) or len(set(ports)) != len(ports)):
        raise ManifestError("invalid network.wss/1 ports")
    for key, maximum in _LIMITS.items():
        if type(scope[key]) is not int or not 1 <= scope[key] <= maximum:
            raise ManifestError(f"invalid network.wss/1 {key}")


@dataclass(frozen=True)
class MarketSocket:
    """Construct host calls. The handle has authority only during its own stream."""

    capability: str
    context: RequestContext

    def _request(self, name, **params):
        return HostCallRequest(self.capability, "network.wss." + name, params, self.context)

    def open(self, url: str):
        return self._request("open", url=url)

    def send(self, connection: str, message: str):
        return self._request("send", connection=connection, message=message)

    def read(self, connection: str, *, limit: int = 1, wait_ms: int = 0):
        return self._request("read", connection=connection, limit=limit, waitMs=wait_ms)

    def close(self, connection: str):
        return self._request("close", connection=connection)
