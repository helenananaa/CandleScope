"""Informational projections of already verified artifacts. No approval or activation policy here."""
from candlescope_plugin_sdk.unified.public_api import KINDS, valid_wire


def overview(manifest, digest):
    features, providers = [], []
    for contribution in manifest.contributions:
        config = contribution.configuration
        feature = {"kind": contribution.kind, "id": contribution.id}
        title = config.get("title")
        if isinstance(title, str) and title and len(title) <= 160 and title.isprintable():
            feature["title"] = title
        features.append(feature)
        if contribution.kind in {KINDS["METHOD_USE"], KINDS["SERIES_IMPORT"]}:
            service = {k: config[k] for k in ("provider", "version", "beforeVersion") if k in config}
            if service not in providers:
                providers.append(service)
    summary = {
        "pluginId": manifest.id, "version": manifest.version, "packageSha256": digest,
        "name": manifest.name, "features": features, "services": providers,
        "requires": dict(manifest.requires), "optional": dict(manifest.optional),
        "dependencies": dict(manifest.dependencies),
    }
    if not valid_wire("PackageOverview", summary):
        raise ValueError("Invalid package overview")
    return summary


def matches_candidate(candidate):
    details = candidate["compatibility"]
    if "overview" not in details:
        return True
    summary = details["overview"]
    return (valid_wire("PackageOverview", summary)
            and summary["pluginId"] == candidate["pluginId"] and summary["version"] == candidate["version"]
            and summary["packageSha256"] == candidate["bundleSha256"])


def unavailable_reason(entry, artifact, allowances, cause, size_limit):
    if entry["latest"]["revoked"]:
        return "revoked"
    if artifact is None:
        return "platform"
    if artifact.size > size_limit:
        return "size"
    if cause:
        return {
            "PLUGIN_MARKETPLACE_ACTIVATION_OWNED": "owner",
            "PLUGIN_MARKETPLACE_MIGRATION_REQUIRED": "migration",
            "PLUGIN_MARKETPLACE_HOST_VERSION_UNSUPPORTED": "host",
            "PLUGIN_MARKETPLACE_UPDATE_NOT_NEWER": "current",
        }.get(cause, "blocked")
    if not allowances["sandbox"]["available"]:
        return "isolation"
    return "blocked"
