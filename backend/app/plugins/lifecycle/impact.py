"""Read-only reverse references. A warning never grants a replacement capability."""
import asyncio

from candlescope_plugin_sdk.unified.manifest import METHOD_USE, SERIES_IMPORT


async def change_impact(runtime, plugin_id):
    """Read saved rules off the event loop, then sample the live activation graph."""
    from app.alerts.validation import extension_fields

    facade = getattr(runtime.app.state, "alert_facade", None)
    rules = await asyncio.to_thread(facade.list_rules) if facade is not None else []
    affected = {plugin_id}
    packages = runtime.packages
    while True:
        more = {pid for pid, p in packages.items()
                if any(dep in affected for dep, _ in p["manifest"].dependencies)}
        if more <= affected:
            break
        affected.update(more)
    users = set()
    for pid, package in packages.items():
        for item in package["manifest"].contributions:
            if item.kind in (METHOD_USE, SERIES_IMPORT) and item.configuration["provider"] in affected:
                users.add(pid + "/" + item.id)
    alerts, archives = [], []
    if runtime._providers is not None:
        ext = runtime.providers.extensions
        # A consumer update also invalidates its own approved links.
        for (pid, name), link in ext.services.links.items():
            if pid in affected and link.token:
                users.add(pid + "/" + name)
        fields = {"ext:" + key for key, signal in ext._live.items() if signal.source.plugin_id in affected}
        alerts = [str(rule["id"]) for rule in rules if fields.intersection(extension_fields(rule.get("expression")))]
        archives = [pid + "/" + name for pid, name in ext._approved if pid in affected]
    return {kind: sorted(names) for kind, names in (
        ("dependents", affected - {plugin_id}), ("services", users), ("alerts", alerts), ("archives", archives),
    ) if names}
