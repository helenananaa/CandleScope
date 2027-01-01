"""Domain references for one lifecycle transition. Never transfer approvals."""
import asyncio
import re
import time

from candlescope_plugin_sdk.unified.compatibility import accepts_version
from candlescope_plugin_sdk.unified.manifest import (
    CHART_LAYER,
    INDICATOR,
    METHOD_USE,
    PANEL,
    SCANNER,
    SERIES_IMPORT,
    WORKSPACE,
)

_REFERENCE = re.compile(r"sha256:[0-9a-f]{64}|[a-z0-9._-]{1,128}:[a-z0-9._-]{1,128}")


def view_references(raw):
    """Accept inert bounded preferences only, never workspace content or grants."""
    if (not isinstance(raw, list) or len(raw) > 520
            or any(not isinstance(key, str) or not _REFERENCE.fullmatch(key) for key in raw)):
        raise ValueError("Invalid extension references")
    return frozenset(raw)


def _saved_views(runtime, ext, affected):
    sessions = [s for (realm, _), s in runtime.sessions.items()
                if realm == "frontend" and time.monotonic() - s["seen"] <= 120]
    # At startup there may not yet be a renderer to vouch for the absence
    # of persisted layouts. In that case keep their exact package pins.
    unknown = not sessions or any("references" not in s for s in sessions)
    active = set().union(*(s.get("references", ()) for s in sessions))
    views = set()
    for (pid, name), (pin, _) in ext._references.items():
        if pid not in affected:
            continue
        item = ext._items.get((pid, name))
        if item and item.kind in (PANEL, CHART_LAYER, WORKSPACE) and (unknown or pin in active):
            views.add(pid + "/" + name)
    for pid in affected.intersection(runtime.packages):
        for item in runtime.packages[pid]["manifest"].contributions:
            if item.kind in (INDICATOR, SCANNER) and pid + ":" + item.id in active:
                views.add(pid + "/" + item.id)
    return views


async def change_impact(runtime, plugin_id, *, automatic_version=None):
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
            if item.kind not in (METHOD_USE, SERIES_IMPORT) or item.configuration["provider"] not in affected:
                continue
            # Silent updates have a separate exact scope gate. An unapproved
            # optional link may continue only within its advertised interval.
            if (automatic_version and item.configuration["provider"] == plugin_id
                    and accepts_version(item.configuration, automatic_version)):
                continue
            users.add(pid + "/" + item.id)
    alerts, archives, views = [], [], []
    if runtime._providers is not None:
        ext = runtime.providers.extensions
        for (pid, name), link in ext.services.links.items():
            if link.token and (pid in affected or link.details["request"]["provider"] in affected):
                users.add(pid + "/" + name)
        fields = {"ext:" + key for key, signal in ext._live.items()
                  if signal.source.plugin_id in affected
                  or (signal.link and signal.link.source.plugin_id in affected)}
        alerts = [str(rule["id"]) for rule in rules if fields.intersection(extension_fields(rule.get("expression")))]
        archives = [pid + "/" + name for pid, name in ext._approved if pid in affected]
        views = _saved_views(runtime, ext, affected)
    result = {kind: sorted(names) for kind, names in (
        ("dependents", affected - {plugin_id}), ("services", users), ("alerts", alerts),
        ("archives", archives), ("views", views),
    ) if names}
    if alerts and automatic_version is None:
        # Only local interactive reviews show private names. Update policy state keeps IDs.
        labels = {str(rule["id"]): " ".join(str(rule.get("name", "")).split())[:120] for rule in rules}
        result["alertLabels"] = [labels.get(identifier) or identifier for identifier in result["alerts"]]
    return result
