"""Two independently signed, permission-free projects using the real service broker."""
from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path
from types import SimpleNamespace

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from plugin_sdk_isolation import BACKEND_ROOT, pin_in_repo_plugin_sdk

    pin_in_repo_plugin_sdk(BACKEND_ROOT)

from app.plugins.capabilities.series.contract import ExtensionError
from app.plugins.lifecycle import PackageStore, build_package, grants
from app.plugins.lifecycle.local_publishers import LocalPublishers
from candlescope_plugin_sdk.unified.diagnostics import diagnose
from scripts.plugin_lab import SDK, _environment
from scripts.plugin_lab_scenario import LabError, digest, require, wire
from scripts.plugin_signing import SigningKey


def validate_pair(manifests):
    provider, consumer = manifests
    for spec in manifests:
        require(spec.trust == "restricted" and not spec.commands and not spec.dependencies
                and not spec.permissions and spec.host_api_version == 2, "UNSUPPORTED_PAIR")
    require(all(e.kind == "data" for e in consumer.entries)
            and any(e.kind == "sidecar" for e in provider.entries)
            and all(e.kind == "data" or (e.kind == "sidecar" and e.runtime == "python-module")
                    for e in provider.entries), "UNSUPPORTED_PAIR")
    report = diagnose(manifests)
    require(report["links"] and report["compatible"] and all(
        row["provider"] == provider.id and row["consumer"] == consumer.id for row in report["links"]
    ), "INCOMPATIBLE_PAIR")
    return report


def _check_upgrade(packages):
    from app.plugins.trust import version_key

    original, consumer, replacement = packages
    require(replacement.publisher_id == original.publisher_id and replacement.signer_id == original.signer_id
            and replacement.manifest.id == original.manifest.id
            and version_key(replacement.manifest.version) > version_key(original.manifest.version), "INVALID_UPGRADE")
    validate_pair([replacement.manifest, consumer.manifest])


def run_pair(provider, consumer, *, commands, upgrade_to=None):
    with tempfile.TemporaryDirectory(prefix="cs-pair-") as scratch:
        root = Path(scratch)
        packages = []
        signer = SigningKey.generate().bundle_signer("lab.provider")
        for name, source in (("provider", provider), ("consumer", consumer)):
            result = build_package(source, root / (name + ".cspkg"),
                                   signer=signer if name == "provider" else SigningKey.generate().bundle_signer("lab.consumer"),
                                   python_sdk=SDK if name == "provider" else None)
            packages.append(result)
        validate_pair([p.manifest for p in packages])
        if upgrade_to is not None:
            packages.append(build_package(upgrade_to, root / "upgrade.cspkg", signer=signer, python_sdk=SDK))
            _check_upgrade(packages)
        try:
            process = subprocess.run(
                [sys.executable, "-I", "-B", "-X", "utf8", str(Path(__file__).resolve())],
                cwd=root, env=_environment(root), input=wire({
                    "packages": [p.sha256 for p in packages], "commands": commands,
                }), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=120, check=False,
            )
        except subprocess.TimeoutExpired:
            raise LabError("WORKER_TIMEOUT") from None
        require(not process.returncode and 0 < len(process.stdout) <= 1024 * 1024, "WORKER_FAILED")
        result = json.loads(process.stdout.splitlines()[-1])
        print(wire(result).decode())
        return 0 if result["status"] == "passed" else 2


async def exercise(ext, link, commands):
    from app.plugins.capabilities.series.methods import call

    request = link["request"]
    mode = request["mode"]
    row = {"service": request["service"], "mode": mode, "protocol": link.get("protocol")}
    if mode == "command" and not commands:
        return {**row, "skipped": "EXPLICIT_COMMAND_REQUIRED"}
    decision = {k: link[k] for k in ("pluginId", "id", "reviewId")}
    await ext.services.review({**decision, "approved": True, **{
            k: link["request"][k] for k in ("additionalModes",) if k in link["request"]
        }})
    entries, links = await ext.discovery()
    current = next(r for r in links if r["id"] == link["id"])
    require(current["approved"], "APPROVAL_FAILED")
    try:
        if mode == "live":
            source = next(c for c in entries if c["pluginId"] == link["pluginId"] and c["id"] == link["id"])
            binding = request["bindings"][0]
            market = {k: binding[k] for k in ("exchange", "marketType", "symbol")}
            target = {k: source[k] for k in ("pluginId", "id", "instanceId", "credentialRevision")}
            result = (await ext.query({**target, "mode": "live", "market": market}))["result"]
            values = result["observations"]
        else:
            desk = next(c for c in entries if c["kind"] == "workspace/1"
                        and any(w["method"] == link["id"] for w in c["configuration"]["widgets"]))
            controls = {c["id"]: c["default"] for c in desk["configuration"]["controls"]}
            target = {"pluginId": link["pluginId"], "workspace": desk["id"], "viewKey": desk["viewKey"],
                      "instanceId": desk["instanceId"], "id": link["id"], "reviewId": current["reviewId"]}
            inputs = {i["id"]: controls[i["id"]] for i in request["inputs"]}
            body = {**target, "inputs": inputs, "action": "open" if mode == "subscription" else mode}
            if mode == "command":
                body["requestId"] = uuid.uuid4().hex
            result = await call(ext.services, body, command=mode == "command")
            values = result["rows"]
            if mode == "subscription":
                await call(ext.services, {**target, "action": "close", "subscription": result["subscription"]})
        return {**row, "rows": len(values), "result": digest(values)}
    finally:
        await ext.services.review({**decision, "reviewId": current["reviewId"], "approved": False})


async def _upgrade(rt, packages, commands):
    from app.plugins.lifecycle.activation import activate_observed

    current, _, pkg = packages
    ext = rt.providers.extensions
    _, links = await ext.discovery()
    # Keep a live grant during the switch to prove it cannot survive a new
    # identity. A command is never authorized without explicit opt-in.
    held = [row for row in links if commands or row["request"]["mode"] != "command"]
    for link in held:
        decision = {k: link[k] for k in ("pluginId", "id", "reviewId")}
        await ext.services.review({**decision, "approved": True, **{
            k: link["request"][k] for k in ("additionalModes",) if k in link["request"]
        }})
    _, links = await ext.discovery()
    require(sum(r["approved"] for r in links) == len(held), "APPROVAL_FAILED")
    review = rt.store.review(pkg.sha256)
    local = review["localReview"]
    outcome = await activate_observed(rt, {
        "digest": pkg.sha256, "revision": review["registryRevision"], "decision": local["decision"],
        "fingerprint": pkg.signer_id if local["requiresFingerprint"] else None,
        "acknowledgement": grants.acknowledgement(pkg.manifest, pkg.sha256),
    }, asyncio.Lock())
    status = outcome["activation"]["status"]
    require(status == "active", "UPGRADE_ROLLED_BACK" if status == "restored" else "UPGRADE_FAILED")
    _, renewed = await ext.discovery()
    prior = {r["id"]: r["reviewId"] for r in links}
    require({row["id"] for row in renewed} == set(prior)
            and all(not row["reason"] and not row["approved"] and row["reviewId"] != prior[row["id"]]
                    for row in renewed), "STALE_APPROVAL")
    for row in links:
        if not row["approved"]:
            continue
        try:
            await ext.services.review({k: row[k] for k in ("pluginId", "id", "reviewId")} | {"approved": False})
        except ExtensionError as exc:
            require(str(exc) == "ACTIVATION_CHANGED", "UNEXPECTED_REVIEW_RESULT")
        else:
            raise LabError("STALE_APPROVAL")
    return {
        "from": current.manifest.version, "to": pkg.manifest.version, "grantsInvalidated": len(held),
        "calls": [await exercise(ext, row, commands) for row in renewed],
    }


async def worker(root, doc):
    from app.plugins.lifecycle.runtime import UnifiedRuntime
    from app.plugins.security import delete_appcontainer_profile, sandbox_profile_name
    from scripts.plugin_lab_worker import Fixtures, MemoryVault

    vault = MemoryVault()
    store = PackageStore(root / "store", local_publishers=LocalPublishers(root / "store", vault=vault))
    staged = []
    for i, name in enumerate(("provider", "consumer")):
        pkg, _ = store.stage_restoring(root / (name + ".cspkg"), for_review=True)
        require(pkg.sha256 == doc["packages"][i] and pkg.publisher_id == "lab." + name, "CANDIDATE_CHANGED")
        staged.append(pkg)
    validate_pair([p.manifest for p in staged])
    if len(doc["packages"]) == 3:
        replacement, _ = store.stage_restoring(root / "upgrade.cspkg", for_review=True)
        require(replacement.sha256 == doc["packages"][2], "CANDIDATE_CHANGED")
        staged.append(replacement)
        _check_upgrade(staged)
    for pkg in staged[:2]:
        review = store.review(pkg.sha256)
        store.activate(pkg.sha256, expected_revision=review["registryRevision"],
                       acknowledgement=grants.acknowledgement(pkg.manifest, pkg.sha256),
                       local_decision=review["localReview"]["decision"], fingerprint=pkg.signer_id)
    rt = UnifiedRuntime(SimpleNamespace(state=SimpleNamespace()), store)
    Fixtures([]).install(rt)
    try:
        await rt.start()
        require(not rt.errors and bool(rt.running), "ISOLATED_START_FAILED")
        ext = rt.providers.extensions
        _, links = await ext.discovery()
        require(bool(links) and all(not r["approved"] for r in links), "INVALID_INITIAL_APPROVAL")
        results = [await exercise(ext, r, doc["commands"]) for r in links]
        change = await _upgrade(rt, staged, doc["commands"]) if len(staged) == 3 else None
        require(not any(v.token or v.jobs or v.methods.feeds for v in ext.services.links.values())
                and not ext.services.waiters and not ext._running, "RESOURCE_LEAK")
    finally:
        try:
            await rt.stop()
        finally:
            if sys.platform == "win32":
                profiles = [sandbox_profile_name(p.manifest.id, p.sha256, int(p.manifest.version.split(".")[0]))
                            for p in staged[::2]]
                await asyncio.gather(*(asyncio.to_thread(delete_appcontainer_profile, key) for key in profiles))
    require(not rt.running, "RESOURCE_LEAK")
    return {"status": "passed", "calls": results, "activeGrants": 0, "running": 0,
            **({"upgrade": change} if change else {})}


if __name__ == "__main__":
    try:
        result = asyncio.run(worker(Path.cwd(), json.loads(sys.stdin.buffer.read(4096))))
    except LabError as exc:
        result = {"status": "failed", "error": exc.code}
    except ExtensionError as exc:
        result = {"status": "failed", "error": str(exc)}
    except (OSError, ValueError, RuntimeError) as exc:
        result = {"status": "failed", "error": type(exc).__name__}
    print(wire(result).decode())
