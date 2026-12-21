import { ReplayDataManager, type ReplayOperationLease } from "./replayDataManager.js";
import { managedTrainingHubApi } from "./managedReplayTransport.js";
import { useReplayDataManager } from "./replayDataContext.js";
import { useEffect, useMemo, useSyncExternalStore } from "react";
import { type PreparationJob, type PreparationCapabilities, type prepareReplay } from "../data-preparation/api.js";
import { PreparationApiError, PreparedReplayDeletedError } from "../data-preparation/api.js";
import { t } from "../../i18n/index.js";
import { ReplayApiError } from "./replayApi.js";
import type { ReplayCapabilities, ReplayCatalog } from "./replayTypes.js";
import type { ReplaySegmentPreparePlan } from "./replaySegmentTypes.js";
import type {
  ReplayStorageGcPlan,
  ReplayStorageGcProtocol,
  ReplayStorageGcRunResult,
  ReplayStorageInventory,
} from "./replayStorageModel.js";
import { defaultReplayV2Api, ReplayV2ApiError } from "./replayV2Api.js";
import type { TrainingRunListQuery } from "./replayV2Api.js";
import { clearReplayIndicatorPreferences } from "./replayIndicatorPreferences.js";
import { trainingRunStatusLabel } from "./trainingHubLabels.js";
import { clearReplaySharedIndicatorPreferences } from "./replaySharedIndicatorPreferences.js";
import { clearReplayWorkspacePreferences } from "./replayWorkspacePreferences.js";
import {
  buildTrainingRunCreateRequest,
  createTrainingRunDraft,
  evaluateTrainingRunSetupDraft,
  patchTrainingRunDraft,
  withUntouchedLeverageDefault,
} from "./trainingHubModel.js";
import type { TrainingRunDraft, TrainingRunDraftEvaluation } from "./trainingHubModel.js";
import { defaultHubDraftStorage, hubDraftKey, readHubDraft, writeHubDraft, type HubDraftStorage } from "./trainingHubDraftStorage.js";
import type { KlineSeriesIdentityWire } from "../market-data/klineSeriesIdentity.js";
import type {
  ReplayLaunchContext,
  ReplayV2RunState,
  ReplayV2SourceKind,
  TrainingRunCard,
  TrainingRunCompatibility,
  TrainingRunCreatePayload,
  TrainingRunPreparationPayload,
  TrainingRunDeleteResponse,
  TrainingRunListResponse,
  TrainingRunMutationResponse,
} from "./replayV2Types.js";
import { browserHost } from "../../app/browserHost.js";

export type TrainingHubPhase = "IDLE" | "LOADING" | "READY" | "ERROR" | "STOPPED";
export type TrainingHubOperation =
  | "list"
  | "create-context"
  | "plan"
  | "create"
  | "delete"
  | "storage-list"
  | "storage-plan"
  | "storage-run"
  | "storage-rehydrate"
  | null;

export interface TrainingHubFilters {
  readonly state: ReplayV2RunState | null;
  readonly sourceKind: ReplayV2SourceKind | null;
  readonly compatibility: TrainingRunCompatibility | null;
}

export interface TrainingHubError {
  readonly code: string;
  readonly message: string;
}

export interface TrainingHubSnapshot {
  readonly automaticPreparationAvailable?: boolean;
  readonly automaticTradePreparationAvailable?: boolean;
  readonly preparationJob?: PreparationJob | null;
  readonly phase: TrainingHubPhase;
  readonly items: readonly TrainingRunCard[];
  readonly nextCursor: string | null;
  readonly filters: TrainingHubFilters;
  readonly operation: TrainingHubOperation;
  readonly error: TrainingHubError | null;
  readonly createOpen: boolean;
  readonly capabilities: ReplayCapabilities | null;
  readonly catalog: ReplayCatalog | null;
  readonly draft: TrainingRunDraft | null;
  readonly evaluation: TrainingRunDraftEvaluation | null;
  readonly segmentPlan: ReplaySegmentPreparePlan | null;
  readonly storageOpen: boolean;
  readonly storageInventory: ReplayStorageInventory | null;
  readonly storagePlan: ReplayStorageGcPlan | null;
  readonly storagePlanConfirmed: boolean;
  readonly storageResult: ReplayStorageGcRunResult | null;
}

export interface TrainingHubApiBoundary {
  prepareReplay?: typeof prepareReplay;
  preparationCapabilities?(signal?: AbortSignal): Promise<PreparationCapabilities>;
  listRuns(query?: TrainingRunListQuery, signal?: AbortSignal): Promise<TrainingRunListResponse>;
  capabilities(signal?: AbortSignal): Promise<ReplayCapabilities>;
  catalog(
    query?: {
      warmupBars?: number;
      horizonMs?: number;
      qualityMode?: "exact" | "best_effort";
      blindMode?: boolean;
      sourceKind?: ReplayV2SourceKind;
      includeVenueRoles?: boolean;
    },
    signal?: AbortSignal,
  ): Promise<ReplayCatalog>;
  createRun(payload: TrainingRunCreatePayload, signal?: AbortSignal): Promise<TrainingRunMutationResponse>;
  deleteRun?(
    runId: string,
    signal?: AbortSignal,
  ): Promise<TrainingRunDeleteResponse>;
  segmentPlan?(
    payload: TrainingRunPreparationPayload,
    signal?: AbortSignal,
  ): Promise<ReplaySegmentPreparePlan>;
  storageInventory?(signal?: AbortSignal): Promise<ReplayStorageInventory>;
  storageGcPlan?(
    protocol: ReplayStorageGcProtocol,
    request: {
      readonly targetReclaimBytes: number;
      readonly maxObjects: number;
    },
    signal?: AbortSignal,
  ): Promise<ReplayStorageGcPlan>;
  storageGcRun?(
    plan: ReplayStorageGcPlan,
    signal?: AbortSignal,
  ): Promise<ReplayStorageGcRunResult>;
  storageRehydrate?(
    protocol: ReplayStorageGcProtocol,
    objectId: string,
    signal?: AbortSignal,
  ): Promise<{ readonly object_id: string; readonly health: "READY" }>;
}

export interface TrainingHubLifecycleOptions {
  readonly dataManager?: ReplayDataManager;
  readonly draftStorage?: HubDraftStorage | null;
  readonly api?: TrainingHubApiBoundary;
  readonly navigateToRun?: (runId: string) => void;
  readonly launchContext?: ReplayLaunchContext;
  /** The launching chart's kline series when it is not the exchange's own (ADR-DATA-002 D1). */
  readonly launchSeries?: KlineSeriesIdentityWire;
  readonly clearDeletedRunState?: (
    runId: string,
    sessionIds: readonly string[],
  ) => void;
}

type Listener = () => void;

function hubError(error: unknown): TrainingHubError {
  if (error instanceof ReplayV2ApiError || error instanceof ReplayApiError || error instanceof PreparationApiError) {
    return { code: error.code, message: error.message };
  }
  if (error instanceof Error) return { code: "TRAINING_HUB_ERROR", message: error.message };
  return { code: "TRAINING_HUB_ERROR", message: "Unknown Training Hub failure" };
}

export function clearDeletedTrainingRunClientState(
  runId: string,
  sessionIds: readonly string[],
): void {
  clearReplayWorkspacePreferences(sessionIds);
  clearReplayIndicatorPreferences(sessionIds);
  clearReplaySharedIndicatorPreferences([
    runId,
    ...sessionIds.map((sessionId) => `session:${sessionId}`),
  ]);
}

function isAbort(error: unknown): boolean {
  return error instanceof DOMException && error.name === "AbortError";
}

function defaultNavigateToRun(runId: string): void {
  if (typeof window === "undefined") return;
  window.location.assign(`/replay.html?run=${encodeURIComponent(runId)}`);
}

export class TrainingHubLifecycle {
  private preparationJob: PreparationJob | null = null;
  private automaticSubmission: { identity: string; key: string } | null = null;
  private readonly draftStorage: HubDraftStorage | null;
  private readonly draftStorageKey: string;
  private readonly api: TrainingHubApiBoundary;
  private readonly navigateToRun: (runId: string) => void;
  private readonly launchContext: ReplayLaunchContext | undefined;
  private readonly launchSeries: KlineSeriesIdentityWire | undefined;
  private readonly clearDeletedRunState: (
    runId: string,
    sessionIds: readonly string[],
  ) => void;
  private readonly listeners = new Set<Listener>();
  private phase: TrainingHubPhase = "IDLE";
  private items: readonly TrainingRunCard[] = [];
  private nextCursor: string | null = null;
  private filters: TrainingHubFilters = { state: null, sourceKind: null, compatibility: null };
  private operation: TrainingHubOperation = null;
  private error: TrainingHubError | null = null;
  private createOpen = false;
  private capabilities: ReplayCapabilities | null = null;
  private preparationCapabilities: PreparationCapabilities | null = null;
  private capabilityRefreshTimer: ReturnType<typeof setTimeout> | null = null;
  private catalog: ReplayCatalog | null = null;
  private draft: TrainingRunDraft | null = null;
  private evaluation: TrainingRunDraftEvaluation | null = null;
  private segmentPlan: ReplaySegmentPreparePlan | null = null;
  private storageOpen = false;
  private storageInventory: ReplayStorageInventory | null = null;
  private storagePlan: ReplayStorageGcPlan | null = null;
  private storagePlanConfirmed = false;
  private storageResult: ReplayStorageGcRunResult | null = null;
  private abortController = new AbortController();
  private storageAbortController = new AbortController();
  private catalogAbortController = new AbortController();
  private requestToken = 0;
  private started = false;
  private disposed = false;
  private readonly operations: ReplayOperationLease;
  private releaseOperations: (() => void) | null = null;
  private snapshot: TrainingHubSnapshot;

  constructor({
    api = defaultReplayV2Api,
    dataManager = new ReplayDataManager(),
    navigateToRun = defaultNavigateToRun,
    launchContext,
    launchSeries,
    clearDeletedRunState = clearDeletedTrainingRunClientState,
    draftStorage = defaultHubDraftStorage(),
  }: TrainingHubLifecycleOptions = {}) {
    this.operations = dataManager.createOperations({ runId: "hub", purpose: "hub" });
    this.api = managedTrainingHubApi({ request: (load, signal) => {
      // Public actions may open preparation before the list has been started.
      // Retain on the first actual request, never during an abandoned render.
      if (!this.disposed) this.releaseOperations ??= this.operations.retain();
      return this.operations.request(load, signal);
    } }, api);
    this.navigateToRun = navigateToRun;
    this.launchContext = launchContext;
    this.launchSeries = launchSeries;
    this.clearDeletedRunState = clearDeletedRunState;
    this.draftStorage = draftStorage;
    this.draftStorageKey = hubDraftKey(launchContext);
    const saved = readHubDraft(draftStorage, this.draftStorageKey);
    this.draft = saved?.draft ?? null;
    this.automaticSubmission = saved?.submission ?? null;
    this.snapshot = this.buildSnapshot();
  }

  subscribe = (listener: Listener): (() => void) => {
    this.listeners.add(listener);
    return () => this.listeners.delete(listener);
  };

  getSnapshot = (): TrainingHubSnapshot => this.snapshot;

  start(): void {
    if (this.started || this.disposed) return;
    this.releaseOperations ??= this.operations.retain();
    this.started = true;
    void this.loadRuns(false, null);
  }

  refresh(): void {
    // PreparationJobsPanel may observe READY before createRun finishes reading
    // that run. A list refresh must not steal its request token/navigation (or
    // the token of another foreground dialog operation).
    if (this.disposed || (this.operation !== null && this.operation !== "list")) return;
    void this.loadRuns(false, null);
  }

  loadNext(): void {
    if (this.disposed || this.nextCursor === null || this.operation !== null) return;
    void this.loadRuns(true, this.nextCursor);
  }

  setFilters(filters: TrainingHubFilters): void {
    if (this.disposed) return;
    this.filters = filters;
    this.nextCursor = null;
    this.publish();
    void this.loadRuns(false, null);
  }

  async openCreate(): Promise<void> {
    if (this.disposed) return;
    this.cancelCapabilityRefresh();
    const preservedDraft = this.draft;
    this.createOpen = true;
    this.error = null;
    this.operation = "create-context";
    this.publish();
    const token = ++this.requestToken;
    try {
      // Local history may have been archived while the workbench was open.
      // Refresh source readiness together with coverage; an empty-history
      // capability cached before import must not keep creation disabled.
      const [capabilities, preparationCapabilities] = await Promise.all([
        this.api.capabilities(this.abortController.signal),
        this.api.preparationCapabilities?.(this.abortController.signal)
          .catch(() => ({ enabled: false, replay_sources: { BAR: false, AGG_TRADE: false } })) ?? null,
      ]);
      if (!this.accept(token)) return;
      this.capabilities = capabilities;
      this.preparationCapabilities = preparationCapabilities;
      this.scheduleCapabilityRefresh();
      const seedDraft = preservedDraft ?? createTrainingRunDraft();
      const catalog = await this.api.catalog({
        warmupBars: seedDraft.indicatorWarmupBars,
        horizonMs: seedDraft.forwardCacheMs,
        qualityMode: "exact",
        blindMode: false,
        sourceKind: this.canPrepare(seedDraft) ? "BAR" : seedDraft.sourceKind,
        ...(preservedDraft === null && !this.launchContext ? { includeVenueRoles: true } : {}),
      }, this.abortController.signal);
      if (!this.accept(token)) return;
      this.catalog = catalog;
      this.draft = preservedDraft ?? createTrainingRunDraft(
        catalog, this.launchContext,
        (entry) => entry.hedge_public_history === true,
      );
      if (!preservedDraft && browserHost() && this.canPrepare(this.draft)) {
        const source = this.launchContext;
        this.draft = patchTrainingRunDraft(this.draft, { exchange: source?.exchange ?? "binance", marketType: source?.market_type ?? "spot",
          symbol: source?.symbol ?? "BTCUSDT", indicatorWarmupBars: 5,
          forwardCacheMs: 15 * 60_000, requestedStartMs: Math.floor(Date.now()/60_000 - 30)*60_000,
          visibleHistoryMode: "DURATION", visibleHistoryLookbackMs: 5 * 60_000 });
      }
      if (preservedDraft === null && !this.canPrepare(this.draft)) {
        this.draft = this.sourceAwareDraft(this.draft, catalog);
      }
      this.evaluation = this.evaluateSourceCoverage(
        this.draft,
        catalog,
      );
      this.operation = null;
      this.publish();
    } catch (error) {
      this.fail(token, error);
    }
  }

  private cancelCapabilityRefresh(): void {
    if (this.capabilityRefreshTimer !== null) clearTimeout(this.capabilityRefreshTimer);
    this.capabilityRefreshTimer = null;
  }

  private scheduleCapabilityRefresh(): void {
    this.cancelCapabilityRefresh();
    const source = this.capabilities?.sources.agg_trade;
    if (this.disposed || !this.createOpen || source?.enabled || source?.reason !== "OFFICIAL_CATALOG_SYNCING") return;
    // Keep ownership through the request. The user can reopen the editor while
    // an earlier capability poll is in flight.
    const timer = setTimeout(async () => {
      if (this.capabilityRefreshTimer !== timer) return;
      let capabilities: ReplayCapabilities;
      try {
        capabilities = await this.api.capabilities(this.abortController.signal);
      } catch {
        if (this.capabilityRefreshTimer === timer) this.scheduleCapabilityRefresh();
        return;
      }
      if (this.capabilityRefreshTimer !== timer) return;
      this.capabilities = capabilities;
      this.scheduleCapabilityRefresh();
      if (this.draft?.sourceKind === "AGG_TRADE" && this.operation === null && this.catalog) {
        if (capabilities.sources.agg_trade.enabled && !this.canPrepare(this.draft)) {
          // A local-only run must check the newly available coverage first.
          void this.loadCreateCatalog(this.draft);
          return;
        }
        this.evaluation = this.evaluateSourceCoverage(this.draft, this.catalog);
      }
      this.publish();
    }, 3_000);
    this.capabilityRefreshTimer = timer;
  }

  closeCreate(): void {
    if (this.disposed) return;
    if (this.operation === "create") {
      if (!this.draft || !this.canPrepare(this.draft)) return;
      // Leave the durable job running but invalidate this observer's navigation.
      this.abortController.abort();
      this.abortController = new AbortController();
      this.requestToken += 1;
      this.operation = null;
    }
    this.cancelCapabilityRefresh();
    this.createOpen = false;
    this.publish();
  }

  async openStorage(): Promise<void> {
    if (this.disposed || this.operation !== null) return;
    this.storageOpen = true;
    this.storagePlan = null;
    this.storagePlanConfirmed = false;
    this.storageResult = null;
    this.error = null;
    this.publish();
    await this.refreshStorage();
  }

  closeStorage(): void {
    if (this.disposed) return;
    this.storageAbortController.abort();
    this.storageAbortController = new AbortController();
    this.requestToken += 1;
    if (this.operation?.startsWith("storage-")) this.operation = null;
    this.storageOpen = false;
    this.storagePlan = null;
    this.storagePlanConfirmed = false;
    this.storageResult = null;
    this.publish();
  }

  async refreshStorage(): Promise<void> {
    if (this.disposed || !this.storageOpen) return;
    if (this.api.storageInventory === undefined) {
      this.error = {
        code: "REPLAY_STORAGE_UNAVAILABLE",
        message: "Replay storage inventory API is unavailable",
      };
      this.publish();
      return;
    }
    this.storageAbortController.abort();
    this.storageAbortController = new AbortController();
    this.operation = "storage-list";
    this.error = null;
    this.publish();
    const token = ++this.requestToken;
    try {
      const inventory = await this.api.storageInventory(
        this.storageAbortController.signal,
      );
      if (!this.accept(token) || !this.storageOpen) return;
      this.storageInventory = inventory;
      this.storagePlan = null;
      this.storagePlanConfirmed = false;
      this.operation = null;
      this.publish();
    } catch (error) {
      this.failStorage(token, error);
    }
  }

  async planStorageGc(
    protocol: ReplayStorageGcProtocol,
    targetReclaimBytes: number,
    maxObjects: number,
  ): Promise<void> {
    if (this.disposed || !this.storageOpen || this.api.storageGcPlan === undefined) return;
    this.operation = "storage-plan";
    this.error = null;
    this.storagePlan = null;
    this.storagePlanConfirmed = false;
    this.storageResult = null;
    this.publish();
    const token = ++this.requestToken;
    try {
      const plan = await this.api.storageGcPlan(
        protocol,
        { targetReclaimBytes, maxObjects },
        this.storageAbortController.signal,
      );
      if (!this.accept(token) || !this.storageOpen) return;
      this.storagePlan = plan;
      this.operation = null;
      this.publish();
    } catch (error) {
      this.failStorage(token, error);
    }
  }

  confirmStoragePlan(confirmed: boolean): void {
    if (this.disposed || this.storagePlan === null) return;
    this.storagePlanConfirmed = confirmed;
    this.publish();
  }

  async runStorageGc(): Promise<void> {
    if (this.disposed
      || !this.storageOpen
      || !this.storagePlanConfirmed
      || this.storagePlan === null
      || this.api.storageGcRun === undefined
      || this.api.storageInventory === undefined) return;
    const submitted = this.storagePlan;
    this.operation = "storage-run";
    this.error = null;
    this.publish();
    const token = ++this.requestToken;
    try {
      const result = await this.api.storageGcRun(
        submitted,
        this.storageAbortController.signal,
      );
      const inventory = await this.api.storageInventory(
        this.storageAbortController.signal,
      );
      if (!this.accept(token) || !this.storageOpen) return;
      this.storageResult = result;
      this.storageInventory = inventory;
      this.storagePlan = null;
      this.storagePlanConfirmed = false;
      this.operation = null;
      this.publish();
    } catch (error) {
      if (error instanceof ReplayV2ApiError
        && error.code.endsWith("_GC_PLAN_CHANGED")) {
        this.storagePlan = null;
        this.storagePlanConfirmed = false;
      }
      this.failStorage(token, error);
    }
  }

  async rehydrateStorageObject(
    protocol: ReplayStorageGcProtocol,
    objectId: string,
  ): Promise<void> {
    if (this.disposed
      || !this.storageOpen
      || this.api.storageRehydrate === undefined
      || this.api.storageInventory === undefined) return;
    this.operation = "storage-rehydrate";
    this.error = null;
    this.publish();
    const token = ++this.requestToken;
    try {
      await this.api.storageRehydrate(
        protocol,
        objectId,
        this.storageAbortController.signal,
      );
      const inventory = await this.api.storageInventory(
        this.storageAbortController.signal,
      );
      if (!this.accept(token) || !this.storageOpen) return;
      this.storageInventory = inventory;
      this.storagePlan = null;
      this.storagePlanConfirmed = false;
      this.operation = null;
      this.publish();
    } catch (error) {
      this.failStorage(token, error);
    }
  }

  setDraft(draft: TrainingRunDraft): void {
    if (this.disposed || this.operation === "create") return;
    const catalogChanged = this.draft !== null
      && this.createCatalogKey(this.draft) !== this.createCatalogKey(draft);
    this.draft = draft;
    this.persistDraft();
    this.segmentPlan = null;
    if (catalogChanged) {
      this.catalog = null;
      // Keep the editor mounted while coverage is refreshed. Replacing it with
      // the loading panel loses focus/scroll after the first typed digit.
      this.evaluation = this.capabilities === null ? null : {
        ...evaluateTrainingRunSetupDraft(draft, this.capabilities), canSubmit: false,
      };
      this.operation = "create-context";
      this.publish();
      void this.loadCreateCatalog(draft, true);
      return;
    }
    this.evaluation = this.capabilities !== null && this.catalog !== null
      ? this.evaluateSourceCoverage(draft, this.catalog)
      : this.capabilities !== null
        ? evaluateTrainingRunSetupDraft(draft, this.capabilities)
      : null;
    if (this.operation === "create-context" && this.evaluation !== null) {
      this.evaluation = { ...this.evaluation, canSubmit: false };
    }
    this.publish();
  }

  async refreshCreatePlan(): Promise<void> {
    if (this.disposed || this.capabilities === null || this.draft === null) {
      return;
    }
    await this.loadCreateCatalog(this.draft);
  }

  async createRun(draft: TrainingRunDraft): Promise<void> {
    if (this.disposed || this.capabilities === null) return;
    if (this.operation === "create") return;
    if (this.canPrepare(draft) && this.api.prepareReplay) {
      const evaluation = this.evaluateAutomaticDraft(draft);
      if (!evaluation.canSubmit) {
        this.error = { code: "TRAINING_RUN_INVALID", message: evaluation.errors.join("；") };
        this.publish();
        return;
      }
      this.operation = "create";
      this.error = null;
      this.preparationJob = null;
      const token = ++this.requestToken;
      this.publish();
      try {
        const setup = buildTrainingRunCreateRequest(draft, evaluation, this.launchContext);
        const progressive = this.preparationCapabilities?.progressive === true
          && draft.sourceKind === "BAR" && draft.startMode === "MANUAL"
          && draft.accountDataMode === "APPROX_PROXY" && draft.positionMode === "ONE_WAY"
          && draft.bookMode === "OFF";
        const market = { exchange: draft.exchange, market_type: draft.marketType, symbol: draft.symbol,
          ...this.seriesFor(draft),
          display_interval: draft.displayInterval,
          ...(draft.startMode === "RANDOM" && draft.randomScope === "MARKET" ? { random_by_market: true } : {}), ...(progressive ? { progressive: true } : {}) };
        const identity = JSON.stringify({ setup, market });
        if (this.automaticSubmission?.identity !== identity) {
          this.automaticSubmission = { identity, key: crypto.randomUUID() };
        }
        this.draft = draft;
        this.persistDraft();
        let result: TrainingRunMutationResponse;
        for (let attempt = 0; ; attempt++) {
          try {
            result = await this.api.prepareReplay(
              setup, market,
              (job) => { if (this.accept(token)) { this.preparationJob = job; this.publish(); } },
              this.abortController.signal, this.automaticSubmission!.key,
            );
            break;
          } catch (error) {
            if (!(error instanceof PreparedReplayDeletedError) || attempt !== 0 || !this.accept(token)) throw error;
            // This click explicitly asks for a new training. Rotate only after
            // the server confirms the old result is gone, and persist before
            // submitting so closing/reopening cannot duplicate the new request.
            this.automaticSubmission = { identity, key: crypto.randomUUID() };
            this.preparationJob = null;
            this.persistDraft();
            this.publish();
          }
        }
        if (!this.accept(token)) return;
        this.automaticSubmission = null;
        // With the submission finished, a leverage kept only for its retry gives way to the market default.
        this.draft = withUntouchedLeverageDefault(draft);
        this.persistDraft();
        this.operation = null;
        this.publish();
        this.navigateToRun(result.run.run_id);
      } catch (error) { this.fail(token, error); }
      return;
    }
    const ready = await this.loadCreateCatalog(draft);
    if (!ready) return;
    if (this.catalog === null || this.draft === null) return;
    draft = this.draft;
    const evaluation = this.evaluateSourceCoverage(draft, this.catalog);
    this.draft = draft;
    this.evaluation = evaluation;
    if (!evaluation.canSubmit) {
      this.error = { code: "TRAINING_RUN_INVALID", message: evaluation.errors.join("；") };
      this.publish();
      return;
    }
    this.operation = "create";
    this.error = null;
    this.publish();
    const token = ++this.requestToken;
    try {
      const result = await this.api.createRun(
        buildTrainingRunCreateRequest(draft, evaluation, this.launchContext),
        this.abortController.signal,
      );
      if (!this.accept(token)) return;
      this.operation = null;
      this.publish();
      this.navigateToRun(result.run.run_id);
    } catch (error) {
      this.fail(token, error);
    }
  }

  async deleteRun(runId: string): Promise<void> {
    if (this.disposed || this.operation !== null) return;
    if (this.api.deleteRun === undefined) {
      this.error = {
        code: "TRAINING_RUN_DELETE_UNAVAILABLE",
        message: t("core.error.replayDeleteUnsupported"),
      };
      this.publish();
      return;
    }
    this.operation = "delete";
    this.error = null;
    this.publish();
    const token = ++this.requestToken;
    try {
      const result = await this.api.deleteRun(
        runId,
        this.abortController.signal,
      );
      if (!this.accept(token)) return;
      if (result.run_id !== runId) {
        throw new TypeError("run deletion response identity changed");
      }
      this.clearDeletedRunState(result.run_id, result.session_ids);
      this.items = this.items.filter((item) => item.run_id !== result.run_id);
      this.operation = null;
      this.publish();
    } catch (error) {
      this.fail(token, error);
    }
  }

  continueRun(card: TrainingRunCard): void {
    if (card.resume_action === "UNAVAILABLE") {
      this.error = { code: "TRAINING_RUN_UNAVAILABLE", message: trainingRunStatusLabel(card) };
      this.publish();
      return;
    }
    this.navigateToRun(card.run_id);
  }

  dispose(): void {
    if (this.disposed) return;
    this.disposed = true;
    this.cancelCapabilityRefresh();
    this.abortController.abort();
    this.storageAbortController.abort();
    this.catalogAbortController.abort();
    this.releaseOperations?.();
    this.releaseOperations = null;
    this.phase = "STOPPED";
    this.operation = null;
    this.publish();
    this.listeners.clear();
  }

  private async loadRuns(append: boolean, cursor: string | null): Promise<void> {
    const token = ++this.requestToken;
    this.phase = this.items.length === 0 ? "LOADING" : this.phase;
    this.operation = "list";
    this.error = null;
    this.publish();
    const query: TrainingRunListQuery = {
      limit: 50,
      ...(cursor === null ? {} : { cursor }),
      ...(this.filters.state === null ? {} : { state: this.filters.state }),
      ...(this.filters.sourceKind === null ? {} : { sourceKind: this.filters.sourceKind }),
      ...(this.filters.compatibility === null
        ? {}
        : { compatibility: this.filters.compatibility }),
    };
    try {
      const result = await this.api.listRuns(query, this.abortController.signal);
      if (!this.accept(token)) return;
      this.items = append ? [...this.items, ...result.items] : result.items;
      this.nextCursor = result.next_cursor;
      this.phase = "READY";
      this.operation = null;
      this.publish();
    } catch (error) {
      this.fail(token, error);
    }
  }

  /** The launching chart's series follows the draft only while it is still that chart's market. */
  private seriesFor(draft: TrainingRunDraft): { identity?: KlineSeriesIdentityWire } {
    const context = this.launchContext;
    return this.launchSeries && context && draft.exchange === context.exchange
      && draft.marketType === context.market_type && draft.symbol === context.symbol
      ? { identity: this.launchSeries } : {};
  }

  private accept(token: number): boolean {
    return !this.disposed && token === this.requestToken;
  }

  private sourceAwareDraft(
    draft: TrainingRunDraft,
    catalog: ReplayCatalog,
  ): TrainingRunDraft {
    const ranges = catalog.entries.flatMap((entry) => entry.eligible_ranges);
    if (ranges.length === 0) return draft;
    const earliest = Math.min(...ranges.map((range) => range.first_start_ms));
    const latest = Math.max(...ranges.map((range) => range.last_start_ms));
    if (draft.startMode === "MANUAL") {
      return { ...draft, requestedStartMs: draft.requestedStartMs ?? latest };
    }
    return {
      ...draft,
      randomRangeStartMs: draft.randomRangeStartMs ?? earliest,
      randomRangeEndMs: draft.randomRangeEndMs ?? latest,
    };
  }

  private evaluateSourceCoverage(
    draft: TrainingRunDraft,
    catalog: ReplayCatalog,
  ): TrainingRunDraftEvaluation {
    if (this.capabilities === null) {
      throw new TypeError("replay capabilities are required for source validation");
    }
    if (this.canPrepare(draft)) return this.evaluateAutomaticDraft(draft);
    if (draft.startMode === "RANDOM" && draft.randomScope === "MARKET") {
      const evaluation = evaluateTrainingRunSetupDraft(draft, this.capabilities);
      return { ...evaluation, canSubmit: false, errors: [...evaluation.errors, t("replay.err.marketRandomUnsupported")] };
    }
    const evaluation = evaluateTrainingRunSetupDraft(draft, this.capabilities);
    const errors = [...evaluation.errors];
    const ranges = catalog.entries.flatMap((entry) => entry.eligible_ranges);
    if (catalog.entries.length === 0 || ranges.length === 0) {
      errors.push(t("core.error.replayNoCoverageProducts"));
    } else if (draft.startMode === "MANUAL" && (
      draft.requestedStartMs === null
      || !ranges.some((range) => (
        draft.requestedStartMs! >= range.first_start_ms
        && draft.requestedStartMs! <= range.last_start_ms
        && (draft.requestedStartMs! - range.first_start_ms) % range.interval_ms === 0
      ))
    )) {
      errors.push(t("core.error.replayStartOutsideCoverage"));
    } else if (draft.startMode === "RANDOM"
      && draft.randomRangeStartMs !== null
      && draft.randomRangeEndMs !== null
      && !ranges.some((range) => {
        const first = Math.max(range.first_start_ms, draft.randomRangeStartMs!);
        const last = Math.min(range.last_start_ms, draft.randomRangeEndMs!);
        const alignedFirst = first
          + ((range.interval_ms - ((first - range.first_start_ms) % range.interval_ms))
            % range.interval_ms);
        return alignedFirst <= last;
      })) {
      errors.push(t("core.error.replayRandomOutsideCoverage"));
    }
    return {
      ...evaluation,
      canSubmit: errors.length === 0,
      errors,
    };
  }

  private persistDraft(): void {
    if (this.draft) writeHubDraft(this.draftStorage, this.draftStorageKey, {
      draft: this.draft, submission: this.automaticSubmission,
    });
  }

  private canPrepare(draft: TrainingRunDraft): boolean {
    if (!this.api.prepareReplay) return false;
    if (draft.bookMode !== "OFF") return false;
    if (draft.accountDataMode === "HISTORICAL_EXACT") {
      if (!this.preparationCapabilities?.replay_account_modes?.includes("HISTORICAL_EXACT") || draft.startMode !== "MANUAL") return false;
    } else if (draft.accountDataMode !== "APPROX_PROXY" || draft.fundingMode === "HISTORICAL_EXACT") return false;
    if (this.preparationCapabilities === null) return draft.sourceKind === "BAR";
    return this.preparationCapabilities.enabled && this.preparationCapabilities.replay_sources[draft.sourceKind];
  }

  private createCatalogKey(draft: TrainingRunDraft): string {
    return JSON.stringify([
      draft.sourceKind, this.canPrepare(draft), draft.accountDataMode,
      draft.fundingMode, draft.bookMode, draft.positionMode,
      draft.indicatorWarmupBars, draft.forwardCacheMs,
    ]);
  }

  private evaluateAutomaticDraft(draft: TrainingRunDraft): TrainingRunDraftEvaluation {
    const capabilities = this.capabilities!;
    // An empty archive can be prepared; an unavailable runtime cannot.
    const source = draft.sourceKind === "BAR" ? "bar" : "agg_trade";
    const advertised = capabilities.sources[source];
    const effective = ["REPLAY_BAR_HISTORY_EMPTY", "DATASET_INCOMPLETE"].includes(advertised.reason ?? "")
      ? { ...capabilities, sources: { ...capabilities.sources, [source]: { ...advertised, enabled: true } } }
      : capabilities;
    return evaluateTrainingRunSetupDraft(draft, effective);
  }

  private async loadCreateCatalog(
    draft: TrainingRunDraft,
    normalizeStart = false,
  ): Promise<boolean> {
    if (this.disposed || this.capabilities === null) return false;
    const token = ++this.requestToken;
    const catalogKey = this.createCatalogKey(draft);
    this.catalogAbortController.abort();
    this.catalogAbortController = new AbortController();
    this.operation = "create-context";
    this.error = null;
    this.publish();
    try {
      const catalog = await this.api.catalog({
        warmupBars: draft.indicatorWarmupBars,
        horizonMs: draft.forwardCacheMs,
        qualityMode: "exact",
        blindMode: false,
        sourceKind: this.canPrepare(draft) ? "BAR" : draft.sourceKind,
      }, this.catalogAbortController.signal);
      if (!this.accept(token)) return false;
      const latestDraft = this.draft;
      if (latestDraft !== null && this.createCatalogKey(latestDraft) !== catalogKey) {
        return false;
      }
      this.catalog = catalog;
      const currentDraft = latestDraft ?? draft;
      this.draft = normalizeStart && !this.canPrepare(currentDraft)
        ? this.sourceAwareDraft(currentDraft, catalog)
        : currentDraft;
      this.evaluation = this.evaluateSourceCoverage(
        this.draft,
        catalog,
      );
      this.operation = null;
      this.publish();
      return true;
    } catch (error) {
      this.fail(token, error);
      return false;
    }
  }

  private fail(token: number, error: unknown): void {
    if (!this.accept(token) || isAbort(error)) return;
    this.phase = this.items.length > 0 ? "READY" : "ERROR";
    this.operation = null;
    this.error = hubError(error);
    this.publish();
  }

  private failStorage(token: number, error: unknown): void {
    if (!this.accept(token) || isAbort(error)) return;
    this.operation = null;
    this.error = hubError(error);
    this.publish();
  }

  private publish(): void {
    this.snapshot = this.buildSnapshot();
    for (const listener of this.listeners) listener();
  }

  private buildSnapshot(): TrainingHubSnapshot {
    return {
      phase: this.phase,
      items: this.items,
      nextCursor: this.nextCursor,
      filters: this.filters,
      operation: this.operation,
      error: this.error,
      createOpen: this.createOpen,
      automaticPreparationAvailable: this.draft !== null && this.canPrepare(this.draft),
      automaticTradePreparationAvailable: this.preparationCapabilities?.enabled === true
        && this.preparationCapabilities.replay_sources.AGG_TRADE,
      preparationJob: this.preparationJob,
      capabilities: this.capabilities,
      catalog: this.catalog,
      draft: this.draft,
      evaluation: this.evaluation,
      segmentPlan: this.segmentPlan,
      storageOpen: this.storageOpen,
      storageInventory: this.storageInventory,
      storagePlan: this.storagePlan,
      storagePlanConfirmed: this.storagePlanConfirmed,
      storageResult: this.storageResult,
    };
  }
}

export interface TrainingHubRuntime extends TrainingHubSnapshot {
  readonly actions: {
    refresh(): void;
    loadNext(): void;
    setFilters(filters: TrainingHubFilters): void;
    openCreate(): void | Promise<void>;
    closeCreate(): void;
    openStorage(): void | Promise<void>;
    closeStorage(): void;
    refreshStorage(): void | Promise<void>;
    planStorageGc(
      protocol: ReplayStorageGcProtocol,
      targetReclaimBytes: number,
      maxObjects: number,
    ): void | Promise<void>;
    confirmStoragePlan(confirmed: boolean): void;
    runStorageGc(): void | Promise<void>;
    rehydrateStorageObject(
      protocol: ReplayStorageGcProtocol,
      objectId: string,
    ): void | Promise<void>;
    setDraft(draft: TrainingRunDraft): void;
    refreshCreatePlan(): void | Promise<void>;
    createRun(draft: TrainingRunDraft): void | Promise<void>;
    deleteRun(runId: string): void | Promise<void>;
    continueRun(card: TrainingRunCard): void;
  };
}

class TrainingHubEffectGuard {
  private readonly pending = new Map<TrainingHubLifecycle, symbol>();

  mount(lifecycle: TrainingHubLifecycle): () => void {
    this.pending.delete(lifecycle);
    lifecycle.start();
    return () => {
      const token = Symbol("training-hub-dispose");
      this.pending.set(lifecycle, token);
      queueMicrotask(() => {
        if (this.pending.get(lifecycle) !== token) return;
        this.pending.delete(lifecycle);
        lifecycle.dispose();
      });
    };
  }
}

export function useTrainingHub(
  options: TrainingHubLifecycleOptions = {},
): TrainingHubRuntime {
  const root = useReplayDataManager();
  const { api, navigateToRun, launchContext, launchSeries } = options;
  const dataManager = options.dataManager ?? root?.replay;
  const lifecycle = useMemo(() => new TrainingHubLifecycle({
    ...(dataManager === undefined ? {} : { dataManager }),
    ...(api === undefined ? {} : { api }),
    ...(navigateToRun === undefined ? {} : { navigateToRun }),
    ...(launchContext === undefined ? {} : { launchContext }),
    ...(launchSeries === undefined ? {} : { launchSeries }),
  }), [api, dataManager, launchContext, launchSeries, navigateToRun]);
  const guard = useMemo(() => new TrainingHubEffectGuard(), []);
  useEffect(() => guard.mount(lifecycle), [guard, lifecycle]);
  const snapshot = useSyncExternalStore(
    lifecycle.subscribe,
    lifecycle.getSnapshot,
    lifecycle.getSnapshot,
  );
  return useMemo(() => ({
    ...snapshot,
    actions: {
      refresh: () => lifecycle.refresh(),
      loadNext: () => lifecycle.loadNext(),
      setFilters: (filters: TrainingHubFilters) => lifecycle.setFilters(filters),
      openCreate: () => lifecycle.openCreate(),
      closeCreate: () => lifecycle.closeCreate(),
      openStorage: () => lifecycle.openStorage(),
      closeStorage: () => lifecycle.closeStorage(),
      refreshStorage: () => lifecycle.refreshStorage(),
      planStorageGc: (protocol, targetReclaimBytes, maxObjects) => (
        lifecycle.planStorageGc(protocol, targetReclaimBytes, maxObjects)
      ),
      confirmStoragePlan: (confirmed) => (
        lifecycle.confirmStoragePlan(confirmed)
      ),
      runStorageGc: () => lifecycle.runStorageGc(),
      rehydrateStorageObject: (protocol, objectId) => (
        lifecycle.rehydrateStorageObject(protocol, objectId)
      ),
      setDraft: (draft: TrainingRunDraft) => lifecycle.setDraft(draft),
      refreshCreatePlan: () => lifecycle.refreshCreatePlan(),
      createRun: (draft: TrainingRunDraft) => lifecycle.createRun(draft),
      deleteRun: (runId: string) => lifecycle.deleteRun(runId),
      continueRun: (card: TrainingRunCard) => lifecycle.continueRun(card),
    },
  }), [lifecycle, snapshot]);
}
