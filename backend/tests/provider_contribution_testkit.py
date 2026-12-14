"""Provider contributions of a v2-shaped test manifest, checked by the provider contract.

The provider contract lives in ``app.plugins.capabilities.provider.contract`` (ADR-PLUGIN-001
P3); unified packages reach it through ``app.plugins.lifecycle.providers``. Tests
that drive ``PluginProviderRuntime`` directly keep their v2-shaped SDK example
manifests and read the provider contributions from them with the same checks.
"""

from __future__ import annotations

from candlescope_plugin_sdk.platform_v2 import PluginManifest

from app.plugins.lifecycle.providers import ProviderContribution
from app.plugins.capabilities.provider.contract import (
    MARKET_PROVIDER_KINDS,
    SYMBOL_PROVIDER_KINDS,
    validate_provider_configuration,
    validate_provider_credential_permissions,
    validate_provider_pairs,
)


def provider_contributions(manifest: PluginManifest) -> tuple[ProviderContribution, ...]:
    plugin_id = manifest.plugin.id
    contributions = tuple(
        ProviderContribution(
            plugin_id,
            item.id,
            f"{plugin_id}.{item.id}",
            item.kind,
            validate_provider_configuration(
                item.kind, item.configuration, plugin_id=plugin_id, contribution_id=item.id
            ),
            item.entrypoint,
        )
        for item in manifest.contributions
        if item.kind in SYMBOL_PROVIDER_KINDS or item.kind in MARKET_PROVIDER_KINDS
    )
    validate_provider_pairs(contributions, plugin_id=plugin_id)
    validate_provider_credential_permissions(
        {
            item.id: item.scope
            for item in (*manifest.permissions.required, *manifest.permissions.optional)
        },
        contributions,
        plugin_id=plugin_id,
    )
    return contributions
