"""Offline resolution over explicit, validated package inputs. Never grants authority."""
from __future__ import annotations

import re
from dataclasses import dataclass

from .compatibility import accepts_version
from .diagnostics import diagnose
from .manifest import METHOD_USE, SERIES_IMPORT, Manifest, identifier, version
from .planning import MAX_PLAN_PLUGINS, PlanError, activation_order
from .public_api import ENUMS

LOCK_SCHEMA = ENUMS["SetSchema"][0]
MAX_STEPS = 2048
_DIGEST = re.compile(r"sha256:[a-f0-9]{64}")


@dataclass(frozen=True)
class Candidate:
    manifest: Manifest
    kind: str
    digest: str | None

    def pin(self):
        if self.kind == "manifest":
            raise PlanError(f"Require full source or archive to lock {self.manifest.id}")
        return {"pluginId": self.manifest.id, "version": self.manifest.version,
                "kind": self.kind, "sha256": self.digest}


def lock_rows(lock, *, install=False):
    if (not isinstance(lock, dict) or set(lock) != {"schema", "artifacts"} or lock["schema"] != LOCK_SCHEMA
            or not isinstance(lock["artifacts"], list) or not 1 <= len(lock["artifacts"]) <= MAX_PLAN_PLUGINS):
        raise PlanError("Invalid plugin set")
    seen = set()
    for row in lock["artifacts"]:
        if (not isinstance(row, dict) or set(row) != {"pluginId", "version", "kind", "sha256"}
                or row["kind"] not in ("source", "archive") or (install and row["kind"] != "archive")
                or not isinstance(row["sha256"], str) or not _DIGEST.fullmatch(row["sha256"])):
            raise PlanError("Invalid set entry or missing archive pin")
        pid = identifier(row["pluginId"], "set.pluginId")
        version(row["version"], "set.version")
        if pid in seen:
            raise PlanError(f"Duplicate set entry for {pid}")
        seen.add(pid)
    return lock["artifacts"]


def make_lock(candidates):
    ordered = activation_order(c.manifest for c in candidates)
    by_id = {c.manifest.id: c for c in candidates}
    lock = {"schema": LOCK_SCHEMA, "artifacts": [by_id[m.id].pin() for m in ordered]}
    lock_rows(lock)
    return lock


def _eligible(candidate, requirements, pins):
    pid = candidate.manifest.id
    if pins is not None and (pid not in pins or candidate.pin() != pins[pid]):
        return False
    for _, ver, upper in requirements:
        spec = {"version": ver, **({"beforeVersion": upper} if upper else {})}
        if not accepts_version(spec, candidate.manifest.version):
            return False
    return True


def resolve(roots, pool=(), *, services=False, locked=None):
    """Find an exact graph. Optional service ranges are the only floating edges."""
    if not roots or len(roots) + len(pool) > MAX_PLAN_PLUGINS:
        raise PlanError("Expected between 1 and 256 inputs")
    pins = {p["pluginId"]: p for p in lock_rows(locked)} if locked is not None else None
    candidates = {}
    for value in (*roots, *pool):
        m = value.manifest
        key = m.id, m.version
        if key in candidates:
            raise PlanError(f"Duplicate candidate for {m.id}@{m.version}")
        candidates[key] = value
    selected = {c.manifest.id: c for c in roots}
    if len(selected) != len(roots):
        raise PlanError("Duplicate root plugin identity")
    if pins is not None:
        for pid, pin in pins.items():
            candidate = candidates.get((pid, pin["version"]))
            if not candidate or candidate.pin() != pin:
                raise PlanError(f"Locked input changed or missing: {pid}@{pin['version']}")
    budget = MAX_STEPS

    def search():
        nonlocal budget
        budget -= 1
        if budget < 0:
            raise PlanError("Resolution budget exceeded. Pin the required versions explicitly.")
        needed = {}
        for project in selected.values():
            manifest = project.manifest
            for pid, ver in manifest.dependencies:
                needed.setdefault(pid, []).append((manifest.id, ver, None))
            if services:
                for item in manifest.contributions:
                    if item.kind in (METHOD_USE, SERIES_IMPORT):
                        spec = item.configuration
                        needed.setdefault(spec["provider"], []).append(
                            (manifest.id + "/" + item.id, spec["version"], spec.get("beforeVersion"))
                        )
        missing = None
        choices = []
        for pid, requirements in sorted(needed.items()):
            matches = [selected[pid]] if pid in selected else [v for (name, _), v in candidates.items() if name == pid]
            viable = [c for c in matches if _eligible(c, requirements, pins)]
            if not viable:
                want = ", ".join(f"{name} needs {pid}@{v}" + (f"..<{end}" if end else "")
                                 for name, v, end in requirements)
                return None, f"{want}. Available: " + (", ".join(c.manifest.version for c in matches) or "none")
            if pid not in selected and (missing is None or len(viable) < len(choices)):
                missing, choices = pid, viable
        if missing is None:
            for c in selected.values():
                if error := c.manifest.missing_capabilities():
                    return None, f"{c.manifest.id}: {error}"
            try:
                result = diagnose([c.manifest for c in selected.values()])
            except PlanError as exc:
                return None, str(exc)
            if services and not result["compatible"]:
                return None, ", ".join(f"{row['consumer']}/{row['id']} -> {row['provider']}: {row['reason']}"
                                       for row in result["links"] if row["reason"])
            return [selected[pid] for pid in result["activationOrder"]], None
        # More than one matching version implies a stable service interval.
        if len(choices) > 1:
            choices.sort(key=lambda c: tuple(map(int, c.manifest.version.split("."))), reverse=True)
        for candidate in choices:
            selected[missing] = candidate
            answer, reason = search()
            del selected[missing]
            if answer:
                return answer, None
        return None, reason

    answer, error = search()
    if not answer:
        raise PlanError(error)
    if locked is not None and make_lock(answer) != locked:
        raise PlanError("The selected graph differs from the lock")
    return answer
