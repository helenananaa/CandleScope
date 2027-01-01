# Composing public extensions

These additions target the public-extension host after P14. They are optional. Old manifests retain their exact identity, fields and version pins. Older hosts reject an unfamiliar field during review.

## Compatible service versions

On a series import or service use, keep `version` as the inclusive lower bound and optionally declare `beforeVersion` as the exclusive upper bound. For example, `"version": "1.2.0", "beforeVersion": "1.3.0"` accepts 1.2.3. Both endpoints and the installed version must be plain stable three-part versions. A range cannot include a different major. Omit the upper bound for an exact match, including an exact prerelease. All imports from one provider must agree.

The host checks the installed version, audience, asset bindings or method schema and protocol, then requires a grant for that concrete pair of activations. Upgrading either endpoint ends that grant. Range membership alone never reinstates it. Matching optional links participate in cycle detection. Hard dependencies still require exact versions.

## Numeric outputs of a layered series

A published series indicator with layers can opt into `numericOutputs` in its configuration. This is an object mapping every plotted ID, including `value`, to a distinct stable local contribution ID. For example, `"numericOutputs": {"value":"daily-score","volume":"daily-count"}`. Keep the IDs stable across releases. The map is signed with the declaration. The total number of contributions after expansion must fit the manifest budget of 16.

The host derives individual indicator projections on the same entry, field, timestamps, unit and expiry as the corresponding plot. It never invokes extra code for a projection. A scanner can refer to the stable projection ID. A service can export its declared source field under the existing explicit audience and license rules. Live charts and alerts use approved live observations. Replay, research scans and offline strategies require an independently approved release archive with matching asset and coverage. Replaying the group uses one verified projection per line. Missing data stays missing. Fills and markers are presentation only. An arbitrary calculation on live bars, a calendar-only estimate or an imported service cannot gain historical eligibility through this declaration.

Validate with the paired funding and metrics examples, equal and exclusive endpoints, an incompatible protocol and a cycle. The layered example must return the same values for each approved consumer at the same UTC opening, including revisions and missing data. A revoked or changed activation must be rejected.

## Standalone author commands

Run `candlescope-plugin check consumer provider` on source directories, manifest files or archives. This is an offline compatibility report, not permission to run. Project directories are bundled in a temporary directory and checked for invalid data, layouts, release history and events. The same checks run on archives. An individual JSON input checks declarations alone and is listed under `manifestOnly`. Incompatible and absent optional links appear with a reason. Pass `--strict` to fail a build if any link is unresolved. Hard dependency failures always fail the check. Use `--previous old.cspkg` for a same-ID update comparison.

Use `candlescope-plugin lab-pair provider consumer` to exercise two restricted, zero-permission projects in a disposable host. It selects the first declared market or each widget's defaults, approves only the named pair inside the test profile, queries live data or methods, opens and closes subscriptions, revokes grants and checks teardown. It skips command widgets unless the author explicitly passes `--commands`. No trading, full-trust entries or network access. Report fields include negotiated protocols, row counts, fingerprints of results and cleanup state. This mode requires the same isolated runtime as the desktop preview.

Pass `--upgrade-to provider-next` to rehearse a compatible update to a higher provider version. The lab holds the test grants open during the switch, verifies stale review IDs are rejected, then approves the new instance and repeats its calls. Compare `calls` with `upgrade.calls`. Only the temporary profile is affected.

Install the two matching local wheels with `python -m pip install PATH_TO_SDK_WHEEL PATH_TO_TOOLS_WHEEL`. List the templates with `candlescope-plugin scaffold --help`. Copy test data with `candlescope-plugin fixture pages pages.json`. See the [walkthrough and platform matrix](../../../docs/PLUGIN_AUTHOR_TOOLS_zh.md) for a clean installation, typed paging and the complete paired exercise.
