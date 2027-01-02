# Calendar events, panels, menus and drawings

[ADR-PLUGIN-003](../../../docs/adr/ADR-PLUGIN-003-public-extension-platform.md)
and [#1044](https://github.com/helenananaa/CandleScope/issues/1044). P5 adds four
optional contributions to `hostApiVersion: 2`. Older hosts reject these kinds.
Existing providers, indicator contracts and grants are unchanged. All references
below are local contribution ids in the **same package and entry**. The host
owns the UI, clock, coordinates, work limits and cleanup. No script, HTML,
arbitrary CSS, callback, remote image or new capability is accepted.

| Kind | Entry | Configuration |
| --- | --- | --- |
| `event-source/1` | JSON `data` | `title`, `bindings` using the exact market and asset vocabulary of [series](live-studies.md) |
| `chart-layer/1` | Same as its event source | `title`, `source`, shape (`circle`, `square`, `arrowUp`, `arrowDown`), position (`aboveBar` or `belowBar`), `color` (#rrggbb), `text` (`title` or `value`) |
| `panel/1` | Same as its source | `title`, `source`, `view` of `events` for that calendar, or `heatmap` for a published series. A heatmap also requires `field`, `maxAgeMs` (1 millisecond to 366 days), a positive symmetric `scale` and distinct `assets` (up to 24) |
| `menu-item/1` | Same as its target | `title`, `target` (panel or layer id), `slot: "chart.extensions"`. Give each visual target exactly one menu item |

A data-only package needs no interpreter. A heatmap references an ordinary
`series-provider/1` on a sidecar entry or an approved [`series-import/1`](services.md)
on its own data entry. The UI receives no host-call handles.
It can only read the selected field of explicitly bound assets. Existing network,
credential, activation and TTL checks still apply. Opening a live heatmap can
spend vendor quota. It must never fetch during replay.

Each heatmap reads up to two cells concurrently. A renderer runs at most three
cell requests across all panels, with up to 48 queued. A quota or authorization
failure ends that panel's batch and preserves its successful cells. Expired and
missing readings remain distinct from transport errors. The refresh timer starts
only on user request, waits at least the cache TTL after each completed batch
and stops after three consecutive transient failures. A restored panel awaits
an explicit refresh.

## Public event archive

The signed JSON file is a ledger or an array of distinct asset ledgers. Use
`candlescope_plugin_sdk.unified.presentation.validate_events` before packaging.
Follow the coverage, evidence, permission and time rules in [release history](release-history.md).
Use `schema: "candlescope.events/1"`, `source`, `asset`, `tier: "public"`,
`license: "redistributable"`, `authority`, `basis` (`publication` or `observation`),
inclusive `startMs`, `throughMs` and nonempty `revisions`. Limit the file to
256 KiB, 128 assets and 256 records in total. Bind every ledger explicitly.

Each revision has `eventId`, `eventTimeMs`, `availableAtMs`, `observedAtMs`,
`revision`, unique `evidenceId`, `title`, `unit`, `value`, `expected` and
`status` (`published` or `withdrawn`). Times are UTC epoch milliseconds.
Event time precedes or equals release, which precedes or equals observation.
Order by release, event id and strictly increasing revision per event.
Revisions keep their anchor and unit. Values and expectations are finite
numbers or explicit nulls. Withdrawals carry two nulls. Zero is a measurement.

The plugin center requires a separate archive review for every activation.
The live archive view displays the latest known version through the archive
end. In training and review the host checks the committed track twice, enforces
the revealed interval and selects only the highest then-visible revision of each
event. Observation mode also waits for first observation. Withdrawals remove
drawings. Only a containing candle can carry an event marker. Never snap across
a gap, move the event to the correction date or feed a chart annotation to a
strategy. Hidden clocks and unsupported series cannot use calendar drawings.

## Qualification

Exercise an independently signed data-only calendar alongside a signed,
multi-asset heatmap. Check first publication, late observation, correction,
rewind, withdrawal, gaps, hostile metadata, symbol switches, coalescing, bounded
requests, close during a read, disable and restart. A failed panel must leave
the others usable. Neither opening a menu nor discovering a package spends
vendor quota. See the [host guide](../../../docs/PLUGIN_PRESENTATIONS_zh.md).
