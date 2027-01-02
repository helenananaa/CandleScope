"""Non-executing package plans and one journaled, observed set activation."""
from __future__ import annotations

import asyncio
import copy

from candlescope_plugin_sdk.unified.composition import Candidate, lock_rows, make_lock
from candlescope_plugin_sdk.unified.diagnostics import diagnose
from candlescope_plugin_sdk.unified.methods import workspace_view
from candlescope_plugin_sdk.unified.planning import activation_edges

from .store import (
    APPEARANCE_KINDS,
    MAX_PLAN_ENTRIES,
    LifecycleError,
    RevisionConflict,
    _sha256,
)

MAX_CHANGES = 16


def validate_trial(store, state):
    trial = state["setTrial"]
    if (not isinstance(trial, dict) or set(trial) != {"previous", "appearance"}
            or state.get("localTrial") or state.get("marketplaceTrial")
            or not isinstance(trial["previous"], dict) or not 1 <= len(trial["previous"]) <= MAX_CHANGES
            or not isinstance(trial["appearance"], dict) or trial["appearance"].keys() - set(APPEARANCE_KINDS)):
        raise LifecycleError("Invalid observed set")
    prior = trial["previous"]
    base = state["generation"] - len(prior)
    prior_generations = set()
    for pid, current in state["plugins"].items():
        if pid not in prior:
            if current["generation"] > base:
                raise LifecycleError("Unrelated observed set record")
            prior_generations.add(current["generation"])
    for pid, previous in prior.items():
        row = state["plugins"].get(pid, {})
        if (not row.get("enabled") or row["generation"] <= base or row["trust"] != "restricted"
                or "marketplace" in row or "development" in row):
            raise LifecycleError("Invalid observed set activation")
        if previous is None:
            continue
        store._validate_record(previous, base)
        if (previous["generation"] in prior_generations or previous["trust"] != "restricted"
                or "marketplace" in previous or "development" in previous
                or previous.get("localPublisher", {}).get("publisherId") != row.get("localPublisher", {}).get("publisherId")):
            raise LifecycleError("Observed set owner changed")
        prior_generations.add(previous["generation"])
    for selected in trial["appearance"].values():
        if selected is not None and (not isinstance(selected, str) or selected not in state["plugins"]
                                     or (selected in prior and prior[selected] is None)):
            raise LifecycleError("Invalid previous selection")


def restore_records(state):
    trial = state.pop("setTrial")
    for pid, previous in trial["previous"].items():
        if previous is not None:
            state["plugins"][pid] = previous
        else:
            del state["plugins"][pid]
    if trial["appearance"]:
        state["appearance"] = trial["appearance"]
    else:
        state.pop("appearance", None)


def verify_transition(before, after):
    """Reserve one distinct generation per member in this single registry replace."""
    earlier = copy.deepcopy(after)
    count = len(earlier["setTrial"]["previous"])
    restore_records(earlier)
    earlier["revision"] -= count
    earlier["generation"] -= count
    if earlier != {k: v for k, v in before.items() if k != "appearance" or v}:
        raise LifecycleError("Invalid observed set transition")
    return count


def _eligible(package, record):
    m = package.manifest
    return (package.signer_id and m.trust == "restricted" and "marketplace" not in record
            and "development" not in record and record.get("trust", "restricted") == "restricted"
            and all((e.kind in ("sidecar", "data") or workspace_view(m, e)) and not e.startup for e in m.entries))


def _lock(packages, selected):
    manifests = {pid: p.manifest for pid, p in packages.items()}
    closure = set(selected)
    remaining = list(selected)
    while remaining:
        for pid in activation_edges(manifests[remaining.pop()], manifests):
            if pid not in closure and pid in manifests:
                closure.add(pid)
                remaining.append(pid)
    return make_lock([Candidate(packages[pid].manifest, "archive", packages[pid].sha256) for pid in sorted(closure)])


def export_set(store, *, selected=None):
    with store._locked() as state:
        cache = {}
        _, live, _ = store._resolve(state, cache)
        packages = {m.id: cache[state["plugins"][m.id]["packageSha256"]] for m in live}
        allowed = [pid for pid, p in packages.items() if _eligible(p, state["plugins"][pid])]
        if selected is None:
            selected = allowed
        if (not isinstance(selected, list) or not selected or any(pid not in allowed for pid in selected)
                or len(set(selected)) != len(selected)):
            raise LifecycleError("SET_NO_SELECTION")
        return {"lock": _lock(packages, selected), "excluded": sorted(state["plugins"].keys() - set(selected))}


def _plan(store, state, digests, supplied, refresh):
    if state.get("marketplaceTrial") or state.get("localTrial") or state.get("setTrial"):
        raise RevisionConflict("Activation under observation")
    if (not isinstance(digests, list) or len(digests) > MAX_CHANGES or not all(_sha256(v) for v in digests)
            or len(set(digests)) != len(digests)):
        raise LifecycleError("Invalid plugin set candidates")
    if supplied is not None:
        pins = lock_rows(supplied, install=True)
        if not set(digests) <= {r["sha256"] for r in pins}:
            raise LifecycleError("SET_ARCHIVE_CHANGED")
        digests = [r["sha256"] for r in pins]
    else:
        pins = None
    if not digests:
        raise LifecycleError("SET_NO_SELECTION")
    cache = {}
    _, live, _ = store._resolve(state, cache)
    packages = {m.id: cache[state["plugins"][m.id]["packageSha256"]] for m in live}
    requested, changes = set(), {}
    for i, digest in enumerate(digests):
        package = store._verified(digest, cache)
        if isinstance(package, Exception):
            label = pins[i]["pluginId"] + "@" + pins[i]["version"] if pins else digest
            raise LifecycleError("SET_MISSING: " + label) from package
        pid = package.manifest.id
        if pid in requested:
            raise LifecycleError("Duplicate package identity: " + pid)
        requested.add(pid)
        record = state["plugins"].get(pid, {})
        if pid in packages and packages[pid].sha256 == digest and pid not in refresh:
            continue
        if not _eligible(package, record) or pid in state.get("marketplaceMigrations", {}):
            raise LifecycleError("SET_UNSUPPORTED: " + pid)
        review = store._review(package, state)
        if review.get("activationBlocked"):
            raise LifecycleError(pid + ": " + review["activationBlocked"])
        changes[pid] = review
        packages[pid] = package
    if len(changes) > MAX_CHANGES:
        raise LifecycleError("SET_LIMIT")
    local = {pid for pid, row in state["plugins"].items() if "localPublisher" in row}
    local.update(pid for pid, review in changes.items() if review.get("localReview"))
    for pid, p in packages.items():
        for dep, _ in p.manifest.dependencies:
            if dep in local:
                raise LifecycleError(f"LOCAL_DEPENDENCY_NOT_ALLOWED: {pid} -> {dep}")
    if sum(len(p.manifest.entries) for p in packages.values()) > MAX_PLAN_ENTRIES:
        raise LifecycleError("Too many enabled entries")
    graph = diagnose([p.manifest for p in packages.values()])
    lock = _lock(packages, requested)
    if supplied is not None and lock != supplied:
        raise LifecycleError("SET_ARCHIVE_CHANGED")
    affected = {p["pluginId"] for p in lock["artifacts"]}
    return {"revision": state["revision"], "lock": lock,
            "links": [row for row in graph["links"] if {row["consumer"], row["provider"]} & affected],
            "reviews": [changes[pid] for pid in graph["activationOrder"] if pid in changes]}


def plan(store, digests, lock=None, *, refresh=(), reserve=False):
    with store._locked() as state:
        result = _plan(store, state, digests, lock, refresh)
        if reserve:
            try:
                for review in result["reviews"]:
                    review["lease"] = store.archives.reserve(review["packageSha256"])
            except BaseException:
                for review in result["reviews"]:
                    if "lease" in review:
                        store.archives.release(review["lease"])
                raise
        return result


def begin(store, body, validate, *, refresh=()):
    with store._locked() as before:
        after = store._next(before, body["revision"])
        result = _plan(store, before, [], body["lock"], refresh)
        items = body["items"]
        if not isinstance(items, list) or not items or len(items) != len(result["reviews"]):
            raise LifecycleError("SET_ARCHIVE_CHANGED")
        previous = {}
        try:
            for index, (item, review) in enumerate(zip(items, result["reviews"], strict=True)):
                if (not isinstance(item, dict) or set(item) != {"digest", "acknowledgement", "decision", "fingerprint"}
                        or item["digest"] != review["packageSha256"]
                        or bool(review.get("localReview")) != (item["decision"] is not None)):
                    raise LifecycleError("SET_ARCHIVE_CHANGED")
                if index:
                    after = store._next(after, after["revision"])
                manifest = store._activate_into(before, after, item["digest"], acknowledgement=item["acknowledgement"],
                                                local_decision=item["decision"], fingerprint=item["fingerprint"])
                validate(manifest)
                previous[manifest.id] = before["plugins"].get(manifest.id)
            after["setTrial"] = {"previous": previous, "appearance": before.get("appearance", {})}
            verify_transition(before, after)
            _, _, failed = store._resolve(after)
            for pid in previous:
                if pid in failed:
                    raise failed[pid]
            store._commit(before, after)
        except BaseException:
            if not store.journal.exists() and store._state() == before:
                store._retire_superseded(after, before)
            raise
        return after


def finish(store, revision, *, healthy):
    with store._locked() as state:
        if not state.get("setTrial"):
            raise RevisionConflict("Set observation ended")
        after = store._next(state, revision, settling=True)
        if healthy:
            _, _, failed = store._resolve(state)
            healthy = not failed.keys() & state["setTrial"]["previous"].keys()
        if healthy:
            del after["setTrial"]
        else:
            restore_records(after)
        store._commit(state, after)
        return after, healthy


async def activate_set(runtime, body, cutover):
    """Keep the original startup and reconciliation path for each member."""
    async with cutover:
        if not runtime.ready or runtime.safe_mode:
            raise LifecycleError("SET_NEEDS_READY_HOST")
        state = await asyncio.to_thread(begin, runtime.store, body, runtime.validate_activation,
                                        refresh=set(runtime.held))
        previous = state["setTrial"]["previous"]
        healthy = False
        failures = {}
        try:
            await runtime.reconcile()
            if any(e.kind == "sidecar" for pid in previous if pid in runtime.packages
                   for e in runtime.packages[pid]["manifest"].entries):
                await asyncio.sleep(0.5)
                await runtime.reconcile()
            for pid in previous:
                package = runtime.packages.get(pid)
                if (not package or not package["coreReady"] or pid in runtime.errors
                        or package["identity"].generation != state["plugins"][pid]["generation"]):
                    failures[pid] = runtime.errors.get(pid) or "SERVICE_UNAVAILABLE"
            healthy = not failures
        finally:
            settled, healthy = await asyncio.to_thread(finish, runtime.store, state["revision"], healthy=healthy)
            await runtime.reconcile()
        return {"revision": settled["revision"], "status": "active" if healthy else "rolled-back", "errors": failures}
