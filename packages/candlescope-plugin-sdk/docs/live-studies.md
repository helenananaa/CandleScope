# Add a series or an indicator to a live chart

Use the SDK in this checkout with its matching host. These are unified `hostApiVersion: 2`
contributions. They run in the trusted desktop session on a supported isolated runtime.
Neither requires a source editor, a custom frontend or a new exchange.

| I want to… | Start here | What the plugin receives |
| --- | --- | --- |
| Calculate a moving average | [close-average](../../../examples/unified-plugins/close-average) | A bounded array of close values and validated integer parameters |
| Chart external observations | [social-data](../../../examples/unified-plugins/social-data) | An asset key from the manifest. The host projects the returned fields into two native panes |
| Supply data without a chart | Remove the two `indicator/1` objects from social-data | The same source, accessible through the plugin center preview |

The second example uses a **fictional service** on `signals.example.com`. Its test substitutes
the HTTP transport. Do not send a real key there. For a real vendor, change the endpoint,
bindings, field mapping, permission scopes and credential destinations together.

## Independent publisher preview

Launch the matching desktop application with `--publisher-preview` for a separate
profile. It keeps its own application data, plugin store and system approval receipts.
The ordinary desktop still requires build-pinned publishers. A preview installation
does not enroll a key into the official policy or marketplace.

Create your sources outside this checkout with the backend Python environment.
Choose new paths in a private directory. Keep the unencrypted signing key outside
the source tree and out of version control. Reuse it for subsequent releases.

```sh
tool=backend/scripts/unified_plugin.py
python "$tool" scaffold ../my-study --plugin-id example.live-average --name "Live average"
python "$tool" keygen --key ../publisher.plugin-signing.key --public ../publisher.pub
python "$tool" build ../my-study ../average.cspkg --include-python-sdk \
  --key ../publisher.plugin-signing.key --publisher example.research
python "$tool" verify-local ../average.cspkg --publisher example.research \
  --plugin-id example.live-average --fingerprint "$INDEPENDENT_FINGERPRINT"
```

Use `--template social-data` to start with the HTTP source. Share the publisher ID,
plugin ID and full `hybrid1:` fingerprint from key generation over a separate trusted
channel. Installers must check those values independently. The verifier compares
the supplied values without installing the package. A key bundled with an archive
cannot establish trust on its own.

Review and explicitly approve each release in Settings → Plugins. An unchanged
scope and key retain the original 30-day deadline. Rotation, scope changes, expiry
or revocation require a new fingerprint check and fresh storage. A plugin cannot
inherit the previous credentials when its destination changes. Review a previous
release to roll back. See the [local approval design](../../../docs/PLUGIN_LOCAL_PUBLISHERS_zh.md)
for the recovery rules and test coverage.

## Build and inspect

Use the repository's backend Python environment. The example directory may be copied to a
separate repository. Keep private keys, virtual environments, caches and outputs outside the
package source directory. The builder includes source files in the archive.

```sh
python backend/scripts/unified_plugin.py build examples/unified-plugins/close-average ./average.cspkg --include-python-sdk
python backend/scripts/unified_plugin.py inspect ./average.cspkg
```

The flag copies the repository SDK's Python and JSON modules into the archive without
modifying the author's directory. It rejects a conflicting bundled SDK. The above candidate
is for inspection only. To sign during build, supply both `--key` and `--publisher` and a new output
filename. Follow the [publisher policy](../../../docs/plugin-signing_zh.md) for independent key
verification and host authorization. Signing alone grants no installation rights. The examples
have no production trust pin. The two examples need network or close-input
permissions, which the market does not grant to public contributions. See
[shared live fields](services.md) for the permission-free consumer path.

After installing an authorized package, check the requested scopes in the plugin center.
For keyed sources, save the named key under Settings → Data sources. Preview explicitly
to test the selected binding, or open Indicators → Plugins on a live chart. Preview and
active plots may spend API credits. Opening the picker alone sends no vendor request.

## Contract

The [manifest validator](../src/candlescope_plugin_sdk/unified/series.py) and
[Python entry helper](../src/candlescope_plugin_sdk/unified/study.py) define the author
surface. Both examples target a sidecar in the same package. The Python helper reads
`manifest.json` from the working directory. Use dotted, lowercase publisher-qualified package
IDs and lowercase local IDs such as `daily-count`. The entry in the Python constructor must
match the manifest entry. Keep stdout for the SDK's wire protocol.

### Scalar source · `series-provider/1`

Declare a title, 1–16 unique field IDs with units, 1–128 exact bindings from
`(exchange, marketType, symbol)` to `asset`, a timing mode and `cacheTtlSeconds` (5–86400).
No symbol guessing or fallback applies. A source can map multiple instruments to the same
asset explicitly. Each binding must be unique on the chart side.

The host sends `{"operation":"series.read","asset":"bitcoin"}`. Return
`{"observations":[…]}` on the wire. In Python, return the list directly from `read` or
return an `HttpSeries` with a URL, a body parser and optional credential IDs.
Each observation has this shape.

```json
{
  "eventTimeMs": 1704067200000,
  "availableAtMs": 1704070800000,
  "revision": 1,
  "values": {"mentions": 0, "sentiment": null}
}
```

- Use UTC epoch milliseconds. Use the end of a completed reporting period for
  `eventTimeMs`. The host stamps the snapshot with its own `observedAtMs`.
- With `timing: "published"`, supply a real availability timestamp for each revision,
  including plan delay. It cannot precede the event. With `"period-end"`, use
  `availableAtMs: null`. This is an explicitly labelled retrospective view.
- All fields are required. Use finite numbers or explicit nulls. Missing values create gaps,
  zero remains zero. Revisions are nonnegative integers, unique per event, increasing in
  release order. The host filters future releases, sorts versions and enforces at most
  4096 observations, 16384 scalar cells and the underlying transport byte limit.
- A chart bar uses the most recent event released by its opening time. A correction to an
  older event cannot replace a newer event. A value expires when age from the event reaches
  `maxAgeMs`. An explicit null stops carry-forward immediately.
- A host-mediated request requires scoped `network.connect/1`. For credential injection
  declare matching `credentials` and `secrets.use/1`, as in the sample. The host adds the
  user key. Never put credentials in script text, query strings, observations or logs.
  A networked series package currently supports one source plus its declarative plots.
- Reads of the same active source, asset and credential revision share an in-flight request
  and a bounded in-memory cache. Errors are not cached. Hiding and showing a failed plot
  retries it. Replacing a key or disabling the package invalidates its previous results.

### Native indicator · `indicator/1`

Declare a title, a `line` or `histogram` plot, a six-digit hex color and one input.
The host assigns bar timestamps and a separate pane.

- **Field projection** uses `{"type":"series","source":"social","field":"mentions","maxAgeMs":172800000}`.
  This two-day lifetime allows a daily bar to use data released just after the previous
  UTC midnight. A one-day lifetime expires at the very next daily open.
  The field must exist on the same entry. The renderer reads the declared source. This
  projection has no calculation callback and the provider never sees chart bars.
- **Close calculation** uses `{"type":"close","window":2048}` with the exclusive
  `indicator.input/1` permission scoped to `{"data":"live-close"}`. A window is 1–2048
  loaded closes, including the forming bar. Up to eight bounded integer parameters can be
  declared. For `indicator.compute`, return `{"values":[…]}` on the wire or return the
  list from `compute`. Supply exactly one finite number or null per input, oldest first.
  The value is relative to this window. Do not assume a full historical warmup.

The calculation entry may not be a data acquisition entry. Chart input and network or secret
permissions cannot coexist in the same package. Commands cannot address contribution entries.
Use `restricted` for the isolation demonstrated here. Full-trust processes retain OS access
independently of the capabilities they request from the host.
Direct reads accept `live` only. Published field projections can also supply bar-close
alerts. To support replay and deterministic BAR strategies, see [release history](release-history.md).
The host rejects unsupported modes and stale instances. Live close code and synthesized
chart axes remain outside this historical contract.

## Verify

The Windows integration test `backend/tests/test_public_studies_browser.py` is opt-in.
Install frontend dependencies, set `CANDLESCOPE_TEST_PLUGIN_STUDIES_BROWSER=1` for the test
process and run that file with the backend test suite. It uses test-only signatures, a
disposable plugin store, Chrome, two real AppContainer processes and a simulated HTTP vendor.
The browser-only fixture also runs with `node scripts/frontend-script-integration.mjs --plugin-studies`
from `frontend`. It uses controlled host responses. Neither test installs a production publisher.
