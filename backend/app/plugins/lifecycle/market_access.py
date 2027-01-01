"""The exact approval for a restricted marketplace contribution."""
from __future__ import annotations

import re

from candlescope_plugin_sdk.platform_v2 import canonical_sha256

from .host_capabilities import HOST_PERMISSIONS

SCOPED = frozenset(HOST_PERMISSIONS) | {"indicator.input/1"}
CHART = "chart.compute/1"


def scoped(names):
    return (isinstance(names, list) and bool(names) and all(isinstance(n, str) and n in SCOPED for n in names)
            and names == sorted(set(names)))


def scopes(manifest):
    result = {}
    for key in manifest.permissions:
        if key not in SCOPED:
            continue
        # Include injection destinations and header/query mappings, never a saved value.
        result[key] = dict(manifest.permission_scope(key) or {})
        if key == "secrets.use/1":
            result[key]["sources"] = [
                {"id": c.id, "credentials": c.configuration["credentials"]}
                for c in manifest.contributions if c.configuration.get("credentials")
            ]
        if key == "indicator.input/1":
            result[key]["inputs"] = [{"id": c.id, "input": c.configuration["input"]}
                                     for c in manifest.contributions if c.kind == "indicator/1"]
    return result


def valid_approval(approval):
    permissions = approval.get("permissions")
    if permissions in ([], [CHART]):
        return "scopes" not in approval
    data = approval.get("scopes")
    return (scoped(permissions) and "contributions" in approval and "legacy" not in approval
            and isinstance(data, dict) and set(data) == set(permissions)
            and all(isinstance(value, dict) and bool(value) for value in data.values()))


def valid_owner(grant):
    names = grant.get("permissions")
    extra = set(grant) - {"marketplaceId", "publisherId", "publisherKeyId", "permissions"}
    if not extra:
        return names in ([], [CHART])
    return (scoped(names) and extra == {"scopeSha256", "isolationId"}
            and isinstance(grant["scopeSha256"], str) and re.fullmatch("sha256:[0-9a-f]{64}", grant["scopeSha256"])
            and isinstance(grant["isolationId"], str) and re.fullmatch("[0-9a-f]{32}", grant["isolationId"]) is not None)


def bound(manifest, grant):
    return list(manifest.permissions) == grant["permissions"] and (
        not scoped(grant["permissions"]) or canonical_sha256(scopes(manifest)) == grant.get("scopeSha256")
    )
