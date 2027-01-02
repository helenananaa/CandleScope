# Scanner and point-in-time research contract

[ADR-PLUGIN-003](../../../docs/adr/ADR-PLUGIN-003-public-extension-platform.md)
and [#1050](https://github.com/helenananaa/CandleScope/issues/1050).
A `scanner/1` contribution describes how to screen a published numeric
[projection](live-studies.md). The host performs selection, comparison and
presentation. A scan does not invoke a second plugin function or grant
new capabilities. A user starts each run.

```json
{
  "id": "leaders",
  "kind": "scanner/1",
  "entryId": "source",
  "configuration": {
    "title": "Activity leaders",
    "indicator": "activity",
    "assets": ["BTC", "ETH", "SOL", "ADA", "DOT", "BNB"],
    "operator": "gte",
    "threshold": 50,
    "modes": ["live", "research"]
  }
}
```

## Inputs

Use a restricted `hostApiVersion: 2` package. The indicator, series and
scanner must share the entry. Use `indicator/1` with a field input. Its
`unit`, `maxAgeMs` and exact asset bindings are authoritative. Declare
1–24 unique assets. Multiple chart mappings of one asset consume one
reader. `gt`, `gte`, `lt` and `lte` compare the raw value to a finite
threshold in that field's unit. The user may narrow the set or change
the comparison. Defaults never trigger reads on activation.

- `live` uses `series-provider/1` with published timing or a separately
  approved [import](services.md). A live read may spend provider credits.
  Existing credential, caching, cancellation and grant checks still apply.
- `research` additionally requires a local published archive and an approved
  [P4 snapshot](../../../docs/PLUGIN_RELEASE_HISTORY_zh.md). Imports remain
  live-only. The signed data must cover the requested interval for each
  asset separately. An unapproved archive cannot fall back to a live query.
- Declare `["live"]`, `["research"]` or `["live","research"]`.
  No support for period-end estimates, arbitrary close windows, replay
  sessions, execution, alerts or orders through this interface.

## Time and results

All times are UTC epoch milliseconds. A live scan uses a single host cutoff.
Research compares an inclusive start and end and samples 17 evenly spaced
instants including both endpoints. At each point the host takes the most
recent period and revision that was visible then. An observation-based
archive also waits for first observation. The value expires at the exact
maximum age. A correction for a previous period cannot replace a later
period. Samples describe those instants, not every intervening event.

Only a numeric reading can match, including an actual zero. Missing,
withdrawn, unreleased, expired, uncovered and failed rows remain distinct.
Research receipts identify the package, archive, per-asset snapshots, query
and evaluator so that the same inputs can be checked again. Instance ids
and approvals are transient. Replacing, disabling or revoking a participant
invalidates the run. A saved result is never an activation credential.

## Compatibility

Existing packages do not start scanning on upgrade. Older hosts reject
unknown contribution kinds. The current language adapters share the
unified entry and `series.read` protocols. The new TypeScript path is a
host-qualified, restricted sidecar for permission-free data. No retired
SDK, interpreter fallback or marketplace entitlement is implied.

## Verification

Exercise the examples through the real installed-package path. Compare
the Python and TypeScript live rows and point-in-time decisions, including
zero, missing values and corrections. Reject unsupported runtimes, malformed
profiles and cross-entry access. Test overload, cancellation, authorization
changes during a run, removal and restart. Record platform-specific evidence
separately from portable SDK tests.

## Build the same study in two languages

Use the backend interpreter and the matching source checkout. Run from
the repository root. The following PowerShell commands use new paths for
author code, signing material and build artifacts. A real publisher keeps
the private key separate from source and backups of public artifacts.

```powershell
$tool = 'backend/scripts/unified_plugin.py'
python $tool scan-support
python $tool scaffold activity-py --template activity-scan --plugin-id lab.activity-py --name 'Activity in Python'
python $tool scaffold activity-ts --template activity-scan-ts --plugin-id lab.activity-ts --name 'Activity in TypeScript'
python $tool keygen --key author.key --public author.pub
python $tool build activity-py activity-py.cspkg --publisher lab.studies --key author.key --include-python-sdk
python $tool build activity-ts activity-ts.cspkg --publisher lab.studies --key author.key
$fingerprint = (Get-Content author.pub -Raw | ConvertFrom-Json).keyId
python $tool verify-local activity-ts.cspkg --publisher lab.studies --plugin-id lab.activity-ts --fingerprint $fingerprint
```

The [shared example](../../../examples/unified-plugins/activity-scan) uses
synthetic scores and a signed-in-package release archive. The two scaffold
commands produce independent directories. Both use the same field, unit,
market bindings, revision evidence and host evaluator. Use the generated
directory for packaging. The TypeScript template adds the
[standalone adapter](../typescript/series.mts) as `candlescope.mts` and
changes the sidecar entry to `node-module` with path `source.mts`.

- **Python** implements `StudyPlugin.read(source, asset)`. The public
  [study SDK](live-studies.md) supplies the dispatcher. A separately
  authorized provider can use the host HTTPS gateway.
- **TypeScript** calls `await serveSeries("source", reader)`. The reader
  receives the series ID, a bound asset and an `AbortSignal`. Return an
  array of `Observation` or a promise for one. Stop pending work when
  cancelled. Use erasable types, ESM and explicit file extensions. Write
  no logs to stdout, which carries bounded JSONL protocol frames.
- **Both** return up to 4,096 observations and 16,384 field values, within
  a 1 MiB control frame. Include `eventTimeMs`, `availableAtMs`, a
  nonnegative integer `revision` and `values` with exactly the declared
  finite numeric fields or explicit nulls. Use safe integers for clocks
  and revisions. Preserve zero. Publication cannot precede the event.
  Duplicate period/revision pairs are rejected. A missing period has no
  synthetic zero. The host validates replies independently of the SDK.

`scan-support` reports the local platform, isolation profile and pinned Node
binary check. This preflight grants no authority and starts no sidecar.
`verify-local` checks the package and expected author, without installing it.
Install in a [publisher preview](../../../docs/PLUGIN_LOCAL_PUBLISHERS_zh.md)
and check the complete fingerprint over an independent trusted channel.
Use [the UI walkthrough and platform matrix](../../../docs/PLUGIN_SCANNERS_zh.md)
for the separate release archive decision.

## Host requests and receipts

The [JSON Schema](../schemas/scanner-1.json) covers the declaration.
`Manifest.from_wire` also checks references, entry boundaries, timing
and archive eligibility. A package may contain at most 16 contributions.
Thresholds are finite numbers with magnitude at most 9,007,199,254,740,991.

The authenticated desktop reads `scanners` from the extension catalog.
Only the host UI submits a user action to
`POST /api/v2/plugins/manage/unified/extensions/scan`. The fields below
document the host contract for reviewers. Plugin code never needs
management credentials or approval handles.

| Mode | Required fields |
| --- | --- |
| Both | `pluginId`, `id`, `instanceId`, `credentialRevision`, `mode`, `assets`, `operator`, `threshold` |
| Research only | `fromMs`, `throughMs`, `approvalId`, all required. Interval length at least 16 ms, inclusive end no later than host time |

The live cutoff is captured before dispatch. Values published later
become eligible on a subsequent run. A read can reuse the source's TTL
cache. Research evaluates `fromMs + floor((throughMs - fromMs) * i / 16)`
for `i = 0 … 16` using pinned releases only. The end reading determines a
match. Displayed change is end minus start in the same unit, and requires
two numeric endpoints. Sorting and filtering issue no requests.

`candlescope.scan/1` reports the evaluator, package identity, scanner,
indicator, field, unit, mode, rule, end time and ordered rows. Research
adds the start and archive SHA-256. A successful row contains a `reading`
with state, value, event time, visibility time and revision. A live row
includes the host's `observedAtMs`. Research includes `before`, `basis`,
`snapshotId` and the 17 `samples`. A row with an error has only `asset`,
`error` and `matched: false`. Never interpolate across missing points.

`receiptId` is the canonical SHA-256 of this result before adding the
receipt ID, `instanceId` and `generation`. It is a comparison aid.
Delivery still requires a current instance, credential revision and any
applicable approval. A new package, different query order or changed
archive can change the digest. Compare the two examples by row meaning,
since their package identities differ.

Four scans can run concurrently across the host, with at most one per
entry instance and two workers per scan. A source call has 8 seconds and
a run has 24 seconds. Busy, invalid, unavailable and uncovered rows stay
distinct. Authentication failures, missing credentials and rate limiting
stop new reads. Unstarted assets show `NOT_REQUESTED`. In-flight reads
may finish. Cancellation releases only this caller's share of a coalesced
read. Changing the approval or instance invalidates the result.

## Qualified execution

| Entry | Live | Research | Scope |
| --- | --- | --- | --- |
| Restricted Python | Yes | Reviewed archive | Windows AppContainer, same package and entry |
| Restricted TypeScript | Yes | Reviewed archive | Windows x64, one permission-free Node entry, no market installation |
| Declarative consumer | Approved import | No | Only the granted live field and bindings |
| Other platforms and engines | No new qualification | No new qualification | Portable SDK tests alone do not establish host isolation |

The [host decision](../../../docs/adr/ADR-PLUGIN-004-restricted-typescript.md)
specifies the exact Node binary policy, permission limits and cleanup.
Extensions do not supply the interpreter. Missing or changed binaries
prevent activation. The host never grants extra privileges to work
around a missing runtime.
