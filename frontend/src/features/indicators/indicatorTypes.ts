import type { KlineSeriesIdentityInput } from "../market-data/klineSeriesIdentity.js";
import type { KlineBar } from "../market-data/marketDataTypes.js";

export type IndicatorParams = Record<string, unknown>;
export type IndicatorSecurityMode = "safe" | "research" | "unsafe";
export type IndicatorKind = "builtin" | "script" | "custom";
export type IndicatorSeriesType = "line" | "histogram" | string;

export interface ScriptRuntimeDescriptor {
  id: string;
  name: string;
  version: string;
  package: string;
  languages: ScriptLanguageIdentity[];
  features: string[];
  requiredHostFeatures: string[];
  meta: Record<string, unknown>;
}

export interface ScriptLanguageIdentity {
  id: string;
  name: string;
  extensions: string[];
  aliases: string[];
}

export interface ScriptLanguageDescriptor extends ScriptLanguageIdentity {
  runtimeId: string | null;
  routeMode: string;
  available: boolean;
  features: string[];
}

export interface ScriptRuntimeCatalog {
  schemaVersion: number;
  defaultLanguage: string;
  languages: ScriptLanguageDescriptor[];
  runtimes: ScriptRuntimeDescriptor[];
}

export interface IndicatorDefinition {
  /** Durable contribution identity. Resolve the signed instance again on each activation. */
  extension?: { pluginId: string; id: string; contract: "indicator/1" };
  /** Runtime-only capability status. Never persist this as user visibility. */
  dormantReason?: string;
  runtimeNotice?: "pine.host.recovered" | "pine.host.resetNotice" | "pine.host.runtimeResetNotice" | "pine.host.alertFailed" | null;
  id: string;
  /** Stable identity shared by linked chart groups; computed results remain cell-local. */
  bindingId?: string;
  /** Explicit execution ownership. Existing indicators remain hosted by default. */
  executionTarget?: "hosted" | "local";
  name?: string;
  engineName?: string | null;
  script?: string;
  language?: string;
  params?: IndicatorParams;
  securityMode?: IndicatorSecurityMode | string;
  visible?: boolean;
  lines?: IndicatorLine[];
  error?: string | null;
  description?: string;
  category?: string;
  paneTarget?: string;
  paramSchema?: IndicatorParameterSchema[];
  isPreset?: boolean;
  is_builtin?: boolean;
  kind?: IndicatorKind | string;
  renderHints?: Record<string, unknown>;
  /** Runtime only: spans of the cached result computed from a partial seed. */
  partialSeed?: readonly IndicatorPartialSeedRange[];
}

interface IndicatorParameterBase {
  label?: string;
  title?: string;
  tooltip?: string;
  group?: string;
  inline?: string;
  type?: string;
  default?: unknown;
  current?: unknown;
  min?: number;
  max?: number;
  minval?: number;
  maxval?: number;
  step?: number;
  options?: string[];
  confirm?: boolean;
  active?: boolean;
  display?: string;
}

export type IndicatorParameterSchema =
  | (IndicatorParameterBase & { key: string; name?: string })
  | (IndicatorParameterBase & { name: string; key?: string });

export interface IndicatorOhlcvBar {
  time: number;
  /** Original script clock for ordered chart rows. */
  sourceTime?: number;
  open: number;
  high: number;
  low: number;
  close: number;
  volume: number;
  is_closed?: boolean;
}

export interface IndicatorValuePoint {
  time: number;
  value: number;
  color?: string;
}

export interface IndicatorColorPoint {
  time: number;
  color: string;
  value?: number;
}

interface IndicatorAnnotationPointFields {
  value?: number;
  color?: string;
  text?: string;
  position?: string;
  shape?: string;
  size?: string;
  endTime?: number;
}

export type IndicatorAnnotationPoint =
  | (IndicatorAnnotationPointFields & { time: number })
  | (IndicatorAnnotationPointFields & { value: number; time?: number });

export interface IndicatorLine {
  latestValueMissing?: boolean;
  inputAxis?: "display-ordinal";
  nativeScene?: Record<string, unknown>;
  data: IndicatorValuePoint[];
  id?: string;
  indicatorId?: string;
  localId?: string;
  outputName?: string | null;
  name?: string;
  title?: string;
  color?: string;
  lineWidth?: number;
  lineStyle?: number;
  type?: IndicatorSeriesType;
  overlay?: boolean;
  pane?: string;
  scale?: string;
  valueFormat?: "notional" | string;
  zIndex?: number;
  visible?: boolean;
  base?: number;
  trackPrice?: boolean;
  colorData?: IndicatorColorPoint[] | null;
  /** Display-only override. A change also affects previously settled bars. */
  histogramPalette?: string;
  /** Internal renderer hint. Historical snapshot/patch/range paths reset it. */
  renderUpdate?: "tail" | "full" | null;
  /** Owner indicator's partial-seed spans, attached by pane projection for legends. */
  partialSeed?: readonly IndicatorPartialSeedRange[];
}

/**
 * Whether a builtin range result had its full convergence warmup before the
 * first returned bar (ADR-INDICATOR-001 §4). `partial` values were computed
 * from the earliest locally stored bar and are recomputed when older history
 * is persisted.
 */
export interface IndicatorSeedState {
  state: "converged" | "partial";
  warmupBars: number;
  seedBars: number;
}

/**
 * Bars whose values came from a partial seed: from the start of a range
 * reported `partial` through the last bar before the convergence warmup was
 * reached. `seedBars` counts stored bars before `start`.
 */
export interface IndicatorPartialSeedRange extends IndicatorRange {
  warmupBars: number;
  seedBars: number;
}

export interface IndicatorDrawing {
  inputAxis?: "display-ordinal";
  id: string;
  indicatorId?: string;
  pane: string;
  asOf: number;
  times: number[];
  objects: Array<{ kind: "lines" | "labels" | "boxes" | "polylines" | "linefills" | "tables" | "plotseries" | "gradientfills"; row: Record<string, unknown> }>;
}

export interface IndicatorMarker {
  inputAxis?: "display-ordinal";
  data: IndicatorAnnotationPoint[];
  indicatorId?: string;
  id?: string;
  pane?: string;
  shape?: string;
  color?: string;
  text?: string;
  position?: string;
  size?: string;
}

export interface IndicatorFill {
  inputAxis?: "display-ordinal";
  indicatorId?: string;
  id?: string;
  pane?: string;
  plot1_id?: string;
  plot2_id?: string;
  color?: string;
  colorData?: IndicatorColorPoint[];
  title?: string;
  type?: "betweenSeries" | string;
  seriesIds?: string[];
  localSeriesIds?: Array<string | null>;
  style?: { color?: string; title?: string };
  data?: IndicatorAnnotationPoint[];
}

export interface IndicatorHLine {
  inputAxis?: "display-ordinal";
  indicatorId?: string;
  id?: string;
  pane?: string;
  price?: number;
  title?: string;
  color?: string;
  linestyle?: number | string;
  linewidth?: number;
  data?: IndicatorAnnotationPoint[];
}

export interface IndicatorBgColor {
  inputAxis?: "display-ordinal";
  indicatorId?: string;
  id?: string;
  pane?: string;
  title?: string;
  color?: string;
  regions?: IndicatorAnnotationPoint[];
  data?: IndicatorAnnotationPoint[];
}

export interface IndicatorBarColor {
  inputAxis?: "display-ordinal";
  indicatorId?: string;
  id?: string;
  pane?: string;
  data: IndicatorColorPoint[];
}

export interface IndicatorSignal {
  inputAxis?: "display-ordinal";
  indicatorId?: string;
  id?: string;
  pane?: string;
  name?: string;
  side?: string;
  message?: string;
  data: IndicatorAnnotationPoint[];
}

export type IndicatorOutput =
  | { kind: "line"; value: IndicatorLine }
  | { kind: "marker"; value: IndicatorMarker }
  | { kind: "fill"; value: IndicatorFill }
  | { kind: "hline"; value: IndicatorHLine }
  | { kind: "bgcolor"; value: IndicatorBgColor }
  | { kind: "barcolor"; value: IndicatorBarColor }
  | { kind: "signal"; value: IndicatorSignal };

export interface NormalizedIndicatorPayload {
  drawings?: IndicatorDrawing[] | undefined;
  lines: IndicatorLine[];
  markers: IndicatorMarker[];
  fills: IndicatorFill[];
  hlines: IndicatorHLine[];
  bgcolors: IndicatorBgColor[];
  barcolors: IndicatorBarColor[];
  signals: IndicatorSignal[];
}

export type IndicatorAuxiliaryItem =
  | IndicatorMarker
  | IndicatorFill
  | IndicatorHLine
  | IndicatorBgColor
  | IndicatorBarColor
  | IndicatorSignal;

export type IndicatorAuxiliaryKey = Exclude<
  keyof NormalizedIndicatorPayload,
  "lines"
>;

export interface IndicatorErrorDetail {
  message: string;
  line?: number;
  column?: number;
  hint?: string;
}

export interface IndicatorUnifiedSeries {
  id: string;
  localId: string;
  indicatorId?: string | null;
  pane: string;
  type: IndicatorSeriesType;
  data: IndicatorValuePoint[];
  style: {
    nativeScene?: Record<string, unknown>;
    title: string;
    color: string;
    lineWidth: number;
    lineStyle: number;
    colorData?: IndicatorColorPoint[];
    visible?: boolean;
    base?: number;
    trackPrice?: boolean;
  };
  scale?: string;
  zIndex?: number;
}

export type IndicatorAnnotationType =
  "marker" | "hline" | "bgcolor" | "barcolor" | "signal";

export interface IndicatorUnifiedAnnotation {
  id: string;
  indicatorId?: string | null;
  pane: string;
  type: IndicatorAnnotationType;
  data: IndicatorAnnotationPoint[];
  style: Record<string, unknown>;
  scale?: string;
  zIndex?: number;
}

export interface IndicatorCalculationReference {
  schemaVersion: 1;
  domainId: string;
  generation: number;
  sequence: number;
}

export interface IndicatorCalculationPosition extends IndicatorCalculationReference {
  view: "current-projection";
  origin: number;
  observedThrough: number;
  closedThrough: number;
  inputRevision: string;
}

export interface IndicatorPayloadEnvelope {
  type?: string;
  calculation?: IndicatorCalculationPosition;
  drawings?: IndicatorDrawing[] | undefined;
  meta?: Record<string, unknown>;
  ok: boolean | null;
  schemaVersion?: number;
  outputSchemaVersion?: number;
  error?: string | null;
  detail?: unknown;
  code?: string;
  errorDetail?: IndicatorErrorDetail;
  lines: IndicatorLine[];
  series: IndicatorUnifiedSeries[];
  annotations: IndicatorUnifiedAnnotation[];
  fills: IndicatorFill[];
  legacyFills: IndicatorFill[];
  markers: IndicatorMarker[];
  hlines: IndicatorHLine[];
  bgcolors: IndicatorBgColor[];
  barcolors: IndicatorBarColor[];
  signals: IndicatorSignal[];
  param_schema: IndicatorParameterSchema[];
  range?: IndicatorRange;
  /** Builtin range payloads only; absent elsewhere. */
  seed?: IndicatorSeedState;
  dataRevision?: IndicatorRevision;
  __httpStatus?: number;
  history_state?: "ready" | "pending" | "exhausted";
  complete?: boolean;
  retryable?: boolean;
  terminal_reason?: string | null;
  earliest_available_ms?: number | null;
  next_before_ms?: number | null;
  availability_revision?: string | null;
  excluded_ranges?: IndicatorExcludedRange[];
}

export interface IndicatorExcludedRange {
  start_ms: number;
  end_ms: number;
  reason?: string;
}

export interface IndicatorRange {
  start: number;
  end: number;
}

export interface IndicatorRevision {
  serverEpoch?: string;
  correctionRevision?: string;
  closedThrough?: number;
  token?: string;
  dirtyRange?: IndicatorRange;
  historyInvalid?: true;
  closed_through?: number;
}

export interface IndicatorRangeSegment extends IndicatorRange {
  revision?: IndicatorRevision;
  points?: number;
}

export interface IndicatorCoverage {
  firstTime: number;
  lastTime: number;
  points: number;
}

export interface IndicatorRangeOptions {
  interval?: unknown;
  step?: unknown;
  revision?: unknown;
  cascadeRight?: boolean;
}

export interface IndicatorRangeIntent extends IndicatorRange {
  reason: string;
  targetKey: string;
  revision?: IndicatorRevision | null;
}

export interface IndicatorVisibleRange {
  time?: { from?: unknown; to?: unknown } | null;
  logical?: { from?: unknown; to?: unknown } | null;
}

export interface InitialHostedRange extends IndicatorRange {
  startIndex: number;
  endIndex: number;
  visibleStart: number | null;
  visibleEnd: number | null;
  visibleStartIndex: number;
  visibleEndIndex: number;
  warmupBars: number;
  paddingBars: number;
}

export interface DeferredRightCatchupPlan {
  key: string;
  signature: string;
  range: IndicatorRange;
  firstSeenAt: number;
  delayMs: number;
  [key: string]: unknown;
}

export interface IndicatorRangeRequest {
  seriesIdentity?: KlineSeriesIdentityInput | undefined;
  clientId: string;
  kind?: IndicatorKind | string;
  language?: string;
  securityMode?: IndicatorSecurityMode | string;
  name?: string;
  customId?: string;
  script?: string;
  params?: IndicatorParams;
  symbol: string;
  interval: string;
  marketType: string;
  exchange: string;
  start: number;
  end: number;
  reason?: string;
  requestScope?: string;
  requestGeneration?: number;
  signal?: AbortSignal;
}

export interface IndicatorRangeBatchItem {
  clientId: string;
  payload: IndicatorPayloadEnvelope;
}

export interface IndicatorRangeBatchResponse {
  ok: boolean;
  results: IndicatorRangeBatchItem[];
}

/** Captured replay observation, shared by all jobs using the same OHLCV. */
export interface IndicatorReplayContext {
  sessionId: string;
  trackId: string;
  dataEpoch: string;
  revealedBoundaryMs: number;
  sourceSequence?: number;
}

export interface IndicatorChartInput {
  request: import("../market-data/synthetic/syntheticSeries.js").SyntheticRequest;
  seriesId: string; generation: string; revision: number;
}

export interface IndicatorComputeRequest {
  chartInput?: IndicatorChartInput;
  seriesIdentity?: KlineSeriesIdentityInput | undefined;
  mode?: string;
  language?: string;
  securityMode?: string;
  name?: string;
  script?: string;
  ohlcv: IndicatorOhlcvBar[];
  params?: IndicatorParams;
  symbol?: string;
  interval?: string;
  marketType?: string;
  exchange?: string;
  replayContext?: IndicatorReplayContext;
}

export interface IndicatorComputeBatchJob {
  clientId: string;
  jobKey: string;
  request: IndicatorComputeRequest;
}

export interface IndicatorComputeBatchItem {
  clientId: string;
  jobKey: string;
  payload: IndicatorPayloadEnvelope;
}

export interface IndicatorComputeBatchResponse {
  ok: boolean;
  results: IndicatorComputeBatchItem[];
}

export interface IndicatorPreset extends IndicatorDefinition {
  name: string;
  engineName: string;
  script: string;
  language?: string;
  params: IndicatorParams;
  description: string;
  category: string;
  paramSchema: IndicatorParameterSchema[];
  outputs: string[];
  is_builtin: boolean;
  defaultEnabled: boolean;
  paneTarget: string;
}

export interface IndicatorRegistrySpec {
  name: string;
  display_name: string;
  description: string;
  category: string;
  inputs: string[];
  outputs: string[];
  params: IndicatorParams;
  paramSchema: IndicatorParameterSchema[];
  is_builtin: boolean;
}

export interface CustomIndicatorRecord {
  schemaVersion: number;
  id: string;
  kind: string;
  name: string;
  description: string;
  script: string;
  language?: string;
  /** A retired Pyne script: listed and kept, never run or relabelled. */
  retired?: boolean;
  params: IndicatorParams;
  paramSchema: IndicatorParameterSchema[];
  renderHints: Record<string, unknown>;
  securityMode?: string | null;
  createdAt?: number;
  updatedAt?: number;
}

export interface CustomIndicatorSaveInput extends Omit<
  CustomIndicatorRecord,
  "id" | "schemaVersion"
> {
  id?: string;
  schemaVersion?: number;
}


export interface IndicatorDeleteResponse {
  ok: true;
  id: string;
}

export interface IndicatorWsParseSuccess {
  ok: true;
  message: IndicatorWsMessage;
}

export interface IndicatorWsParseFailure {
  ok: false;
  error: Error;
}

export type IndicatorWsParseResult =
  IndicatorWsParseSuccess | IndicatorWsParseFailure;

export interface IndicatorWsHandlers {
  onSnapshot?: (indicatorId: string, message: IndicatorSnapshotMessage) => void;
  onPatch?: (indicatorId: string, message: IndicatorPatchMessage) => void;
  onReplaceRange?: (
    indicatorId: string,
    message: IndicatorReplaceRangeMessage,
  ) => void;
  onRecomputed?: (
    indicatorId: string,
    message: IndicatorRecomputedMessage,
  ) => void;
  onSubscribed?: (
    indicatorId: string,
    message: IndicatorSubscribedMessage,
  ) => void;
  onValues?: (
    indicatorId: string,
    values: Record<string, unknown>,
    barTime: number,
    isFinal: boolean,
    message: IndicatorValuesMessage,
    sourceSubscriptionSignature?: string,
  ) => void;
  onError?: (indicatorId: string, message: IndicatorErrorMessage) => void;
}

export interface IndicatorCacheContext {
  /** Current script projections include chart-owned opaque observations. */
  projectionOwner?: string | undefined;
  inputSource?: import("./indicatorInputBinding.js").IndicatorCacheInputSource | undefined;
  /** Entire provided input including calculation origin, not just output range. */
  localInputKey?: string | undefined;
  seriesIdentity?: KlineSeriesIdentityInput | undefined;
  exchange: string;
  marketType: string;
  symbol: string;
  interval: string;
  candleUpColor: string;
  candleDownColor: string;
}

export interface IndicatorCacheMetadata {
  inputVersion?: import("../market-data/manager/sharedMarketCache.js").MarketInputVersion;
  range?: IndicatorRange | null;
  revision?: IndicatorRevision | null;
  dataRevision?: IndicatorRevision | null;
  cascadeRight?: boolean;
  /** Seed state of the payload being cached; applies to `range`. */
  seed?: IndicatorSeedState | null;
}

export interface IndicatorCacheEntry {
  key: string;
  contentVersion: number;
  dependencyKey: string;
  indicatorId: string;
  context: IndicatorCacheContext;
  normalized: NormalizedIndicatorPayload;
  schema: IndicatorParameterSchema[];
  outputCoverage: IndicatorCoverage | null;
  coverage: IndicatorCoverage | null;
  computedSegments: IndicatorRangeSegment[];
  staleSegments: IndicatorRangeSegment[];
  revision: IndicatorRevision | null;
  /** Present only while some cached values came from a partial seed. */
  partialSeed?: readonly IndicatorPartialSeedRange[];
  lastUpdatedMs: number;
  lastAccessMs: number;
}

export interface IndicatorCacheResult {
  indicatorId: string;
  contentVersion: number;
  normalized: NormalizedIndicatorPayload;
  schema: IndicatorParameterSchema[];
  outputCoverage: IndicatorCoverage | null;
  coverage: IndicatorCoverage | null;
  computedSegments: IndicatorRangeSegment[];
  staleSegments: IndicatorRangeSegment[];
  revision: IndicatorRevision | null;
  partialSeed?: readonly IndicatorPartialSeedRange[];
  lastUpdatedMs: number;
}

export interface IndicatorCacheResultMetadata {
  key: string;
  indicatorId: string;
  contentVersion: number;
  outputCoverage: IndicatorCoverage | null;
  coverage: IndicatorCoverage | null;
  computedSegments: IndicatorRangeSegment[];
  staleSegments: IndicatorRangeSegment[];
  revision: IndicatorRevision | null;
  partialSeed?: readonly IndicatorPartialSeedRange[];
  lastUpdatedMs: number;
}

export interface IndicatorSubscriptionContext {
  calculation?: IndicatorCalculationReference;
  seriesIdentity?: KlineSeriesIdentityInput | undefined;
  candleDownColor?: string;
  candleUpColor?: string;
  chartData?: KlineBar[];
  chartDataLength?: number;
  exchange: string;
  interval: string;
  marketType: string;
  symbol: string;
  resumeFrom?: unknown;
  serverEpoch?: unknown;
  correctionRevision?: unknown;
}

export interface IndicatorSubscribeMessage {
  calculation?: IndicatorCalculationReference;
  pineChartTransport?: "snapshot";
  seriesIdentity?: KlineSeriesIdentityInput | undefined;
  action: "subscribe";
  clientId: string;
  kind: "builtin" | "script";
  exchange: string;
  marketType: string;
  symbol: string;
  interval: string;
  displayName: string;
  params: IndicatorParams;
  historyLimit: number;
  name?: string;
  customId?: string;
  script?: string;
  language?: string;
  securityMode?: string;
  resumeFrom?: number;
  serverEpoch?: string;
  correctionRevision?: string;
}

interface IndicatorWsBase {
  type: string;
  seq?: number;
  clientId?: string;
}

export interface IndicatorSnapshotMessage
  extends IndicatorWsBase, IndicatorPayloadEnvelope {
  type: "indicator.snapshot";
  clientId: string;
  indicatorId?: string;
  barTime?: number;
}

export interface IndicatorPatchMessage
  extends IndicatorWsBase, IndicatorPayloadEnvelope {
  type: "indicator.patch";
  clientId: string;
  range: IndicatorRange;
  reason?: string;
}

export interface IndicatorReplaceRangeMessage
  extends IndicatorWsBase, IndicatorPayloadEnvelope {
  type: "indicator.replace_range";
  clientId: string;
  range: IndicatorRange;
  reason?: string;
}

export interface IndicatorRecomputedMessage extends IndicatorWsBase {
  type: "indicator.recomputed";
  clientId: string;
  range: IndicatorRange;
  dirtyRange?: IndicatorRange;
  dirty_range?: IndicatorRange;
  dataRevision?: IndicatorRevision;
  data_revision?: IndicatorRevision;
  revision?: IndicatorRevision;
  timestampMs?: number;
}

export interface IndicatorSubscribedMessage extends IndicatorWsBase {
  calculation?: IndicatorCalculationPosition;
  type: "indicator.subscribed";
  clientId: string;
  ok?: boolean | null;
  indicatorId?: string;
  subscriptionStatus?: "accepted" | "failed" | string;
  realtimeStatus?: "live" | "unavailable" | string;
  requestedInterval?: string;
  canonicalInterval?: string;
  failure?: {
    interval?: string;
    code?: string;
    message?: string;
  };
  code?: string;
  error?: string | null;
  detail?: unknown;
  errorDetail?: IndicatorErrorDetail;
  resumeStatus?: string;
  resume_status?: string;
  resumeReason?: string | null;
  resume_reason?: string | null;
  dataRevision?: IndicatorRevision;
  data_revision?: IndicatorRevision;
  revision?: IndicatorRevision;
  interval?: string;
  range?: IndicatorRange;
  resumeRange?: IndicatorRange;
  resume_range?: IndicatorRange;
  historyRange?: IndicatorRange;
  history_range?: IndicatorRange;
}

export interface IndicatorValuesMessage extends IndicatorWsBase {
  type: "indicator.preview" | "indicator.update";
  clientId: string;
  values: Record<string, unknown>;
  barTime: number;
  bar?: KlineBar;
}

export interface IndicatorErrorMessage extends IndicatorWsBase {
  type: "indicator.error" | "error";
  clientId: string;
  error?: string;
  detail?: unknown;
  code?: string;
  errorDetail?: IndicatorErrorDetail;
}

export interface IndicatorControlMessage extends IndicatorWsBase {
  type: "heartbeat" | "connected" | "indicator.unsubscribed";
}

export type IndicatorWsMessage =
  | IndicatorSnapshotMessage
  | IndicatorPatchMessage
  | IndicatorReplaceRangeMessage
  | IndicatorRecomputedMessage
  | IndicatorSubscribedMessage
  | IndicatorValuesMessage
  | IndicatorErrorMessage
  | IndicatorControlMessage;

export interface IndicatorWsSequenceState {
  hasGap: boolean;
  nextSeq: number;
  expectedSeq: number | null;
  actualSeq: number | null;
}

export interface IndicatorOutputState {
  drawings?: IndicatorDrawing[] | undefined;
  markers: IndicatorMarker[];
  fills: IndicatorFill[];
  hlines: IndicatorHLine[];
  bgcolors: IndicatorBgColor[];
  barcolors: IndicatorBarColor[];
  signals: IndicatorSignal[];
  paramSchemas: Record<string, IndicatorParameterSchema[]>;
}

export type IndicatorOutputAction =
  | { type: "reset-context"; preserveParamSchemas?: boolean }
  | { type: "hydrate-cache"; entries: IndicatorCacheResult[] }
  | {
      type: "snapshot";
      indicatorId: string;
      normalized: NormalizedIndicatorPayload;
      schema?: IndicatorParameterSchema[];
    }
  | {
      type: "patch";
      indicatorId: string;
      normalized: NormalizedIndicatorPayload;
      range?: IndicatorRange;
      ok?: boolean;
    }
  | {
      type: "replace-range";
      indicatorId: string;
      normalized: NormalizedIndicatorPayload;
      range: IndicatorRange;
    }
  | { type: "remove-indicator"; indicatorId: string }
  | {
      type: "compute-results";
      drawings?: IndicatorDrawing[] | undefined;
      processedIds?: string[];
      markers?: IndicatorMarker[];
      fills?: IndicatorFill[];
      hlines?: IndicatorHLine[];
      bgcolors?: IndicatorBgColor[];
      barcolors?: IndicatorBarColor[];
      signals?: IndicatorSignal[];
      paramSchemas?: Record<string, IndicatorParameterSchema[]>;
    };
