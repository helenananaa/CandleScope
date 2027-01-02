# Published series in historical decisions

ADR-PLUGIN-003 §4 and [issue #1041](https://github.com/helenananaa/CandleScope/issues/1041).
This additive extension of `series-provider/1` needs a host and SDK that understand
`historyEntry`. Existing live manifests and saved indicator ids keep their meaning.
Older hosts reject the new field. There is no new executable entry or permission.

A source with `timing: "published"` may name **one** JSON
`data` entry of the same signed package in `configuration.historyEntry`. It must
map markets explicitly to archived assets. Keep the regular live sidecar and
`indicator/1` field projections. The live sidecar can read the same file.
See [the working package](../../../examples/unified-plugins/public-releases).
Use `candlescope_plugin_sdk.unified.history.validate_history` to preflight the
decoded document. Pass a single ledger or an array of up to 128 ledgers with
distinct asset keys. The validator returns a dictionary indexed by asset.
The existing 256 KiB data limit, 4096 records and 16384 cells apply to the
whole file. Each asset gets its own coverage check and snapshot identity.
Live credentials can coexist with a separately reviewed, public archive.
Neither private data nor credentials belong in this file.

| Required key | Meaning |
| --- | --- |
| schema | `candlescope.series-history/1` |
| source, asset | Contribution id and exact asset of the declared bindings |
| tier, license | `public`, `redistributable`. Private feeds need separate retention and redistribution controls |
| basis | `publication` for a reviewed publication archive, `observation` for conservative first-seen replay |
| authority | Independently checkable archive or collection identity, plain text |
| startMs, throughMs | Inclusive range with complete revision history, including any earlier values still in force at the start |
| revisions | Nonempty ordered array of at most 4096 records, up to 16384 scalar cells |

Each record supplies UTC epoch millisecond integers `eventTimeMs`, `availableAtMs`,
`observedAtMs`, a nonnegative integer `revision`, unique `evidenceId` for the
original receipt, `status` (`published` or `withdrawn`) and `values` for every
declared field. The event is an instant or the completed period end. Each field
is finite or explicitly null. A withdrawal carries only nulls. Order by
availability, event and revision. Revisions increase for each event. Observation
cannot precede availability. No future claims, date-only rows, inferred times,
latest-only exports or unknown coverage. Provide the independent evidence for
each receipt and for completeness to the reviewer outside the plugin.

The host validates the file against the signed manifest. The user must separately
verify its evidence and approve the specific archive for this activation in
the plugin center. A signature authenticates the package. Historical evidence requires its own review.
Stopping or changing the activation clears the decision. The host never follows
links in evidence. Only reviewed archives support replay and strict backtests.
A pin covers the package and dependency versions and digests, mapping, unit,
field, age, data digest, subscription, time rule and deterministic evaluator.
Strategies receive just the current numeric feature or a gap. They cannot
request the ledger or call the source. No wall clock, network or random input
participates in the projection.

At a bar open take the newest event, then highest revision, visible at the
earlier of the open and revealed time. Observation mode also waits for
`observedAtMs`. Values expire at event plus `maxAgeMs`. A withdrawal or
null clears the prior reading and zero is valid. Reject uncovered strict runs.
Live bar-close alerts sample the same open-time rule using published live
observations, including revisions. A missing sample breaks crossing continuity.
No implicit execution of live-close scripts in historical modes.
