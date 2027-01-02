# CandleScope Plugin SDK

[Create, preview, test and submit a release locally](docs/author-workflow.md) · [Formula builder](docs/computation.md) · [Isolated workspaces](docs/isolated-views.md)

[简体中文](README_zh.md)

[Standalone author tools, optional service ranges and layered numeric outputs](docs/composition.md) are available in the public extensions preview. See the [support matrix and walkthrough](../../docs/PLUGIN_AUTHOR_TOOLS_zh.md).

Use [window indicators](docs/window-indicators.md) for reproducible OHLCV and published data. The [field sharing contract](docs/services.md) covers live access, alerts, and historical projections. The [desktop guide](../../docs/PLUGIN_COMPOSITION_zh.md) covers consent, recovery, and diagnostics.

**Scan published indicators** · [Build the same live screen and historical comparison in Python and TypeScript](docs/scanners.md). See the [qualified environments](../../docs/PLUGIN_SCANNERS_zh.md) before packaging.

**Practice account cards** · [Declare a read-only view or an optional spot rehearsal ticket](docs/practice.md). The preview host owns account selection, display and each simulated fill. No account callbacks or exchange credentials.

**Chart extensions** · [Add a public event calendar, host-drawn markers, menus and multi-asset heatmaps](docs/presentations.md).

**Shared live fields** · [Declare an export and a pinned request](docs/services.md). The user reviews a link between two installed packages. See the [signed market walkthrough](../../docs/PLUGIN_SERVICES_MARKET_zh.md) for publishing and withdrawal.

**Live chart extensions** · [Build a scalar series provider or a native indicator](docs/live-studies.md)

**Historical decisions** · [Declare release times, corrections and independently verifiable evidence](docs/release-history.md)
with the unified SDK, including a keyed HTTP example and an offline moving average.
Use the matching host and SDK from this branch. The guide distinguishes runtime support
from the [long-term architecture](../../docs/adr/ADR-PLUGIN-003-public-extension-platform.md).

An independent author can [scaffold and sign a restricted plugin](docs/live-studies.md)
for the isolated publisher preview. The desktop host keeps its default trust policy.

The [unified plugin implementation](../../docs/UNIFIED_PLUGIN_IMPLEMENTATION_zh.md)
is in progress under #349/#350/#351. The dependency-free
`candlescope_plugin_sdk.unified` namespace provides metadata validation and
dependency preflight. The unified host now consumes these contracts through its
common store, lifecycle, management UI and entry executors. See the
[host guide](../../backend/app/plugins/lifecycle/README_zh.md). The new
[TypeScript series adapter](typescript/series.mts) speaks `candlescope.unified-entry/1`.
The [retired SDKs](../../docs/adr/ADR-PLUGIN-002-v2-language-sdks.md) remain retired.

## Earlier protocol references

The following sections document the earlier Python namespaces. New public
extensions use the unified entry points above.

- the frozen top-level `candlescope.script-runtime/1` API for script/indicator
  runtimes;
- the additive `candlescope_plugin_sdk.platform_v2` API for general plugin
  manifests, contributions, permissions, lifecycle, cancellation, and bounded
  bidirectional Host calls.

Both use UTF-8 JSON-RPC 2.0 over newline-delimited stdin/stdout. Process
separation remains a dependency/transport boundary, not a complete OS sandbox.

The v1 protocol identifier is:

```text
candlescope.script-runtime/1
```

Phase 13 compatibility discovery does not convert v1 bundles or activations to
v2. Runtime authors continue to use the frozen v1 SDK and `.cspkg` template;
the Host exposes validated routes through a read-only `script-runtime/1`
compatibility contribution. See
[`docs/v1-compatibility-adapter.md`](docs/v1-compatibility-adapter.md) for the
release checklist, compatibility matrix, and troubleshooting guide.

The general platform identifiers are `candlescope.plugin/2` and
`candlescope.host-api/1`. See
[`docs/protocol-v2.md`](docs/protocol-v2.md). The chart-layer, market-consumer
and Paper models were removed from the SDK (ADR-PLUGIN-002); the
[`chart analysis guide`](docs/chart-analysis-v2_zh.md) is kept as history.
Packaged references include the
[`Hello Command`](examples/platform-v2/hello-command.manifest.json) and the
market-data provider examples. The Platform v2 Host, installer and the
v2-only reference plugins (Scheduled Notification, Market Scanner, Sandbox
View, Integration Gateway, Paper Broker) are retired (ADR-PLUGIN-001 P4);
providers built on these models run as unified packages. The SDK itself grants
no Host capability; effective scopes and trust policy remain owned by the
installation target.

## What v1 freezes

- Required lifecycle methods: `handshake`, `describe`, `analyze`,
  `executeBatch`, and `shutdown`.
- Explicit feature negotiation before any runtime work.
- Typed chart context and OHLCV batch input.
- Structured diagnostics for source/runtime failures.
- CandleScope-owned `candlescope.render/1` output. Line series are the base;
  negotiated histogram and structured render collections are additive.
- Protocol-only stdout: plugins must send logs to stderr.

Realtime sessions, host data callbacks, secrets, trading actions, arbitrary
frontend JavaScript, and marketplace packaging are intentionally outside v1.
Process separation is a transport and dependency boundary, not a complete
security sandbox; the CandleScope Host remains responsible for resource
limits, process termination, permissions, and trust policy.

Plugins that need markers, horizontal lines, fills, backgrounds, bar colors,
signals, strategy reports, or drawing objects use the public
`render.structured-output/1` feature and `RenderCollections`. The collection
names and JSON-only validation belong to the SDK, so community runtimes do not
need a CandleScope-private serializer. See
[`docs/protocol-v1.md`](docs/protocol-v1.md) for the complete list.

## Minimal runtime

```python
from candlescope_plugin_sdk import (
    AnalyzeResult,
    BaseRuntimePlugin,
    ExecuteBatchResult,
    FEATURE_BATCH_EXECUTION_V1,
    FEATURE_RENDER_LINE_SERIES_V1,
    FEATURE_SOURCE_ANALYSIS_V1,
    LanguageDescriptor,
    LinePoint,
    LineSeries,
    RenderOutput,
    RuntimeDescriptor,
    serve_runtime,
)


class MyRuntime(BaseRuntimePlugin):
    def describe(self) -> RuntimeDescriptor:
        return RuntimeDescriptor(
            id="my-runtime",
            name="My Runtime",
            version="0.1.0",
            package="candlescope-plugin-my-runtime",
            languages=(LanguageDescriptor(id="my", name="My Script"),),
            features=(
                FEATURE_SOURCE_ANALYSIS_V1,
                FEATURE_BATCH_EXECUTION_V1,
                FEATURE_RENDER_LINE_SERIES_V1,
            ),
            required_host_features=(
                FEATURE_BATCH_EXECUTION_V1,
                FEATURE_RENDER_LINE_SERIES_V1,
            ),
        )

    def analyze(self, request):
        return AnalyzeResult(ok=True, executable=True)

    def execute_batch(self, request):
        points = tuple(LinePoint(bar.time, bar.close) for bar in request.bars)
        return ExecuteBatchResult(
            ok=True,
            output=RenderOutput(
                series=(LineSeries(id="close", title="Close", points=points),)
            ),
        )


if __name__ == "__main__":
    raise SystemExit(serve_runtime(MyRuntime()))
```

The installed package also includes a working `candlescope-hello-runtime`
command. It accepts the tiny source `plot(close)` and returns one line series.

The frontend discovers languages from the runtime descriptor; it does not use
a closed runtime-ID union. A plugin may optionally advertise safe editor hints
under `RuntimeDescriptor.meta.ui.languages.<language-id>`:

```python
meta={
    "ui": {
        "languages": {
            "my": {
                "monacoLanguage": "plaintext",
                "starterSource": "plot(close)\n",
            }
        }
    }
}
```

These fields select a built-in Monaco grammar and initial text only. Plugins
cannot inject frontend JavaScript, components, themes, or network resources;
unknown or missing hints safely fall back to a plain-text editor.

See [docs/protocol-v1.md](docs/protocol-v1.md) for the wire contract.

## Package for CandleScope

Phase 3 does not require community authors to maintain a private CandleScope
adapter. Build wheels for the plugin and every runtime dependency, copy and
edit
[`examples/hello-runtime.manifest.json`](examples/hello-runtime.manifest.json),
then use CandleScope's `scripts/candlescope_plugin.py build` command to create a
`.cspkg`. The installer creates one isolated venv per bundle, installs wheels
offline, and validates the descriptor plus deterministic analyze/execute
results from the manifest probe.

The v1 `.cspkg` installer described above was retired by
[ADR-PLUGIN-001](../../docs/adr/ADR-PLUGIN-001-one-plugin-lifecycle.md); CandleScope
now installs plugins through its unified lifecycle. Plugins
must not import `app.*` or depend on a CandleScope source snapshot; integration
stays on the public SDK protocol and Render IR.

`candlescope.plugin/2` packages are retired with the v2 installer
(ADR-PLUGIN-001 P4): CandleScope lists an existing v2 install read-only and
asks for an updated package, and the repository CLI no longer builds or
inspects them. Build unified packages with
`python backend\scripts\candlescope_plugin.py unified build`, or from a GitHub
source with `v3 build` (see the
[GitHub integration guide](../../docs/PLUGIN_PLATFORM_GITHUB_INTEGRATION_GUIDE_zh.md)).

The installed wheel also exposes:

```powershell
candlescope-hello-command
candlescope-mock-exchange-provider
```

`candlescope-mock-exchange-provider` demonstrates the
paired Phase 10 `symbol-provider/1` and `market-data-provider/1` contributions,
bounded history plus `candlescope.stream/1` Kline/full-depth sessions. Provider
output always returns to the Host-owned ingestion and storage path. These
contracts do not grant direct network or filesystem access, secrets, accounts,
or trading APIs.

## Development checks

```powershell
python -m ruff check .
python -m ruff format --check .
python -m pytest -q
python -m build
python scripts/package_smoke.py --dist-dir dist
```

`package_smoke.py` installs the wheel into a fresh offline venv, replays both
the frozen v1 Hello Runtime transcript and the v2 Hello Command transcript, and
checks that the Mock Exchange Provider module, manifest resource, and console
entry point were packaged. Run it once
with Python 3.12 and once with Python 3.13 before promoting a release.

Use `python -m build --no-isolation` only when the selected interpreter already
has the declared build backend installed.
