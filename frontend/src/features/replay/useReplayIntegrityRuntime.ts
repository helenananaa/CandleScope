import { useReplayOperations } from "./useReplayOperations.js";
import { describeError } from "../../i18n/serverErrors.js";
import { useCallback, useEffect, useRef, useState } from "react";
import { t } from "../../i18n/index.js";

import {
  SemanticViewActionSampler,
  type ReplayCurrentDrawingDocumentResponse,
  type ReplayEquityResponse,
  type ReplayIntegrityResponse,
  type ReplayReviewBudget,
  type ReplayReviewControlResponse,
  type ReplayReviewForkResponse,
  type ReplayReviewResponse,
  type ReplayRunRulesResponse,
  type ReplayTrainingReportResponse,
  type SemanticViewAction,
} from "./replayIntegrityModel.js";
import { ReplayRefreshGate } from "./replayRefreshGate.js";
import { replayEffectiveTrainingState } from "./replayUiModel.js";
import type {
  ReplayV2Command,
  ReplayV2CommandResult,
  ReplayV2CommandType,
  ReplayV2Json,
} from "./replayV2Types.js";
import type { ReplayRuntime } from "./useReplayRuntime.js";
import type { ReplayViewerRuntime } from "./useReplayViewerRuntime.js";
import { seedForkReplayChartWorkspace, type ReplayWorkspaceSeed } from "./replayChartWorkspaceRepository.js";

export type ReplayIntegrityOperation =
  | "refresh"
  | "policy"
  | "drawing"
  | "marker"
  | "review"
  | "review-control"
  | "fork"
  | null;

export interface ReplayIntegrityRuntime {
  readonly runId: string | null;
  readonly integrity: ReplayIntegrityResponse | null;
  readonly rules: ReplayRunRulesResponse | null;
  readonly equity: ReplayEquityResponse | null;
  readonly report: ReplayTrainingReportResponse | null;
  readonly currentDrawing: ReplayCurrentDrawingDocumentResponse | null;
  readonly drawingLoaded: boolean;
  readonly review: ReplayReviewResponse | null;
  readonly forked: ReplayReviewForkResponse | null;
  readonly budget: ReplayReviewBudget | null;
  readonly operation: ReplayIntegrityOperation;
  readonly error: string | null;
  readonly actions: {
    refresh(): Promise<void>;
    deposit(amount: string, reason: string): Promise<ReplayV2CommandResult>;
    withdraw(amount: string, reason: string): Promise<ReplayV2CommandResult>;
    revealTime(reason: string): Promise<ReplayV2CommandResult>;
    changeFeePolicy(
      makerFeeBps: string,
      takerFeeBps: string,
      reason: string,
    ): Promise<ReplayV2CommandResult>;
    changeLeverageCap(maxLeverage: string, reason: string): Promise<ReplayV2CommandResult>;
    changeFundingPolicy(
      fundingMode: "OFF" | "SANDBOX_FIXED",
      fixedFundingRate: string | null,
      fundingIntervalMs: number | null,
      reason: string,
    ): Promise<ReplayV2CommandResult>;
    recordDrawing(
      document: Readonly<Record<string, unknown>>,
      documentHash: `sha256:${string}`,
      entityCount: number,
    ): Promise<void>;
    addMarker(text: string): Promise<void>;
    offerViewAction(
      eventType: string,
      semanticKey: string,
      value: Readonly<Record<string, ReplayV2Json>>,
    ): void;
    startReview(eventId?: string | null): Promise<ReplayReviewResponse>;
    controlReview(
      action: "JUMP" | "PREVIOUS" | "NEXT" | "PLAY" | "PAUSE",
      options?: {
        readonly eventId?: string | null;
        readonly playbackRate?: "0.25" | "0.5" | "1" | "2" | "4" | "8" | null;
      },
    ): Promise<ReplayReviewControlResponse>;
    closeReview(): void;
    forkReview(eventId: string): Promise<ReplayReviewForkResponse>;
  };
}

function commandId(prefix: string): string {
  const random = typeof globalThis.crypto?.randomUUID === "function"
    ? globalThis.crypto.randomUUID()
    : `${Date.now()}-${Math.random().toString(16).slice(2)}`;
  return `${prefix}-${random}`.slice(0, 128);
}

function replayRunId(viewer: ReplayViewerRuntime): string | null {
  return viewer.viewerState?.run_id ?? viewer.marketTracks?.run_id ?? null;
}

export function useReplayIntegrityRuntime(
  runtime: ReplayRuntime,
  viewer: ReplayViewerRuntime,
  equityVisible = true,
  enabled = true,
  forkWorkspace?: () => ReplayWorkspaceSeed,
): ReplayIntegrityRuntime {
  const { api } = useReplayOperations(replayRunId(viewer), "review");
  const forkWorkspaceRef = useRef(forkWorkspace);
  forkWorkspaceRef.current = forkWorkspace;
  const pendingFork = useRef<{ parent: string; event: string; response: ReplayReviewForkResponse; seed: ReplayWorkspaceSeed | undefined } | null>(null);
  const [integrity, setIntegrity] = useState<ReplayIntegrityResponse | null>(null);
  const [rules, setRules] = useState<ReplayRunRulesResponse | null>(null);
  const [equity, setEquity] = useState<ReplayEquityResponse | null>(null);
  const [report, setReport] = useState<ReplayTrainingReportResponse | null>(null);
  const [currentDrawing, setCurrentDrawing] = useState<ReplayCurrentDrawingDocumentResponse | null>(null);
  const [drawingLoaded, setDrawingLoaded] = useState(false);
  const [review, setReview] = useState<ReplayReviewResponse | null>(null);
  const [forked, setForked] = useState<ReplayReviewForkResponse | null>(null);
  const [budget, setBudget] = useState<ReplayReviewBudget | null>(null);
  const [operation, setOperation] = useState<ReplayIntegrityOperation>(null);
  const [error, setError] = useState<string | null>(null);
  const sampler = useRef(new SemanticViewActionSampler());
  const viewTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const viewWork = useRef(Promise.resolve());
  const viewActionsPaused = useRef(false);
  const generation = useRef(0);
  const refreshGate = useRef(new ReplayRefreshGate());
  const equityRefreshGate = useRef(new ReplayRefreshGate());
  const reportRefreshGate = useRef(new ReplayRefreshGate());
  const loadedRunRef = useRef<string | null>(null);
  const pendingPolicy = useRef(false);
  const pendingReviewOpen = useRef(false);
  const pendingReviewControl = useRef(false);
  const reviewGeneration = useRef(0);
  const resetReview = useCallback(() => {
    reviewGeneration.current += 1;
    pendingReviewControl.current = false;
    pendingReviewOpen.current = false;
    setOperation(current => current === "review" || current === "review-control" ? null : current);
  }, []);
  const runtimeRef = useRef(runtime);
  const viewerRef = useRef(viewer);
  runtimeRef.current = runtime;
  viewerRef.current = viewer;
  const runId = enabled ? replayRunId(viewer) : null;
  const globalClock = viewer.marketTracks?.global_clock ?? null;
  const effectiveState = replayEffectiveTrainingState(
    globalClock?.state,
    runtime.store.state,
    runtime.store.controllerClientId,
  );
  const clockIsAdvancing = effectiveState === "PLAYING"
    || effectiveState === "ADVANCING"
    // Explicit advance commands leave the playback clock PAUSED between
    // committed source cohorts. Do not re-query the whole equity history on
    // each intermediate revision while that command is still in flight.
    || viewer.controlPending?.type === "advance"
    || runtime.pendingCommand !== null;
  // Auto-follow updates the visible range on every print. A viewport
  // sample is cursor-bound, so coalesce it until the selected actor has
  // settled and the user can issue controls against that same revision.
  const viewWritable = runId !== null && effectiveState === "PAUSED" && !clockIsAdvancing
    && runtime.store.connectionState === "connected" && !viewer.viewerPending
    && viewer.controlPending === null;
  const viewWritableRef = useRef(viewWritable);
  viewWritableRef.current = viewWritable;

  const refreshReport = useCallback(async (): Promise<void> => {
    const currentRunId = replayRunId(viewerRef.current);
    if (currentRunId === null) return;
    return reportRefreshGate.current.run(currentRunId, async () => {
      const requestGeneration = generation.current;
      try {
        const nextReport = await api.reportRun(currentRunId);
        if (requestGeneration !== generation.current
          || replayRunId(viewerRef.current) !== currentRunId) return;
        setReport(nextReport);
        setError(null);
      } catch (cause) {
        if (requestGeneration !== generation.current) return;
        setError(cause instanceof Error ? describeError(cause, cause.message) : t("replay.rt.integrityLoad"));
      }
    });
  }, [api]);

  const refresh = useCallback(async (): Promise<void> => {
    const currentRunId = replayRunId(viewerRef.current);
    if (currentRunId === null) return;
    return refreshGate.current.run(currentRunId, async () => {
      const requestGeneration = generation.current;
      // A manual refresh after the run ended must also update the report.
      // It has a separate retry gate and must not hold up the other evidence.
      if (replayEffectiveTrainingState(viewerRef.current.marketTracks?.global_clock?.state,
        runtimeRef.current.store.state, runtimeRef.current.store.controllerClientId) === "ENDED") {
        void refreshReport();
      }
      setOperation((current) => current ?? "refresh");
      try {
        const [
          nextIntegrity,
          nextRules,
          nextEquity,
          nextDrawing,
        ] = await Promise.all([
          api.integrityRun(currentRunId),
          api.rulesRun(currentRunId),
          api.equityRun(currentRunId, "AUTO", 1_000),
          api.currentDrawingRun(currentRunId),
        ]);
        if (requestGeneration !== generation.current
          || replayRunId(viewerRef.current) !== currentRunId) return;
        setIntegrity(nextIntegrity);
        setRules(nextRules);
        setEquity(nextEquity);
        setCurrentDrawing((current) => (
          current?.run_id === nextDrawing.run_id
          && current.document_hash === nextDrawing.document_hash
          && current.revision === nextDrawing.revision
            ? current
            : nextDrawing
        ));
        setDrawingLoaded(true);
        setBudget(nextDrawing.budget);
        loadedRunRef.current = currentRunId;
        setError(null);
      } catch (cause) {
        if (requestGeneration !== generation.current) return;
        setError(cause instanceof Error ? describeError(cause, cause.message) : t("replay.rt.integrityLoad"));
      } finally {
        if (requestGeneration === generation.current) {
          setOperation((current) => current === "refresh" ? null : current);
        }
      }
    });
  }, [api, refreshReport]);

  const refreshEquity = useCallback(async (): Promise<void> => {
    const currentRunId = replayRunId(viewerRef.current);
    if (currentRunId === null) return;
    return equityRefreshGate.current.run(currentRunId, async () => {
      const requestGeneration = generation.current;
      try {
        const nextEquity = await api.equityRun(
          currentRunId,
          "AUTO",
          1_000,
        );
        if (requestGeneration !== generation.current
          || replayRunId(viewerRef.current) !== currentRunId) return;
        setEquity(nextEquity);
        setError(null);
      } catch (cause) {
        if (requestGeneration !== generation.current) return;
        setError(cause instanceof Error ? describeError(cause, cause.message) : t("replay.rt.integrityLoad"));
      }
    });
  }, [api]);

  const discardPendingViewActions = useCallback(() => {
    if (viewTimer.current !== null) clearTimeout(viewTimer.current);
    viewTimer.current = null;
    sampler.current.flush();
  }, []);

  useEffect(() => {
    generation.current += 1;
    resetReview();
    discardPendingViewActions();
    viewActionsPaused.current = false;
    setIntegrity(null);
    setRules(null);
    setEquity(null);
    setReport(null);
    setCurrentDrawing(null);
    setDrawingLoaded(false);
    setReview(null);
    setForked(null);
    setBudget(null);
    setError(null);
    loadedRunRef.current = null;
    if (runId !== null) void refresh();
  }, [discardPendingViewActions, refresh, resetReview, runId]);

  useEffect(() => {
    if (
      runId === null
      || clockIsAdvancing
      || !equityVisible
      || loadedRunRef.current !== runId
    ) return;
    // The clock also changes on a settled step. Leave rules, drawings and
    // the full report alone while refreshing the visible drawer.
    const abort = new AbortController();
    const timer = setTimeout(() => {
      void refreshEquity();
      void api.integrityRun(runId, abort.signal).then(next => {
        if (!abort.signal.aborted && next.run_id === runId) {
          setIntegrity(current => current?.run_id === runId
            && current.effective_time_disclosure_policy === next.effective_time_disclosure_policy
            ? { ...current, public_time: next.public_time } : current);
        }
      }).catch((cause: unknown) => {
        if (!abort.signal.aborted) setError(cause instanceof Error
          ? describeError(cause, cause.message) : t("replay.rt.integrityLoad"));
      });
    }, 50);
    return () => { clearTimeout(timer); abort.abort(); };
  }, [
    api,
    clockIsAdvancing,
    equityVisible,
    effectiveState,
    globalClock?.generation,
    globalClock?.tick,
    refreshEquity,
    runId,
    runtime.store.sessionId,
    runtime.store.virtualTimeMs,
    runtime.store.revision,
  ]);

  useEffect(() => {
    if (runId === null || effectiveState !== "ENDED" || report !== null) return;
    // The terminal adapter snapshot and immutable v2 report commit are
    // separate projections of one command. Retry while the report is absent;
    // a transient read cannot strand an already-ended training page forever.
    void refreshReport();
    const timer = setInterval(() => { void refreshReport(); }, 1_000);
    return () => clearInterval(timer);
  }, [effectiveState, refreshReport, report, runId]);

  const buildCommand = useCallback((
    type: ReplayV2CommandType,
    payload: Readonly<Record<string, ReplayV2Json>>,
    prefix: string,
  ): ReplayV2Command => {
    const currentRuntime = runtimeRef.current;
    const currentViewer = viewerRef.current.viewerState;
    const virtualTimeMs = currentRuntime.store.virtualTimeMs;
    if (currentViewer === null || virtualTimeMs === null) {
      throw new Error("replay.v3 integrity runtime is not command-ready");
    }
    return {
      protocol: "replay.v3",
      run_id: currentViewer.run_id,
      command_id: commandId(prefix),
      client_instance_id: currentRuntime.clientInstanceId,
      expected_revision: currentRuntime.store.revision,
      expected_cursor: {
        virtual_time_ms: virtualTimeMs,
        source_sequence: currentRuntime.store.sourceSequence,
        revision: currentRuntime.store.revision,
      },
      type,
      payload,
    };
  }, []);

  const submitPolicy = useCallback(async (
    type: Extract<ReplayV2CommandType,
      | "deposit"
      | "withdraw"
      | "reveal_time"
      | "change_fee_policy"
      | "change_leverage_cap"
      | "change_funding_policy"
    >,
    payload: Readonly<Record<string, ReplayV2Json>>,
  ): Promise<ReplayV2CommandResult> => {
    if (pendingPolicy.current) throw new Error("another integrity policy command is pending");
    const command = buildCommand(type, payload, "integrity");
    pendingPolicy.current = true;
    setOperation("policy");
    setError(null);
    try {
      const result = await api.commandRun(command.run_id, command);
      await refresh();
      return result;
    } catch (cause) {
      setError(cause instanceof Error ? describeError(cause, cause.message) : t("replay.rt.integrityCmd"));
      throw cause;
    } finally {
      pendingPolicy.current = false;
      setOperation((current) => current === "policy" ? null : current);
    }
  }, [api, buildCommand, refresh]);

  const flushViewActions = useCallback(async (
    actions: readonly SemanticViewAction[],
    runGeneration: number,
  ) => {
    for (const action of actions) {
      if (viewActionsPaused.current || !viewWritableRef.current || generation.current !== runGeneration) break;
      try {
        const command = buildCommand("record_view_action", {
          event_type: action.event_type,
          semantic_key: action.semantic_key,
          value: action.value,
        }, "view");
        await api.commandRun(command.run_id, command);
      } catch {
        // View telemetry is outside the domain hash. A cursor race drops this
        // sample instead of interfering with replay controls.
      }
    }
  }, [api, buildCommand]);

  useEffect(() => () => {
    generation.current += 1;
    reviewGeneration.current += 1;
    discardPendingViewActions();
  }, [discardPendingViewActions]);

  const scheduleViewActions = useCallback(() => {
    if (viewTimer.current !== null || !viewWritableRef.current
        || viewActionsPaused.current || sampler.current.pendingCount === 0) return;
    const runGeneration = generation.current;
    viewTimer.current = setTimeout(() => {
      viewTimer.current = null;
      // A play/advance or Review can start while an older request drains.
      // Leave the latest range in the sampler until it is safe to send.
      viewWork.current = viewWork.current.then(() => {
        if (viewActionsPaused.current || generation.current !== runGeneration || !viewWritableRef.current) return;
        return flushViewActions(sampler.current.flush(), runGeneration);
      });
    }, 500);
  }, [flushViewActions]);

  useEffect(() => {
    // A range sampled on another market must never be saved at this cursor.
    return discardPendingViewActions;
  }, [discardPendingViewActions, runtime.store.sessionId, viewer.viewerState?.selected_track_id]);

  useEffect(() => {
    if (viewWritable) scheduleViewActions();
    else if (viewTimer.current !== null) {
      clearTimeout(viewTimer.current);
      viewTimer.current = null;
    }
  }, [scheduleViewActions, viewWritable]);

  const offerViewAction = useCallback((
    eventType: string,
    semanticKey: string,
    value: Readonly<Record<string, ReplayV2Json>>,
  ) => {
    if (viewActionsPaused.current) return;
    sampler.current.offer(eventType, semanticKey, value);
    scheduleViewActions();
  }, [scheduleViewActions]);

  const recordDrawing = useCallback(async (
    document: Readonly<Record<string, unknown>>,
    documentHash: `sha256:${string}`,
    entityCount: number,
  ): Promise<void> => {
    const currentRunId = replayRunId(viewerRef.current);
    if (currentRunId === null) throw new Error("replay.v3 run is unavailable");
    setOperation("drawing");
    setError(null);
    try {
      const response = await api.recordDrawingRun(currentRunId, {
        command_id: commandId("drawing"),
        document_hash: documentHash,
        document,
        entity_count: entityCount,
      });
      const hydrated = await api.currentDrawingRun(currentRunId);
      if (hydrated.document_hash !== response.document_hash
        || hydrated.revision !== response.revision) {
        throw new Error("drawing evidence hydration drifted after commit");
      }
      setCurrentDrawing((current) => (
        current?.run_id === hydrated.run_id
        && current.document_hash === hydrated.document_hash
        && current.revision === hydrated.revision
          ? current
          : hydrated
      ));
      setDrawingLoaded(true);
      setBudget(hydrated.budget);
    } catch (cause) {
      setError(cause instanceof Error ? describeError(cause, cause.message) : t("replay.rt.drawingCommit"));
      throw cause;
    } finally {
      setOperation((current) => current === "drawing" ? null : current);
    }
  }, [api]);

  const addMarker = useCallback(async (text: string): Promise<void> => {
    const currentRunId = replayRunId(viewerRef.current);
    if (currentRunId === null) throw new Error("replay.v3 run is unavailable");
    setOperation("marker");
    setError(null);
    try {
      const response = await api.recordMarkerRun(
        currentRunId,
        text,
        commandId("marker"),
      );
      setBudget(response.budget);
    } catch (cause) {
      setError(cause instanceof Error ? describeError(cause, cause.message) : t("replay.rt.reviewMark"));
      throw cause;
    } finally {
      setOperation((current) => current === "marker" ? null : current);
    }
  }, [api]);

  const startReview = useCallback(async (eventId: string | null = null): Promise<ReplayReviewResponse> => {
    const currentRunId = replayRunId(viewerRef.current);
    if (currentRunId === null) throw new Error("replay.v3 run is unavailable");
    if (pendingReviewOpen.current) throw new Error("another Review is opening");
    pendingReviewOpen.current = true;
    const wasPaused = viewActionsPaused.current;
    const opening = ++reviewGeneration.current;
    pendingReviewControl.current = false;
    viewActionsPaused.current = true;
    // A read-only projection must open after any already-submitted training
    // telemetry. Drop unsent samples and stop collecting during Review.
    discardPendingViewActions();
    setOperation("review");
    setError(null);
    try {
      await viewWork.current;
      if (reviewGeneration.current !== opening) throw new DOMException("Review closed", "AbortError");
      const response = await api.reviewRun(currentRunId, eventId);
      if (reviewGeneration.current !== opening) throw new DOMException("Review closed", "AbortError");
      setReview(response);
      setRules(response.projection.rules);
      setBudget(response.budget);
      return response;
    } catch (cause) {
      if (reviewGeneration.current === opening) {
        viewActionsPaused.current = wasPaused;
        setError(cause instanceof Error ? describeError(cause, cause.message) : t("replay.rt.reviewLoad"));
      }
      throw cause;
    } finally {
      if (reviewGeneration.current === opening) {
        pendingReviewOpen.current = false;
        setOperation(current => current === "review" ? null : current);
      }
    }
  }, [api, discardPendingViewActions]);

  const controlReview = useCallback(async (
    action: "JUMP" | "PREVIOUS" | "NEXT" | "PLAY" | "PAUSE",
    options: {
      readonly eventId?: string | null;
      readonly playbackRate?: "0.25" | "0.5" | "1" | "2" | "4" | "8" | null;
    } = {},
  ): Promise<ReplayReviewControlResponse> => {
    const current = review;
    const currentRunId = replayRunId(viewerRef.current);
    if (currentRunId === null || current === null) {
      throw new Error("ReviewMode is not active");
    }
    if (pendingReviewControl.current) throw new Error("another Review control is pending");
    const controlling = reviewGeneration.current;
    pendingReviewControl.current = true;
    setOperation("review-control");
    setError(null);
    try {
      const response = await api.controlReviewRun(
        currentRunId,
        current.review_id,
        {
          action,
          event_id: options.eventId ?? null,
          expected_cursor_revision: current.cursor_revision,
          playback_rate: options.playbackRate ?? null,
        },
      );
      if (reviewGeneration.current !== controlling) throw new DOMException("Review closed", "AbortError");
      if (response.review_id !== current.review_id
        || response.original_state_hash !== current.original_state_hash) {
        throw new Error("Review cursor response drifted from its immutable session");
      }
      setReview({
        ...current,
        selected_event_id: response.selected_event_id,
        selected_timeline_sequence: response.selected_timeline_sequence,
        selected_state_hash: response.selected_state_hash,
        cursor_revision: response.cursor_revision,
        playback_state: response.playback_state,
        playback_rate: response.playback_rate,
        projection: response.projection,
        drawing_document: response.drawing_document,
        immutability_proof: response.immutability_proof,
        budget: response.budget,
      });
      setRules(response.projection.rules);
      setBudget(response.budget);
      return response;
    } catch (cause) {
      if (reviewGeneration.current === controlling) {
        setError(cause instanceof Error ? describeError(cause, cause.message) : t("replay.rt.reviewCursor"));
      }
      throw cause;
    } finally {
      if (reviewGeneration.current === controlling) {
        pendingReviewControl.current = false;
        setOperation(current => current === "review-control" ? null : current);
      }
    }
  }, [api, review]);

  useEffect(() => {
    if (review?.playback_state !== "PLAYING") return;
    const rate = Number(review.playback_rate);
    const timer = setTimeout(() => {
      void controlReview("NEXT").catch(() => undefined);
    }, Math.max(60, Math.round(1_000 / rate)));
    return () => clearTimeout(timer);
  }, [
    controlReview,
    review?.cursor_revision,
    review?.playback_rate,
    review?.playback_state,
    review?.selected_timeline_sequence,
  ]);

  const closeReview = useCallback(() => {
    resetReview();
    viewActionsPaused.current = false;
    setReview(null);
    setForked(null);
    void refresh();
  }, [refresh, resetReview]);

  const forkReview = useCallback(async (eventId: string): Promise<ReplayReviewForkResponse> => {
    const currentRunId = replayRunId(viewerRef.current);
    if (currentRunId === null) throw new Error("replay.v3 run is unavailable");
    setOperation("fork");
    setError(null);
    try {
      const previous = pendingFork.current;
      // Capture before the request; layout edits while awaiting it cannot
      // change this fork. Retrying a failed local save reuses the created run.
      const seed = previous?.parent === currentRunId && previous.event === eventId
        ? previous.seed : forkWorkspaceRef.current?.();
      const response = previous?.parent === currentRunId && previous.event === eventId
        ? previous.response : await api.forkRun(currentRunId, eventId);
      pendingFork.current = { parent: currentRunId, event: eventId, response, seed };
      if (seed) {
        const tracks = await api.tracksRun(response.run.run_id);
        if (!seedForkReplayChartWorkspace(response.run.run_id, seed, tracks)) throw new Error("Replay workspace save failed");
      }
      setForked(response);
      pendingFork.current = null;
      return response;
    } catch (cause) {
      setError(cause instanceof Error ? describeError(cause, cause.message) : t("replay.rt.reviewFork"));
      throw cause;
    } finally {
      setOperation((current) => current === "fork" ? null : current);
    }
  }, [api]);

  return {
    runId,
    integrity,
    rules,
    equity,
    report,
    currentDrawing,
    drawingLoaded,
    review,
    forked,
    budget,
    operation,
    error,
    actions: {
      refresh,
      deposit: (amount, reason) => submitPolicy("deposit", { amount, reason }),
      withdraw: (amount, reason) => submitPolicy("withdraw", { amount, reason }),
      revealTime: (reason) => submitPolicy("reveal_time", { reason }),
      changeFeePolicy: (makerFeeBps, takerFeeBps, reason) => (
        submitPolicy("change_fee_policy", {
          maker_fee_bps: makerFeeBps,
          taker_fee_bps: takerFeeBps,
          reason,
        })
      ),
      changeLeverageCap: (maxLeverage, reason) => (
        submitPolicy("change_leverage_cap", { max_leverage: maxLeverage, reason })
      ),
      changeFundingPolicy: (
        fundingMode,
        fixedFundingRate,
        fundingIntervalMs,
        reason,
      ) => submitPolicy("change_funding_policy", {
        funding_mode: fundingMode,
        fixed_funding_rate: fixedFundingRate,
        funding_interval_ms: fundingIntervalMs,
        reason,
      }),
      recordDrawing,
      addMarker,
      offerViewAction,
      startReview,
      controlReview,
      closeReview,
      forkReview,
    },
  };
}
