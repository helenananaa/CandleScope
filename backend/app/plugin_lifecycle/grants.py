"""What a unified package asks for and offers, as the user approves it.

ADR-PLUGIN-001 P3. A ``hostApiVersion`` 2 manifest can request capability
permissions and offer contributions. The approval that activates it names their
digest, so a client that never showed them cannot grant them. Only that approval
creates the activation record, and the record's package digest pins exactly what
was approved, so the grant belongs to the record's digest and generation (its
``ActivationIdentity``) without a field of its own: an older build reads the
same registry and fails only the package it cannot parse. Disabling,
uninstalling or upgrading writes a new generation, which ends the grant;
enabling again asks again. Version 1 manifests keep their approval unchanged.

Until their contributions and capabilities can run, the runtime refuses to
activate any version 2 package, so the product reaches this approval only
through review.
"""

from __future__ import annotations

from typing import Any

from candlescope_plugin_sdk.platform_v2.json_codec import canonical_sha256
from candlescope_plugin_sdk.unified import Manifest


def requested_capabilities(manifest: Manifest) -> dict[str, Any] | None:
    """The permissions and contributions the user approves, or None."""
    if manifest.host_api_version < 2 or not (manifest.permissions or manifest.contributions):
        return None
    return {
        "permissions": manifest.permissions_to_wire(),
        "contributions": [
            {"id": item.id, "kind": item.kind, "entryId": item.entry_id}
            for item in manifest.contributions
        ],
    }


def capabilities_sha256(manifest: Manifest) -> str | None:
    requested = requested_capabilities(manifest)
    return None if requested is None else canonical_sha256(requested)


def acknowledgement(manifest: Manifest, digest: str) -> str:
    """The exact approval that activates ``digest``."""
    approved = capabilities_sha256(manifest)
    suffix = "" if approved is None else f":capabilities:{approved}"
    return f"{manifest.trust}:{digest}{suffix}"


def review(manifest: Manifest) -> dict[str, Any] | None:
    """The approval section of a package review, or None when there is none."""
    requested = requested_capabilities(manifest)
    if requested is None:
        return None
    return {"sha256": canonical_sha256(requested), **requested}
