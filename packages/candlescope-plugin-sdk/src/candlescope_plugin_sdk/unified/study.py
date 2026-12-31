"""Python authoring surface for unified series and indicator sidecars."""
from __future__ import annotations

import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from ..platform_v2.integration import HOST_HTTP_REQUEST_METHOD, HostHttpRequest, HostHttpResponse
from ..platform_v2.models import (
    BackendEntrypoint, Contribution, HostCallRequest, PermissionRequest, PermissionSet,
    PluginIdentity, PluginManifest, descriptor_from_manifest,
)
from ..platform_v2.rpc import RpcFailure
from ..platform_v2.runtime import BasePlatformPlugin, HostCallInvocation
from .manifest import INDICATOR, SERIES_PROVIDER, Manifest
from .platform import serve_unified_platform_plugin


@dataclass(frozen=True)
class HttpSeries:
    """The gateway injects the named key. parse receives a successful body only."""

    url: str
    parse: Callable[[bytes], list[dict]]
    credentials: tuple[str, ...] = ()


class StudyPlugin(BasePlatformPlugin):
    """Implement read() and/or compute(). Only manifest.json travels with the package."""

    def __init__(self, entry_id: str, *, publisher: str, license: str,
                 manifest_path: Path = Path("manifest.json")):
        package = Manifest.from_json(manifest_path.read_bytes())
        self.entry_id = entry_id
        self._network = None
        self._pending = {}
        # Adapt the existing dispatcher descriptor in memory. No second
        # manifest, install path, handshake or activation.
        self._manifest = PluginManifest(
            plugin=PluginIdentity(package.id, package.name, package.version, publisher, license, "unified/2"),
            backend_entrypoints=(BackendEntrypoint(
                entry_id, "study", "service", ("onMarketSubscription",)
            ),),
            contributions=tuple(
                Contribution(item.id, item.kind, item.configuration["title"], entry_id)
                for item in package.contributions if item.entry_id == entry_id
                and item.kind in (SERIES_PROVIDER, INDICATOR)
            ),
            permissions=PermissionSet(required=tuple(
                PermissionRequest(name.split("/")[0], package.permission_scope(name) or {})
                for name in package.permissions if name in ("network.connect/1", "secrets.use/1")
            )),
            probes=(),
        )

    def read(self, source: str, asset: str) -> list[dict] | HttpSeries:
        raise NotImplementedError

    def compute(self, indicator: str, close: list[float], params: dict[str, int]) -> list[float | None]:
        raise NotImplementedError

    def serve(self) -> int:
        return serve_unified_platform_plugin(self)

    def manifest(self):
        return self._manifest

    def describe(self):
        return descriptor_from_manifest(self._manifest, entrypoint_id=self.entry_id)

    def activate(self, request):
        handles = {item.permission_id: item.handle for item in request.capabilities}
        self._network = handles.get("network.connect")

    def deactivate(self, reason):
        self._pending.clear()
        self._network = None

    def cancel(self, token):
        self._pending.pop(token, None)

    def invoke(self, request):
        data = request.input
        if data["operation"] == "indicator.compute":
            return {"values": self.compute(request.contribution_id, data["close"], data["params"])}
        if data["operation"] != "series.read":
            return {"error": "INVALID_DATA"}
        result = self.read(request.contribution_id, data["asset"])
        if not isinstance(result, HttpSeries):
            return {"observations": result}
        if self._network is None:
            return {"error": "SERVICE_UNAVAILABLE"}
        call = HostCallRequest(
            self._network, HOST_HTTP_REQUEST_METHOD,
            HostHttpRequest("GET", result.url, {"accept": "application/json"},
                            credentials=result.credentials).to_host_params(),
            request.request_context,
        )
        token = uuid.uuid4().hex
        self._pending[token] = result.parse
        return HostCallInvocation(token=token, call=call)

    def complete_host_call(self, token, response):
        parse = self._pending.pop(token)
        if isinstance(response, RpcFailure):
            return {"error": "CREDENTIAL_MISSING" if response.error.code == "PLUGIN_CREDENTIAL_MISSING"
                    else "SERVICE_UNAVAILABLE"}
        reply = HostHttpResponse.from_wire(response.result)
        if reply.status != 200:
            return {"error": {401: "AUTH_REFUSED", 403: "AUTH_REFUSED", 404: "NO_COVERAGE",
                              422: "NO_COVERAGE", 429: "RATE_LIMITED"}.get(reply.status, "SERVICE_UNAVAILABLE")}
        try:
            return {"observations": parse(reply.body)}
        except (ValueError, KeyError, TypeError, OverflowError):
            return {"error": "INVALID_DATA"}
