"""The network.connect scope a plugin declares (Host gateway contract).

Platform v2 contributions are retired (ADR-PLUGIN-001 P4); unified provider
entries declare the same scope (P3).
"""

from __future__ import annotations

import ipaddress
from typing import Any

from app.plugins.capabilities.provider.contract import _DOMAIN  # the provider contract (P3)

from .contract_helpers import _bounded_int, _exact_keys, _fail

_HTTP_METHODS = frozenset({"GET", "POST"})


def _scope_list(
    value: Any,
    *,
    allowed: frozenset[str] | None,
    minimum: int,
    maximum: int,
    label: str,
    plugin_id: str,
    contribution_id: str,
) -> list[str]:
    if (
        not isinstance(value, list)
        or not minimum <= len(value) <= maximum
        or not all(isinstance(item, str) for item in value)
        or len(set(value)) != len(value)
        or (allowed is not None and not set(value) <= allowed)
    ):
        _fail(
            f"{label} is invalid",
            plugin_id=plugin_id,
            contribution_id=contribution_id,
        )
    return value


def _validate_network_scope(
    scope: dict[str, Any], *, plugin_id: str, contribution_id: str
) -> None:
    _exact_keys(
        scope,
        allowed={
            "schemes",
            "domains",
            "ports",
            "methods",
            "maxRequestBytes",
            "maxResponseBytes",
            "maxRedirects",
            "maxConcurrent",
            "ratePerMinute",
        },
        required={
            "schemes",
            "domains",
            "ports",
            "methods",
            "maxRequestBytes",
            "maxResponseBytes",
            "maxRedirects",
            "maxConcurrent",
            "ratePerMinute",
        },
        label="network.connect scope",
        plugin_id=plugin_id,
        contribution_id=contribution_id,
    )
    schemes = _scope_list(
        scope["schemes"],
        allowed=frozenset({"https"}),
        minimum=1,
        maximum=1,
        label="network schemes",
        plugin_id=plugin_id,
        contribution_id=contribution_id,
    )
    if schemes != ["https"]:
        _fail(
            "Phase 9 network scope is HTTPS-only",
            plugin_id=plugin_id,
            contribution_id=contribution_id,
        )
    domains = _scope_list(
        scope["domains"],
        allowed=None,
        minimum=1,
        maximum=32,
        label="network domains",
        plugin_id=plugin_id,
        contribution_id=contribution_id,
    )
    for domain in domains:
        try:
            ipaddress.ip_address(domain)
        except ValueError:
            is_ip = False
        else:
            is_ip = True
        if (
            domain != domain.lower()
            or _DOMAIN.fullmatch(domain) is None
            or is_ip
            or "*" in domain
        ):
            _fail(
                "network domains must be exact lowercase DNS names",
                plugin_id=plugin_id,
                contribution_id=contribution_id,
            )
    ports = scope["ports"]
    if (
        not isinstance(ports, list)
        or not 1 <= len(ports) <= 16
        or not all(
            not isinstance(port, bool) and isinstance(port, int) and 1 <= port <= 65535
            for port in ports
        )
        # Only integers reach set(): a nested list would raise TypeError.
        or len(set(ports)) != len(ports)
    ):
        _fail(
            "network ports are invalid",
            plugin_id=plugin_id,
            contribution_id=contribution_id,
        )
    _scope_list(
        scope["methods"],
        allowed=_HTTP_METHODS,
        minimum=1,
        maximum=len(_HTTP_METHODS),
        label="network methods",
        plugin_id=plugin_id,
        contribution_id=contribution_id,
    )
    for key, minimum, maximum in (
        ("maxRequestBytes", 0, 128 * 1024),
        ("maxResponseBytes", 1, 128 * 1024),
        ("maxRedirects", 0, 8),
        ("maxConcurrent", 1, 16),
        ("ratePerMinute", 1, 10_000),
    ):
        _bounded_int(
            scope[key],
            minimum=minimum,
            maximum=maximum,
            label=f"network {key}",
            plugin_id=plugin_id,
            contribution_id=contribution_id,
        )


def validate_network_scope(scope: dict[str, Any], *, plugin_id: str, contribution_id: str) -> None:
    """A network.connect scope, as unified packages declare it too (ADR-PLUGIN-001 P3)."""
    _validate_network_scope(scope, plugin_id=plugin_id, contribution_id=contribution_id)
