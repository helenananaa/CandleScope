# Public API reference

Generated from packages/plugin-protocol/protocol.json. Edit the protocol and run generate.py.

## Negotiated capabilities

| Capability | Versions |
| --- | --- |
| data | 1 |
| indicators | 1 |
| charts | 1 |
| workspace | 1, 2 |
| commands | 1 |
| events | 1 |
| storage | 1 |
| services | 1 |
| history | 1 |
| alerts | 1 |
| scanners | 1 |
| sets | 1 |
| programs | 1 |
| isolated-views | 1 |
| tasks | 1 |
| notifications | 1 |

## Wire objects

A leading ? denotes an optional field. See [schema](manifest.schema.json).

### Window

`version WindowVersion`, `operation Operation`, `length WindowLength`

### Entry

`id Identifier`, `kind EntryKind`, `path string`, `runtime ?Runtime`, `startup ?Targets`

### Command

`id Identifier`, `title string`, `entryId Identifier`, `exampleInput ?object`

### Scope

`id string`, `scope object`

### Contribution

`id Identifier`, `kind ContributionKind`, `entryId Identifier`, `configuration object`

### Manifest

`schema ManifestSchema`, `id Identifier`, `name string`, `version string`, `hostApiVersion ApiVersion`, `trust Trust`, `entries Entries`, `commands ?Commands`, `contributions ?Contributions`, `permissions ?Permissions`, `dependencies ?Dependencies`, `requires ?Capabilities`, `optional ?Capabilities`

### Pin

`pluginId Identifier`, `version string`, `kind PinKind`, `sha256 Digest`

### SetLock

`schema SetSchema`, `artifacts Pins`

### Instruction

`op Opcode`, `field ?CandleField`, `value ?number`, `args ?Arguments`, `period ?ProgramLength`

### Program

`version ProgramVersion`, `length ProgramLength`, `warmup ProgramLength`, `steps Instructions`, `anchorMs ?EpochMs`

### ChartTarget

`key string`, `exchange string`, `marketType string`, `symbol string`

### Surface

`entryId Identifier`, `height SurfaceHeight`, `focusColumn ?string`, `markets ?SurfaceTargets`

### SurfaceMessage

`type ViewAction`, `sequence MessageSequence`, `challenge string`, `row ?RowIndex`, `height ?SurfaceHeight`, `revision ?MessageSequence`

### Feature

`id Identifier`, `kind ContributionKind`, `title ?string`

### ServiceRequirement

`provider Identifier`, `version string`, `beforeVersion ?string`

### PackageOverview

`pluginId Identifier`, `version string`, `name string`, `packageSha256 Digest`, `requires Capabilities`, `optional Capabilities`, `dependencies Dependencies`, `services OverviewServices`, `features OverviewFeatures`

## Enums

- **ManifestSchema** · `candlescope.unified-plugin/1`
- **SetSchema** · `candlescope.plugin-set/1`
- **Trust** · `restricted`, `full-trust`
- **EntryKind** · `frontend`, `backend`, `desktop`, `sandbox-view`, `sidecar`, `data`
- **Runtime** · `python-module`, `native-executable`, `java-jar`, `node-module`, `wasm-component`
- **ApiVersion** · `1`, `2`
- **CandleField** · `open`, `high`, `low`, `close`, `volume`
- **Operation** · `mean`, `sum`, `minimum`, `maximum`, `change`, `deviation`, `upperBand`, `lowerBand`
- **WindowVersion** · `1`
- **PinKind** · `source`, `archive`
- **MethodMode** · `query`, `subscription`, `command`
- **ScalarType** · `integer`, `text`, `boolean`, `number`
- **ProgramVersion** · `2`
- **ViewProtocol** · `candlescope.workspace-view/1`
- **ViewAction** · `ready`, `select`, `height`, `notice`
- **MarketKind** · `series-provider/1`, `series-export/1`, `series-import/1`, `service-method/1`, `service-use/1`, `workspace/1`, `indicator/1`, `scanner/1`, `event-source/1`, `panel/1`, `chart-layer/1`, `menu-item/1`, `symbol-provider/2`, `market-data-provider/2`
- **MarketBlock** · `revoked`, `owner`, `current`, `isolation`, `platform`, `host`, `size`, `migration`, `blocked`
- **ContributionKind** · `series-provider/1`, `series-export/1`, `series-import/1`, `service-method/1`, `service-use/1`, `workspace/1`, `indicator/1`, `scanner/1`, `practice-account/1`, `practice-ticket/1`, `event-source/1`, `panel/1`, `chart-layer/1`, `menu-item/1`, `symbol-provider/2`, `market-data-provider/2`
- **PublicError** · `CAPABILITY_REQUIRED`, `CAPABILITY_OPTIONAL`, `INVALID_INPUT`, `NO_COVERAGE`, `SERVICE_UNAVAILABLE`, `SERVICE_SCOPE`, `SERVICE_VERSION`, `SET_ARCHIVE_CHANGED`
- **Opcode** · `sample`, `field`, `constant`, `abs`, `negate`, `lag`, `sqrt`, `add`, `subtract`, `multiply`, `divide`, `minimum`, `maximum`, `greater`, `less`, `equal`, `prior`, `select`

## Errors

- `CAPABILITY_REQUIRED`  Update the host or select a release with compatible requirements.
- `CAPABILITY_OPTIONAL`  Optional features are unavailable. Other compatible features remain usable.
- `INVALID_INPUT`  Check the declared type, range and input identity.
- `NO_COVERAGE`  The requested interval does not have complete evidence.
- `SERVICE_UNAVAILABLE`  Activate the named service provider first.
- `SERVICE_SCOPE`  Review the field, market and data-use scope on both sides.
- `SERVICE_VERSION`  Choose a compatible provider version.
- `SET_ARCHIVE_CHANGED`  Select the packages matching the saved lock.
