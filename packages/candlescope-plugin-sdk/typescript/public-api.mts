// Generated from packages/plugin-protocol/protocol.json. Edit the protocol and run generate.py.
export const api = "candlescope.public-api/1";
export const capabilities = {"data":["1"],"indicators":["1"],"charts":["1"],"workspace":["1","2"],"commands":["1"],"events":["1"],"storage":["1"],"services":["1"],"history":["1"],"alerts":["1"],"scanners":["1"],"sets":["1"],"programs":["1"],"isolated-views":["1"],"tasks":["1"],"notifications":["1"]} as const;
export const errors = {"CAPABILITY_REQUIRED":"Update the host or select a release with compatible requirements.","CAPABILITY_OPTIONAL":"Optional features are unavailable. Other compatible features remain usable.","INVALID_INPUT":"Check the declared type, range and input identity.","NO_COVERAGE":"The requested interval does not have complete evidence.","SERVICE_UNAVAILABLE":"Activate the named service provider first.","SERVICE_SCOPE":"Review the field, market and data-use scope on both sides.","SERVICE_VERSION":"Choose a compatible provider version.","SET_ARCHIVE_CHANGED":"Select the packages matching the saved lock."} as const;
export const formula = {"arity":{"sample":0,"field":0,"constant":0,"abs":1,"negate":1,"lag":1,"sqrt":1,"add":2,"subtract":2,"multiply":2,"divide":2,"minimum":2,"maximum":2,"greater":2,"less":2,"equal":2,"prior":2,"select":3},"delaySlots":1024,"windowWork":4096,"publishedWork":1024} as const;
export const contributions = {"SERIES_PROVIDER":"series-provider/1","SERIES_EXPORT":"series-export/1","SERIES_IMPORT":"series-import/1","METHOD":"service-method/1","METHOD_USE":"service-use/1","WORKSPACE":"workspace/1","INDICATOR":"indicator/1","SCANNER":"scanner/1","PRACTICE_ACCOUNT":"practice-account/1","PRACTICE_TICKET":"practice-ticket/1","EVENT_SOURCE":"event-source/1","PANEL":"panel/1","CHART_LAYER":"chart-layer/1","MENU_ITEM":"menu-item/1","SYMBOL_PROVIDER":"symbol-provider/2","MARKET_DATA_PROVIDER":"market-data-provider/2"} as const;
export const enums = {"ManifestSchema":["candlescope.unified-plugin/1"],"SetSchema":["candlescope.plugin-set/1"],"Trust":["restricted","full-trust"],"EntryKind":["frontend","backend","desktop","sandbox-view","sidecar","data"],"Runtime":["python-module","native-executable","java-jar","node-module","wasm-component"],"ApiVersion":[1,2],"CandleField":["open","high","low","close","volume"],"Operation":["mean","sum","minimum","maximum","change","deviation","upperBand","lowerBand"],"WindowVersion":[1],"PinKind":["source","archive"],"MethodMode":["query","subscription","command"],"ScalarType":["integer","text","boolean","number"],"ProgramVersion":[2],"ViewProtocol":["candlescope.workspace-view/1"],"ViewAction":["ready","select","height","notice"],"MarketKind":["series-provider/1","series-export/1","series-import/1","service-method/1","service-use/1","workspace/1","indicator/1","scanner/1","event-source/1","panel/1","chart-layer/1","menu-item/1","symbol-provider/2","market-data-provider/2"],"MarketBlock":["revoked","owner","current","isolation","platform","host","size","migration","blocked"],"ContributionKind":["series-provider/1","series-export/1","series-import/1","service-method/1","service-use/1","workspace/1","indicator/1","scanner/1","practice-account/1","practice-ticket/1","event-source/1","panel/1","chart-layer/1","menu-item/1","symbol-provider/2","market-data-provider/2"],"PublicError":["CAPABILITY_REQUIRED","CAPABILITY_OPTIONAL","INVALID_INPUT","NO_COVERAGE","SERVICE_UNAVAILABLE","SERVICE_SCOPE","SERVICE_VERSION","SET_ARCHIVE_CHANGED"],"Opcode":["sample","field","constant","abs","negate","lag","sqrt","add","subtract","multiply","divide","minimum","maximum","greater","less","equal","prior","select"]} as const;
export const types = {"Identifier":{"pattern":"[a-z0-9](?:[a-z0-9._-]{0,126}[a-z0-9])?"},"Digest":{"pattern":"sha256:[0-9a-f]{64}"},"Capability":{"pattern":"[a-z][a-z0-9.-]{0,63}"},"Major":{"pattern":"[1-9][0-9]{0,3}"},"WindowLength":{"range":[1,256]},"Capabilities":{"map":["Capability","Major",32]},"Dependencies":{"map":["Identifier","string",32]},"Entries":{"list":["Entry",1,32]},"Contributions":{"list":["Contribution",0,16]},"Commands":{"list":["Command",0,16]},"Permissions":{"list":["Permission",0,64]},"Targets":{"list":["string",0,16]},"Permission":{"either":["string","Scope"]},"Pins":{"list":["Pin",1,256]},"ProgramLength":{"range":[1,4096]},"EpochMs":{"range":[0,8640000000000000]},"Index":{"range":[0,31]},"Arguments":{"list":["Index",1,3]},"Instructions":{"list":["Instruction",1,32]},"SurfaceHeight":{"range":[120,540]},"SurfaceTargets":{"list":["ChartTarget",1,24]},"RowIndex":{"range":[0,63]},"MessageSequence":{"range":[1,2147483647]},"OverviewFeatures":{"list":["Feature",0,16]},"OverviewServices":{"list":["ServiceRequirement",0,16]}} as const;
const records = {"Window":{"version":"WindowVersion","operation":"Operation","length":"WindowLength"},"Entry":{"id":"Identifier","kind":"EntryKind","path":"string","runtime":"?Runtime","startup":"?Targets"},"Command":{"id":"Identifier","title":"string","entryId":"Identifier","exampleInput":"?object"},"Scope":{"id":"string","scope":"object"},"Contribution":{"id":"Identifier","kind":"ContributionKind","entryId":"Identifier","configuration":"object"},"Manifest":{"schema":"ManifestSchema","id":"Identifier","name":"string","version":"string","hostApiVersion":"ApiVersion","trust":"Trust","entries":"Entries","commands":"?Commands","contributions":"?Contributions","permissions":"?Permissions","dependencies":"?Dependencies","requires":"?Capabilities","optional":"?Capabilities"},"Pin":{"pluginId":"Identifier","version":"string","kind":"PinKind","sha256":"Digest"},"SetLock":{"schema":"SetSchema","artifacts":"Pins"},"Instruction":{"op":"Opcode","field":"?CandleField","value":"?number","args":"?Arguments","period":"?ProgramLength"},"Program":{"version":"ProgramVersion","length":"ProgramLength","warmup":"ProgramLength","steps":"Instructions","anchorMs":"?EpochMs"},"ChartTarget":{"key":"string","exchange":"string","marketType":"string","symbol":"string"},"Surface":{"entryId":"Identifier","height":"SurfaceHeight","focusColumn":"?string","markets":"?SurfaceTargets"},"SurfaceMessage":{"type":"ViewAction","sequence":"MessageSequence","challenge":"string","row":"?RowIndex","height":"?SurfaceHeight","revision":"?MessageSequence"},"Feature":{"id":"Identifier","kind":"ContributionKind","title":"?string"},"ServiceRequirement":{"provider":"Identifier","version":"string","beforeVersion":"?string"},"PackageOverview":{"pluginId":"Identifier","version":"string","name":"string","packageSha256":"Digest","requires":"Capabilities","optional":"Capabilities","dependencies":"Dependencies","services":"OverviewServices","features":"OverviewFeatures"}} as const;
const api2Only = ["contributions","requires","optional"] as const;
export type ManifestSchema = "candlescope.unified-plugin/1";
export type SetSchema = "candlescope.plugin-set/1";
export type Trust = "restricted" | "full-trust";
export type EntryKind = "frontend" | "backend" | "desktop" | "sandbox-view" | "sidecar" | "data";
export type Runtime = "python-module" | "native-executable" | "java-jar" | "node-module" | "wasm-component";
export type ApiVersion = 1 | 2;
export type CandleField = "open" | "high" | "low" | "close" | "volume";
export type Operation = "mean" | "sum" | "minimum" | "maximum" | "change" | "deviation" | "upperBand" | "lowerBand";
export type WindowVersion = 1;
export type PinKind = "source" | "archive";
export type MethodMode = "query" | "subscription" | "command";
export type ScalarType = "integer" | "text" | "boolean" | "number";
export type ProgramVersion = 2;
export type ViewProtocol = "candlescope.workspace-view/1";
export type ViewAction = "ready" | "select" | "height" | "notice";
export type MarketKind = "series-provider/1" | "series-export/1" | "series-import/1" | "service-method/1" | "service-use/1" | "workspace/1" | "indicator/1" | "scanner/1" | "event-source/1" | "panel/1" | "chart-layer/1" | "menu-item/1" | "symbol-provider/2" | "market-data-provider/2";
export type MarketBlock = "revoked" | "owner" | "current" | "isolation" | "platform" | "host" | "size" | "migration" | "blocked";
export type ContributionKind = "series-provider/1" | "series-export/1" | "series-import/1" | "service-method/1" | "service-use/1" | "workspace/1" | "indicator/1" | "scanner/1" | "practice-account/1" | "practice-ticket/1" | "event-source/1" | "panel/1" | "chart-layer/1" | "menu-item/1" | "symbol-provider/2" | "market-data-provider/2";
export type PublicError = "CAPABILITY_REQUIRED" | "CAPABILITY_OPTIONAL" | "INVALID_INPUT" | "NO_COVERAGE" | "SERVICE_UNAVAILABLE" | "SERVICE_SCOPE" | "SERVICE_VERSION" | "SET_ARCHIVE_CHANGED";
export type Opcode = "sample" | "field" | "constant" | "abs" | "negate" | "lag" | "sqrt" | "add" | "subtract" | "multiply" | "divide" | "minimum" | "maximum" | "greater" | "less" | "equal" | "prior" | "select";
export type Identifier = string;
export type Digest = string;
export type Capability = string;
export type Major = string;
export type WindowLength = number;
export type Capabilities = Record<string, Major>;
export type Dependencies = Record<string, string>;
export type Entries = Array<Entry>;
export type Contributions = Array<Contribution>;
export type Commands = Array<Command>;
export type Permissions = Array<Permission>;
export type Targets = Array<string>;
export type Permission = string | Scope;
export type Pins = Array<Pin>;
export type ProgramLength = number;
export type EpochMs = number;
export type Index = number;
export type Arguments = Array<Index>;
export type Instructions = Array<Instruction>;
export type SurfaceHeight = number;
export type SurfaceTargets = Array<ChartTarget>;
export type RowIndex = number;
export type MessageSequence = number;
export type OverviewFeatures = Array<Feature>;
export type OverviewServices = Array<ServiceRequirement>;
export interface Window {
  version: WindowVersion;
  operation: Operation;
  length: WindowLength;
}
export interface Entry {
  id: Identifier;
  kind: EntryKind;
  path: string;
  runtime?: Runtime;
  startup?: Targets;
}
export interface Command {
  id: Identifier;
  title: string;
  entryId: Identifier;
  exampleInput?: Record<string, unknown>;
}
export interface Scope {
  id: string;
  scope: Record<string, unknown>;
}
export interface Contribution {
  id: Identifier;
  kind: ContributionKind;
  entryId: Identifier;
  configuration: Record<string, unknown>;
}
export interface Manifest {
  schema: ManifestSchema;
  id: Identifier;
  name: string;
  version: string;
  hostApiVersion: ApiVersion;
  trust: Trust;
  entries: Entries;
  commands?: Commands;
  contributions?: Contributions;
  permissions?: Permissions;
  dependencies?: Dependencies;
  requires?: Capabilities;
  optional?: Capabilities;
}
export interface Pin {
  pluginId: Identifier;
  version: string;
  kind: PinKind;
  sha256: Digest;
}
export interface SetLock {
  schema: SetSchema;
  artifacts: Pins;
}
export interface Instruction {
  op: Opcode;
  field?: CandleField;
  value?: number;
  args?: Arguments;
  period?: ProgramLength;
}
export interface Program {
  version: ProgramVersion;
  length: ProgramLength;
  warmup: ProgramLength;
  steps: Instructions;
  anchorMs?: EpochMs;
}
export interface ChartTarget {
  key: string;
  exchange: string;
  marketType: string;
  symbol: string;
}
export interface Surface {
  entryId: Identifier;
  height: SurfaceHeight;
  focusColumn?: string;
  markets?: SurfaceTargets;
}
export interface SurfaceMessage {
  type: ViewAction;
  sequence: MessageSequence;
  challenge: string;
  row?: RowIndex;
  height?: SurfaceHeight;
  revision?: MessageSequence;
}
export interface Feature {
  id: Identifier;
  kind: ContributionKind;
  title?: string;
}
export interface ServiceRequirement {
  provider: Identifier;
  version: string;
  beforeVersion?: string;
}
export interface PackageOverview {
  pluginId: Identifier;
  version: string;
  name: string;
  packageSha256: Digest;
  requires: Capabilities;
  optional: Capabilities;
  dependencies: Dependencies;
  services: OverviewServices;
  features: OverviewFeatures;
}
const dictionary = (v: unknown): v is Record<string, unknown> =>
  v !== null && typeof v === "object" && !Array.isArray(v);
const has = (v: object, key: string) => Object.prototype.hasOwnProperty.call(v, key);
export function validWire(name: string, value: unknown): boolean {
  if (name === "object") return dictionary(value);
  if (name === "string" || name === "boolean") return typeof value === name;
  if (name === "number") return typeof value === "number" && Math.abs(value) <= Number.MAX_SAFE_INTEGER;
  if (has(enums, name)) return enums[name as keyof typeof enums].some(v => v === value);
  if (has(records, name)) {
    if (!dictionary(value)) return false;
    const fields = records[name as keyof typeof records];
    if (name === "Manifest" && value.hostApiVersion === 1 && api2Only.some(k => has(value, k))) return false;
    return Object.keys(value).every(key => has(fields, key)) && Object.entries(fields).every(([k, v]) =>
      has(value, k) ? validWire(v.replace(/^\?/, ""), value[k]) : v.startsWith("?"));
  }
  if (!has(types, name)) return false;
  const kind = types[name as keyof typeof types];
  if ("pattern" in kind) return typeof value === "string" && new RegExp("^(?:" + kind.pattern + ")$").test(value);
  if ("range" in kind) return typeof value === "number" && Number.isInteger(value)
      && kind.range[0] <= value && value <= kind.range[1];
  if ("list" in kind) {
    const [item, min, max] = kind.list;
    return Array.isArray(value) && value.length >= min && value.length <= max && value.every(v => validWire(item, v));
  }
  if ("map" in kind) {
    const [key, type, max] = kind.map;
    return dictionary(value) && Object.keys(value).length <= max
      && Object.entries(value).every(([k, v]) => validWire(key, k) && validWire(type, v));
  }
  return "either" in kind && (kind.either as readonly string[]).some(k => validWire(k, value));
}

export function negotiate(required: Capabilities, optional: Capabilities,
  available: Readonly<Record<string, readonly string[]>> = capabilities) {
  if (!validWire("Capabilities", required) || !validWire("Capabilities", optional)
      || Object.keys(required).some(k => has(optional, k))) throw Error("Invalid capability requirements");
  const enabled: Capabilities = {}, missing: Capabilities = {}, unavailable: Capabilities = {};
  for (const [k, v] of Object.entries({ ...required, ...optional })) {
    (has(available, k) && available[k]!.includes(v) ? enabled : has(required, k) ? missing : unavailable)[k] = v;
  }
  return { enabled, missing, unavailable };
}

export function isWindow(value: unknown): value is Window { return validWire("Window", value); }
export function isEntry(value: unknown): value is Entry { return validWire("Entry", value); }
export function isCommand(value: unknown): value is Command { return validWire("Command", value); }
export function isScope(value: unknown): value is Scope { return validWire("Scope", value); }
export function isContribution(value: unknown): value is Contribution { return validWire("Contribution", value); }
export function isManifest(value: unknown): value is Manifest { return validWire("Manifest", value); }
export function isPin(value: unknown): value is Pin { return validWire("Pin", value); }
export function isSetLock(value: unknown): value is SetLock { return validWire("SetLock", value); }
export function isInstruction(value: unknown): value is Instruction { return validWire("Instruction", value); }
export function isProgram(value: unknown): value is Program { return validWire("Program", value); }
export function isChartTarget(value: unknown): value is ChartTarget { return validWire("ChartTarget", value); }
export function isSurface(value: unknown): value is Surface { return validWire("Surface", value); }
export function isSurfaceMessage(value: unknown): value is SurfaceMessage { return validWire("SurfaceMessage", value); }
export function isFeature(value: unknown): value is Feature { return validWire("Feature", value); }
export function isServiceRequirement(value: unknown): value is ServiceRequirement { return validWire("ServiceRequirement", value); }
export function isPackageOverview(value: unknown): value is PackageOverview { return validWire("PackageOverview", value); }
export function isIdentifier(value: unknown): value is Identifier { return validWire("Identifier", value); }
export function isDigest(value: unknown): value is Digest { return validWire("Digest", value); }
export function isCapability(value: unknown): value is Capability { return validWire("Capability", value); }
export function isMajor(value: unknown): value is Major { return validWire("Major", value); }
export function isWindowLength(value: unknown): value is WindowLength { return validWire("WindowLength", value); }
export function isCapabilities(value: unknown): value is Capabilities { return validWire("Capabilities", value); }
export function isDependencies(value: unknown): value is Dependencies { return validWire("Dependencies", value); }
export function isEntries(value: unknown): value is Entries { return validWire("Entries", value); }
export function isContributions(value: unknown): value is Contributions { return validWire("Contributions", value); }
export function isCommands(value: unknown): value is Commands { return validWire("Commands", value); }
export function isPermissions(value: unknown): value is Permissions { return validWire("Permissions", value); }
export function isTargets(value: unknown): value is Targets { return validWire("Targets", value); }
export function isPermission(value: unknown): value is Permission { return validWire("Permission", value); }
export function isPins(value: unknown): value is Pins { return validWire("Pins", value); }
export function isProgramLength(value: unknown): value is ProgramLength { return validWire("ProgramLength", value); }
export function isEpochMs(value: unknown): value is EpochMs { return validWire("EpochMs", value); }
export function isIndex(value: unknown): value is Index { return validWire("Index", value); }
export function isArguments(value: unknown): value is Arguments { return validWire("Arguments", value); }
export function isInstructions(value: unknown): value is Instructions { return validWire("Instructions", value); }
export function isSurfaceHeight(value: unknown): value is SurfaceHeight { return validWire("SurfaceHeight", value); }
export function isSurfaceTargets(value: unknown): value is SurfaceTargets { return validWire("SurfaceTargets", value); }
export function isRowIndex(value: unknown): value is RowIndex { return validWire("RowIndex", value); }
export function isMessageSequence(value: unknown): value is MessageSequence { return validWire("MessageSequence", value); }
export function isOverviewFeatures(value: unknown): value is OverviewFeatures { return validWire("OverviewFeatures", value); }
export function isOverviewServices(value: unknown): value is OverviewServices { return validWire("OverviewServices", value); }
