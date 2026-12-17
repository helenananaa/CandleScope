"""Record what the macOS plugin acceptance verified and what it did not (#819).

CI receipts count as the macOS evidence for #351. Whatever this run could not
check is written as 待验 to unverified.json and to the step summary, never as a
pass. A step counts as verified only when GitHub reports it as ``success``.

Usage: macos_unified_plugin_summary.py <unverified.json>  (summary on stdout)
Environment: OUTCOMES ("id=outcome ..."), ARCH, COMMIT, RUN_URL,
PREDECESSOR_REQUESTED ("true"/"false").
"""

import json
import os
import sys
from pathlib import Path

STEPS = (
    ("tracker", "Installed process tracker"),
    ("rust", "Rust aho-corasick build"),
    (
        "candidate",
        "Candidate executor check from the source checkout; the source-level marketplace "
        "policy refuses the restricted sidecar without isolation",
    ),
    ("package", "Unpacked .app, ad-hoc signed; codesign --verify"),
    (
        "installed",
        "Hello Command: install, invoke, full quit, restart, invoke; the bundled Python "
        "indicator computes the same values before and after the restart (sent afresh each "
        "time); restricted aho-corasick imported locally is refused with the isolation message",
    ),
    (
        "takeover",
        "LOCAL_OFFLINE: startup takeover, startup fault, independent disable, restart, "
        "private file unchanged",
    ),
    (
        "pine",
        "Bundled Pine: chart frames, CSV import, queued and native runs, replay snapshot, "
        "restart restore, upgrade, rollback, disable, process cleanup",
    ),
    (
        "marketplace",
        "Marketplace install, upgrade, migration from a Platform v2 predecessor, restart, "
        "manual and health rollback",
    ),
    (
        "predecessor",
        "Migrated profile's plugin data reopened in the preceding packaged application",
    ),
)

# Fixed gaps of a GitHub macOS runner (user decision on #819, 2026-12-14).
ALWAYS_UNVERIFIED = (
    ("dmg-install", "CI tests the unpacked .app; no DMG is built, mounted or installed."),
    (
        "developer-id-signing",
        "The app is ad-hoc signed (build.mac.identity \"-\"); no Developer ID signature exists.",
    ),
    ("notarization", "The app is not notarized (build.mac.notarize false)."),
    (
        "gatekeeper-quarantine",
        "The app is launched by path without a quarantine attribute; Gatekeeper does not assess it.",
    ),
    (
        "cross-release-upgrade",
        "The desktop app is not upgraded from a previous release; only plugin upgrades within one build run.",
    ),
    (
        "live-market-data",
        "Live market data is not asserted. LIVE-mode steps check no market data (the app may "
        "still refresh exchange metadata in the background); only the marketplace step routes "
        "network to a closed local proxy.",
    ),
    (
        "pine-in-chart-windows",
        "Pine runs through scripted chart frames and a replay snapshot; it is not mounted in live "
        "and replay chart windows across several windows.",
    ),
    ("cmd-q", "The scripts end the app by closing it, not with Cmd+Q from the menu."),
    (
        "live-startup-takeover",
        "Startup takeover runs in LOCAL_OFFLINE only; LIVE takeover of the other factories "
        "and non-main windows is #496.",
    ),
    (
        "saved-python-indicator-restore",
        "The Python indicator source is sent again after the restart; restoring a saved "
        "Python indicator from the workspace is not checked.",
    ),
    (
        "installed-marketplace-restricted",
        "The packaged marketplace step uses theme fixtures; no restricted sidecar package is "
        "submitted through the installed app's marketplace.",
    ),
)

# The preceding application cannot open databases the current one moved to a newer schema
# (#914), so the predecessor step reuses only the migrated plugin data.
PREDECESSOR_PLUGIN_DATA_ONLY = (
    "The preceding application reopens only the migrated plugin data (profile/plugins); its "
    "app data, databases, library, HOME and temp folders are new and empty. Going back "
    "across non-plugin database versions follows the restore steps in RELEASE_NOTES.md and "
    "is not checked."
)

RESULT = {"success": "passed", "failure": "failed", "cancelled": "cancelled"}


def restricted_refusal(outcomes):
    """The macOS result for restricted sidecars, claimed only where a step checked it."""
    return {
        "sourceMarketplacePolicy": "refused"
        if outcomes.get("candidate") == "success"
        else "待验",
        "installedLocalImport": "refused; still not enabled after a full restart"
        if outcomes.get("installed") == "success"
        else "待验",
        "installedMarketplace": "待验",
    }


def build(outcomes, arch, predecessor_requested):
    steps, unverified = [], []
    for step_id, check in STEPS:
        outcome = outcomes.get(step_id) or "not reached"
        if step_id == "predecessor" and not predecessor_requested:
            result = "待验"
            unverified.append({
                "id": "predecessor-reopen",
                "status": "待验",
                "reason": "Runs only on workflow_dispatch with verify_predecessor.",
            })
        else:
            result = RESULT.get(outcome, "not run (待验)")
            if outcome != "success":
                unverified.append({
                    "id": step_id,
                    "status": "待验" if outcome in {"skipped", "not reached"} else "未验",
                    "reason": f"Step outcome: {outcome}.",
                })
        steps.append({"id": step_id, "check": check, "outcome": outcome, "result": result})
    if predecessor_requested:
        unverified.append({
            "id": "predecessor-plugin-data-only",
            "status": "待验",
            "reason": PREDECESSOR_PLUGIN_DATA_ONLY,
        })
    other = "x64 (Intel)" if arch == "arm64" else "arm64 (Apple Silicon)"
    unverified.append({
        "id": "other-architecture",
        "status": "待验",
        "reason": f"This run covers {arch} only; {other} needs its own run.",
    })
    unverified.extend(
        {"id": item_id, "status": "待验", "reason": reason}
        for item_id, reason in ALWAYS_UNVERIFIED
    )
    return {
        "platform": "darwin",
        "arch": arch,
        "steps": steps,
        "verified": [step["id"] for step in steps if step["outcome"] == "success"],
        "platformResults": {"restrictedSidecar": restricted_refusal(outcomes)},
        "unverified": unverified,
    }


def markdown(report):
    lines = [
        f"## macOS unified plugin acceptance ({report['arch']})",
        "",
        f"Commit `{report.get('commit', '')}` · [run]({report.get('run', '')})",
        "",
        "| Step | Check | Result |",
        "| --- | --- | --- |",
    ]
    lines += [f"| {s['id']} | {s['check']} | {s['result']} |" for s in report["steps"]]
    refusal = report["platformResults"]["restrictedSidecar"]
    verified = {
        "source marketplace policy": refusal["sourceMarketplacePolicy"],
        "installed app, local import": refusal["installedLocalImport"],
        "installed app, marketplace": refusal["installedMarketplace"],
    }
    note = (
        "Restricted sidecars (macOS has no isolated runtime; refusal is the macOS result): "
        + "; ".join(f"{where}: **{value}**" for where, value in verified.items())
        + "."
    )
    lines += [
        "",
        note,
        "",
        "### 待验 / 未验 (not verified by this run)",
        "",
    ]
    lines += [f"- **{u['id']}** ({u['status']}): {u['reason']}" for u in report["unverified"]]
    return "\n".join(lines) + "\n"


def main():
    outcomes = dict(
        item.split("=", 1) for item in os.environ.get("OUTCOMES", "").split() if "=" in item
    )
    report = build(
        outcomes,
        os.environ.get("ARCH", ""),
        os.environ.get("PREDECESSOR_REQUESTED") == "true",
    )
    report["commit"] = os.environ.get("COMMIT", "")
    report["run"] = os.environ.get("RUN_URL", "")
    target = Path(sys.argv[1])
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    sys.stdout.write(markdown(report))


if __name__ == "__main__":
    main()
