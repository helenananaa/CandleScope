"""Capability Broker binding for HTTPS requests through the Host gateway."""

from __future__ import annotations

from app.plugin_security_v2.capabilities import CapabilityMethodPolicy

from .network import HostHttpGateway, network_required_scope


NETWORK_CALLS_PER_MINUTE = 10_000


def network_request_policy(
    network: HostHttpGateway, *, max_calls_per_activation: int = 100_000
) -> CapabilityMethodPolicy:
    """The broker policy for HTTPS requests through the Host gateway.

    Unified sidecars (ADR-PLUGIN-001 P3) register it and size the activation
    budget to their renewal period.
    """
    return CapabilityMethodPolicy(
        "network.http.request",
        "network.connect",
        handler_with_lease=network.request,
        scope_extractor=network_required_scope,
        max_calls_per_minute=NETWORK_CALLS_PER_MINUTE,
        max_calls_per_activation=max_calls_per_activation,
    )
