"""Phase 12 signed Plugin Marketplace public surface.

Exports load on first use, as in the plugin center: the GitHub import CLI lives
in this package (ADR-PLUGIN-001 P5, Q3) and starts without the marketplace's
cryptography or the backend settings its service reads.
"""

from __future__ import annotations

from importlib import import_module
from typing import Any

__all__ = [
    "SIGNATURE_ALGORITHM",
    "INDEX_SCHEMA_VERSION",
    "INDEX_SCHEMA_VERSION_V2",
    "MarketplaceError",
    "MarketplaceFetcher",
    "MarketplaceRoot",
    "MultiRuntimeReleaseRecord",
    "PinnedMarketplaceFetcher",
    "PluginMarketplaceService",
    "PublisherRecord",
    "ROOTS_SCHEMA_VERSION",
    "ReleaseRecord",
    "SignedArtifactRecord",
    "VerifiedMarketplaceIndex",
    "encode_base64url",
    "key_id",
    "load_marketplace_roots_bytes",
    "verify_marketplace_index",
]

_EXPORTS = {
    "SIGNATURE_ALGORITHM": ".crypto",
    "encode_base64url": ".crypto",
    "key_id": ".crypto",
    "MarketplaceError": ".errors",
    "INDEX_SCHEMA_VERSION": ".models",
    "INDEX_SCHEMA_VERSION_V2": ".models",
    "ROOTS_SCHEMA_VERSION": ".models",
    "MarketplaceRoot": ".models",
    "PublisherRecord": ".models",
    "ReleaseRecord": ".models",
    "VerifiedMarketplaceIndex": ".models",
    "load_marketplace_roots_bytes": ".models",
    "verify_marketplace_index": ".models",
    "MultiRuntimeReleaseRecord": ".supply_chain",
    "SignedArtifactRecord": ".supply_chain",
    "MarketplaceFetcher": ".service",
    "PinnedMarketplaceFetcher": ".service",
    "PluginMarketplaceService": ".service",
}


def __getattr__(name: str) -> Any:
    module_name = _EXPORTS.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(module_name, __name__), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted({*globals(), *__all__})
