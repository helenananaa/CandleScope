"""Pure author-side discovery and link checks. No runtime imports or grants."""
from .compatibility import accepts_version
from .manifest import METHOD, METHOD_USE, SERIES_EXPORT, SERIES_IMPORT, SERIES_PROVIDER
from .methods import negotiate
from .outputs import expand_outputs
from .planning import activation_order
from .services import accepts_series


def resolve_offer(client, request, provider, offer, source=None):
    """Apply the same version and schema checks at build and activation time."""
    if not accepts_version(request, provider):
        return None, "SERVICE_VERSION"
    if "protocol" in request:
        return negotiate(client, request, offer)
    if source and accepts_series(client, request, offer, source):
        return None, None
    return None, "SERVICE_SCOPE"


def diagnose(manifests):
    ordered = activation_order(manifests)
    packages = {p.id: p for p in ordered}
    items = {(p.id, c.id): c for p in ordered for c in expand_outputs(p.contributions)}
    links = []
    for (pid, name), item in items.items():
        if item.kind not in (METHOD_USE, SERIES_IMPORT):
            continue
        c = item.configuration
        target = c["provider"]
        provider = packages.get(target)
        offer = items.get((target, c["service"]))
        expected = METHOD if item.kind == METHOD_USE else SERIES_EXPORT
        protocol, issue = None, "SERVICE_UNAVAILABLE"
        if provider and offer and offer.kind == expected:
            field = items.get((target, offer.configuration.get("source")))
            protocol, issue = resolve_offer(
                pid, c, provider.version, offer.configuration,
                field.configuration if field and field.kind == SERIES_PROVIDER else None,
            )
        links.append({"consumer": pid, "id": name, "provider": target, "service": c["service"],
                      "version": provider.version if provider else None, "protocol": protocol, "reason": issue})
    requirements = {m.id: m.compatibility() for m in ordered if m.requires or m.optional}
    return {
        **({"requirements": requirements} if requirements else {}),
        "activationOrder": list(packages),
        "contributions": [{"pluginId": pid, "id": name, "entry": c.entry_id, "kind": c.kind}
                          for (pid, name), c in items.items()],
        "links": links, "compatible": not any(row["reason"] for row in links)
        and not any(state["missing"] for state in requirements.values()),
    }


def compare_manifests(previous, target):
    """Summarize public changes in the direction of the proposed switch."""
    if previous.id != target.id:
        raise ValueError("Plugin ID does not match the previous release")
    before = {c.id: c for c in expand_outputs(previous.contributions)}
    after = {c.id: c for c in expand_outputs(target.contributions)}
    return {
        "pluginId": previous.id, "from": previous.version, "to": target.version,
        "added": sorted(after.keys() - before.keys()),
        "removed": sorted(before.keys() - after.keys()),
        "changed": sorted(k for k in before.keys() & after.keys() if before[k] != after[k]),
    }
