# Share a live field with another plugin

[P6](https://github.com/helenananaa/CandleScope/issues/1046) adds two optional
contributions to `hostApiVersion: 2`. The host resolves a signed offer and a
signed request. The user approves the pair separately from installing either
package. Only a bounded series of values crosses this boundary.

See [the provider](../../../examples/unified-plugins/funding-rates) and
[the consumer](../../../examples/unified-plugins/funding-board) for complete
manifests. The examples use synthetic values with eight-hour UTC boundaries.
The chart symbols identify the underlying spot assets.

## Offer one published field

Declare this contribution **on the entry that owns the source**.

```json
{
  "id": "public-rate",
  "kind": "series-export/1",
  "entryId": "source",
  "configuration": {
    "title": "8h funding rates",
    "source": "settlements",
    "field": "rate",
    "assets": ["BTC", "ETH"],
    "consumers": ["example.funding-board"],
    "license": "redistributable",
    "mode": "live"
  }
}
```

- Both packages must use `restricted` trust. The source is a local
  [`series-provider/1`](live-studies.md) with `timing: "published"` and an
  exact field such as `{"id":"rate","unit":"%"}`. Keep the original
  `series.read` handler. The host filters the reply before handing it to
  the consumer's native chart or panel.
- List 1–128 distinct assets from the source's bindings and 1–32 distinct
  consumer plugin IDs. The provider cannot list itself. No wildcard, callback,
  arbitrary path, second hop or re-export is available.
- `redistributable` is an assertion by the publisher. Verify the upstream
  terms before offering any data. A package signature, a software license
  and a user grant cannot confer upstream redistribution rights.

## Request a subset

Use a **data** entry and a local id. Here `rates` is local to the consumer.

```json
{
  "id": "rates",
  "kind": "series-import/1",
  "entryId": "data",
  "configuration": {
    "title": "Shared funding rates",
    "provider": "example.funding-rates",
    "version": "0.1.0",
    "service": "public-rate",
    "field": "rate",
    "unit": "%",
    "mode": "live",
    "bindings": [
      {"exchange":"binance","marketType":"spot","symbol":"BTCUSDT","asset":"BTC"}
    ]
  }
}
```

| Check | Required behavior |
| --- | --- |
| Identity | Pin the export ID and the exact version or an [explicit stable interval](composition.md). Use the same pin for all imports of this provider. |
| Mapping | Each of 1–128 bindings must occur verbatim in the source. The exchange, market type and symbol together must be unique. The export must include every requested asset and name this consumer. |
| Field | The export field and source unit must match exactly. No implicit conversion between percentages, fractions or basis points. |
| Output | The local series receives `asset`, `observedAtMs` and observations with `eventTimeMs`, `availableAtMs`, `revision` and `values` containing just the approved field. Times use UTC epoch milliseconds. A missing value remains distinct from zero. |
| Use | An `indicator/1` with `input.type: "series"` or a [heatmap](presentations.md) on the same data entry can name `rates` as its `source`. No consumer process, network permission, secret, provider handle or custom renderer is required. |
| Scan | A [`scanner/1`](scanners.md) on the same data entry can target that indicator with `modes: ["live"]`. The same approved asset and field limits apply. The import conveys no archive rights. |
| Modes | Live display only. The import grants no historical archive, replay, offline strategy, alert, order, or other invocation capability. |

A chart projection for that import can use the following contribution.

```json
{
  "id": "histogram",
  "kind": "indicator/1",
  "entryId": "data",
  "configuration": {
    "title": "Funding rate · 8h",
    "plot": "histogram",
    "color": "#43B6B0",
    "input": {"type":"series","source":"rates","field":"rate","maxAgeMs":28800000}
  }
}
```

## Activation, review and recovery

Keep ordinary `dependencies` for hard requirements. Do not repeat the same
provider as a hard dependency. A missing or mismatched service leaves unrelated
features available. Matching optional edges participate in the same cycle check
as hard edges. Self-imports and cycles fail preflight.

The host shows both package identities, the export, field, unit and markets.
Review is tied to the two current activations and the provider credential
revision. A market activation under observation cannot receive approval.
Revocation, a new instance, disabling, uninstalling, a package upgrade or
rollback, restart, or a source credential change requires a fresh review.
Never persist a review id, transport token, instance id or result as authority.

| State | Recovery |
| --- | --- |
| `SERVICE_UNAVAILABLE` | Check the provider, export, process and marketplace access. Finish any pending observation. |
| `SERVICE_VERSION` | Install a matching pair or publish a new request pinned to the new version. |
| `SERVICE_SCOPE` | Review the allowlist, field, unit and each exact binding with the publisher. |
| `SERVICE_APPROVAL` | Return to the consumer in the plugin manager and approve the current pair. |
| `ACTIVATION_CHANGED` | Discard stale results and reload the catalog before reviewing or reading. |
| `BUSY` | Let existing requests finish. There are at most eight in-flight readers per link and 64 across links. |

An authorized read spends the provider's own quota. Direct and shared reads
of the same asset can coalesce. The source owns the cache lifetime. Losing a
consumer cancels its waiters while unrelated readers continue. A saved chart
can keep its reference and restore it after the new grant.

## Build and distribute

The templates `funding-rates` and `funding-board` take `--peer-id`. If you
change either id, update its peer, the signed manifest and its CycloneDX
component identity. For a new provider version also change the consumer pin
and reissue the consumer under a new version. Build each package with its
own publisher. The Python sample needs `--include-python-sdk`. The declarative
board needs no Python SDK in its package.

Follow the [offline publication and verification walkthrough](../../../docs/PLUGIN_SERVICES_MARKET_zh.md)
for the owner and curator commands. Local publication and signed markets
use separate trust paths. P6 market contributions require zero permissions
and zero commands. A credentialed live source must use an independently
approved path such as the local publisher preview. Earlier hosts reject
unknown contributions. Existing manifests need no edits.

## Additional modes (P16)

A series export and import may add `additionalModes`. Accepted values are `["alert"]`, `["history"]` or `["alert", "history"]` in this order. Omission keeps the original live-only behavior. The requested modes must be a subset of the offer. An offer including history needs a published local archive. Only the named field, unit, mapped assets and declared consumers are eligible. Re-export remains forbidden.

The host requires the user's explicit decision naming the requested modes. A legacy approval cannot silently enable them. Alert access permits a local closed-bar signal. History access permits only host projections of independently reviewed public data for replay, research and backtest. It cannot read future revisions, call the exporter for historical values or transfer the provider's archive approval. The scope binds both artifacts and both effective dependency sets. Active reads check both activations. Revoking the service retires the consumer's alert and history. Revoking the archive leaves live and separately granted alert use intact. A history-only request cannot create alerts.
