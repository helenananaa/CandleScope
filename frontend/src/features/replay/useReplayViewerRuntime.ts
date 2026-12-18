import { buildReplayViewerCommand } from "./replayViewerCommands.js";
import type { ReplayDigest } from "./replayTypes.js";
import { describeError } from "../../i18n/serverErrors.js";
import { useCallback, useEffect, useMemo, useReducer, useRef, useState } from "react";
import { t } from "../../i18n/index.js";
import { recordPerfEvent } from "../../runtime/performance/perfMarks.js";
import type { PreparationJob } from "../data-preparation/api.js";

import type { WindowDelta, WindowDeltaType } from "../market-data/klineContracts.js";
import { WINDOW_DELTA_TYPES } from "../market-data/window/windowDeltas.js";
import { SeriesWindowStore } from "../market-data/window/seriesWindowStore.js";
import { intervalsSemanticallyEquivalent } from "../../utils/intervals.js";
import type {
  ReplayAccountAuditResponse,
  ReplayOrderPreview,
  ReplayOrderCapacity,
  ReplayOrderCapacityContext,
  ReplayOrderRequest,
  ReplayTradePlanDraft,
  ReplayV2Command,
  ReplayV2CommandResult,
  ReplayV2CommandType,
  ReplayV2Json,
  ReplayTrainingMarketTrack,
  ReplayMarketTracksResponse,
  ReplayV2SubscriptionTier,
  ReplayViewerState,
} from "./replayV2Types.js";
import { useReplayOperations } from "./useReplayOperations.js";
import { parseReplayMarketTracksResponse } from "./replayV2Types.js";
import { parseReplayDisplayProjection, type ReplayDisplayProjectionResponse } from "./replayDisplayProjection.js";
import type { ReplayPeriodSummaryStatusResponse } from "./replayPeriodSummary.js";
import {
  applyReplayViewerSeriesDelta,
  applyReplayViewerServerTail,
  replayUsesAuthoritativeSourceBucketProjection,
  ReplayViewerSeriesCache,
  replaceReplayViewerSeriesFromServer,
} from "./replayViewerProjection.js";
import type { ReplayRuntime } from "./useReplayRuntime.js";
import { ReplayTrainingRunStream } from "./replayTrainingRunStream.js";
import { marketTrackProjectionIsOlder } from "./marketTrackProjectionOrder.js";
import { ReplayTapeViewer, type ReplayTapeViewerObservation } from "./replayTapeViewer.js";


export type ReplayPhase3ControlType = Extract<ReplayV2CommandType,
  | "acquire_controller"
  | "takeover_controller"
  | "release_controller"
  | "play"
  | "pause"
  | "set_speed"
  | "step_event"
  | "step_base"
  | "step_display"
  | "advance"
  | "advance_by"
  | "advance_to"
  | "end"
>;

export type ReplayPhase5TradeType = Extract<ReplayV2CommandType,
  | "place_order"
  | "replace_order"
  | "cancel_order"
  | "cancel_orders"
  | "close_position"
  | "execute_position_intent"
  | "set_position_protection"
  | "set_position_leverage"
  | "allocate_isolated_margin"
>;

/** Commands that move the replay cursor; their result arrives as stream frames. */
export function replayCommandAdvancesCursor(type: ReplayV2CommandType | null | undefined): boolean {
  return type === "advance"
    || type === "advance_by"
    || type === "advance_to"
    || type === "step_base"
    || type === "step_display"
    || type === "step_event";
}

export function replayAdvanceIsCancelable(
  command: ReplayV2Command | null,
  allowBarDisplay = false,
): boolean {
  return command?.type === "advance_by"
    || command?.type === "advance_to"
    || (
      command?.type === "advance"
      && (command.payload.basis === "VIRTUAL_TIME"
        || (allowBarDisplay && command.payload.basis === "DISPLAY_BAR"))
    );
}

export interface ReplayViewerProjectionScheduler {
  readonly schedule: () => void;
  readonly cancel: () => void;
}

export interface ReplayViewerProjectionRequestGate {
  readonly begin: (key: string) => AbortController | null;
  readonly isCurrent: (key: string, request: AbortController) => boolean;
  readonly commit: (key: string, request: AbortController) => boolean;
  readonly finish: (request: AbortController) => void;
  readonly cancel: () => void;
}

export type ReplayMarketTracksRequestKind = "poll" | "authoritative";

export interface ReplayMarketTracksRequestGate {
  readonly begin: (kind: ReplayMarketTracksRequestKind) => AbortController | null;
  readonly isCurrent: (request: AbortController) => boolean;
  readonly finish: (request: AbortController) => void;
  readonly cancel: () => void;
}

/**
 * Keep the growing MarketTrack projection single-flight without allowing a
 * background poll to supersede a command acknowledgement. Authoritative
 * refreshes may preempt an old poll; polls only start while the gate is idle.
 */
export function createReplayMarketTracksRequestGate(
  createController: () => AbortController = () => new AbortController(),
): ReplayMarketTracksRequestGate {
  let active: AbortController | null = null;
  return {
    begin: (kind) => {
      if (kind === "poll" && active !== null) return null;
      active?.abort();
      const request = createController();
      active = request;
      return request;
    },
    isCurrent: (request) => active === request && !request.signal.aborted,
    finish: (request) => {
      if (active === request) active = null;
    },
    cancel: () => {
      active?.abort();
      active = null;
    },
  };
}

export async function runReplayMarketTracksRequest<T>(
  gate: ReplayMarketTracksRequestGate,
  kind: ReplayMarketTracksRequestKind,
  load: (signal: AbortSignal) => Promise<T>,
  publish: (response: T) => void,
): Promise<T | null> {
  const request = gate.begin(kind);
  if (request === null) return null;
  try {
    const response = await load(request.signal);
    if (gate.isCurrent(request)) publish(response);
    return response;
  } finally {
    gate.finish(request);
  }
}

export function createReplayViewerProjectionRequestGate(
  createController: () => AbortController = () => new AbortController(),
): ReplayViewerProjectionRequestGate {
  let active: { readonly key: string; readonly request: AbortController } | null = null;
  let committedKey: string | null = null;
  const isCurrent = (key: string, request: AbortController): boolean => (
    active?.key === key
    && active.request === request
    && !request.signal.aborted
  );
  return {
    begin: (key) => {
      if (active?.key === key || committedKey === key) return null;
      active?.request.abort();
      const request = createController();
      active = { key, request };
      return request;
    },
    isCurrent,
    commit: (key, request) => {
      if (!isCurrent(key, request)) return false;
      committedKey = key;
      active = null;
      return true;
    },
    finish: (request) => {
      if (active?.request === request) active = null;
    },
    cancel: () => {
      active?.request.abort();
      active = null;
    },
  };
}

export function createReplayViewerProjectionScheduler(
  rebuild: () => void,
  requestFrame: (callback: FrameRequestCallback) => number = requestAnimationFrame,
  cancelFrame: (handle: number) => void = cancelAnimationFrame,
): ReplayViewerProjectionScheduler {
  let pendingFrame: number | null = null;
  return {
    schedule: () => {
      if (pendingFrame !== null) return;
      pendingFrame = requestFrame(() => {
        pendingFrame = null;
        rebuild();
      });
    },
    cancel: () => {
      if (pendingFrame === null) return;
      cancelFrame(pendingFrame);
      pendingFrame = null;
    },
  };
}

export interface ReplayViewerProjectionRequestScheduler {
  schedule(): void;
  cancel(): void;
}

/**
 * Coalesce source-authority notifications without gating HTTP work on paint.
 *
 * The source series publishes synchronously while ReplayStore applies a stream
 * event, before the enclosing event handler commits its envelope cursor.  A
 * microtask therefore provides the required authority barrier.  Unlike
 * requestAnimationFrame, it also remains prompt when Chrome throttles paint in
 * an occluded/background tab, so a coarse display projection does not inherit
 * a roughly one-second frame delay before its request even starts.
 */
export function createReplayViewerProjectionRequestScheduler(
  refresh: () => void,
  enqueueMicrotask: (callback: () => void) => void = queueMicrotask,
): ReplayViewerProjectionRequestScheduler {
  let pending = false;
  let generation = 0;
  return {
    schedule: () => {
      if (pending) return;
      pending = true;
      const scheduledGeneration = generation;
      enqueueMicrotask(() => {
        if (!pending || scheduledGeneration !== generation) return;
        pending = false;
        refresh();
      });
    },
    cancel: () => {
      pending = false;
      generation += 1;
    },
  };
}

interface ReplayRevisionStore {
  readonly getAuthoritySnapshot: () => { readonly revision: number };
  readonly subscribe: (listener: () => void) => () => void;
}

export const REPLAY_STORE_REVISION_ACK_TIMEOUT_MS = 1_000;

export function waitForReplayStoreRevision(
  store: ReplayRevisionStore,
  targetRevision: number,
  timeoutMs = REPLAY_STORE_REVISION_ACK_TIMEOUT_MS,
): Promise<boolean> {
  if (store.getAuthoritySnapshot().revision >= targetRevision) {
    return Promise.resolve(true);
  }
  return new Promise((resolve) => {
    let settled = false;
    let unsubscribe: (() => void) | null = null;
    let unsubscribeWhenReady = false;
    const finish = (converged: boolean) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      if (unsubscribe === null) unsubscribeWhenReady = true;
      else unsubscribe();
      resolve(converged);
    };
    const timer = setTimeout(() => finish(false), Math.max(0, timeoutMs));
    unsubscribe = store.subscribe(() => {
      if (store.getAuthoritySnapshot().revision >= targetRevision) finish(true);
    });
    if (unsubscribeWhenReady) unsubscribe();
    if (store.getAuthoritySnapshot().revision >= targetRevision) finish(true);
  });
}

export function coalesceReplayViewerSourceDeltas(
  deltas: readonly WindowDelta[],
): WindowDelta | null {
  const changed = deltas.filter((delta) => delta.changed);
  if (changed.length === 0) return null;
  if (changed.length === 1) return changed[0] ?? null;
  const types = changed.map((delta) => delta.type);
  let type: WindowDeltaType;
  if (types.includes(WINDOW_DELTA_TYPES.REPLACE)) {
    type = WINDOW_DELTA_TYPES.REPLACE;
  } else if (types.includes(WINDOW_DELTA_TYPES.CLEAR)) {
    // A clear mixed with another write describes a new authoritative shape.
    type = WINDOW_DELTA_TYPES.REPLACE;
  } else if (types.every((item) => item === WINDOW_DELTA_TYPES.TICK)) {
    type = WINDOW_DELTA_TYPES.TICK;
  } else if (types.every((item) => (
    item === WINDOW_DELTA_TYPES.TICK || item === WINDOW_DELTA_TYPES.APPEND
  ))) {
    type = WINDOW_DELTA_TYPES.APPEND;
  } else if (types.every((item) => item === WINDOW_DELTA_TYPES.PREPEND)) {
    type = WINDOW_DELTA_TYPES.PREPEND;
  } else {
    type = WINDOW_DELTA_TYPES.MID_MERGE;
  }
  const latest = changed[changed.length - 1] as WindowDelta;
  const replacements = changed.filter((delta) => delta.type === WINDOW_DELTA_TYPES.REPLACE);
  return {
    ...latest,
    type,
    changed: true,
    // The viewer projects from the earliest changed bucket. Keeping only the
    // final notification's range would skip earlier bars in this frame.
    changedRanges: changed.flatMap((delta) => delta.type === WINDOW_DELTA_TYPES.TICK && delta.bar
      ? [{ start: delta.bar.time, end: delta.bar.time, type: "mid-merge" as const }]
      : delta.changedRanges ?? []),
    addedLeft: changed.reduce((total, delta) => (
      total + (Number(delta.addedLeft) || 0)
    ), 0),
    addedRight: changed.reduce((total, delta) => (
      total + (Number(delta.addedRight) || 0)
    ), 0),
    trimmedLeft: changed.reduce((total, delta) => (
      total + (Number(delta.trimmedLeft) || 0)
    ), 0),
    trimmedRight: changed.reduce((total, delta) => (
      total + (Number(delta.trimmedRight) || 0)
    ), 0),
    ...(replacements.length > 0
      ? {
          preserveRevealedPrefix: replacements.every((delta) => (
            delta.preserveRevealedPrefix === true
          )),
        }
      : {}),
    ...(changed.some((delta) => delta.replayHistoryReset === true)
      ? { replayHistoryReset: true }
      : {}),
    source: "replay-viewer-source-burst",
  };
}

function publicTimeMsFromDelta(
  delta: WindowDelta | null,
  fallback: number | null,
): number | null {
  const value = Number(delta?.publicTimeMs);
  if (Number.isSafeInteger(value) && value >= 0) return value;
  return Number.isSafeInteger(fallback) && Number(fallback) >= 0
    ? Number(fallback)
    : null;
}

export interface ReplayViewerRuntime {
  readonly viewerState: ReplayViewerState | null;
  readonly marketTracks: ReplayMarketTracksResponse | null;
  readonly seriesStore: SeriesWindowStore;
  readonly historyBootstrapBeforeMs?: number | null;
  readonly tapeObservation?: ReplayTapeViewerObservation | null;
  readonly loading: boolean;
  readonly error: string | null;
  readonly eventStopMessage?: string | null;
  readonly controlPending: ReplayV2Command | null;
  readonly viewerPending: boolean;
  readonly marketPreparation?: PreparationJob | null;
  readonly progress: Readonly<Record<string, ReplayV2Json>> | null;
  readonly periodSummary: ReplayPeriodSummaryStatusResponse | null;
  readonly summaryPreparing: boolean;
  readonly summaryError: string | null;
  readonly actions: {
    setDisplayInterval(interval: string): Promise<ReplayV2CommandResult | null>;
    submitControl(
      type: ReplayPhase3ControlType,
      payload: Readonly<Record<string, ReplayV2Json>>,
    ): Promise<ReplayV2CommandResult>;
    cancelAdvance(): Promise<ReplayV2CommandResult>;
    selectTrack(trackId: string): Promise<ReplayV2CommandResult>;
    openTrack?(trackId: string, target: "current" | "new"): Promise<void>;
    addTrack?(identity: {
      readonly exchange: string;
      readonly marketType: string;
      readonly symbol: string;
    }): Promise<ReplayTrainingMarketTrack>;
    setSubscriptionTier(
      trackId: string,
      tier: ReplayV2SubscriptionTier,
    ): Promise<ReplayV2CommandResult>;
    addAndSelectTrack(identity: {
      readonly exchange: string;
      readonly marketType: string;
      readonly symbol: string;
    }): Promise<ReplayV2CommandResult>;
    submitTrade(
      type: ReplayPhase5TradeType,
      payload: Readonly<Record<string, ReplayV2Json>>,
    ): Promise<ReplayV2CommandResult>;
    previewOrder(
      order: ReplayOrderRequest,
      positionIntent: "NET" | "OPEN",
      tradePlan?: ReplayTradePlanDraft | null,
      signal?: AbortSignal,
    ): Promise<ReplayOrderPreview>;
    orderCapacity(
      context: ReplayOrderCapacityContext,
      positionIntent: "NET" | "OPEN",
      signal?: AbortSignal,
    ): Promise<ReplayOrderCapacity>;
    auditAccount(): Promise<ReplayAccountAuditResponse>;
    resyncHistoricalBook(): Promise<void>;
    preparePeriodSummaries(): Promise<void>;
    reload(): void;
    restoreLatestProjection?(): Promise<boolean>;
  };
}

export interface ReplayViewerRuntimeOptions {
  readonly runId?: string;
  readonly controllerOnly?: boolean;
  readonly onSelectedSessionChange?: (sessionId: string) => void;
}

function commandId(prefix: string): string {
  const random = typeof globalThis.crypto?.randomUUID === "function"
    ? globalThis.crypto.randomUUID()
    : `${Date.now()}-${Math.random().toString(16).slice(2)}`;
  return `${prefix}-${random}`.slice(0, 128);
}

function progressFromResult(result: ReplayV2CommandResult): Readonly<Record<string, ReplayV2Json>> | null {
  const progress = result.data.progress;
  return progress !== null && typeof progress === "object" && !Array.isArray(progress)
    ? progress as Readonly<Record<string, ReplayV2Json>>
    : null;
}

// A BAR track can disappear and return between successive session changes.
// Give this callback its own scope: sharing the viewer render's closure would
// link the previous series preparation and cancellation handlers on every
// alternating update, retaining all prior chart stores.
function useAdvanceCancellation(
  allowBarDisplayCancellation: boolean,
  controlRef: { readonly current: ReplayV2Command | null },
  buildCommand: (
    type: ReplayV2CommandType, payload: Readonly<Record<string, ReplayV2Json>>, prefix: string,
  ) => ReplayV2Command,
  api: ReturnType<typeof useReplayOperations>["api"],
  setProgress: (progress: ReturnType<typeof progressFromResult>) => void,
) {
  return useCallback(async (): Promise<ReplayV2CommandResult> => {
    const active = controlRef.current;
    if (!replayAdvanceIsCancelable(active, allowBarDisplayCancellation)) {
      throw new Error("no cancelable advance is active");
    }
    if (active === null) throw new Error("no cancelable advance is active");
    const command = buildCommand(
      "cancel_advance",
      { advance_command_id: active.command_id },
      "cancel",
    );
    const result = await api.commandRun(command.run_id, command);
    setProgress(progressFromResult(result));
    return result;
  }, [allowBarDisplayCancellation, buildCommand, api, controlRef, setProgress]);
}

export function useReplayViewerRuntime(
  // Keep command callbacks independent of the rendered chart. The full
  // runtime also owns marketData.view.bars for this particular render.
  {
    replayStore, clientInstanceId, lifecycle, actions: runtimeActions,
    store: { sessionId, sessionConfig: config, dataEpoch, virtualTimeMs, revision, sourceSequence },
  }: ReplayRuntime,
  options: ReplayViewerRuntimeOptions = {},
): ReplayViewerRuntime {
  const { operations, api, request: managedRequest } = useReplayOperations(options.runId, "viewer");
  const onSelectedSessionChange = options.onSelectedSessionChange;
  const controllerOnly = options.controllerOnly === true;
  const [viewerState, setViewerState] = useState<ReplayViewerState | null>(null);
  const [marketTracks, setMarketTracks] = useReducer(
    (current: ReplayMarketTracksResponse | null, next: ReplayMarketTracksResponse | null) =>
      current !== null && next !== null && marketTrackProjectionIsOlder(next, current) ? current : next,
    null,
  );
  const allowBarDisplayCancellation = marketTracks?.tracks.some((track) => track.source_kind === "BAR") ?? false;
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [eventStopMessage, setEventStopMessage] = useState<string | null>(null);
  useEffect(() => { setEventStopMessage(null); }, [viewerState?.run_id]);
  const [controlPending, setControlPending] = useState<ReplayV2Command | null>(null);
  const [viewerPending, setViewerPending] = useState(false);
  const [marketPreparation, setMarketPreparation] = useState<PreparationJob | null>(null);
  const marketPreparationRef = useRef<AbortController | null>(null);
  useEffect(() => () => marketPreparationRef.current?.abort(), [viewerState?.run_id]);
  const [progress, setProgress] = useState<Readonly<Record<string, ReplayV2Json>> | null>(null);
  const [periodSummary, setPeriodSummary] = useState<ReplayPeriodSummaryStatusResponse | null>(null);
  const [summaryPreparing, setSummaryPreparing] = useState(false);
  const [summaryError, setSummaryError] = useState<string | null>(null);
  const [reloadRevision, setReloadRevision] = useState(0);
  const viewerRef = useRef(viewerState);
  viewerRef.current = viewerState;
  const controlRef = useRef(controlPending);
  controlRef.current = controlPending;
  const viewerCommandRef = useRef<string | null>(null);
  const inlineCommandRef = useRef(false);
  const inlineTailRef = useRef<{
    projection: ReplayDisplayProjectionResponse;
    previousBoundaryMs: number;
  } | null>(null);
  const refreshProjectionRef = useRef<(() => void) | null>(null);
  const tapeViewerRef = useRef<ReplayTapeViewer | null>(null);
  const streamedTracksRef = useRef<ReplayMarketTracksResponse | null>(null);
  const coordinatedPresentationRef = useRef(false);
  const bufferedMarketTracksRef = useRef<ReplayMarketTracksResponse | null>(null);
  const tracksRecoveryTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const marketTracksRequestGateRef = useRef<ReplayMarketTracksRequestGate | null>(null);
  if (marketTracksRequestGateRef.current === null) {
    marketTracksRequestGateRef.current = createReplayMarketTracksRequestGate();
  }
  const marketTracksRequestGate = marketTracksRequestGateRef.current;
  const sourceStore = replayStore.seriesStore;
  const baseInterval = config?.base_interval ?? null;
  const adapterDisplayInterval = config?.display_interval ?? null;
  const displayInterval = viewerState?.display_interval ?? null;
  const sourceExchange = config?.exchange ?? null;
  const sourceMarketType = config?.market_type ?? null;
  const sourceSymbol = config?.symbol ?? null;
  const sourceKind = config?.source_kind;
  const requiresTapeProjection = sourceKind === "agg_trade";
  const requiresSourceBucketProjection = replayUsesAuthoritativeSourceBucketProjection(
    sourceKind,
    baseInterval,
    displayInterval,
  );
  const sourceSeriesKey = sourceStore.seriesKey;
  const sourcePublicTimeMsRef = useRef(virtualTimeMs);
  sourcePublicTimeMsRef.current = virtualTimeMs;
  const viewerStores = useMemo(() => ({
    ownerSessionId: sessionId,
    viewerSeriesCache: new ReplayViewerSeriesCache(),
    unavailableSeriesStore: new SeriesWindowStore(),
  }), [sessionId]);
  const { viewerSeriesCache, unavailableSeriesStore } = viewerStores;
  useEffect(() => {
    const unsubscribe = sourceStore.subscribe((delta) => {
      if (delta.replayHistoryReset === true) viewerSeriesCache.noteHistoryReset(sourceStore);
    });
    return () => { unsubscribe(); };
  }, [sourceStore, viewerSeriesCache]);
  const prepareViewerSeries = useCallback((next: ReplayViewerState): void => {
    if (controllerOnly) return;
    if (baseInterval === null) throw new Error("replay base interval is unavailable");
    if (adapterDisplayInterval !== null && !intervalsSemanticallyEquivalent(
      baseInterval,
      adapterDisplayInterval,
    )) {
      throw new Error("authoritative replay adapter is not projected at the base interval");
    }
    if (sourceKind === "agg_trade" || replayUsesAuthoritativeSourceBucketProjection(
      sourceKind,
      baseInterval,
      next.display_interval,
    )) {
      viewerSeriesCache.storeFor(sourceStore, next.display_interval).clear({
        source: "replay-viewer-awaiting-source-bucket-projection",
      });
      return;
    }
    viewerSeriesCache.prepare(
      sourceStore,
      baseInterval,
      next.display_interval,
      sourcePublicTimeMsRef.current,
    );
  }, [
    controllerOnly,
    adapterDisplayInterval,
    baseInterval,
    sourceKind,
    sourceStore,
    viewerSeriesCache,
  ]);
  const publishViewerState = useCallback((next: ReplayViewerState): boolean => {
    const current = viewerRef.current;
    if (current !== null
      && next.semantic_view_revision < current.semantic_view_revision) return true;
    if (current !== null && JSON.stringify(current) === JSON.stringify(next)) return true;
    const targetChanged = current === null
      || current.run_id !== next.run_id
      || !intervalsSemanticallyEquivalent(
        current.display_interval,
        next.display_interval,
      );
    try {
      if (targetChanged) prepareViewerSeries(next);
    } catch (cause) {
      setViewerState(null);
      setError(cause instanceof Error ? describeError(cause, cause.message) : t("replay.rt.displayRebuild"));
      return false;
    }
    viewerRef.current = next;
    setViewerState(next);
    return true;
  }, [prepareViewerSeries]);
  const viewerSeriesBinding = useMemo(() => ({
    sourceSeriesKey,
    store: displayInterval === null
      ? unavailableSeriesStore
      : viewerSeriesCache.storeFor(sourceStore, displayInterval),
  }), [
    displayInterval,
    sourceSeriesKey,
    sourceStore,
    unavailableSeriesStore,
    viewerSeriesCache,
  ]);
  const seriesStore = viewerSeriesBinding.store;
  const [tapeStatus, setTapeStatus] = useState<{ store: SeriesWindowStore; loading: boolean;
    observation: ReplayTapeViewerObservation | null } | null>(null);
  const [historyBootstrap, setHistoryBootstrap] = useState<{
    store: SeriesWindowStore; dataEpoch: ReplayDigest; beforeMs: number;
  } | null>(null);

  useEffect(() => {
    if (sessionId === null) {
      setViewerState(null);
      setMarketTracks(null);
      setPeriodSummary(null);
      setSummaryError(null);
      return;
    }
    const abort = new AbortController();
    setLoading(true);
    setError(null);
    void Promise.all([
      api.viewerBySession(sessionId, abort.signal),
      api.tracksBySession(sessionId, abort.signal),
    ]).then(([viewerResponse, tracksResponse]) => {
      const authoritative = tracksResponse.viewer_state.semantic_view_revision
        >= viewerResponse.viewer_state.semantic_view_revision
        ? tracksResponse.viewer_state
        : viewerResponse.viewer_state;
      publishViewerState(authoritative);
      setMarketTracks(tracksResponse);
    }).catch((cause: unknown) => {
      if (cause instanceof DOMException && cause.name === "AbortError") return;
      setError(cause instanceof Error ? describeError(cause, cause.message) : t("replay.rt.viewerLoad"));
    }).finally(() => {
      if (!abort.signal.aborted) setLoading(false);
    });
    return () => abort.abort();
  }, [api, publishViewerState, reloadRevision, sessionId]);

  useEffect(() => {
    const runId = viewerState?.run_id;
    if (runId === undefined) {
      setPeriodSummary(null);
      return;
    }
    const abort = new AbortController();
    void api.periodSummaryStatusRun(runId, abort.signal)
      .then((response) => {
        setPeriodSummary(response);
        setSummaryError(null);
      })
      .catch((cause: unknown) => {
        if (cause instanceof DOMException && cause.name === "AbortError") return;
        setPeriodSummary(null);
        setSummaryError(cause instanceof Error ? describeError(cause, cause.message) : t("replay.rt.summaryLoad"));
      });
    return () => abort.abort();
  }, [api, reloadRevision, viewerState?.run_id]);

  useEffect(() => () => marketTracksRequestGate.cancel(), [marketTracksRequestGate]);

  const requestMarketTracks = useCallback(async (
    runId: string,
    kind: ReplayMarketTracksRequestKind,
  ): Promise<ReplayMarketTracksResponse | null> => {
    return runReplayMarketTracksRequest(
      marketTracksRequestGate,
      kind,
      (signal) => api.tracksRun(runId, signal),
      (response) => {
        if (!publishViewerState(response.viewer_state)) {
          throw new Error("authoritative replay viewer projection could not be prepared");
        }
        setMarketTracks(response);
      },
    );
  }, [api, marketTracksRequestGate, publishViewerState]);

  const refreshMarketTracks = useCallback(async (
    runId: string,
  ): Promise<ReplayMarketTracksResponse> => {
    const response = await requestMarketTracks(runId, "authoritative");
    if (response === null) {
      throw new Error("authoritative MarketTrack refresh could not acquire the request gate");
    }
    return response;
  }, [requestMarketTracks]);

  const failClosedAndRefreshMarketTracks = useCallback(async (
    runId: string,
  ): Promise<ReplayMarketTracksResponse | null> => {
    // A rejected command may already have paused the Run and cleared a
    // continuity-gated projection server-side. Remove every local track
    // projection before attempting the authoritative refresh so a second
    // network failure cannot leave stale L2 or fills visible.
    setMarketTracks(null);
    try {
      return await refreshMarketTracks(runId);
    } catch {
      // The original command error remains the user-facing failure. Keeping
      // marketTracks null is the deliberate fail-closed state.
      return null;
    }
  }, [refreshMarketTracks]);

  useEffect(() => {
    const runId = viewerState?.run_id;
    if (runId === undefined) return;
    const stream = operations.openResource(current => new ReplayTrainingRunStream({
      runId,
      onProjection: (response) => {
        if (!current()) return;
        if (!publishViewerState(response.viewer_state)) return;
        streamedTracksRef.current = response;
        if (coordinatedPresentationRef.current) bufferedMarketTracksRef.current = response;
        else setMarketTracks(response);
      },
      onError: (cause, fatal) => {
        if (current() && fatal) setError(cause.message);
      },
    }), value => value.stop());
    try { stream.value.start(); } catch (cause) { stream.release(); throw cause; }
    return () => {
      stream.release();
      streamedTracksRef.current = null;
      if (tracksRecoveryTimerRef.current !== null) clearTimeout(tracksRecoveryTimerRef.current);
    };
  }, [operations, publishViewerState, viewerState?.run_id]);

  useEffect(() => {
    if (controllerOnly) return;
    if (requiresTapeProjection) {
      const trackId = viewerState?.selected_track_id;
      if (!sessionId || !trackId || !dataEpoch || !displayInterval || !baseInterval
        || !sourceExchange || !sourceMarketType || !sourceSymbol) return;
      setTapeStatus({ store: seriesStore, loading: true, observation: null });
      const tape = new ReplayTapeViewer({ sessionId, trackId, dataEpoch, request: managedRequest,
        identity: { exchange: sourceExchange, market_type: sourceMarketType, symbol: sourceSymbol,
          source_kind: "AGG_TRADE", base_interval: baseInterval, display_interval: displayInterval },
        source: sourceStore, target: seriesStore, authority: () => {
          const current = replayStore.getAuthoritySnapshot();
          return current.sessionId === sessionId && current.hasAuthoritativeSnapshot && current.virtualTimeMs !== null
            ? { generation: current.generation, sourceSequence: current.sourceSequence, virtualTimeMs: current.virtualTimeMs } : null;
        }, observation: observation => setTapeStatus(previous => ({ store: seriesStore,
          loading: previous?.store === seriesStore && previous.loading, observation })),
        loading: loading => setTapeStatus(previous => ({ store: seriesStore, loading,
          observation: previous?.store === seriesStore ? previous.observation : null })),
        error: cause => setError(cause === null ? null : describeError(cause, cause.message)),
      });
      tapeViewerRef.current = tape;
      const refresh = () => { if (!inlineCommandRef.current) tape.update(); };
      refreshProjectionRef.current = refresh;
      const unsubscribeSource = sourceStore.subscribe(refresh);
      const unsubscribeAuthority = replayStore.subscribe(refresh);
      refresh();
      return () => {
        unsubscribeSource(); unsubscribeAuthority(); tape.dispose();
        if (tapeViewerRef.current === tape) tapeViewerRef.current = null;
        if (refreshProjectionRef.current === refresh) refreshProjectionRef.current = null;
      };
    }
    if (requiresSourceBucketProjection) {
      let disposed = false;
      let projectedBoundaryMs: number | null = null;
      const requestGate = createReplayViewerProjectionRequestGate();
      const refresh = () => {
        if (disposed || inlineCommandRef.current) return;
        const boundaryMs = replayStore.getAuthoritySnapshot().virtualTimeMs;
        const activeDataEpoch = dataEpoch;
        const trackId = viewerRef.current?.selected_track_id ?? null;
        if (sessionId === null
          || displayInterval === null
          || boundaryMs === null
          || activeDataEpoch === null
          || trackId === null) {
          seriesStore.clear({ source: "replay-viewer-source-bucket-unavailable" });
          return;
        }
        const requestKey = JSON.stringify([
          sessionId,
          trackId,
          displayInterval,
          activeDataEpoch,
          boundaryMs,
        ]);
        const inline = inlineTailRef.current;
        if (inline !== null) {
          inlineTailRef.current = null;
          const tail = inline.projection;
          if (projectedBoundaryMs === inline.previousBoundaryMs
            && tail.run_id === viewerRef.current?.run_id
            && tail.session_id === sessionId && tail.track_id === trackId
            && tail.data_epoch === activeDataEpoch
            && tail.display_interval === displayInterval
            && tail.revealed_boundary_ms === boundaryMs
            && tail.identity.exchange === sourceExchange
            && tail.identity.market_type === sourceMarketType
            && tail.identity.symbol === sourceSymbol
            && tail.identity.source_kind === "BAR"
            && baseInterval !== null
            && intervalsSemanticallyEquivalent(tail.identity.base_interval, baseInterval)
            && applyReplayViewerServerTail(seriesStore, tail.bars, inline.previousBoundaryMs, boundaryMs)) {
            requestGate.cancel();
            projectedBoundaryMs = boundaryMs;
            viewerSeriesCache.markSynchronized(seriesStore, sourceStore, boundaryMs);
            recordPerfEvent("replay.viewer.tail", { boundaryMs, bars: seriesStore.barCount });
            setError(null);
            return;
          }
        }
        if (projectedBoundaryMs === boundaryMs) return;
        const request = requestGate.begin(requestKey);
        if (request === null) return;
        void api.displayProjectionBySession(
          sessionId,
          {
            trackId,
            displayInterval,
            revealedBoundaryMs: boundaryMs,
            dataEpoch: activeDataEpoch,
          },
          request.signal,
        ).then((response) => {
          if (disposed || !requestGate.isCurrent(requestKey, request)) return;
          const latestBoundaryMs = replayStore.getAuthoritySnapshot().virtualTimeMs;
          if (response.session_id !== sessionId
            || response.track_id !== trackId
            || response.display_interval !== displayInterval
            || response.data_epoch !== activeDataEpoch
            || response.revealed_boundary_ms !== boundaryMs
            || response.identity.exchange !== sourceExchange
            || response.identity.market_type !== sourceMarketType
            || response.identity.symbol !== sourceSymbol
            || response.identity.source_kind !== "BAR"
            || baseInterval === null
            || !intervalsSemanticallyEquivalent(
              response.identity.base_interval,
              baseInterval,
            )) {
            throw new Error("source-bucket projection identity changed");
          }
          if (latestBoundaryMs !== boundaryMs
            || dataEpoch !== activeDataEpoch) {
            projectionRequestScheduler.schedule();
            return;
          }
          replaceReplayViewerSeriesFromServer(
            seriesStore,
            sourceStore,
            displayInterval,
            response.bars,
            response.revealed_boundary_ms,
          );
          viewerSeriesCache.markSynchronized(
            seriesStore,
            sourceStore,
            response.revealed_boundary_ms,
          );
          if (response.history_before_ms !== undefined) {
            setHistoryBootstrap({ store: seriesStore, dataEpoch: activeDataEpoch,
              beforeMs: response.history_before_ms });
          }
          projectedBoundaryMs = response.revealed_boundary_ms;
          requestGate.commit(requestKey, request);
          setError(null);
        }).catch((cause: unknown) => {
          if (disposed
            || request.signal.aborted
            || (cause instanceof DOMException && cause.name === "AbortError")) return;
          seriesStore.clear({ source: "replay-viewer-source-bucket-error" });
          setError(cause instanceof Error ? describeError(cause, cause.message) : t("replay.rt.exchangeBars"));
        }).finally(() => {
          requestGate.finish(request);
        });
      };
      refreshProjectionRef.current = refresh;
      const projectionRequestScheduler = createReplayViewerProjectionRequestScheduler(refresh);
      const unsubscribe = sourceStore.subscribe(() => {
        projectionRequestScheduler.schedule();
      });
      // Subscribe before the first projection request. The atomic replay
      // snapshot may arrive between render and this effect; refreshing after
      // the subscription observes that snapshot and cannot miss a later one.
      refresh();
      return () => {
        disposed = true;
        if (refreshProjectionRef.current === refresh) refreshProjectionRef.current = null;
        unsubscribe();
        projectionRequestScheduler.cancel();
        requestGate.cancel();
      };
    }
    let initialized = false;
    let pendingSourceDeltas: WindowDelta[] = [];
    const rebuild = () => {
      if (baseInterval === null || displayInterval === null) {
        seriesStore.clear({ source: "replay-viewer-unavailable" });
        initialized = false;
        pendingSourceDeltas = [];
        return;
      }
      try {
        const sourceDelta = coalesceReplayViewerSourceDeltas(pendingSourceDeltas);
        pendingSourceDeltas = [];
        if (!initialized || sourceDelta === null) {
          viewerSeriesCache.synchronize(
            seriesStore,
            sourceStore,
            baseInterval,
            displayInterval,
            sourcePublicTimeMsRef.current,
          );
          initialized = true;
        } else {
          applyReplayViewerSeriesDelta(
            seriesStore,
            sourceStore,
            baseInterval,
            displayInterval,
            sourceDelta,
          );
          viewerSeriesCache.markSynchronized(
            seriesStore,
            sourceStore,
            publicTimeMsFromDelta(sourceDelta, sourcePublicTimeMsRef.current),
          );
        }
        setError(null);
      } catch (cause) {
        seriesStore.clear({ source: "replay-viewer-error" });
        setError(cause instanceof Error ? describeError(cause, cause.message) : t("replay.rt.displayRebuild"));
      }
    };
    const projectionScheduler = createReplayViewerProjectionScheduler(rebuild);
    const unsubscribe = sourceStore.subscribe((delta) => {
      pendingSourceDeltas.push(delta);
      projectionScheduler.schedule();
    });
    // Subscribe before the initial rebuild so an atomic snapshot published
    // during effect setup is either read by rebuild or queued as a delta.
    rebuild();
    return () => {
      unsubscribe();
      projectionScheduler.cancel();
      pendingSourceDeltas = [];
    };
  }, [
    managedRequest,
    api,
    controllerOnly,
    baseInterval,
    dataEpoch,
    displayInterval,
    requiresSourceBucketProjection,
    requiresTapeProjection,
    replayStore,
    seriesStore,
    sessionId,
    sourceExchange,
    sourceMarketType,
    sourceSymbol,
    sourceStore,
    viewerSeriesCache,
    viewerState?.selected_track_id,
  ]);

  useEffect(() => {
    const active = controlPending;
    if (!replayAdvanceIsCancelable(active, allowBarDisplayCancellation)) return;
    if (active === null) return;
    const abort = new AbortController();
    let timer: ReturnType<typeof setTimeout> | null = null;
    const poll = async () => {
      try {
        const response = await api.advanceProgress(
          active.run_id,
          active.command_id,
          abort.signal,
        );
        setProgress(response.progress);
      } catch (cause) {
        if (cause instanceof DOMException && cause.name === "AbortError") return;
        // The command request and progress endpoint race during startup and
        // teardown. The authoritative command result remains the final state.
      }
      if (!abort.signal.aborted) timer = setTimeout(() => { void poll(); }, 100);
    };
    timer = setTimeout(() => { void poll(); },
      allowBarDisplayCancellation && active.type === "advance" && active.payload.basis === "DISPLAY_BAR" ? 250 : 100);
    return () => {
      abort.abort();
      if (timer !== null) clearTimeout(timer);
    };
  }, [controlPending, allowBarDisplayCancellation, api]);

  const buildCommand = useCallback((
    type: ReplayV2CommandType,
    payload: Readonly<Record<string, ReplayV2Json>>,
    prefix: string,
  ): ReplayV2Command => {
    return buildReplayViewerCommand({
      store: replayStore, viewer: viewerRef.current,
      clientInstanceId, commandId: commandId(prefix), type, payload,
    });
  }, [clientInstanceId, replayStore]);

  const submitControl = useCallback(async (
    type: ReplayPhase3ControlType,
    payload: Readonly<Record<string, ReplayV2Json>>,
  ): Promise<ReplayV2CommandResult> => {
    if (marketPreparationRef.current !== null) throw new Error("market history preparation is pending");
    if (controlRef.current !== null) throw new Error("another replay.v3 control is pending");
    const viewer = viewerRef.current;
    if (viewer === null) throw new Error("ViewerState is unavailable");
    const canonicalDisplayBinding = (
      type === "advance"
      || type === "play"
      || type === "set_speed"
    ) && payload.basis === "DISPLAY_BAR";
    const boundPayload = type === "step_display" || canonicalDisplayBinding
      ? {
          ...payload,
          ...((type === "advance" || type === "step_display")
            ? { stop_on_event: payload.stop_on_event ?? true } : {}),
          display_interval: viewer.display_interval,
          viewer_revision: viewer.semantic_view_revision,
        }
      : payload;
    const command = buildCommand(type, boundPayload, "control");
    const includeDisplayTail = requiresSourceBucketProjection
      && type === "advance" && payload.basis === "DISPLAY_BAR" && payload.count === 1;
    const previousBoundaryMs = replayStore.getAuthoritySnapshot().virtualTimeMs;
    inlineCommandRef.current = includeDisplayTail;
    const coordinated = includeDisplayTail && (streamedTracksRef.current?.tracks.filter(
      (track) => track.source_kind === "BAR" && track.subscription_tier === "FULL",
    ).length ?? 0) > 1;
    coordinatedPresentationRef.current = coordinated;
    bufferedMarketTracksRef.current = null;
    const releasePresentation = includeDisplayTail ? lifecycle.beginPresentationBatch({ allowEquityChanges: coordinated }) : null;
    let completed = false;
    setControlPending(command);
    setEventStopMessage(null);
    setProgress(null);
    setError(null);
    try {
      recordPerfEvent("replay.control.dispatch", { commandId: command.command_id });
      const result = await api.commandRun(command.run_id, command, undefined, { includeDisplayTail });
      recordPerfEvent("replay.control.response", { commandId: command.command_id, revision: result.revision });
      if (coordinated && result.data.market_tracks) {
        try {
          const projection = parseReplayMarketTracksResponse(result.data.market_tracks);
          if (projection.run_id === command.run_id && projection.tracks.some((track) =>
            track.adapter_session_id === result.session_id && track.cursor?.revision === result.revision)) {
            bufferedMarketTracksRef.current = projection;
          }
        } catch {
          // Optional UI metadata cannot turn a committed command into a failure.
          // The authoritative run stream and existing recovery timer converge it.
        }
      }
      if (result.state === "PAUSED" && result.data.event_stop && typeof result.data.event_stop === "object") {
        setEventStopMessage(t("replay.rt.eventStop"));
      }
      publishViewerState(result.viewer_state);
      setProgress(progressFromResult(result));
      if (replayCommandAdvancesCursor(type)) {
        const converged = await waitForReplayStoreRevision(
          replayStore,
          result.revision,
        );
        if (!converged) runtimeActions.requestResync("v2-cursor-advance-ack-timeout");
        recordPerfEvent("replay.control.authority", { commandId: command.command_id, converged });
        if (includeDisplayTail && converged && previousBoundaryMs !== null && result.data.display_tail) {
          try {
            inlineTailRef.current = {
              projection: parseReplayDisplayProjection(result.data.display_tail),
              previousBoundaryMs,
            };
          } catch {
            // A malformed optional tail cannot invalidate the committed command.
            // Recover the authoritative full projection instead.
            inlineTailRef.current = null;
          }
        }
        if (tracksRecoveryTimerRef.current !== null) clearTimeout(tracksRecoveryTimerRef.current);
        tracksRecoveryTimerRef.current = setTimeout(() => {
          tracksRecoveryTimerRef.current = null;
          const caughtUp = streamedTracksRef.current?.run_id === command.run_id
            && streamedTracksRef.current.tracks.some((track) => (
              track.adapter_session_id === result.session_id
              && (track.cursor?.revision ?? -1) >= result.revision
            ));
          if (caughtUp) return;
          void refreshMarketTracks(command.run_id).catch((cause: unknown) => {
            setMarketTracks(null);
            setError(cause instanceof Error ? describeError(cause, cause.message) : t("replay.rt.tracksRefresh"));
          });
        }, 750);
      } else {
        await refreshMarketTracks(command.run_id);
      }
      completed = true;
      return result;
    } catch (cause) {
      // The command acknowledgement has its own bounded deadline.  Do not
      // extend that deadline by awaiting a tracks refresh which is serialized
      // behind the same server Run lock.  The helper clears local projections
      // synchronously before its first await, then restores them only from an
      // authoritative response when the server becomes available again.
      void failClosedAndRefreshMarketTracks(command.run_id);
      setError(cause instanceof Error ? describeError(cause, cause.message) : t("replay.rt.control"));
      throw cause;
    } finally {
      try {
        inlineCommandRef.current = false;
        if (includeDisplayTail) refreshProjectionRef.current?.();
      } finally {
        coordinatedPresentationRef.current = false;
        if (completed && bufferedMarketTracksRef.current?.run_id === viewerRef.current?.run_id) setMarketTracks(bufferedMarketTracksRef.current);
        bufferedMarketTracksRef.current = null;
        releasePresentation?.();
        setControlPending((current) => current?.command_id === command.command_id ? null : current);
      }
    }
  }, [
    api,
    buildCommand,
    failClosedAndRefreshMarketTracks,
    publishViewerState,
    refreshMarketTracks,
    runtimeActions,
    replayStore,
    requiresSourceBucketProjection,
    lifecycle,
  ]);

  const setDisplayInterval = useCallback(async (
    interval: string,
  ): Promise<ReplayV2CommandResult | null> => {
    if (viewerCommandRef.current !== null) {
      throw new Error("another replay.v3 viewer command is pending");
    }
    const viewer = viewerRef.current;
    if (viewer === null) throw new Error("ViewerState is unavailable");
    const command = buildCommand(
      "set_display_interval",
      {
        display_interval: interval,
        expected_viewer_revision: viewer.semantic_view_revision,
      },
      "viewer",
    );
    viewerCommandRef.current = command.command_id;
    setViewerPending(true);
    setError(null);
    try {
      const result = await api.commandRun(command.run_id, command);
      publishViewerState(result.viewer_state);
      return result;
    } catch (cause) {
      const authoritative = await failClosedAndRefreshMarketTracks(command.run_id);
      if (authoritative !== null && intervalsSemanticallyEquivalent(
        authoritative.viewer_state.display_interval,
        interval,
      )) {
        // The command committed but its response was lost. The authoritative
        // refresh already published the requested target, so preserve the
        // pending viewport hand-off and report a recovered success.
        setError(null);
        return null;
      }
      setError(cause instanceof Error ? describeError(cause, cause.message) : t("replay.rt.intervalSwitch"));
      throw cause;
    } finally {
      if (viewerCommandRef.current === command.command_id) {
        viewerCommandRef.current = null;
        setViewerPending(false);
      }
    }
  }, [api, buildCommand, failClosedAndRefreshMarketTracks, publishViewerState]);

  const cancelAdvance = useAdvanceCancellation(
    allowBarDisplayCancellation, controlRef, buildCommand, api, setProgress,
  );

  const submitTrackCommand = useCallback(async (
    type: Extract<ReplayV2CommandType,
      "add_track" | "select_track" | "set_subscription_tier"
    >,
    payload: Readonly<Record<string, ReplayV2Json>>,
    prefix: string,
  ): Promise<ReplayV2CommandResult> => {
    if (controlRef.current !== null) throw new Error("another replay.v3 control is pending");
    if (viewerCommandRef.current !== null) {
      throw new Error("another replay.v3 viewer command is pending");
    }
    const command = buildCommand(type, payload, prefix);
    viewerCommandRef.current = command.command_id;
    setViewerPending(true);
    setError(null);
    let committed: ReplayV2CommandResult | undefined;
    try {
      committed = await api.commandRun(command.run_id, command);
      publishViewerState(committed.viewer_state);
      await refreshMarketTracks(command.run_id);
      return committed;
    } catch (cause) {
      const recovered = await failClosedAndRefreshMarketTracks(command.run_id);
      const result = committed;
      if (type === "select_track" && result && recovered?.run_id === command.run_id
        && recovered.viewer_state.selected_track_id === payload.track_id
        && recovered.viewer_state.semantic_view_revision >= result.viewer_state.semantic_view_revision
        && recovered.tracks.some(track => track.track_id === payload.track_id
          && track.adapter_session_id === result.session_id)) {
        // Complete the adapter handoff without sending a second command.
        setError(null);
        return result;
      }
      setError(cause instanceof Error ? describeError(cause, cause.message) : t("replay.rt.trackOp"));
      throw cause;
    } finally {
      if (viewerCommandRef.current === command.command_id) {
        viewerCommandRef.current = null;
        setViewerPending(false);
      }
    }
  }, [api, buildCommand, failClosedAndRefreshMarketTracks, publishViewerState, refreshMarketTracks]);

  const selectTrack = useCallback(async (trackId: string): Promise<ReplayV2CommandResult> => {
    const viewer = viewerRef.current;
    if (viewer === null) throw new Error("ViewerState is unavailable");
    const result = await submitTrackCommand(
      "select_track",
      {
        track_id: trackId,
        expected_viewer_revision: viewer.semantic_view_revision,
      },
      "select-track",
    );
    if (sessionId !== result.session_id) {
      onSelectedSessionChange?.(result.session_id);
    }
    return result;
  }, [onSelectedSessionChange, sessionId, submitTrackCommand]);

  const setSubscriptionTier = useCallback(async (
    trackId: string,
    tier: ReplayV2SubscriptionTier,
  ): Promise<ReplayV2CommandResult> => submitTrackCommand(
    "set_subscription_tier",
    { track_id: trackId, subscription_tier: tier },
    "track-tier",
  ), [submitTrackCommand]);

  const addTrack = useCallback(async (identity: {
    readonly exchange: string;
    readonly marketType: string;
    readonly symbol: string;
  }): Promise<ReplayTrainingMarketTrack> => {
    const viewer = viewerRef.current;
    if (viewer === null) throw new Error("ViewerState is unavailable");
    if (controlRef.current !== null || viewerCommandRef.current !== null) throw new Error("another replay operation is pending");
    const observer = new AbortController();
    marketPreparationRef.current = observer;
    viewerCommandRef.current = "market-preparation";
    setViewerPending(true);
    let plan;
    try {
      plan = await api.planMarketTrack(viewer.run_id, {
        exchange: identity.exchange,
        marketType: identity.marketType,
        symbol: identity.symbol,
        subscriptionTier: "NONE",
      }, observer.signal, setMarketPreparation);
      observer.signal.throwIfAborted();
      if (viewerRef.current?.run_id !== viewer.run_id) throw new Error("training changed while preparing history");
    } finally {
      if (marketPreparationRef.current === observer) {
        marketPreparationRef.current = null;
        viewerCommandRef.current = null;
        setMarketPreparation(null);
        setViewerPending(false);
      }
    }
    await submitTrackCommand(
      "add_track",
      { plan_id: plan.plan_id },
      "add-track",
    );
    const refreshed = await refreshMarketTracks(viewer.run_id);
    const track = refreshed?.tracks.find((candidate) => (
      candidate.exchange === identity.exchange
      && candidate.market_type === identity.marketType
      && candidate.symbol === identity.symbol
    ));
    if (track === undefined) throw new Error("created MarketTrack is missing from replay.v3");
    return track;
  }, [api, refreshMarketTracks, submitTrackCommand]);
  const addAndSelectTrack = useCallback(async (identity: {
    readonly exchange: string; readonly marketType: string; readonly symbol: string;
  }): Promise<ReplayV2CommandResult> => {
    const track = await addTrack(identity);
    return selectTrack(track.track_id);
  }, [addTrack, selectTrack]);

  const submitTrade = useCallback(async (
    type: ReplayPhase5TradeType,
    payload: Readonly<Record<string, ReplayV2Json>>,
  ): Promise<ReplayV2CommandResult> => {
    if (controlRef.current !== null) throw new Error("another replay.v3 control is pending");
    if (viewerCommandRef.current !== null) {
      throw new Error("another replay.v3 viewer command is pending");
    }
    const command = buildCommand(type, payload, "trade");
    viewerCommandRef.current = command.command_id;
    setViewerPending(true);
    setError(null);
    try {
      const result = await api.commandRun(command.run_id, command);
      publishViewerState(result.viewer_state);
      await refreshMarketTracks(command.run_id);
      return result;
    } catch (cause) {
      await failClosedAndRefreshMarketTracks(command.run_id);
      setError(cause instanceof Error ? describeError(cause, cause.message) : t("replay.rt.paper"));
      throw cause;
    } finally {
      if (viewerCommandRef.current === command.command_id) {
        viewerCommandRef.current = null;
        setViewerPending(false);
      }
    }
  }, [api, buildCommand, failClosedAndRefreshMarketTracks, publishViewerState, refreshMarketTracks]);

  const previewOrder = useCallback(async (
    order: ReplayOrderRequest,
    positionIntent: "NET" | "OPEN",
    tradePlan: ReplayTradePlanDraft | null = null,
    signal?: AbortSignal,
  ): Promise<ReplayOrderPreview> => {
    const viewer = viewerRef.current;
    if (viewer === null || virtualTimeMs === null || sessionId === null) {
      throw new Error("replay.v3 viewer is not preview-ready");
    }
    return api.previewOrder(
      viewer.run_id,
      {
        protocol: "replay.v3",
        expected_revision: revision,
        expected_cursor: {
          virtual_time_ms: virtualTimeMs,
          source_sequence: sourceSequence,
          revision,
        },
        position_intent: positionIntent,
        order,
        trade_plan: tradePlan,
      },
      signal,
    );
  }, [api, sessionId, revision, virtualTimeMs, sourceSequence]);

  const orderCapacity = useCallback(async (
    context: ReplayOrderCapacityContext,
    positionIntent: "NET" | "OPEN",
    signal?: AbortSignal,
  ): Promise<ReplayOrderCapacity> => {
    const viewer = viewerRef.current;
    if (viewer === null || virtualTimeMs === null || sessionId === null) {
      throw new Error("replay.v3 viewer is not capacity-ready");
    }
    return api.orderCapacity(
      viewer.run_id,
      {
        protocol: "replay.v3",
        expected_revision: revision,
        expected_cursor: {
          virtual_time_ms: virtualTimeMs,
          source_sequence: sourceSequence,
          revision,
        },
        position_intent: positionIntent,
        context,
      },
      signal,
    );
  }, [api, sessionId, revision, virtualTimeMs, sourceSequence]);

  const resyncHistoricalBook = useCallback(async (): Promise<void> => {
    const runId = viewerRef.current?.run_id;
    if (runId === undefined) throw new Error("ViewerState is unavailable");
    if (controlRef.current !== null) throw new Error("another replay.v3 control is pending");
    setViewerPending(true);
    setError(null);
    try {
      await api.resyncHistoricalBook(runId);
      await refreshMarketTracks(runId);
    } catch (cause) {
      await failClosedAndRefreshMarketTracks(runId);
      setError(cause instanceof Error ? describeError(cause, cause.message) : t("replay.rt.bookResync"));
      throw cause;
    } finally {
      setViewerPending(false);
    }
  }, [api, failClosedAndRefreshMarketTracks, refreshMarketTracks]);

  const auditAccount = useCallback(async (): Promise<ReplayAccountAuditResponse> => {
    const runId = viewerRef.current?.run_id;
    if (runId === undefined) throw new Error("ViewerState is unavailable");
    if (controlRef.current !== null) throw new Error("another replay.v3 control is pending");
    setViewerPending(true);
    setError(null);
    try {
      const audit = await api.auditAccount(runId);
      await refreshMarketTracks(runId);
      return audit;
    } catch (cause) {
      await failClosedAndRefreshMarketTracks(runId);
      setError(cause instanceof Error ? describeError(cause, cause.message) : t("replay.rt.audit"));
      throw cause;
    } finally {
      setViewerPending(false);
    }
  }, [api, failClosedAndRefreshMarketTracks, refreshMarketTracks]);

  const preparePeriodSummaries = useCallback(async (): Promise<void> => {
    const runId = viewerRef.current?.run_id;
    if (runId === undefined) throw new Error("ViewerState is unavailable");
    if (controlRef.current !== null || summaryPreparing) {
      throw new Error("another replay operation is pending");
    }
    setSummaryPreparing(true);
    setSummaryError(null);
    try {
      const prepared = await api.preparePeriodSummariesRun(runId);
      setPeriodSummary({
        protocol: prepared.protocol,
        run_id: prepared.run_id,
        enabled: prepared.enabled,
        status: prepared.status,
      });
    } catch (cause) {
      setSummaryError(cause instanceof Error ? describeError(cause, cause.message) : t("replay.rt.summaryPrep"));
      throw cause;
    } finally {
      setSummaryPreparing(false);
    }
  }, [api, summaryPreparing]);

  const actions = useMemo(() => ({
    setDisplayInterval, submitControl, cancelAdvance, selectTrack, setSubscriptionTier,
    addAndSelectTrack, addTrack, submitTrade, previewOrder, orderCapacity, auditAccount,
    resyncHistoricalBook, preparePeriodSummaries,
    reload: () => { setReloadRevision((value) => value + 1); void tapeViewerRef.current?.restoreLatest(); },
    restoreLatestProjection: () => tapeViewerRef.current?.restoreLatest() ?? Promise.resolve(false),
  }), [setDisplayInterval, submitControl, cancelAdvance, selectTrack, setSubscriptionTier,
    addAndSelectTrack, addTrack, submitTrade, previewOrder, orderCapacity, auditAccount,
    resyncHistoricalBook, preparePeriodSummaries]);
  return {
    viewerState,
    marketTracks,
    seriesStore,
    historyBootstrapBeforeMs: historyBootstrap?.store === seriesStore
      && historyBootstrap.dataEpoch === dataEpoch ? historyBootstrap.beforeMs : null,
    ...(requiresTapeProjection ? { tapeObservation: tapeStatus?.store === seriesStore ? tapeStatus.observation : null } : {}),
    loading: loading || (!controllerOnly && requiresTapeProjection && seriesStore.isEmpty() && (tapeStatus?.store !== seriesStore || tapeStatus.loading)),
    error,
    eventStopMessage,
    controlPending,
    viewerPending,
    marketPreparation,
    progress,
    periodSummary,
    summaryPreparing,
    summaryError,
    actions,
  };
}
