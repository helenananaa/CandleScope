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
