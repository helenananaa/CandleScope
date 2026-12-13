"""Serve a Platform v2 plugin as a unified sidecar entry (ADR-PLUGIN-001 P3).

A ``hostApiVersion`` 2 unified package can reuse a ``BasePlatformPlugin``
written for Platform v2: the unified host activates the entry with the
``candlescope.unified-entry/1`` protocol instead of a handshake, then invokes
its contributions and answers its ``host.call`` requests with the same frames
Platform v2 uses::

    from candlescope_plugin_sdk.unified.platform import serve_unified_platform_plugin

    raise SystemExit(serve_unified_platform_plugin(MyProvider()))

The activate request carries the entry's identity and the capability handles
the user approved; the plugin sees them as a Platform v2 ``ActivationRequest``.
Contribution ids in the unified manifest must match the plugin's descriptor.
"""

from __future__ import annotations

import sys
from collections import deque
from typing import TextIO

from ..platform_v2.constants import (
    HOST_API_V1,
    METHOD_ACTIVATE,
    RPC_CAPABILITY_INVALID,
    RPC_GENERATION_MISMATCH,
    RPC_INVALID_PARAMS,
    RPC_INVALID_STATE,
)
from ..platform_v2.errors import PlatformProtocolError
from ..platform_v2.json_codec import DEFAULT_JSON_LIMITS, JsonLimits
from ..platform_v2.models import ActivationRequest, CapabilityGrant
from ..platform_v2.rpc import RpcRequest, RpcSuccess
from ..platform_v2.runtime import BasePlatformPlugin, PlatformDispatcher
from ..platform_v2.server import PlatformJsonLineServer

PROTOCOL = "candlescope.unified-entry/1"


# The host admits up to 512 contribution calls at once per sidecar entry (its
# providers' gates; review refuses more), and a synchronous sidecar queues the
# ones that arrive while a call waits on the host. Keep every one it admits.
UNIFIED_MAX_IN_FLIGHT = 512


class UnifiedPlatformDispatcher(PlatformDispatcher):
    """PlatformDispatcher that starts with the unified activate request."""

    def __init__(
        self, plugin: BasePlatformPlugin, *, max_in_flight: int = UNIFIED_MAX_IN_FLIGHT
    ) -> None:
        super().__init__(plugin, max_in_flight=max_in_flight)
        # Each pending call waits on at most one host call, so at most that
        # many dropped host calls can still be answered late: remember them all.
        self._dropped_host_calls = deque(maxlen=2 * max_in_flight)

    def _handle_request(self, request: RpcRequest):
        if request.method == METHOD_ACTIVATE:
            return (self._unified_activate(request),)
        if self._state == "created":
            raise PlatformProtocolError(
                RPC_INVALID_STATE,
                "ACTIVATION_REQUIRED",
                "a unified entry must be activated first",
            )
        return super()._handle_request(request)

    def _handle_host_response(self, response):
        # The unified host answers a host.call it was still handling when the
        # invocation was cancelled; that late answer is dropped, not an error.
        if (
            response.id not in self._host_calls
            and response.id in self._dropped_host_calls
        ):
            self._dropped_host_calls.remove(response.id)
            return ()
        return super()._handle_host_response(response)

    def _unified_activate(self, request: RpcRequest) -> RpcSuccess:
        if self._state != "created":
            raise PlatformProtocolError(
                RPC_INVALID_STATE,
                "ACTIVATION_STATE_INVALID",
                "a unified entry is activated once per process",
            )
        params = request.params
        identity = params.get("identity")
        capabilities = params.get("capabilities", [])
        if (
            set(params) - {"protocol", "identity", "storage", "capabilities"}
            or not {"protocol", "identity", "storage"} <= set(params)
            or params["protocol"] != PROTOCOL
            or not isinstance(identity, dict)
            or not isinstance(identity.get("instanceId"), str)
            or not isinstance(capabilities, list)
        ):
            raise PlatformProtocolError(
                RPC_INVALID_PARAMS, "ACTIVATION_INVALID", "invalid unified activation"
            )
        if identity.get("generation") != request.generation or request.generation < 1:
            raise PlatformProtocolError(
                RPC_GENERATION_MISMATCH,
                "GENERATION_MISMATCH",
                "activation identity and envelope generations differ",
            )
        descriptor = self._runtime_descriptor()
        required = set(descriptor.required_permissions)
        named = required | set(descriptor.optional_permissions)
        grants = tuple(CapabilityGrant.from_wire(item) for item in capabilities)
        # The unified host grants a package's approved capabilities to each of
        # its contribution entries; this one keeps those its descriptor names.
        activation = ActivationRequest(
            instance_id=identity["instanceId"],
            generation=request.generation,
            capabilities=tuple(item for item in grants if item.permission_id in named),
        )
        missing = sorted(required - {item.permission_id for item in activation.capabilities})
        if missing:
            raise PlatformProtocolError(
                RPC_CAPABILITY_INVALID,
                "CAPABILITY_GRANTS_INVALID",
                "Activation grants do not match the static descriptor.",
                {"missing": missing, "unexpected": []},
            )
        self._plugin.activate(activation)
        self._generation = self._highest_generation = activation.generation
        self._instance_id = activation.instance_id
        self._capabilities = {
            item.handle: item.permission_id for item in activation.capabilities
        }
        # Host calls use the v1 host API; the unified host serves no other.
        self._negotiated_host_apis = (HOST_API_V1,)
        self._state = "active"
        return RpcSuccess(
            request.id, {"protocol": PROTOCOL, "identity": identity}, request.generation
        )


def serve_unified_platform_plugin(
    plugin: BasePlatformPlugin,
    *,
    input_stream: TextIO | None = None,
    output_stream: TextIO | None = None,
    limits: JsonLimits = DEFAULT_JSON_LIMITS,
    max_in_flight: int = UNIFIED_MAX_IN_FLIGHT,
) -> int:
    server = PlatformJsonLineServer(plugin, limits=limits, max_in_flight=max_in_flight)
    server.dispatcher = UnifiedPlatformDispatcher(plugin, max_in_flight=max_in_flight)
    return server.serve(input_stream or sys.stdin, output_stream or sys.stdout)
