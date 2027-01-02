"""Approved calls from native workspaces. No generic inter-process handles."""
from __future__ import annotations

import asyncio
import re
import time
import uuid
from collections import deque
from dataclasses import dataclass, field

from candlescope_plugin_sdk.unified.manifest import METHOD_USE, WORKSPACE
from candlescope_plugin_sdk.unified.methods import scalar

from .contract import ExtensionError

_TOKEN = re.compile(r"[a-f0-9]{32}")
_BASE = {"pluginId", "id", "reviewId", "workspace", "viewKey", "instanceId", "action"}
_KEYS = {"query": {"inputs"}, "command": {"inputs", "requestId"}, "open": {"inputs"},
         "next": {"subscription"}, "close": {"subscription"}}


@dataclass(eq=False)
class Feed:
    view: str
    inputs: dict
    sequence: int = 0
    due: float = 0
    task: asyncio.Task | None = None
    timer: asyncio.TimerHandle | None = None

    def cancel(self):
        if self.timer:
            self.timer.cancel()
        if self.task:
            self.task.cancel()


@dataclass
class MethodState:
    feeds: dict[str, Feed] = field(default_factory=dict)
    commands: set[str] = field(default_factory=set)
    calls: deque = field(default_factory=deque)

    def close(self, handle):
        feed = self.feeds.pop(handle, None)
        if feed:
            feed.cancel()

    def revoke(self):
        for handle in tuple(self.feeds):
            self.close(handle)
        self.commands.clear()
        self.calls.clear()

    def charge(self, mode):
        now = time.monotonic()
        while self.calls and self.calls[0] <= now - 60:
            self.calls.popleft()
        if len(self.calls) >= {"query": 60, "command": 12, "subscription": 240}[mode]:
            raise ExtensionError("RATE_LIMITED")
        self.calls.append(now)


def inputs_for(config, values):
    fields = config["inputs"]
    if (not isinstance(values, dict) or set(values) != {k["id"] for k in fields}
            or any(not scalar(values[f["id"]], f["type"]) or values[f["id"]] not in f["choices"] for f in fields)):
        raise ExtensionError("INVALID_PARAMETERS")
    return dict(values)


def checked_rows(config, reply):
    if not isinstance(reply, dict) or set(reply) != {"rows"}:
        raise ExtensionError("INVALID_DATA")
    rows = reply["rows"]
    if not isinstance(rows, list) or len(rows) > config["maxRows"]:
        raise ExtensionError("INVALID_DATA")
    fields = {f["id"]: f["type"] for f in config["outputs"]}
    for row in rows:
        if not isinstance(row, dict) or row.keys() != fields.keys():
            raise ExtensionError("INVALID_DATA")
        for key, kind in fields.items():
            if row[key] is None and kind in ("number", "integer"):
                continue
            if not scalar(row[key], kind):
                raise ExtensionError("INVALID_DATA")
    return rows


def resolve(services, body, snapshot, *, command):
    if (not isinstance(body, dict) or not all(isinstance(body.get(k), str) and 0 < len(body[k]) <= 128
                                             for k in _BASE)
            or body["action"] not in _KEYS or set(body) != _BASE | _KEYS[body["action"]]):
        raise ExtensionError("INVALID_TARGET")
    host = services.owner
    pid, action = body["pluginId"], body["action"]
    request = host._items.get((pid, body["id"]))
    key = (pid, body["workspace"])
    view = host._items.get(key)
    if (not request or request.kind != METHOD_USE or not view or view.kind != WORKSPACE
            or view.instance != body["instanceId"] or request.instance != view.instance
            or not host._current(view, snapshot) or not host._reference_current(view, snapshot)
            or host._references[key][0] != body["viewKey"]):
        raise ExtensionError("ACTIVATION_CHANGED")
    link = services._resolve(request, snapshot)
    if not link or not link.token or link.review_id != body["reviewId"]:
        raise ExtensionError("SERVICE_APPROVAL")
    mode = request.configuration["mode"]
    if (command != (action == "command") or not any(w["method"] == request.id for w in view.configuration["widgets"])
            or mode != ("subscription" if action in ("open", "next", "close") else action)):
        raise ExtensionError("SERVICE_SCOPE")
    return link


async def call(services, body, *, command=False):
    from .services import MAX_LINK_WAITERS, MAX_SHARED_WAITERS

    host = services.owner
    link = resolve(services, body, await asyncio.to_thread(host._snapshot), command=command)
    state = link.methods
    spec = link.request.configuration
    action, mode = body["action"], spec["mode"]
    handle, feed = body.get("subscription"), None
    if action in ("next", "close"):
        feed = state.feeds.get(handle) if isinstance(handle, str) else None
        if feed is None or feed.view != body["viewKey"]:
            raise ExtensionError("ACTIVATION_CHANGED")
        if action == "close":
            state.close(handle)
            if feed.task:
                await asyncio.gather(feed.task, return_exceptions=True)
            return {"closed": True}
        if feed.task:
            raise ExtensionError("BUSY")
        if time.monotonic() < feed.due:
            raise ExtensionError("RATE_LIMITED")
        inputs = feed.inputs
    else:
        inputs = inputs_for(spec, body["inputs"])
    if (services.waiters >= MAX_SHARED_WAITERS or len(link.jobs) >= MAX_LINK_WAITERS
            or (action == "open" and len(state.feeds) >= 4)):
        raise ExtensionError("BUSY")
    state.charge(mode)
    if command:
        rid = body["requestId"]
        if not isinstance(rid, str) or not _TOKEN.fullmatch(rid) or rid in state.commands:
            raise ExtensionError("DUPLICATE_COMMAND")
        if len(state.commands) >= 256:
            raise ExtensionError("RATE_LIMITED")
        state.commands.add(rid)
    if action == "open":
        handle = uuid.uuid4().hex
        feed = state.feeds[handle] = Feed(body["viewKey"], inputs)
    sequence = feed.sequence + 1 if feed else 1
    payload = {"operation": "service.call", "consumer": link.request.plugin_id, "mode": mode,
               "protocol": link.details["protocol"], "sequence": sequence, "inputs": inputs}
    task = None
    completed = False
    services.waiters += 1
    try:
        task = host._start(link.source, payload)
        link.jobs.add(task)
        if feed:
            if feed.timer:
                feed.timer.cancel()
            feed.task = task
        result = await task
        rows = checked_rows(spec, result)
        if resolve(services, body, await asyncio.to_thread(host._snapshot), command=command) is not link:
            raise ExtensionError("ACTIVATION_CHANGED")
        response = {"rows": rows, "sequence": sequence, "protocol": payload["protocol"]}
        if feed:
            if state.feeds.get(handle) is not feed:
                raise ExtensionError("ACTIVATION_CHANGED")
            interval = spec["intervalMs"] / 1000
            feed.sequence = sequence
            feed.due = time.monotonic() + interval
            feed.timer = asyncio.get_running_loop().call_later(max(15, interval * 3), state.close, handle)
            response.update(subscription=handle, intervalMs=spec["intervalMs"])
        completed = True
        return response
    except asyncio.CancelledError:
        if asyncio.current_task().cancelling():
            raise
        raise ExtensionError("ACTIVATION_CHANGED") from None
    finally:
        services.waiters -= 1
        link.jobs.discard(task)
        if feed:
            feed.task = None
            if not completed:
                state.close(handle)
