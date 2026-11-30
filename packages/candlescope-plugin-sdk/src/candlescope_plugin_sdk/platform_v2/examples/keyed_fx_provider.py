"""Reference contract v2 provider whose history comes from a keyed HTTPS API.

It serves the same FX market as ``mock_fx_provider``, but each history page is
one request to ``https://fx.example.com/v1/bars``. The request names the
declared ``apiKey`` credential; the Host adds the user's saved key as the
``x-api-key`` header, so the plugin never holds it (ADR-DATA-002 D6b). A test
transport stands in for the vendor.

The vendor answers ``{"bars": [{"t": <open ms>, "o": .., "h": .., "l": ..,
"c": .., "v": ..}, ...]}``, oldest first, and stops at ``limit`` bars.
"""

from __future__ import annotations

import json
import uuid
from importlib.resources import files
from typing import Any
from urllib.parse import urlencode

from ..errors import PlatformContractError
from ..integration import HOST_HTTP_REQUEST_METHOD, HostHttpRequest, HostHttpResponse
from ..json_codec import loads_strict
from ..models import ActivationRequest, HostCallRequest, InvokeRequest, PluginManifest
from ..provider import (
    PROVIDER_HISTORY_PAGE_V1,
    ProviderHistoryRequest,
    ProviderSymbolsRequest,
    parse_provider_operation,
)
from ..rpc import RpcFailure, RpcSuccess
from ..runtime import HostCallInvocation, InvocationOutcome
from ..server import serve_platform_plugin
from .mock_exchange_provider import _QUALITY, _interval_ms
from .mock_fx_provider import MockFxProviderPlugin


VENDOR_BARS_URL = "https://fx.example.com/v1/bars"
_EXCHANGE = "keyed-fx"


def keyed_fx_provider_manifest() -> PluginManifest:
    resource = files(__package__).joinpath("keyed-fx-provider.manifest.json")
    return PluginManifest.from_wire(loads_strict(resource.read_bytes()))


class KeyedFxProviderPlugin(MockFxProviderPlugin):
    def __init__(self) -> None:
        super().__init__()
        self._manifest = keyed_fx_provider_manifest()
        self._network: str | None = None
        self._pending: dict[str, ProviderHistoryRequest] = {}

    def activate(self, request: ActivationRequest) -> None:
        super().activate(request)
        handles = {item.permission_id: item.handle for item in request.capabilities}
        self._network = handles.get("network.connect")
        self._pending.clear()

    def deactivate(self, reason: str) -> None:
        super().deactivate(reason)
        self._pending.clear()

    def cancel(self, token: str) -> None:
        self._pending.pop(token, None)

    def health_check(self) -> dict[str, Any]:
        return {"status": "ready", "provider": _EXCHANGE, "pendingHistory": len(self._pending)}

    @staticmethod
    def _symbols(request: ProviderSymbolsRequest) -> dict[str, Any]:
        page = MockFxProviderPlugin._symbols(request)
        page["exchange"] = _EXCHANGE
        for row in page["symbols"]:
            row["exchange"] = _EXCHANGE
        return page

    def invoke(self, request: InvokeRequest) -> InvocationOutcome:
        operation = parse_provider_operation(request.input)
        if request.contribution_id == "symbols" and isinstance(operation, ProviderSymbolsRequest):
            return self._symbols(operation)
        if request.contribution_id != "market-data" or not isinstance(
            operation, ProviderHistoryRequest
        ):
            raise PlatformContractError(
                "INVALID_CONTRACT", "keyed provider serves symbols and history only"
            )
        if self._network is None:
            raise PlatformContractError("INVALID_CONTRACT", "network.connect is unavailable")
        query = {
            "symbol": operation.descriptor.symbol,
            "interval": operation.descriptor.interval,
            "limit": operation.limit,
            **({"start": operation.start_ms} if operation.start_ms is not None else {}),
            **({"end": operation.end_ms} if operation.end_ms is not None else {}),
        }
        token = f"history-{uuid.uuid4().hex}"
        self._pending[token] = operation
        return HostCallInvocation(
            token=token,
            call=HostCallRequest(
                self._network,
                HOST_HTTP_REQUEST_METHOD,
                HostHttpRequest(
                    "GET",
                    f"{VENDOR_BARS_URL}?{urlencode(query)}",
                    {"accept": "application/json"},
                    credentials=("apiKey",),
                ).to_host_params(),
                request.request_context,
            ),
        )

    def complete_host_call(
        self, token: str, response: RpcSuccess | RpcFailure
    ) -> dict[str, Any]:
        operation = self._pending.pop(token, None)
        if operation is None:
            raise PlatformContractError("INVALID_CONTRACT", "history token is stale")
        if isinstance(response, RpcFailure):
            # Pass the gateway's code on, e.g. PLUGIN_CREDENTIAL_MISSING before
            # the user has saved a key.
            raise PlatformContractError(response.error.code, "vendor request failed")
        reply = HostHttpResponse.from_wire(response.result)
        if reply.status != 200:
            raise PlatformContractError(
                "INVALID_CONTRACT", f"vendor answered HTTP {reply.status}"
            )
        bars = json.loads(reply.body)["bars"]
        assert operation.descriptor.interval is not None
        interval_ms = _interval_ms(operation.descriptor.interval)
        rows = [
            {
                "openTimeMs": int(bar["t"]),
                "closeTimeMs": int(bar["t"]) + interval_ms - 1,
                "open": float(bar["o"]),
                "high": float(bar["h"]),
                "low": float(bar["l"]),
                "close": float(bar["c"]),
                "volume": float(bar["v"]),
                "finality": "final",
            }
            for bar in bars
        ]
        full = len(rows) >= operation.limit
        return {
            "schemaVersion": PROVIDER_HISTORY_PAGE_V1,
            "descriptor": operation.descriptor.to_wire(),
            "rows": rows,
            "nextBeforeMs": rows[0]["openTimeMs"] - 1 if full and rows else None,
            "exhausted": not full,
            "sourceQuality": dict(_QUALITY),
        }


def main() -> int:
    return serve_platform_plugin(KeyedFxProviderPlugin())


if __name__ == "__main__":
    raise SystemExit(main())
