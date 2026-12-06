import {
  BacktestApiError,
  type BacktestApiClient,
  type BacktestQuickPreset,
  type BacktestSnapshot,
  type ChartContextResolution,
  type ChartContextResolveRequest,
  type StrategyRevisionRecord,
} from "../backtestApi.js";
import {
  validExecutionOverrides, validStrategyRunSettings, type StrategyExecutionOverrides, type StrategyRunSettings,
} from "../../../shared/strategyRunSettings.js";
import { PreparationApiError, type PreparationJob } from "../../data-preparation/api.js";
import { aShareRulesApply, findLocalImportCalendar } from "../../local-data/localTradingCalendars.js";
import type { BacktestRunRecord } from "../backtestTypes.js";
import { StrategyRunStreamError } from "../backtestRunStream.js";
import {
  FROZEN_RESEARCH_CONTEXT_SCHEMA,
  type FrozenResearchContextV1,
  type ResearchQualitySummaryV1,
} from "../../research-data/researchDataTypes.js";
import {
  assembleFrozenResearchContext,
  projectResearchCapabilities,
} from "../../research-data/researchDataSourceModel.js";
import type { ResultProjectionIdentity } from "./chartStrategyTesterState.js";
import type { ChartStrategyRunRequest } from "./chartStrategyTesterUiModel.js";
import { parsePineLibraries } from "../../indicators/pineLibraryModel.js";
import { klineSeriesIdentityField } from "../../market-data/klineSeriesIdentity.js";
import { freezePineChartContexts, restoreAdvancedInputs } from "../native/nativeInputs.js";

export type ChartStrategyRunApi = Pick<BacktestApiClient,
  | "createStrategyRevision"
  | "resolveChartContext"
  | "materializeChartContext"
  | "smokeStrategyRevision"
  | "validate"
  | "createRun"
  | "getRun"
> & Partial<Pick<BacktestApiClient, "previewSnapshot" | "prepareChartContext">>;

export type ResearchRunSource =
  | { kind: "CURRENT_CHART"; materializeResolution?: ChartContextResolution | null }
  | { kind: "MARKET_HISTORY"; endTimeMsExclusive: number }
  | {
    kind: "IMPORTED_DATASET";
    datasetId: string;
    dataEpoch: string;
    interval: string;
    symbol: string;
    startTimeMs: number;
    endTimeMs: number;
    quality: ResearchQualitySummaryV1;
    marketTradeInput?: boolean;
    /** The dataset's import calendar (ADR-DATA-002 D2e) and declared quote currency; yuan A-share data runs with A-share rules. */
    calendarId?: string | null | undefined;
    quoteAsset?: string | null | undefined;
  };

export type ChartStrategyRunStage =
  | "COMPILING"
  | "RESOLVING"
  | "MATERIALIZING"
  | "VALIDATING"
  | "QUEUED"
  | "RUNNING";

export interface ChartStrategyFrozenRunRequest extends ChartStrategyRunRequest {
  parameterHash: string;
}

export interface ChartStrategyRunDiagnostics {
  code: string;
  message: string;
  action: string;
  details: Record<string, unknown>;
  sourceDiagnostics: Array<Record<string, unknown>>;
}

export type ChartStrategyRunOutcome =
  | {
    kind: "NEEDS_DATA";
    frozen: ChartStrategyFrozenRunRequest;
    revision: StrategyRevisionRecord;
    resolution: ChartContextResolution;
    frozenContext: FrozenResearchContextV1 | null;
  }
  | {
    kind: "UNSUPPORTED";
    frozen: ChartStrategyFrozenRunRequest;
    revision: StrategyRevisionRecord;
    resolution: ChartContextResolution;
    frozenContext: FrozenResearchContextV1 | null;
  }
  | {
    kind: "TERMINAL";
    frozen: ChartStrategyFrozenRunRequest;
    revision: StrategyRevisionRecord;
    resolution: ChartContextResolution;
    run: BacktestRunRecord;
    identity: ResultProjectionIdentity;
    frozenContext: FrozenResearchContextV1;
  };

export class ChartStrategyRunError extends Error {
  constructor(
    readonly code: string,
    message: string,
    readonly details: Record<string, unknown> = {},
  ) {
    super(message);
    this.name = "ChartStrategyRunError";
  }
}

export function canonicalChartStrategyJson(value: unknown): string {
  if (value === null) return "null";
  if (typeof value === "string" || typeof value === "boolean") return JSON.stringify(value);
  if (typeof value === "number") {
    if (!Number.isFinite(value)) throw new TypeError("non-finite values cannot enter Run identity");
    return JSON.stringify(value);
  }
  if (Array.isArray(value)) return `[${value.map(canonicalChartStrategyJson).join(",")}]`;
  if (typeof value === "object") {
    const source = value as Record<string, unknown>;
    return `{${Object.keys(source).sort().map((key) => (
      `${JSON.stringify(key)}:${canonicalChartStrategyJson(source[key])}`
    )).join(",")}}`;
  }
  throw new TypeError("unsupported value in Run identity");
}

export async function chartStrategySha256(value: unknown): Promise<`sha256:${string}`> {
  const subtle = globalThis.crypto?.subtle;
  if (!subtle) throw new ChartStrategyRunError("HASH_UNAVAILABLE", "SHA-256 is unavailable");
  const bytes = new TextEncoder().encode(canonicalChartStrategyJson(value));
  const digest = new Uint8Array(await subtle.digest("SHA-256", bytes));
  return `sha256:${[...digest].map((item) => item.toString(16).padStart(2, "0")).join("")}`;
}

function cloneFrozen<T>(value: T): T {
  return JSON.parse(canonicalChartStrategyJson(value)) as T;
}

function selectedOutputMode(frozen: ChartStrategyFrozenRunRequest, revision: StrategyRevisionRecord): "SIGNAL" | "TARGET_POSITION" | "ORDER_INTENT" {
  if (frozen.attachment.pythonBarExecution) return frozen.attachment.pythonBarExecution.outputMode;
  if (frozen.language === "pine" && revision.output_modes.includes("ORDER_INTENT")) return "ORDER_INTENT";
  if (revision.output_modes.includes("TARGET_POSITION")) return "TARGET_POSITION";
  return revision.output_modes[0] === "ORDER_INTENT" ? "ORDER_INTENT" : "SIGNAL";
}

function executionParameters(frozen: ChartStrategyRunRequest): Record<string, unknown> {
  const parameters = cloneFrozen(frozen.attachment.parameters);
  if (frozen.language === "pine") {
    delete parameters.__pineLibraries;
    delete parameters.__pineLibrariesText;
    delete parameters.__pineInputs;
  }
  return parameters;
}

export function chartStrategyQuickPresetIdForMarket(marketType: string): string {
  return marketType === "spot" ? "CRYPTO_SPOT_STANDARD_V1" : "CRYPTO_PERP_STANDARD_V1";
}

export async function freezeChartStrategyRunRequest(
  request: ChartStrategyRunRequest,
): Promise<ChartStrategyFrozenRunRequest> {
  const cloned = cloneFrozen(request);
  if (cloned.language === "pine") {
    const parameters = cloned.attachment.parameters;
    const libraries = parsePineLibraries(typeof parameters.__pineLibrariesText === "string"
      ? parameters.__pineLibrariesText : JSON.stringify(parameters.__pineLibraries ?? {}));
    delete parameters.__pineLibrariesText;
    delete parameters.__pineLibraries;
    if (Object.keys(libraries).length) parameters.__pineLibraries = libraries;
  }
  if (cloned.language === "python" && !cloned.pythonTrustedConfirmed) {
    throw new ChartStrategyRunError("TRUSTED_LOCAL_UNCONFIRMED", "Confirm local Python permissions before running");
  }
  if (cloned.attachment.executionOverrides !== undefined && !validExecutionOverrides(cloned.attachment.executionOverrides)) {
    throw new ChartStrategyRunError("INVALID_EXECUTION_SETTINGS", "Invalid account or cost settings", { next_step: "check capital, position, leverage and costs" });
  }
  const parameterHash = await chartStrategySha256(cloned.attachment.parameters);
  return Object.freeze({
    ...cloned,
    session: Object.freeze({ ...cloned.session }),
    attachment: Object.freeze({
      ...cloned.attachment,
      quickPresetId: chartStrategyQuickPresetIdForMarket(cloned.session.marketType),
      parameters: Object.freeze({ ...cloned.attachment.parameters }),
      customRange: cloned.attachment.customRange
        ? Object.freeze({ ...cloned.attachment.customRange })
        : null,
    }),
    parameterHash,
  });
}

export function chartContextRequestForFrozen(
  frozen: ChartStrategyFrozenRunRequest,
): ChartContextResolveRequest {
  const rangeMode = frozen.attachment.rangeMode;
  const range = frozen.attachment.customRange;
  if (rangeMode !== "ALL_AVAILABLE" && !range) {
    throw new ChartStrategyRunError(
      "RANGE_UNAVAILABLE",
      "the selected chart range is not frozen yet",
      { next_step: "choose all available data or freeze a custom range" },
    );
  }
  return {
    exchange: frozen.session.exchange,
    market_type: frozen.session.marketType,
    symbol: frozen.session.symbol,
    interval: frozen.session.interval,
    range_mode: rangeMode,
    start_time_ms: rangeMode === "ALL_AVAILABLE" ? null : range!.startMs,
    // The precise research editor uses an exclusive end. Preparation expands
    // the inclusive wire timestamp to the end of its containing bar.
    end_time_ms: rangeMode === "ALL_AVAILABLE" ? null : range!.endMs
      - (rangeMode === "CUSTOM" && frozen.attachment.fidelityPreference === "PRECISE" ? 1 : 0),
    fidelity_preference: frozen.attachment.fidelityPreference,
    ...klineSeriesIdentityField(frozen.session.exchange, frozen.session),
  };
}

function revisionLanguage(language: ChartStrategyFrozenRunRequest["language"]): string {
  return language === "python" ? "PYTHON_EDITOR" : "PINE_ENGINE";
}

function requireString(source: Record<string, string>, name: string): string {
  const value = String(source[name] ?? "").trim();
  if (!value) {
    throw new ChartStrategyRunError(
      "FEE_PRESET_UNKNOWN",
      `quick preset field ${name} is unavailable`,
      { next_step: "select or confirm the market fee preset" },
    );
  }
  return value;
}

function readyRange(resolution: ChartContextResolution): { startTimeMs: number; endTimeMs: number } {
  const startTimeMs = resolution.coverage.requested_start_ms
    ?? resolution.coverage.available_start_ms;
  const endTimeMs = resolution.coverage.requested_end_ms
    ?? resolution.coverage.available_end_ms;
  if (startTimeMs === null || endTimeMs === null || startTimeMs >= endTimeMs) {
    throw new ChartStrategyRunError(
      "DATA_COVERAGE_INCOMPLETE",
      "the immutable chart range has no valid absolute boundaries",
      { next_step: "resolve the chart range again" },
    );
  }
  return { startTimeMs, endTimeMs };
}

function requireReadyIdentity(resolution: ChartContextResolution): {
  datasetId: string;
  dataEpoch: string;
  snapshotHash: string;
} {
  if (resolution.status !== "READY"
    || !resolution.dataset_id
    || !resolution.data_epoch
    || !resolution.snapshot_hash
    || !resolution.coverage.complete) {
    throw new ChartStrategyRunError(
      "CHART_CONTEXT_NOT_READY",
      "chart context is not an immutable READY snapshot",
      { next_step: "resolve or prepare data again" },
    );
  }
  return {
    datasetId: resolution.dataset_id,
    dataEpoch: resolution.data_epoch,
    snapshotHash: resolution.snapshot_hash,
  };
}

export function buildChartStrategyRunBody(input: {
  frozen: ChartStrategyFrozenRunRequest;
  revision: StrategyRevisionRecord;
  resolution: ChartContextResolution;
  pineContexts?: Awaited<ReturnType<typeof freezePineChartContexts>>;
}): Record<string, unknown> {
  return {
    ...fixedStrategyRunBody({
      session: input.frozen.session,
      attachment: input.frozen.attachment,
      cellScope: input.frozen.cellScope,
      revision: input.revision,
      resolution: input.resolution,
      outputMode: selectedOutputMode(input.frozen, input.revision),
      parameters: executionParameters(input.frozen),
      warmupBars: input.frozen.attachment.pythonBarExecution?.warmupBars ?? input.resolution.preparation?.warmup_bars ?? 0,
    }),
    ...(input.frozen.language === "python" ? {
      python_runtime_mode: "TRUSTED_LOCAL",
      python_trusted_confirmed: input.frozen.pythonTrustedConfirmed === true,
    } : {}),
    ...(input.pineContexts?.length ? { pine_contexts: input.pineContexts } : {}),
    strategy_draft_id: input.frozen.draftId,
  };
}

/**
 * ADR-DATA-002 D2h: a dataset on a trading calendar runs with that market's preset
 * instead of its market type's (`quick_preset_for_dataset`). The selected preset stays
 * the market type's; the resolution names the one the run uses.
 */
const DATASET_PRESET_MARKET_PRESET: Readonly<Record<string, string>> = {
  CN_A_SHARE_STANDARD_V1: "CRYPTO_SPOT_STANDARD_V1",
};

/** Pine strategies keep their own fills: market rules apply to builtin, Python and external strategies only. */
const PINE_PROVIDER_KINDS: ReadonlySet<string> = new Set(["PINE_ENGINE", "PINE_SUBSET"]);

function fixedStrategyRunBody(input: {
  session: ChartStrategyRunRequest["session"];
  attachment: Pick<ChartStrategyRunRequest["attachment"], "rangeMode" | "quickPresetId" | "executionOverrides" | "pythonBarExecution" | "signalChart">;
  cellScope: string;
  revision: StrategyRevisionRecord;
  resolution: ChartContextResolution;
  parameters: Record<string, unknown>;
  outputMode: string;
  warmupBars: number;
}): Record<string, unknown> {
  const identity = requireReadyIdentity(input.resolution);
  const range = readyRange(input.resolution);
  const cost = input.resolution.cost_preset;
  const account = input.resolution.account_execution_preset;
  const feeSource = requireString(cost, "fee_source");
  const feeBps = requireString(cost, "fee_bps");
  const presetRevision = requireString(cost, "preset_revision");
  const quickPresetId = input.resolution.quick_preset_id;
  const selectedPresetId = String(input.attachment.quickPresetId || quickPresetId).trim();
  if (!selectedPresetId || (selectedPresetId !== quickPresetId
    && DATASET_PRESET_MARKET_PRESET[quickPresetId] !== selectedPresetId)) {
    throw new ChartStrategyRunError(
      "QUICK_PRESET_MISMATCH",
      "the selected quick preset does not match the resolved market",
      { next_step: "use the resolved market preset and run again" },
    );
  }
  const overrides = input.attachment.executionOverrides;
  const profile = input.attachment.pythonBarExecution;
  const marketRules = PINE_PROVIDER_KINDS.has(input.revision.provider_kind) ? undefined : account.market_rules;
  if (marketRules && profile?.executionModel === "PRACTICE") {
    throw new ChartStrategyRunError("FIDELITY_UNSUPPORTED", "A-share rules run with the standard bar execution, not the practice account model");
  }
  return {
    ...(input.attachment.signalChart ? { signal_chart: input.attachment.signalChart } : {}),
    strategy_revision_id: input.revision.revision_id,
    dataset_id: identity.datasetId,
    data_epoch: identity.dataEpoch,
    snapshot_hash: identity.snapshotHash,
    fidelity_mode: input.resolution.fidelity.mode,
    source_event_kind: input.resolution.fidelity.mode === "BAR_APPROX" ? "BAR" : "AGG_TRADE",
    start_time_ms: range.startTimeMs,
    end_time_ms: range.endTimeMs,
    symbol: input.session.symbol,
    interval: input.session.interval,
    warmup_bars: input.warmupBars,
    parameters: input.parameters,
    output_mode: input.outputMode,
    signal_trace_mode: "PAGED_V1",
    account_model: requireString(account, "account_model"),
    ...(marketRules ? { market_rules: marketRules } : {}),
    contract_data_mode: requireString(account, "contract_data_mode"),
    initial_balance: overrides?.initialBalance ?? requireString(account, "initial_cash"),
    slippage_bps: overrides?.slippageBps ?? requireString(cost, "slippage_bps"),
    taker_fee_bps: overrides?.feeBps ?? feeBps,
    maker_fee_bps: overrides?.feeBps ?? feeBps,
    fee_source: overrides ? "user-defined" : feeSource,
    funding_rate: "0",
    funding_interval_hours: 8,
    funding_mode: requireString(account, "funding_mode"),
    leverage: overrides?.leverage ?? requireString(account, "leverage"),
    sizing_policy: requireString(account, "sizing_policy"),
    equity_percent: overrides?.equityPercent ?? requireString(account, "equity_percent"),
    ...(profile?.executionModel === "LEGACY" || profile?.executionModel === "PRACTICE" ? {} : {
      execution_model_revision: requireString(account, "execution_model_revision"), participation_rate: "0.1",
    }),
    // ADR-BACKTEST-015 P6e: the practice account model, shared with practice accounts.
    ...(profile?.executionModel === "PRACTICE" ? { account_rules: "PRACTICE_V1" } : {}),
    latency_ms: 0,
    latency_events: 0,
    order_end_policy: "CANCEL_AT_END",
    exchange: input.session.exchange,
    market_type: input.session.marketType,
    gap_policy: "REJECT",
    quick_preset_id: quickPresetId,
    quick_preset_revision: presetRevision,
    chart_range_mode: input.attachment.rangeMode,
    chart_cell_scope: input.cellScope,
  };
}

function sameReadyContext(left: ChartContextResolution, right: ChartContextResolution): boolean {
  return left.status === "READY"
    && right.status === "READY"
    && left.chart_context_hash === right.chart_context_hash
    && left.dataset_id === right.dataset_id
    && left.data_epoch === right.data_epoch
    && left.snapshot_hash === right.snapshot_hash
    && left.coverage.requested_start_ms === right.coverage.requested_start_ms
    && left.coverage.requested_end_ms === right.coverage.requested_end_ms
    && left.fidelity.mode === right.fidelity.mode;
}

export async function chartStrategyMaterializeKey(
  frozen: ChartStrategyFrozenRunRequest,
  resolution: ChartContextResolution,
): Promise<string> {
  const digest = await chartStrategySha256({
    schema: "CHART_STRATEGY_MATERIALIZE_V1",
    cellScope: frozen.cellScope,
    chartContextHash: resolution.chart_context_hash,
    request: resolution.request,
  });
  return `chart-data:${digest.slice("sha256:".length)}`;
}

export async function chartStrategyRunIdempotencyKey(input: {
  revisionId: string;
  resolution: ChartContextResolution;
  body: Record<string, unknown>;
}): Promise<string> {
  const digest = await chartStrategySha256({
    schema: "CHART_STRATEGY_RUN_V1",
    strategyRevisionId: input.revisionId,
    chartContextHash: input.resolution.chart_context_hash,
    config: input.body,
  });
  return `chart-run:${digest.slice("sha256:".length)}`;
}

function resultIdentity(input: {
  frozen: ChartStrategyFrozenRunRequest;
  revision: StrategyRevisionRecord;
  resolution: ChartContextResolution;
  body: Record<string, unknown>;
  runId: string;
  frozenContext: FrozenResearchContextV1;
}): ResultProjectionIdentity {
  const immutable = requireReadyIdentity(input.resolution);
  const range = readyRange(input.resolution);
  return {
    cellScope: input.frozen.cellScope,
    chartContextHash: input.resolution.chart_context_hash,
    strategyRevisionId: input.revision.revision_id,
    parameterHash: input.frozen.parameterHash,
    datasetId: immutable.datasetId,
    dataEpoch: immutable.dataEpoch,
    snapshotHash: immutable.snapshotHash,
    frozenContextHash: input.frozenContext.contextHash,
    startTimeMs: range.startTimeMs,
    endTimeMs: range.endTimeMs,
    executionProfileRevision: String(input.body.execution_model_revision ?? ""),
    runId: input.runId,
  };
}

interface ImportedExecutionPresets {
  quick_preset_id: string;
  cost_preset: Record<string, string>;
  account_execution_preset: Record<string, string>;
}

/**
 * The quick preset of an imported dataset, as the backend's chart context picks it
 * (`quick_preset_for_dataset`). ADR-DATA-002 D2h: datasets on the A-share calendar
 * run with A-share lots, costs and T+1 (`market_rules`).
 */
function importedSpotExecutionPresets(calendarId: string | null | undefined, quoteAsset: string | null | undefined,
  symbol: string): ImportedExecutionPresets {
  const execution = {
    execution_model_revision: "EXECUTION_REALISM_V2",
    contract_data_mode: "LEGACY_FIXED_V1",
    funding_mode: "OFF",
  };
  if (aShareRulesApply(calendarId, quoteAsset, symbol)) {
    return {
      quick_preset_id: "CN_A_SHARE_STANDARD_V1",
      cost_preset: {
        preset_id: "CN_A_SHARE_STANDARD_V1",
        preset_revision: "1",
        fee_source: "cn-a-share-preset",
        fee_bps: "2.5",
        slippage_bps: "1",
      },
      account_execution_preset: {
        account_model: "SPOT_CASH_V1",
        market_rules: "CN_A_SHARE_V1",
        sizing_policy: "EQUITY_PERCENT_V1",
        equity_percent: "50",
        initial_cash: "1000000",
        leverage: "1",
        ...execution,
      },
    };
  }
  return {
    quick_preset_id: "CRYPTO_SPOT_STANDARD_V1",
    cost_preset: {
      preset_id: "CRYPTO_SPOT_STANDARD_V1",
      preset_revision: "2",
      fee_source: "exchange-market-preset",
      fee_bps: "10",
      slippage_bps: "1",
    },
    account_execution_preset: {
      account_model: "SPOT_CASH_V1",
      sizing_policy: "EQUITY_PERCENT_V1",
      equity_percent: "10",
      initial_cash: "10000",
      leverage: "1",
      ...execution,
    },
  };
}

/** The account and costs an imported dataset's runs start from, for the custom execution fields. */
export function importedExecutionDefaults(calendarId: string | null | undefined,
  quoteAsset: string | null | undefined, symbol: string): StrategyExecutionOverrides {
  const { cost_preset: cost, account_execution_preset: account } = importedSpotExecutionPresets(calendarId, quoteAsset,
    symbol);
  return {
    initialBalance: requireString(account, "initial_cash"),
    equityPercent: requireString(account, "equity_percent"),
    leverage: requireString(account, "leverage"),
    feeBps: requireString(cost, "fee_bps"),
    slippageBps: requireString(cost, "slippage_bps"),
  };
}

export function qualitySummaryFromImportedManifest(input: {
  rows: number;
  excludedRangeCount: number;
  volumeAvailable: boolean;
  calendarId?: string | null | undefined;
}): ResearchQualitySummaryV1 {
  return {
    // ADR-DATA-002 D2f: on an import calendar the excluded ranges are the stock's suspensions, which runs go through.
    status: input.excludedRangeCount > 0 && findLocalImportCalendar(input.calendarId) === null ? "gap" : "ok",
    rows: input.rows,
    excludedRangeCount: input.excludedRangeCount,
    volumeAvailable: input.volumeAvailable,
  };
}

export async function assembleFrozenContextFromResolution(
  sourceKind: "CURRENT_CHART" | "IMPORTED_DATASET",
  resolution: ChartContextResolution,
  quality: ResearchQualitySummaryV1,
): Promise<FrozenResearchContextV1> {
  const identity = requireReadyIdentity(resolution);
  const range = readyRange(resolution);
  return assembleFrozenResearchContext(
    {
      schemaVersion: FROZEN_RESEARCH_CONTEXT_SCHEMA,
      sourceKind,
      datasetId: identity.datasetId,
      dataEpoch: identity.dataEpoch,
      snapshotHash: identity.snapshotHash,
      interval: resolution.request.interval,
      startTimeMs: range.startTimeMs,
      endTimeMs: range.endTimeMs,
      symbol: resolution.request.symbol,
      qualitySummary: quality,
    },
    projectResearchCapabilities({
      sourceKind, quality, hasFrozenTrades: resolution.fidelity.mode === "AGG_TRADE_EXECUTION",
    }),
    identity.snapshotHash,
  );
}

function resolutionFromImportedPreview(input: {
  source: Extract<ResearchRunSource, { kind: "IMPORTED_DATASET" }>;
  rangeMode: ChartStrategyRunRequest["attachment"]["rangeMode"];
  preview: BacktestSnapshot;
  precise: boolean;
}): ChartContextResolution {
  const presets = importedSpotExecutionPresets(input.source.calendarId, input.source.quoteAsset, input.source.symbol);
  const mode = input.precise ? "AGG_TRADE_EXECUTION" : "BAR_APPROX";
  const gapped = input.source.quality.status === "gap";
  return {
    schema_version: "candlescope.backtest-chart-context/1",
    status: gapped ? "UNAVAILABLE" : "READY",
    resolution_token: `imported-${input.source.datasetId}`.padEnd(16, "0"),
    chart_context_hash: input.preview.snapshot_hash,
    expires_at_ms: Date.now() + 3_600_000,
    request: {
      exchange: "local",
      market_type: "spot",
      symbol: input.source.symbol,
      interval: input.source.interval,
      range_mode: input.rangeMode,
      start_time_ms: input.source.startTimeMs,
      end_time_ms: input.source.endTimeMs,
      fidelity_preference: input.precise ? "PRECISE" : "FAST",
    },
    dataset_id: input.source.datasetId,
    data_epoch: input.source.dataEpoch,
    snapshot_hash: input.preview.snapshot_hash,
    coverage: {
      requested_start_ms: input.source.startTimeMs,
      requested_end_ms: input.source.endTimeMs,
      available_start_ms: input.preview.coverage_start_ms,
      available_end_ms: input.preview.coverage_end_ms,
      row_count: input.preview.row_count,
      missing_ranges: gapped
        ? [{
          start_ms: input.source.startTimeMs,
          end_ms: input.source.endTimeMs,
          reason: "DATA_GAP",
          missing_bars: input.source.quality.excludedRangeCount,
        }]
        : [],
      complete: !gapped,
    },
    fidelity: {
      preference: input.precise ? "PRECISE" : "FAST",
      mode,
      capabilities: [mode],
    },
    quality_warnings: input.source.quality.status === "gap"
      ? [{ code: "DATA_GAP", message: "imported data has gaps" }]
      : [],
    quick_preset_id: presets.quick_preset_id,
    cost_preset: presets.cost_preset,
    account_execution_preset: presets.account_execution_preset,
    materialize: { required: false },
  };
}

export async function buildImportedExternalRunBody(input: {
  api: ChartStrategyRunApi;
  source: Extract<ResearchRunSource, { kind: "IMPORTED_DATASET" }>;
  settings: StrategyRunSettings;
  revision: StrategyRevisionRecord;
  outputMode: string;
  signal: AbortSignal;
}): Promise<Record<string, unknown>> {
  const { api, source, settings, revision, outputMode, signal } = input;
  if (!validStrategyRunSettings(settings) || settings.fidelityPreference === "PRECISE"
    || settings.pythonBarExecution || source.marketTradeInput) {
    throw new ChartStrategyRunError("FIDELITY_UNSUPPORTED", "External research needs imported candles and BAR execution");
  }
  if (revision.provider_kind !== "EXTERNAL_PROVIDER" || !revision.external_provider || !revision.output_modes.includes(outputMode)) {
    throw new ChartStrategyRunError("SCHEMA_UNKNOWN_FIELD", "Choose a supported output mode from the external model revision");
  }
  const preview = await previewImportedSnapshot(api, source, false, signal);
  const resolution = resolutionFromImportedPreview({ source, rangeMode: settings.rangeMode, preview, precise: false });
  if (!resolution.coverage.complete) {
    throw new ChartStrategyRunError("DATA_COVERAGE_INCOMPLETE", "Imported candles have gaps");
  }
  return fixedStrategyRunBody({
    session: { exchange: "local", marketType: "spot", symbol: source.symbol, interval: source.interval },
    attachment: { ...settings, quickPresetId: resolution.quick_preset_id },
    cellScope: "strategy-research-external",
    revision,
    resolution,
    parameters: {},
    outputMode,
    warmupBars: Number(revision.warmup_requirement.bars ?? 0),
  });
}

/** The bar snapshot of imported research data (ADR-BACKTEST-015 P5c4b: a saved strategy's coverage and smoke). */
export function previewImportedBars(api: Pick<ChartStrategyRunApi, "previewSnapshot">,
  source: Extract<ResearchRunSource, { kind: "IMPORTED_DATASET" }>, signal?: AbortSignal): Promise<BacktestSnapshot> {
  return previewImportedSnapshot(api, source, false, signal);
}

/**
 * A run of a saved strategy revision (a Python bundle, a builtin template; ADR-BACKTEST-015 P5c4b) over
 * imported candles with the workspace's run settings, built as an external model's run is. Returns the
 * body and the snapshot it runs on, which the revision's smoke must cover.
 */
export async function buildImportedSavedRunBody(input: {
  api: Pick<ChartStrategyRunApi, "previewSnapshot">;
  source: Extract<ResearchRunSource, { kind: "IMPORTED_DATASET" }>;
  settings: StrategyRunSettings;
  revision: StrategyRevisionRecord;
  outputMode: string;
  parameters: Record<string, unknown>;
  /** Bars before the range a strategy needs (a builtin RSI its length); at least the revision's own requirement. */
  warmupBars?: number;
  signal?: AbortSignal;
}): Promise<{ body: Record<string, unknown>; snapshot: BacktestSnapshot }> {
  const { api, source, settings, revision, outputMode, signal } = input;
  if (!validStrategyRunSettings(settings) || settings.fidelityPreference === "PRECISE"
    || settings.pythonBarExecution || source.marketTradeInput) {
    throw new ChartStrategyRunError("FIDELITY_UNSUPPORTED", "A saved strategy runs on imported candles with bar execution");
  }
  if (revision.provider_kind === "EXTERNAL_PROVIDER" || !revision.output_modes.includes(outputMode)) {
    throw new ChartStrategyRunError("SCHEMA_UNKNOWN_FIELD", "Choose an output mode the saved strategy supports");
  }
  const snapshot = await previewImportedSnapshot(api, source, false, signal);
  const resolution = resolutionFromImportedPreview({ source, rangeMode: settings.rangeMode, preview: snapshot, precise: false });
  if (!resolution.coverage.complete) {
    throw new ChartStrategyRunError("DATA_COVERAGE_INCOMPLETE", "Imported candles have gaps");
  }
  return { snapshot, body: fixedStrategyRunBody({
    session: { exchange: "local", marketType: "spot", symbol: source.symbol, interval: source.interval },
    attachment: { ...settings, quickPresetId: resolution.quick_preset_id },
    cellScope: "strategy-research-saved",
    revision,
    resolution,
    parameters: input.parameters,
    outputMode,
    warmupBars: Math.max(Number(revision.warmup_requirement?.bars ?? 0) || 0, input.warmupBars ?? 0),
  }) };
}

async function previewImportedSnapshot(
  api: Pick<ChartStrategyRunApi, "previewSnapshot">,
  source: Extract<ResearchRunSource, { kind: "IMPORTED_DATASET" }>,
  precise: boolean,
  signal?: AbortSignal,
): Promise<BacktestSnapshot> {
  if (typeof api.previewSnapshot !== "function") {
    throw new ChartStrategyRunError(
      "SNAPSHOT_PREVIEW_UNAVAILABLE",
      "imported data requires a backend snapshot preview",
      { next_step: "use the local library preview and run again" },
    );
  }
  const preview = await api.previewSnapshot({
    dataset_id: source.datasetId,
    data_epoch: source.dataEpoch,
    start_time_ms: source.startTimeMs,
    end_time_ms: source.endTimeMs,
    interval: source.interval,
    fidelity_mode: precise ? "AGG_TRADE_EXECUTION" : "BAR_APPROX",
    exchange: "local",
    market_type: "spot",
    contract_data_mode: "LEGACY_FIXED_V1",
    account_model: precise ? "SPOT_CASH_V1" : "LINEAR_PERP_ONE_WAY_V1",
    funding_mode: "OFF",
  }, signal);
  if (preview.data_epoch !== source.dataEpoch) {
    throw new ChartStrategyRunError(
      "DATA_SNAPSHOT_MISMATCH",
      "data version changed after preview",
      { next_step: "select the current data version and run again" },
    );
  }
  if (!preview.snapshot_hash) {
    throw new ChartStrategyRunError(
      "FRONTEND_MUST_NOT_INVENT_SNAPSHOT",
      "snapshot hash must come from the backend freeze step",
    );
  }
  if (precise && (!(preview.fidelity_capabilities ?? []).includes("AGG_TRADE_EXECUTION")
    || preview.quality?.source_quality !== "user_market_trades"
    || preview.coverage_start_ms !== source.startTimeMs || preview.coverage_end_ms !== source.endTimeMs)) {
    throw new ChartStrategyRunError("FIDELITY_UNSUPPORTED", "The frozen snapshot lacks the requested user market trades");
  }
  return preview;
}

/** A run over a frozen snapshot is accepted after a bounded smoke of the revision on that snapshot, then validation. */
async function smokeAndValidate(api: Pick<ChartStrategyRunApi, "smokeStrategyRevision" | "validate">, frozen: ChartStrategyFrozenRunRequest,
  revision: StrategyRevisionRecord, resolution: ChartContextResolution, body: Record<string, unknown>,
  range: ReturnType<typeof readyRange>, signal?: AbortSignal): Promise<void> {
  await api.smokeStrategyRevision(revision.revision_id, {
    ...(frozen.language === "python" ? { python_runtime_mode: "TRUSTED_LOCAL", python_trusted_confirmed: frozen.pythonTrustedConfirmed === true } : {}),
    dataset_id: resolution.dataset_id,
    snapshot_hash: resolution.snapshot_hash,
    start_time_ms: range.startTimeMs,
    end_time_ms: Math.min(range.endTimeMs, range.startTimeMs + 7 * 86_400_000),
    parameters: executionParameters(frozen),
  }, signal);
  await api.validate(body, signal);
}

/** What a strategy data preparation runs once the history is ready: the same run as a direct research run. */
function strategyPreparationIntent(frozen: ChartStrategyFrozenRunRequest, revision: StrategyRevisionRecord,
  pineContexts: Awaited<ReturnType<typeof freezePineChartContexts>>) {
  const profile = frozen.attachment.pythonBarExecution;
  return {
    ...(frozen.language === "python" ? { python_runtime_mode: "TRUSTED_LOCAL", python_trusted_confirmed: frozen.pythonTrustedConfirmed === true } : {}),
    ...(frozen.attachment.signalChart ? { signal_chart: frozen.attachment.signalChart } : {}),
    strategy_revision_id: revision.revision_id,
    parameters: executionParameters(frozen),
    ...(frozen.language === "pine" ? { output_mode: selectedOutputMode(frozen, revision) } : {}),
    ...(profile ? { python_bar_execution: profile } : {}),
    ...(pineContexts.length ? { pine_contexts: pineContexts } : {}),
    ...(frozen.attachment.executionOverrides ? { execution_overrides: frozen.attachment.executionOverrides } : {}),
    chart_cell_scope: frozen.cellScope,
    strategy_draft_id: frozen.draftId,
  };
}

/** One input of a research experiment: imported data (a frozen snapshot) or exchange history over a range. */
export type ResearchExperimentInput =
  | { input: Record<string, unknown>; source: Extract<ResearchRunSource, { kind: "IMPORTED_DATASET" }> }
  | { input: Record<string, unknown>; source: { kind: "MARKET_HISTORY"; session: ChartStrategyRunRequest["session"]; startMs: number; endMs: number } };

/**
 * The members of an experiment that runs one research request over several inputs (ADR-BACKTEST-015 P5b):
 * imported data becomes a run over its frozen snapshot, exchange history a strategy data preparation that
 * starts its run when the history is ready. One strategy revision serves every member.
 */
/** One strategy revision for every run an experiment makes, frozen from the request. */
function createResearchRevision(api: Pick<ChartStrategyRunApi, "createStrategyRevision">, base: ChartStrategyFrozenRunRequest,
  signal?: AbortSignal): Promise<StrategyRevisionRecord> {
  return api.createStrategyRevision({
    name: base.displayName,
    language: revisionLanguage(base.language),
    base_revision_id: null,
    source_text: base.source,
    parameter_schema: [],
    ...(base.language === "pine" ? { libraries: base.attachment.parameters.__pineLibraries ?? {} } : {}),
  }, signal);
}

/**
 * A robustness check's study (ADR-BACKTEST-015 P5c3): the request's Python strategy, frozen as one
 * revision, with the rule ``fields`` over an imported dataset. Study V2 runs strategies that output
 * signals on perpetual accounts, so the data must carry its historical contract data; the study runs
 * the strategy in trusted local Python, which the request has confirmed.
 */
export async function buildRobustnessStudy(options: {
  api: Pick<ChartStrategyRunApi, "createStrategyRevision" | "previewSnapshot">;
  request: ChartStrategyRunRequest;
  dataset: { dataset_id: string; data_epoch: string; interval: string };
  fields: Record<string, unknown> & { start_ms: number; end_ms: number };
  signal?: AbortSignal;
}): Promise<{ revision: StrategyRevisionRecord; study: Record<string, unknown> }> {
  const { request, dataset, fields } = options;
  if (request.language !== "python" || request.attachment.pythonBarExecution) {
    throw new ChartStrategyRunError("FIDELITY_UNSUPPORTED", "A robustness check runs a Python strategy that outputs signals",
      { next_step: "open a Python strategy" });
  }
  if (!request.pythonTrustedConfirmed) {
    throw new ChartStrategyRunError("PYTHON_TRUST_REQUIRED", "Confirm running this Python strategy on this computer");
  }
  const base = await freezeChartStrategyRunRequest(request);
  const revision = await createResearchRevision(options.api, base, options.signal);
  if (!revision.output_modes.includes("SIGNAL")) {
    throw new ChartStrategyRunError("PROVIDER_PROTOCOL_VIOLATION", "The strategy cannot output signals");
  }
  if (typeof options.api.previewSnapshot !== "function") {
    throw new ChartStrategyRunError("SNAPSHOT_PREVIEW_UNAVAILABLE", "imported data requires a backend snapshot preview");
  }
  const preview = await options.api.previewSnapshot({
    dataset_id: dataset.dataset_id, data_epoch: dataset.data_epoch, start_time_ms: fields.start_ms,
    end_time_ms: fields.end_ms - 1, interval: dataset.interval, fidelity_mode: "BAR_APPROX",
    contract_data_mode: "HISTORICAL_CONTRACT_V1", account_model: "LINEAR_PERP_ONE_WAY_V2",
    funding_mode: typeof fields.funding_mode === "string" ? fields.funding_mode : "OFF",
  }, options.signal);
  if ((preview.quality.contract_data as Record<string, unknown> | undefined)?.status !== "complete") {
    throw new ChartStrategyRunError("CONTRACT_DATA_REQUIRED", "The data has no complete historical contract data",
      { next_step: "import the contract history for this dataset" });
  }
  return { revision, study: {
    ...fields,
    strategy_revision_id: revision.revision_id, dataset_id: dataset.dataset_id, data_epoch: preview.data_epoch,
    dataset_snapshot_hash: preview.snapshot_hash, interval: dataset.interval, parameters: executionParameters(base),
    python_runtime_mode: "TRUSTED_LOCAL", python_trusted_confirmed: true,
  } };
}

export async function buildResearchExperimentMembers(options: {
  api: Pick<ChartStrategyRunApi, "createStrategyRevision" | "previewSnapshot" | "smokeStrategyRevision" | "validate">;
  request: ChartStrategyRunRequest;
  inputs: readonly ResearchExperimentInput[];
  signal?: AbortSignal;
}): Promise<{ revision: StrategyRevisionRecord; members: Array<Record<string, unknown>> }> {
  if (options.request.attachment.pythonBarExecution) {
    throw new ChartStrategyRunError("FIDELITY_UNSUPPORTED", "A saved continuous profile runs on its own chart market only");
  }
  const base = await freezeChartStrategyRunRequest(options.request);
  const revision = await createResearchRevision(options.api, base, options.signal);
  const members: Array<Record<string, unknown>> = [];
  for (const { input, source } of options.inputs) {
    const session = source.kind === "IMPORTED_DATASET"
      ? { exchange: "local", marketType: "spot", symbol: source.symbol, interval: source.interval }
      : { ...source.session };
    const attachment = source.kind === "IMPORTED_DATASET" ? options.request.attachment
      : { ...options.request.attachment, rangeMode: "CUSTOM" as const, customRange: { startMs: source.startMs, endMs: source.endMs } };
    const frozen = await freezeChartStrategyRunRequest({ ...options.request, session, attachment });
    const pineContexts = frozen.language === "pine" ? await freezePineChartContexts(
      restoreAdvancedInputs(frozen.attachment.parameters.__pineInputs, true).contexts,
      { exchange: frozen.session.exchange, market_type: frozen.session.marketType }, undefined, options.signal) : [];
    if (source.kind === "MARKET_HISTORY") {
      const context = chartContextRequestForFrozen(frozen);
      context.end_time_ms = source.endMs - 1;
      members.push({ input, preparation: { context, strategy: strategyPreparationIntent(frozen, revision, pineContexts) } });
      continue;
    }
    const precise = frozen.attachment.fidelityPreference === "PRECISE";
    if (precise && !source.marketTradeInput) {
      throw new ChartStrategyRunError("FIDELITY_UNSUPPORTED", "Imported data only supports bar estimates", { next_step: "use bar estimate" });
    }
    const preview = await previewImportedSnapshot(options.api, source, precise, options.signal);
    const resolution = resolutionFromImportedPreview({ source, rangeMode: frozen.attachment.rangeMode, preview, precise });
    if (resolution.status !== "READY" || !resolution.coverage.complete) {
      throw new ChartStrategyRunError("IMPORTED_DATASET_NOT_READY", "Imported data has gaps in the selected range",
        { next_step: "choose complete data or a shorter range" });
    }
    const body = buildChartStrategyRunBody({ frozen, revision, resolution, pineContexts });
    // As for a single run: the backend accepts a run over a snapshot only after the revision's smoke on it.
    await smokeAndValidate(options.api, frozen, revision, resolution, body, readyRange(resolution), options.signal);
    members.push({ input, run: body });
  }
  return { revision, members };
}

export async function runResearchBacktest(options: {
  api: ChartStrategyRunApi;
  request: ChartStrategyRunRequest;
  source: ResearchRunSource;
  signal?: AbortSignal;
  onStage?(stage: ChartStrategyRunStage): void;
  onRevision?(revision: StrategyRevisionRecord): void;
  onPreparation?(job: PreparationJob): void | Promise<void>;
  onResolution?(resolution: ChartContextResolution): void;
  onRunCreated?(run: BacktestRunRecord, identity: ResultProjectionIdentity): void | Promise<void>;
  onRunUpdate?(run: BacktestRunRecord): void;
  /**
   * The current chart's series must be committed before its range can be resolved (RC 34): right after
   * a switch the backend has no stored bars yet. Resolves once the chart is ready; rejects on abort.
   */
  waitForChartData?(signal: AbortSignal | undefined): Promise<void>;
  /** Follows the created run to its terminal record; the strategy data manager streams it (no polling). */
  waitForTerminal: (runId: string, signal: AbortSignal | undefined, onUpdate: (run: BacktestRunRecord) => void) => Promise<BacktestRunRecord>;
}): Promise<ChartStrategyRunOutcome> {
  const request = options.source.kind === "IMPORTED_DATASET"
    ? {
      ...options.request,
      session: {
        exchange: "local",
        marketType: "spot",
        symbol: options.source.symbol,
        interval: options.source.interval,
      },
    }
    : options.request;
  const frozen = await freezeChartStrategyRunRequest(request);
  const precise = frozen.attachment.fidelityPreference === "PRECISE";
  if (precise && options.source.kind === "IMPORTED_DATASET" && !options.source.marketTradeInput) {
    throw new ChartStrategyRunError(
      "FIDELITY_UNSUPPORTED", "Imported data only supports bar estimates", { next_step: "use bar estimate" },
    );
  }
  options.onStage?.("COMPILING");
  const revision = await options.api.createStrategyRevision({
    name: frozen.displayName,
    language: revisionLanguage(frozen.language),
    base_revision_id: null,
    source_text: frozen.source,
    parameter_schema: [],
    ...(frozen.language === "pine" ? { libraries: frozen.attachment.parameters.__pineLibraries ?? {} } : {}),
  }, options.signal);
  options.onRevision?.(revision);
  const pineContexts = frozen.language === "pine" ? await freezePineChartContexts(
    restoreAdvancedInputs(frozen.attachment.parameters.__pineInputs, true).contexts,
    { exchange: frozen.session.exchange, market_type: frozen.session.marketType }, undefined, options.signal) : [];

  let resolution: ChartContextResolution;
  let frozenContext: FrozenResearchContextV1 | null = null;
  if (options.source.kind === "IMPORTED_DATASET") {
    options.onStage?.("RESOLVING");
    const preview = await previewImportedSnapshot(options.api, options.source, precise, options.signal);
    resolution = resolutionFromImportedPreview({ source: options.source, rangeMode: frozen.attachment.rangeMode, preview, precise });
    options.onResolution?.(resolution);
    if (resolution.status !== "READY" || !resolution.coverage.complete) {
      return { kind: "UNSUPPORTED", frozen, revision, resolution, frozenContext: null };
    }
    frozenContext = await assembleFrozenContextFromResolution(
      "IMPORTED_DATASET",
      resolution,
      options.source.quality,
    );
  } else {
    const profile = frozen.attachment.pythonBarExecution;
    if (profile && (frozen.language !== "python" || frozen.attachment.fidelityPreference !== "FAST"
      || frozen.session.interval !== "1m" || !options.api.prepareChartContext)) {
      throw new ChartStrategyRunError("FIDELITY_UNSUPPORTED", "The saved continuous profile needs Python 1-minute BAR preparation");
    }
    const contextRequest = chartContextRequestForFrozen(frozen);
    if (options.source.kind === "MARKET_HISTORY") contextRequest.end_time_ms = options.source.endTimeMsExclusive - 1;
    if (options.source.kind === "CURRENT_CHART") await options.waitForChartData?.(options.signal);
    if (!precise && options.source.kind === "CURRENT_CHART" && options.source.materializeResolution) {
      options.onStage?.("MATERIALIZING");
      await options.api.materializeChartContext({
        resolution_token: options.source.materializeResolution.resolution_token,
        user_confirmed: true,
        idempotency_key: await chartStrategyMaterializeKey(frozen, options.source.materializeResolution),
        ...(options.source.materializeResolution.dataset_id
          ? { expected_dataset_id: options.source.materializeResolution.dataset_id }
          : {}),
        ...(options.source.materializeResolution.data_epoch
          ? { expected_data_epoch: options.source.materializeResolution.data_epoch }
          : {}),
      }, options.signal);
    }
    options.onStage?.("RESOLVING");
    resolution = await options.api.resolveChartContext(contextRequest, options.signal);
    options.onResolution?.(resolution);
    if (precise && resolution.status === "READY" && resolution.fidelity.mode !== "AGG_TRADE_EXECUTION") {
      throw new ChartStrategyRunError("FIDELITY_UNSUPPORTED", "The resolved snapshot lacks aggregate-trade fidelity");
    }
    if (options.api.prepareChartContext && resolution.automatic_preparation_available !== false
      && (resolution.status === "NEEDS_DATA" || (resolution.status === "READY" && resolution.automatic_preparation_available))) {
      options.onStage?.("MATERIALIZING");
      const strategyIntent = strategyPreparationIntent(frozen, revision, pineContexts);
      const preparationKey = await chartStrategySha256({ context: contextRequest, strategy: strategyIntent,
        resolved_context: resolution.chart_context_hash });
      resolution = await options.api.prepareChartContext(contextRequest, options.signal, strategyIntent, preparationKey, options.onPreparation);
      options.onResolution?.(resolution);
    }
    if (profile && resolution.status === "READY" && !resolution.prepared_run) {
      throw new ChartStrategyRunError("FIDELITY_UNSUPPORTED", "The continuous execution profile was not prepared");
    }
    if (precise && (resolution.status === "NEEDS_DATA" || resolution.status === "UNSUPPORTED_FIDELITY")) {
      throw new ChartStrategyRunError("FIDELITY_UNSUPPORTED", "Verified aggregate-trade coverage is unavailable for this run");
    }
    if (precise && resolution.status === "READY" && resolution.fidelity.mode !== "AGG_TRADE_EXECUTION") {
      throw new ChartStrategyRunError("FIDELITY_UNSUPPORTED", "Preparation did not return an aggregate-trade run context");
    }
    if (resolution.status === "NEEDS_DATA") {
      return { kind: "NEEDS_DATA", frozen, revision, resolution, frozenContext: null };
    }
    if (resolution.status !== "READY") {
      if (precise) {
        const warning = resolution.quality_warnings[0];
        throw new ChartStrategyRunError(warning?.code ?? resolution.status, warning?.message ?? "Trade-sequence data is unavailable");
      }
      return { kind: "UNSUPPORTED", frozen, revision, resolution, frozenContext: null };
    }
    frozenContext = await assembleFrozenContextFromResolution(
      "CURRENT_CHART",
      resolution,
      {
        status: resolution.coverage.complete && resolution.coverage.missing_ranges.length === 0 ? "ok" : "gap",
        rows: resolution.coverage.row_count ?? 0,
        excludedRangeCount: resolution.coverage.missing_ranges.length,
        volumeAvailable: true,
      },
    );
  }

  const body = buildChartStrategyRunBody({ frozen, revision, resolution, pineContexts });
  const range = readyRange(resolution);
  options.onStage?.("VALIDATING");
  if (!resolution.prepared_run) await smokeAndValidate(options.api, frozen, revision, resolution, body, range, options.signal);

  let refreshed = resolution;
  if (options.source.kind === "IMPORTED_DATASET") {
    const preview = await previewImportedSnapshot(options.api, options.source, precise, options.signal);
    refreshed = resolutionFromImportedPreview({ source: options.source, rangeMode: frozen.attachment.rangeMode, preview, precise });
    if (!sameReadyContext(resolution, refreshed)) {
      throw new ChartStrategyRunError(
        "DATA_SNAPSHOT_MISMATCH",
        "imported data version changed between validation and Run creation",
        { next_step: "select the current data version and run again" },
      );
    }
    frozenContext = await assembleFrozenContextFromResolution(
      "IMPORTED_DATASET",
      refreshed,
      options.source.quality,
    );
  } else if (!resolution.prepared_run) {
    refreshed = await options.api.resolveChartContext(resolution.request, options.signal);
    options.onResolution?.(refreshed);
    if (!sameReadyContext(resolution, refreshed)) {
      throw new ChartStrategyRunError(
        "CHART_CONTEXT_CHANGED",
        "chart context changed between validation and Run creation",
        { next_step: "resolve the current chart and run again" },
      );
    }
    frozenContext = await assembleFrozenContextFromResolution(
      "CURRENT_CHART",
      refreshed,
      {
        status: refreshed.coverage.complete && refreshed.coverage.missing_ranges.length === 0 ? "ok" : "gap",
        rows: refreshed.coverage.row_count ?? 0,
        excludedRangeCount: refreshed.coverage.missing_ranges.length,
        volumeAvailable: true,
      },
    );
  }

  const refreshedBody = buildChartStrategyRunBody({ frozen, revision, resolution: refreshed, pineContexts });
  const idempotencyKey = await chartStrategyRunIdempotencyKey({
    revisionId: revision.revision_id,
    resolution: refreshed,
    body: {
      ...refreshedBody,
      frozen_context_hash: frozenContext.contextHash,
    },
  });
  const created = resolution.prepared_run ?? await options.api.createRun(refreshedBody, idempotencyKey, options.signal);
  if (precise && (created.fidelity_mode !== "AGG_TRADE_EXECUTION" || created.source_event_kind !== "AGG_TRADE")) {
    throw new ChartStrategyRunError("FIDELITY_UNSUPPORTED", "The run was not created with aggregate-trade fidelity");
  }
  const identity = resultIdentity({
    frozen,
    revision,
    resolution: refreshed,
    body: refreshedBody,
    runId: created.run_id,
    frozenContext,
  });
  options.onStage?.(created.state === "QUEUED" ? "QUEUED" : "RUNNING");
  await options.onRunCreated?.(created, identity);
  if (created.state === "COMPLETED") {
    return { kind: "TERMINAL", frozen, revision, resolution: refreshed, run: created, identity, frozenContext };
  }
  const onUpdate = (run: BacktestRunRecord) => {
    options.onStage?.(run.state === "QUEUED" ? "QUEUED" : "RUNNING");
    options.onRunUpdate?.(run);
  };
  const terminal = await options.waitForTerminal(created.run_id, options.signal, onUpdate);
  return { kind: "TERMINAL", frozen, revision, resolution: refreshed, run: terminal, identity, frozenContext };
}

export async function runChartStrategyBacktest(options: {
  api: ChartStrategyRunApi;
  request: ChartStrategyRunRequest;
  signal?: AbortSignal;
  materializeResolution?: ChartContextResolution | null;
  waitForTerminal: Parameters<typeof runResearchBacktest>[0]["waitForTerminal"];
  onStage?(stage: ChartStrategyRunStage): void;
  onRevision?(revision: StrategyRevisionRecord): void;
  onResolution?(resolution: ChartContextResolution): void;
  onRunCreated?(run: BacktestRunRecord, identity: ResultProjectionIdentity): void | Promise<void>;
  onRunUpdate?(run: BacktestRunRecord): void;
  waitForChartData?: Parameters<typeof runResearchBacktest>[0]["waitForChartData"];
}): Promise<ChartStrategyRunOutcome> {
  return runResearchBacktest({
    api: options.api,
    request: options.request,
    source: {
      kind: "CURRENT_CHART",
      ...(options.materializeResolution
        ? { materializeResolution: options.materializeResolution }
        : {}),
    },
    ...(options.signal ? { signal: options.signal } : {}),
    waitForTerminal: options.waitForTerminal,
    ...(options.onStage ? { onStage: options.onStage } : {}),
    ...(options.onRevision ? { onRevision: options.onRevision } : {}),
    ...(options.onResolution ? { onResolution: options.onResolution } : {}),
    ...(options.onRunCreated ? { onRunCreated: options.onRunCreated } : {}),
    ...(options.onRunUpdate ? { onRunUpdate: options.onRunUpdate } : {}),
    ...(options.waitForChartData ? { waitForChartData: options.waitForChartData } : {}),
  });
}

function sourceDiagnostics(message: string): Array<Record<string, unknown>> {
  const start = message.indexOf("[");
  if (start < 0) return [];
  try {
    const parsed = JSON.parse(message.slice(start)) as unknown;
    return Array.isArray(parsed)
      ? parsed.filter((item): item is Record<string, unknown> => Boolean(item) && typeof item === "object")
      : [];
  } catch {
    return [];
  }
}

/** Data that is missing, incomplete or outside the prepared range: resolve the chart again rather than wait on the backend. */
export function chartStrategyDataErrorCode(code: string): boolean {
  return code.includes("DATA") || code.includes("SNAPSHOT") || code.includes("CONTEXT")
    || code.includes("RANGE") || code.includes("COVERAGE");
}

export function chartStrategyRunDiagnostics(error: unknown): ChartStrategyRunDiagnostics {
  // A preparation failure keeps its own code: a missing chart range is not an unavailable backend.
  const code = error instanceof BacktestApiError || error instanceof ChartStrategyRunError
    || error instanceof StrategyRunStreamError || error instanceof PreparationApiError
    ? error.code
    : "BACKTEST_API_UNAVAILABLE";
  const message = error instanceof BacktestApiError
    ? error.apiMessage
    : error instanceof Error
      ? error.message
      : "backtest request failed";
  const details = error instanceof BacktestApiError || error instanceof ChartStrategyRunError
    ? error.details
    : {};
  let action = "retry";
  if (code.includes("FEE") || code.includes("PRESET")) action = "confirm-fee";
  else if (code.includes("INTERVAL")) action = "switch-interval";
  else if (code.includes("FIDELITY")) action = "use-fast";
  else if (chartStrategyDataErrorCode(code)) action = "resolve-data";
  else if (code.includes("PROVIDER") || code.includes("SMOKE")) action = "fix-strategy";
  else if (code.includes("BUDGET") || code === "RUN_CAPACITY_EXCEEDED") action = "wait-and-retry";
  return { code, message, details, action, sourceDiagnostics: sourceDiagnostics(message) };
}

export function quickPresetFromResolution(
  resolution: ChartContextResolution,
): BacktestQuickPreset {
  return {
    id: resolution.quick_preset_id,
    revision: requireString(resolution.cost_preset, "preset_revision"),
    label: resolution.quick_preset_id,
    market_types: [resolution.request.market_type],
    account_model: requireString(resolution.account_execution_preset, "account_model"),
    sizing_policy: requireString(resolution.account_execution_preset, "sizing_policy"),
    equity_percent: requireString(resolution.account_execution_preset, "equity_percent"),
    initial_cash: requireString(resolution.account_execution_preset, "initial_cash"),
    leverage: requireString(resolution.account_execution_preset, "leverage"),
    fee_source: requireString(resolution.cost_preset, "fee_source"),
    fee_bps: requireString(resolution.cost_preset, "fee_bps"),
    slippage_bps: requireString(resolution.cost_preset, "slippage_bps"),
    execution_model_revision: requireString(resolution.account_execution_preset, "execution_model_revision"),
    contract_data_mode: requireString(resolution.account_execution_preset, "contract_data_mode"),
    funding_mode: requireString(resolution.account_execution_preset, "funding_mode"),
  };
}
