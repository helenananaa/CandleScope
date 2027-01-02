# Generated from packages/plugin-protocol/protocol.json. Edit the protocol and run generate.py.

import math
import re
from typing import Any, Literal, NotRequired, TypedDict, Union

API = 'candlescope.public-api/1'
CAPABILITIES = {'data': ('1',), 'indicators': ('1',), 'charts': ('1',), 'workspace': ('1', '2'), 'commands': ('1',), 'events': ('1',), 'storage': ('1',), 'services': ('1',), 'history': ('1',), 'alerts': ('1',), 'scanners': ('1',), 'sets': ('1',), 'programs': ('1',), 'isolated-views': ('1',), 'tasks': ('1',), 'notifications': ('1',)}
ERRORS = {'CAPABILITY_REQUIRED': 'Update the host or select a release with compatible requirements.', 'CAPABILITY_OPTIONAL': 'Optional features are unavailable. Other compatible features remain usable.', 'INVALID_INPUT': 'Check the declared type, range and input identity.', 'NO_COVERAGE': 'The requested interval does not have complete evidence.', 'SERVICE_UNAVAILABLE': 'Activate the named service provider first.', 'SERVICE_SCOPE': 'Review the field, market and data-use scope on both sides.', 'SERVICE_VERSION': 'Choose a compatible provider version.', 'SET_ARCHIVE_CHANGED': 'Select the packages matching the saved lock.'}
KINDS = {'SERIES_PROVIDER': 'series-provider/1', 'SERIES_EXPORT': 'series-export/1', 'SERIES_IMPORT': 'series-import/1', 'METHOD': 'service-method/1', 'METHOD_USE': 'service-use/1', 'WORKSPACE': 'workspace/1', 'INDICATOR': 'indicator/1', 'SCANNER': 'scanner/1', 'PRACTICE_ACCOUNT': 'practice-account/1', 'PRACTICE_TICKET': 'practice-ticket/1', 'EVENT_SOURCE': 'event-source/1', 'PANEL': 'panel/1', 'CHART_LAYER': 'chart-layer/1', 'MENU_ITEM': 'menu-item/1', 'SYMBOL_PROVIDER': 'symbol-provider/2', 'MARKET_DATA_PROVIDER': 'market-data-provider/2'}
FORMULA = {'arity': {'sample': 0, 'field': 0, 'constant': 0, 'abs': 1, 'negate': 1, 'lag': 1, 'sqrt': 1, 'add': 2, 'subtract': 2, 'multiply': 2, 'divide': 2, 'minimum': 2, 'maximum': 2, 'greater': 2, 'less': 2, 'equal': 2, 'prior': 2, 'select': 3}, 'delaySlots': 1024, 'windowWork': 4096, 'publishedWork': 1024}
ENUMS = {'ManifestSchema': ('candlescope.unified-plugin/1',), 'SetSchema': ('candlescope.plugin-set/1',), 'Trust': ('restricted', 'full-trust'), 'EntryKind': ('frontend', 'backend', 'desktop', 'sandbox-view', 'sidecar', 'data'), 'Runtime': ('python-module', 'native-executable', 'java-jar', 'node-module', 'wasm-component'), 'ApiVersion': (1, 2), 'CandleField': ('open', 'high', 'low', 'close', 'volume'), 'Operation': ('mean', 'sum', 'minimum', 'maximum', 'change', 'deviation', 'upperBand', 'lowerBand'), 'WindowVersion': (1,), 'PinKind': ('source', 'archive'), 'MethodMode': ('query', 'subscription', 'command'), 'ScalarType': ('integer', 'text', 'boolean', 'number'), 'ProgramVersion': (2,), 'ViewProtocol': ('candlescope.workspace-view/1',), 'ViewAction': ('ready', 'select', 'height', 'notice'), 'MarketKind': ('series-provider/1', 'series-export/1', 'series-import/1', 'service-method/1', 'service-use/1', 'workspace/1', 'indicator/1', 'scanner/1', 'event-source/1', 'panel/1', 'chart-layer/1', 'menu-item/1', 'symbol-provider/2', 'market-data-provider/2'), 'MarketBlock': ('revoked', 'owner', 'current', 'isolation', 'platform', 'host', 'size', 'migration', 'blocked'), 'ContributionKind': ('series-provider/1', 'series-export/1', 'series-import/1', 'service-method/1', 'service-use/1', 'workspace/1', 'indicator/1', 'scanner/1', 'practice-account/1', 'practice-ticket/1', 'event-source/1', 'panel/1', 'chart-layer/1', 'menu-item/1', 'symbol-provider/2', 'market-data-provider/2'), 'PublicError': ('CAPABILITY_REQUIRED', 'CAPABILITY_OPTIONAL', 'INVALID_INPUT', 'NO_COVERAGE', 'SERVICE_UNAVAILABLE', 'SERVICE_SCOPE', 'SERVICE_VERSION', 'SET_ARCHIVE_CHANGED'), 'Opcode': ('sample', 'field', 'constant', 'abs', 'negate', 'lag', 'sqrt', 'add', 'subtract', 'multiply', 'divide', 'minimum', 'maximum', 'greater', 'less', 'equal', 'prior', 'select')}
TYPES = {'Identifier': {'pattern': '[a-z0-9](?:[a-z0-9._-]{0,126}[a-z0-9])?'}, 'Digest': {'pattern': 'sha256:[0-9a-f]{64}'}, 'Capability': {'pattern': '[a-z][a-z0-9.-]{0,63}'}, 'Major': {'pattern': '[1-9][0-9]{0,3}'}, 'WindowLength': {'range': [1, 256]}, 'Capabilities': {'map': ['Capability', 'Major', 32]}, 'Dependencies': {'map': ['Identifier', 'string', 32]}, 'Entries': {'list': ['Entry', 1, 32]}, 'Contributions': {'list': ['Contribution', 0, 16]}, 'Commands': {'list': ['Command', 0, 16]}, 'Permissions': {'list': ['Permission', 0, 64]}, 'Targets': {'list': ['string', 0, 16]}, 'Permission': {'either': ['string', 'Scope']}, 'Pins': {'list': ['Pin', 1, 256]}, 'ProgramLength': {'range': [1, 4096]}, 'EpochMs': {'range': [0, 8640000000000000]}, 'Index': {'range': [0, 31]}, 'Arguments': {'list': ['Index', 1, 3]}, 'Instructions': {'list': ['Instruction', 1, 32]}, 'SurfaceHeight': {'range': [120, 540]}, 'SurfaceTargets': {'list': ['ChartTarget', 1, 24]}, 'RowIndex': {'range': [0, 63]}, 'MessageSequence': {'range': [1, 2147483647]}, 'OverviewFeatures': {'list': ['Feature', 0, 16]}, 'OverviewServices': {'list': ['ServiceRequirement', 0, 16]}}
RECORDS = {'Window': {'version': 'WindowVersion', 'operation': 'Operation', 'length': 'WindowLength'}, 'Entry': {'id': 'Identifier', 'kind': 'EntryKind', 'path': 'string', 'runtime': '?Runtime', 'startup': '?Targets'}, 'Command': {'id': 'Identifier', 'title': 'string', 'entryId': 'Identifier', 'exampleInput': '?object'}, 'Scope': {'id': 'string', 'scope': 'object'}, 'Contribution': {'id': 'Identifier', 'kind': 'ContributionKind', 'entryId': 'Identifier', 'configuration': 'object'}, 'Manifest': {'schema': 'ManifestSchema', 'id': 'Identifier', 'name': 'string', 'version': 'string', 'hostApiVersion': 'ApiVersion', 'trust': 'Trust', 'entries': 'Entries', 'commands': '?Commands', 'contributions': '?Contributions', 'permissions': '?Permissions', 'dependencies': '?Dependencies', 'requires': '?Capabilities', 'optional': '?Capabilities'}, 'Pin': {'pluginId': 'Identifier', 'version': 'string', 'kind': 'PinKind', 'sha256': 'Digest'}, 'SetLock': {'schema': 'SetSchema', 'artifacts': 'Pins'}, 'Instruction': {'op': 'Opcode', 'field': '?CandleField', 'value': '?number', 'args': '?Arguments', 'period': '?ProgramLength'}, 'Program': {'version': 'ProgramVersion', 'length': 'ProgramLength', 'warmup': 'ProgramLength', 'steps': 'Instructions', 'anchorMs': '?EpochMs'}, 'ChartTarget': {'key': 'string', 'exchange': 'string', 'marketType': 'string', 'symbol': 'string'}, 'Surface': {'entryId': 'Identifier', 'height': 'SurfaceHeight', 'focusColumn': '?string', 'markets': '?SurfaceTargets'}, 'SurfaceMessage': {'type': 'ViewAction', 'sequence': 'MessageSequence', 'challenge': 'string', 'row': '?RowIndex', 'height': '?SurfaceHeight', 'revision': '?MessageSequence'}, 'Feature': {'id': 'Identifier', 'kind': 'ContributionKind', 'title': '?string'}, 'ServiceRequirement': {'provider': 'Identifier', 'version': 'string', 'beforeVersion': '?string'}, 'PackageOverview': {'pluginId': 'Identifier', 'version': 'string', 'name': 'string', 'packageSha256': 'Digest', 'requires': 'Capabilities', 'optional': 'Capabilities', 'dependencies': 'Dependencies', 'services': 'OverviewServices', 'features': 'OverviewFeatures'}}
API2_ONLY = ('contributions', 'requires', 'optional')

ManifestSchema = Literal["candlescope.unified-plugin/1"]
SetSchema = Literal["candlescope.plugin-set/1"]
Trust = Literal["restricted", "full-trust"]
EntryKind = Literal["frontend", "backend", "desktop", "sandbox-view", "sidecar", "data"]
Runtime = Literal["python-module", "native-executable", "java-jar", "node-module", "wasm-component"]
ApiVersion = Literal[1, 2]
CandleField = Literal["open", "high", "low", "close", "volume"]
Operation = Literal["mean", "sum", "minimum", "maximum", "change", "deviation", "upperBand", "lowerBand"]
WindowVersion = Literal[1]
PinKind = Literal["source", "archive"]
MethodMode = Literal["query", "subscription", "command"]
ScalarType = Literal["integer", "text", "boolean", "number"]
ProgramVersion = Literal[2]
ViewProtocol = Literal["candlescope.workspace-view/1"]
ViewAction = Literal["ready", "select", "height", "notice"]
MarketKind = Literal["series-provider/1", "series-export/1", "series-import/1", "service-method/1", "service-use/1", "workspace/1", "indicator/1", "scanner/1", "event-source/1", "panel/1", "chart-layer/1", "menu-item/1", "symbol-provider/2", "market-data-provider/2"]
MarketBlock = Literal["revoked", "owner", "current", "isolation", "platform", "host", "size", "migration", "blocked"]
ContributionKind = Literal["series-provider/1", "series-export/1", "series-import/1", "service-method/1", "service-use/1", "workspace/1", "indicator/1", "scanner/1", "practice-account/1", "practice-ticket/1", "event-source/1", "panel/1", "chart-layer/1", "menu-item/1", "symbol-provider/2", "market-data-provider/2"]
PublicError = Literal["CAPABILITY_REQUIRED", "CAPABILITY_OPTIONAL", "INVALID_INPUT", "NO_COVERAGE", "SERVICE_UNAVAILABLE", "SERVICE_SCOPE", "SERVICE_VERSION", "SET_ARCHIVE_CHANGED"]
Opcode = Literal["sample", "field", "constant", "abs", "negate", "lag", "sqrt", "add", "subtract", "multiply", "divide", "minimum", "maximum", "greater", "less", "equal", "prior", "select"]
Identifier = str
Digest = str
Capability = str
Major = str
WindowLength = int
Capabilities = dict[str, "Major"]
Dependencies = dict[str, str]
Entries = list["Entry"]
Contributions = list["Contribution"]
Commands = list["Command"]
Permissions = list["Permission"]
Targets = list[str]
Permission = Union[str, "Scope"]
Pins = list["Pin"]
ProgramLength = int
EpochMs = int
Index = int
Arguments = list["Index"]
Instructions = list["Instruction"]
SurfaceHeight = int
SurfaceTargets = list["ChartTarget"]
RowIndex = int
MessageSequence = int
OverviewFeatures = list["Feature"]
OverviewServices = list["ServiceRequirement"]


class Window(TypedDict):
    version: WindowVersion
    operation: Operation
    length: WindowLength


class Entry(TypedDict):
    id: Identifier
    kind: EntryKind
    path: str
    runtime: NotRequired[Runtime]
    startup: NotRequired[Targets]


class Command(TypedDict):
    id: Identifier
    title: str
    entryId: Identifier
    exampleInput: NotRequired[dict[str, Any]]


class Scope(TypedDict):
    id: str
    scope: dict[str, Any]


class Contribution(TypedDict):
    id: Identifier
    kind: ContributionKind
    entryId: Identifier
    configuration: dict[str, Any]


class Manifest(TypedDict):
    schema: ManifestSchema
    id: Identifier
    name: str
    version: str
    hostApiVersion: ApiVersion
    trust: Trust
    entries: Entries
    commands: NotRequired[Commands]
    contributions: NotRequired[Contributions]
    permissions: NotRequired[Permissions]
    dependencies: NotRequired[Dependencies]
    requires: NotRequired[Capabilities]
    optional: NotRequired[Capabilities]


class Pin(TypedDict):
    pluginId: Identifier
    version: str
    kind: PinKind
    sha256: Digest


class SetLock(TypedDict):
    schema: SetSchema
    artifacts: Pins


class Instruction(TypedDict):
    op: Opcode
    field: NotRequired[CandleField]
    value: NotRequired[float]
    args: NotRequired[Arguments]
    period: NotRequired[ProgramLength]


class Program(TypedDict):
    version: ProgramVersion
    length: ProgramLength
    warmup: ProgramLength
    steps: Instructions
    anchorMs: NotRequired[EpochMs]


class ChartTarget(TypedDict):
    key: str
    exchange: str
    marketType: str
    symbol: str


class Surface(TypedDict):
    entryId: Identifier
    height: SurfaceHeight
    focusColumn: NotRequired[str]
    markets: NotRequired[SurfaceTargets]


class SurfaceMessage(TypedDict):
    type: ViewAction
    sequence: MessageSequence
    challenge: str
    row: NotRequired[RowIndex]
    height: NotRequired[SurfaceHeight]
    revision: NotRequired[MessageSequence]


class Feature(TypedDict):
    id: Identifier
    kind: ContributionKind
    title: NotRequired[str]


class ServiceRequirement(TypedDict):
    provider: Identifier
    version: str
    beforeVersion: NotRequired[str]


class PackageOverview(TypedDict):
    pluginId: Identifier
    version: str
    name: str
    packageSha256: Digest
    requires: Capabilities
    optional: Capabilities
    dependencies: Dependencies
    services: OverviewServices
    features: OverviewFeatures


def valid_wire(name: str, value: Any) -> bool:
    """Check decoded structures. Scope, package identity and permissions require host review."""
    if name == "object":
        return isinstance(value, dict)
    if name == "string":
        return isinstance(value, str)
    if name == "number":
        return type(value) in (int, float) and abs(value) <= 2**53 - 1 and math.isfinite(value)
    if name == "boolean":
        return type(value) is bool
    if name in ENUMS:
        return type(value) is type(ENUMS[name][0]) and value in ENUMS[name]
    if name in RECORDS:
        fields = RECORDS[name]
        if not isinstance(value, dict) or value.keys() - fields.keys():
            return False
        if name == "Manifest" and value.get("hostApiVersion") == 1 and any(k in value for k in API2_ONLY):
            return False
        return all((k not in value and v.startswith("?")) or
                   (k in value and valid_wire(v.lstrip("?"), value[k])) for k, v in fields.items())
    kind = TYPES.get(name, {})
    if "pattern" in kind:
        return isinstance(value, str) and re.fullmatch(kind["pattern"], value) is not None
    if "range" in kind:
        lo, hi = kind["range"]
        return type(value) is int and lo <= value <= hi
    if "list" in kind:
        item, lo, hi = kind["list"]
        return isinstance(value, list) and lo <= len(value) <= hi and all(valid_wire(item, x) for x in value)
    if "map" in kind:
        key, val, hi = kind["map"]
        return isinstance(value, dict) and len(value) <= hi and all(
            valid_wire(key, k) and valid_wire(val, v) for k, v in value.items()
        )
    return any(valid_wire(k, value) for k in kind.get("either", ()))


def negotiate(required, optional, available=CAPABILITIES):
    if not valid_wire("Capabilities", required) or not valid_wire("Capabilities", optional) or required.keys() & optional.keys():
        raise ValueError("invalid or overlapping capability requirements")
    enabled, missing, omitted = {}, {}, {}
    for k, v in sorted({**required, **optional}.items()):
        if v in available.get(k, ()):
            enabled[k] = v
        elif k in required:
            missing[k] = v
        else:
            omitted[k] = v
    return {"enabled": enabled, "missing": missing, "unavailable": omitted}
