# Activity leaders

Use the [author guide](../../../packages/candlescope-plugin-sdk/docs/scanners.md)
to scaffold one of the two independent examples.

| Template | Generated entry | SDK |
| --- | --- | --- |
| `activity-scan` | `source.py`, as declared in `manifest.json` | Pass `--include-python-sdk` at build time |
| `activity-scan-ts` | `source.mts` with `runtime: "node-module"` | The scaffold copies `candlescope.mts` and selects the Node entry |

Both templates copy the same `activity.json` and `releases.json`. This directory
stores the shared inputs and both implementations. Each generated plugin
contains one executable entry. All readings are synthetic. No external account,
secret or subscription is needed.

With all assets and the default rule (`score ≥ 50 pts`), the live matches are
SOL, BTC and ETH. The default archive comparison ends with BTC and ETH above
the threshold. See the [expected results and platform matrix](../../../docs/PLUGIN_SCANNERS_zh.md).
