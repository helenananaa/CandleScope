# Calendar windows and live deltas

Add the optional `paging` object to a published `series-provider/1`.
See [the sample manifest](../../../examples/unified-plugins/paged-activity/manifest.json)
and [the Python entry](../../../examples/unified-plugins/paged-activity/source.py).

```json
{"pageSize":7,"maxPages":8,"lookbackMs":2592000000,"incremental":true}
```

All four fields are required. Request 1–1024 rows per page, 1–16 pages,
1 ms to 366 days per window. The original limits of 4096 observations
and 16384 scalar values apply to the merged window. The host shares an
eight-second deadline and a single concurrency slot across pages. Old
sources continue to receive `series.read`.

Implement `StudyPlugin.page(source, request)`. The wire operation
`series.page` carries the mapped asset, inclusive event bounds
`startMs` and `endMs`, a frozen visibility cutoff `asOfMs`, `limit`,
`cursor` and `since`. The corresponding Python fields are in snake case.
Return `SeriesPage(observations, checkpoint, next_cursor)`, or an
`HttpSeries` whose parser returns that page. Use the authorized HTTPS
gateway to acquire each page. A null cursor starts a read. A null
`nextCursor` ends it. Each page must use the same nonempty checkpoint.
Use 1–256 ASCII letters, digits or `._~=-` for opaque tokens. Never put
credentials in tokens. If the upstream cannot freeze pagination, reject
the read. A partial page chain never replaces committed data.

On live refresh the host supplies the last committed checkpoint in
`since`. Return all new published versions in the window, including
corrections for older periods. A period and revision uniquely identify
immutable data. Identical overlaps between pages are harmless. To
withdraw a field, send a new revision with a null value. Never infer
deletion from an omitted row. An empty refresh returns an empty final
page. If a delta checkpoint has expired, raise `CheckpointExpired` on
the first call. This authorizes one bounded read without that checkpoint.
Other failures, repeated cursors, mixed checkpoints and incomplete
windows cannot trigger automatic retries.

The live chart provides the subscription through demand-driven refresh
at the declared TTL. Selecting dates explicitly requests an independent
window, never a live checkpoint. The cutoff is the time of this query.
These are current views of prior event periods. Strict replay and
backtesting still require [verified release evidence](release-history.md).
A caller cannot use a live cursor to cross a service, activation,
publisher, credential or asset boundary.

### TypeScript

For a zero-permission published series use the `paged-activity-ts` template.
`servePages(entryId, readPage)` receives the same bounds, cutoff and opaque
cursor as the Python adapter. The third argument is an AbortSignal. Return
a SeriesPage with a checkpoint and nullable nextCursor. Reply with
`{error: "CHECKPOINT_EXPIRED"}` only for a stale incremental base. Existing
`serveSeries` projects continue to use the original read operation. Both
templates run the same `pages` fixture. This adds no Node network access.
