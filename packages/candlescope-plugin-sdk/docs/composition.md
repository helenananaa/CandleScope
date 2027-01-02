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

## Resolve and lock inputs

```text
candlescope-plugin check dashboard --pool activity --strict --lock-out source.lock.json
candlescope-plugin check dashboard --pool activity --strict --locked source.lock.json
candlescope-plugin check dashboard.cspkg activity.cspkg --strict --lock-out install.lock.json
```

Each positional project is required. Each repeatable pool argument is one source project or package file. Follow exact dependency pins. With strict checking also resolve the provider interface, caller, asset, mode and version of each optional link. Prefer the latest compatible version. Fail on missing pins, different candidates of the same ID and version, incompatible constraints, cycles or search budget exhaustion. Without strict checking unresolved optional links remain diagnostics.

A lock has schema `candlescope.plugin-set/1` and an ordered `artifacts` array. Each entry contains only `pluginId`, `version`, `kind` and `sha256`. Use SDK activation order. For kind `source` use the canonical digest of the bundle file index. For kind `archive` use the exact complete cspkg digest. Loose manifests cannot be locked. Source locks cannot be installed. A changed input requires a new lock. Existing output files are never overwritten.

A desktop plan verifies supplied local archives and eligible retained copies against the current registry. In a lock-based restore all rows must match. Stable active entries can satisfy a pin without reinstallation. Supply any missing archives separately. Plans expose exact inputs, affected dependents and unresolved optional links. Each change still needs signature verification and explicit review. A lock supplies no authority or independent fingerprint. No resolver downloads or runs an artifact. A local signer cannot satisfy another package's hard dependency.

One managed set switch can change up to 16 restricted, signed data and sidecar packages using the lifecycle journal. Only settled packages may receive user grants. A failed health check or interrupted switch restores the previous selection before normal startup. Restore cannot extend approvals or start packages with expired authority. It covers the registry and package selection. External effects, active jobs, credentials, service grants, databases and arbitrary plugin state are outside the set. Startup hooks, full trust, development and marketplace activations retain their existing distribution paths.

### Optional local view preferences

Save a separate `candlescope.plugin-profile/1` JSON containing the exact lock and inert view preferences only by explicit choice. Scope is limited to the most recent layout per workspace and scanner drafts (including selected assets and thresholds). Before writing, recheck the active package bytes, view pin, declared controls, scanner fields and limits. A workspace layout is a fallback for charts without their own saved layout. Scanner drafts replace the corresponding preset options. The profile contains no chart identifiers, open-panel flags, auto-run switches, approval receipts, worker identifiers, responses or credentials. Applying packages and importing settings are two separate user actions.

## Author diagnostics and graph rehearsal

`doctor [PROJECT ...]` checks the local build, host contract, supported profiles, static links and runtime prerequisites without executing code. It cannot prove that an operating system will start an isolated sidecar. A strict check and the target desktop remain the authority.

`lab-graph PROJECT PROJECT ... [--commands] [--report PATH.html]` rehearses up to 16 independently signed, restricted, zero-permission source trees together using the desktop set transaction in a disposable profile. Include each participant of an explicitly compatible series or method link. No genuine user data, credentials, external transports, marketplace installs, arbitrary process arguments or full-trust projects are supported. A TypeScript published series may export a restricted redistributable field using the same service broker and original host read protocol. Use the shared-releases-ts scaffold with release-desk. TypeScript execution requires the qualified Windows x64 binary and unchanged sandbox constraints.

An exercise records a consumer, provider, link, operation, protocol, duration, count and digest. A command widget is skipped unless explicitly selected. A successful run must close leases, revoke links and stop processes. A static HTML report is optional. It contains no response bodies, caller-supplied secrets or grants. A source or plan error fails before activation. A startup or call failure must report the failed stage. Existing lab-pair and its upgrade rehearsal remain supported.
