"""Host capabilities a unified package may ask for (ADR-PLUGIN-001 P3).

Kept apart from ``capabilities.py`` so that checking a manifest does not import
the broker, the HTTPS gateway or the market data stack.
"""

# Unified permission ids and the broker permissions they grant.
HOST_PERMISSIONS = {
    "network.connect/1": "network.connect",
    "network.wss/1": "network.wss",
    "secrets.use/1": "secrets.use",
}
