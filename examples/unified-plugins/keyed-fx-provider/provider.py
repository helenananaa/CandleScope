"""The Keyed FX Provider example as a unified sidecar entry (ADR-PLUGIN-001 P3).

The provider logic is the Platform v2 example; the unified host activates it
with the unified-entry protocol. Package it with the CandleScope plugin SDK next
to this file (see README_zh.md).
"""

from candlescope_plugin_sdk.platform_v2.examples.keyed_fx_provider import KeyedFxProviderPlugin
from candlescope_plugin_sdk.unified.platform import serve_unified_platform_plugin

raise SystemExit(serve_unified_platform_plugin(KeyedFxProviderPlugin()))
