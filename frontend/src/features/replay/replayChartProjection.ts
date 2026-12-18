import { useCallback, useEffect, useMemo, useSyncExternalStore } from "react";
import { describeError } from "../../i18n/serverErrors.js";
import { ReplayDataManager, type ReplaySequenceLease } from "./replayDataManager.js";
import { useReplayDataManager } from "./replayDataContext.js";
import { defaultReplayV2Api } from "./replayV2Api.js";
import {
  buildReplayViewerSeriesKey,
  rebuildReplayViewerSeries,
  replaceReplayViewerSeriesFromServer,
  replayUsesAuthoritativeSourceBucketProjection,
} from "./replayViewerProjection.js";
import type { ReplayRuntime, ReplayRuntimeLifecycle } from "./useReplayRuntime.js";
import { ReplayTapeViewer, type ReplayTapeViewerObservation } from "./replayTapeViewer.js";
import { replaySeriesContinuesBeforeMs } from "./replaySeriesProjection.js";

interface ProjectionState {
  readonly loading: boolean;
  readonly error: string | null;
  readonly boundaryMs: number | null;
  readonly historyBootstrapBeforeMs?: number | null;
  readonly tapeObservation?: ReplayTapeViewerObservation | null;
}

/** A cell owns its paged window; an old response can never replace a new dataset. */
export class ReplayChartProjection {
  readonly seriesStore;
  private readonly data: ReplaySequenceLease;
  private releaseData: (() => void) | null = null;
  private state: ProjectionState = { loading: true, error: null, boundaryMs: null };
  private listeners = new Set<() => void>();
  private unsubscribe: (() => void) | null = null;
  private request: AbortController | null = null;
  private requestKey: string | null = null;
  private authorityKey: string | null = null;
  private generation: number | null = null;
  private runRevealed = false;
  private projectionRevealed = false;
  private completedKey: string | null = null;
  private timer: ReturnType<typeof setTimeout> | null = null;
  private leases = 0;
  private tape: ReplayTapeViewer | null = null;
  private historyResets = 0;
  private advancePending = false;

  constructor(
    private readonly lifecycle: ReplayRuntimeLifecycle,
    private readonly trackId: string,
    private readonly interval: string,
    private readonly api: Pick<typeof defaultReplayV2Api, "displayProjectionBySession"> = defaultReplayV2Api,
    private readonly fetcher?: typeof fetch,
    dataManager: ReplayDataManager = new ReplayDataManager(),
    private readonly runId = "standalone",
  ) {
    this.data = dataManager.createSequence();
    this.seriesStore = this.data.store;
    // A period change renders the new, initially empty store before retain()
    // starts its fetch. Publish its real identity immediately so the chart
    // transfer never binds to an intermediate "uninitialized" dataset.
    this.seriesStore.seriesKey = buildReplayViewerSeriesKey(lifecycle.store.seriesStore, interval);
  }

  getSnapshot = () => this.state;
  subscribe = (listener: () => void) => {
    this.listeners.add(listener);
    return () => { this.listeners.delete(listener); };
  };
  private publish(next: ProjectionState) {
    if (this.state.loading === next.loading && this.state.error === next.error
      && this.state.boundaryMs === next.boundaryMs
      && this.state.tapeObservation === next.tapeObservation
      && this.state.historyBootstrapBeforeMs === next.historyBootstrapBeforeMs) return;
    this.state = next;
    this.listeners.forEach((listener) => listener());
  }

  retain = () => {
    if (this.leases++ === 0) {
      this.releaseData = this.data.retain();
      this.unsubscribe = this.lifecycle.subscribe(this.schedule);
      this.refresh();
    }
    let released = false;
    return () => {
      if (released) return;
      released = true;
      if (--this.leases !== 0) return;
      this.unsubscribe?.();
      this.unsubscribe = null;
      if (this.timer !== null) clearTimeout(this.timer);
      this.timer = null;
      this.request?.abort();
      this.request = null;
      this.tape?.dispose();
      this.tape = null;
      this.releaseData?.();
      this.releaseData = null;
    };
  };

  private schedule = () => {
    if (this.timer !== null) return;
    this.timer = setTimeout(() => { this.timer = null; this.refresh(); }, 0);
  };

  private refresh = () => {
    if (this.leases === 0 || !this.data.active) return;
    const { store } = this.lifecycle.getSnapshot();
    const config = store.sessionConfig;
    const boundary = store.virtualTimeMs;
    const epoch = store.dataEpoch;
    const sessionId = store.sessionId;
    const sourceBucketProjection = !!config
      && replayUsesAuthoritativeSourceBucketProjection(config.source_kind, config.base_interval, this.interval);
    const revealed = sourceBucketProjection && (this.runRevealed || store.revealed === true);
    const authorityKey = JSON.stringify([sessionId, epoch, this.lifecycle.store.seriesStore.seriesKey]);
    const generationChanged = this.generation !== store.generation;
    const rewound = boundary !== null && this.state.boundaryMs !== null && boundary < this.state.boundaryMs;
    // A transport generation fences requests, not the already admitted BAR
    // history. Dropping that history races the hook's paging cursor reset and
    // can leave a resumed coarse chart permanently at its tiny execution tail.
    const preserveWindow = config?.source_kind === "bar" && store.hasAuthoritativeSnapshot === true
      && this.authorityKey === authorityKey && !rewound;
    if (sessionId !== null && epoch !== null) this.data.bind({ runId: this.runId,
      trackId: this.trackId, sessionId, dataEpoch: epoch, generation: store.generation, interval: this.interval }, { preserveWindow });
    if (this.authorityKey !== authorityKey || generationChanged || rewound || this.projectionRevealed !== revealed) {
      this.authorityKey = authorityKey;
      this.generation = store.generation;
      this.projectionRevealed = revealed;
      this.request?.abort();
      this.request = null;
      this.tape?.dispose();
      this.tape = null;
      this.completedKey = null;
      if (!preserveWindow) {
        this.seriesStore.clear({ source: "replay-cell-authority-change" });
        this.publish({ loading: true, error: null, boundaryMs: null,
          ...(config?.source_kind === "agg_trade" ? { tapeObservation: null } : {}) });
      }
    }
    // Multi-chart cells own the production display path. The run-level viewer
    // only controls the account and must not supply a cell's sampled boundary.
    if (config?.source_kind === "agg_trade") {
      if (sessionId === null || epoch === null) return;
      if (this.tape === null) this.tape = new ReplayTapeViewer({
        sessionId, trackId: this.trackId, dataEpoch: epoch,
        identity: { exchange: config.exchange, market_type: config.market_type, symbol: config.symbol,
          source_kind: "AGG_TRADE", base_interval: config.base_interval, display_interval: this.interval },
        source: this.lifecycle.store.seriesStore, target: this.seriesStore,
        authority: () => {
          const current = this.lifecycle.store.getAuthoritySnapshot();
          return current.sessionId === sessionId && current.hasAuthoritativeSnapshot && current.virtualTimeMs !== null
            ? { generation: current.generation, sourceSequence: current.sourceSequence, virtualTimeMs: current.virtualTimeMs } : null;
        },
        observation: tapeObservation => this.publish({ ...this.state, tapeObservation,
          boundaryMs: tapeObservation?.virtualTimeMs ?? null }),
        loading: loading => this.publish({ ...this.state, loading: loading && this.seriesStore.isEmpty() }),
        error: error => this.publish({ ...this.state, error: error ? describeError(error, error.message) : null }),
        request: this.data.request.bind(this.data),
        ...(this.fetcher ? { fetcher: this.fetcher } : {}),
      });
      this.tape.hold(this.advancePending);
      this.tape.update();
      return;
    }
    if (!config || boundary === null || epoch === null || sessionId === null) return;
    const source = this.lifecycle.store.seriesStore;
    const sourceVersion = source.version;
    const key = JSON.stringify([sessionId, epoch, store.generation, boundary, sourceVersion]);
    if (this.completedKey === key) return;
    // A paged-back chart owns its historical window until the user returns to
    // the right edge. Advancing the clock must not replace it with the tail.
    if (this.seriesStore.rightTruncated && !this.seriesStore.isEmpty()) {
      this.completedKey = key;
      this.publish({ loading: false, error: null, boundaryMs: boundary });
      return;
    }
    if (!sourceBucketProjection) {
      // The execution series started over after a gap it could not bridge.
      // This chart's history rows belong to the old window; history pages
      // the new one back from the tail. Several closed-bar tail snapshots
      // can also land between two refreshes, each continuing the series but
      // together starting it after this chart's newest row.
      const resets = this.lifecycle.store.historyResets;
      const newest = this.seriesStore.last();
      const first = source.first();
      const skipped = store.historyTargetBars > 0 && newest !== null && first !== null
        && Number(first.time) * 1_000 > replaySeriesContinuesBeforeMs(newest);
      const restarted = !this.seriesStore.isEmpty() && (resets !== this.historyResets || skipped);
      try {
        rebuildReplayViewerSeries(this.seriesStore, source, config.base_interval, this.interval,
          { preserveContextHistory: !restarted && !this.seriesStore.isEmpty(), publicTimeMs: boundary,
            historyReset: restarted });
        this.historyResets = resets;
        this.completedKey = key;
        this.publish({ loading: false, error: null, boundaryMs: boundary });
      } catch (error) {
        this.seriesStore.clear({ source: "replay-cell-projection-error" });
        this.publish({ loading: false, error: describeError(error, String(error)), boundaryMs: null });
      }
      return;
    }
    // A paused step needs its own projection immediately. During continuous
    // playback let each bounded read finish instead of starving the chart.
    if (this.request !== null) {
      if (store.state !== "PAUSED" || this.requestKey === key) return;
      this.request.abort();
    }
    this.requestKey = key;
    const request = new AbortController();
    this.request = request;
    this.publish({ ...this.state, loading: this.state.boundaryMs === null || store.state === "PAUSED" });
    const superseded = () => {
      const latest = this.lifecycle.getSnapshot().store;
      return latest.virtualTimeMs !== boundary || source.version !== sourceVersion;
    };
    void this.data.request(async signal => {
      for (let attempt = 0; ; attempt++) {
        signal.throwIfAborted();
        try {
          return await this.api.displayProjectionBySession(sessionId, {
            trackId: this.trackId, displayInterval: this.interval,
            revealedBoundaryMs: boundary, dataEpoch: epoch,
          }, signal);
        } catch (cause) {
          // The stream can publish a paused step just before the durable
          // history cursor catches up. No subsequent tick is guaranteed.
          if (attempt >= 3 || store.state !== "PAUSED" || superseded()
            || !(cause instanceof Error && "code" in cause && cause.code === "HISTORY_BOUNDARY_AHEAD")) throw cause;
          await new Promise(resolve => setTimeout(resolve, 50 * (2 ** attempt)));
        }
      }
    }, request.signal).then((response) => {
      if (request.signal.aborted || this.request !== request) return;
      const current = this.lifecycle.getSnapshot().store;
      if (current.dataEpoch !== epoch || current.generation !== store.generation
        || current.sessionId !== sessionId) return;
      if (current.state === "PAUSED" && superseded()) return;
      if (response.session_id !== sessionId || response.track_id !== this.trackId
        || response.data_epoch !== epoch || response.display_interval !== this.interval
        || response.revealed_boundary_ms !== boundary
        || response.identity.symbol !== config.symbol
        || response.identity.exchange !== config.exchange
        || response.identity.market_type !== config.market_type) {
        throw new Error("Replay chart projection identity mismatch");
      }
      replaceReplayViewerSeriesFromServer(this.seriesStore, source, this.interval, response.bars, boundary);
      this.completedKey = key;
      this.publish({ loading: false, error: null, boundaryMs: boundary,
        historyBootstrapBeforeMs: response.history_before_ms ?? null });
    }).catch((error: unknown) => {
      if (request.signal.aborted || !this.data.active || superseded()) return;
      this.seriesStore.clear({ source: "replay-cell-projection-error" });
      this.publish({ loading: false, error: describeError(error, String(error)), boundaryMs: null });
    }).finally(() => {
      if (this.request !== request) return;
      this.request = null;
      // A step may have consumed the scheduled refresh while the old read
      // was pending. Its failure must not strand the newer cursor.
      if (this.leases > 0 && superseded()) this.schedule();
    });
  };

  /** A running cursor command (fast-forward, step) slows tape progress loads. */
  setAdvancePending = (pending: boolean) => {
    this.advancePending = pending;
    this.tape?.hold(pending);
  };

  setRunRevealed = (revealed: boolean) => {
    this.runRevealed = revealed;
    this.refresh();
  };

  retry = () => {
    if (this.tape !== null) { void this.tape.restoreLatest(); return; }
    this.completedKey = null;
    this.refresh();
  };

  restoreLatest = () => this.tape?.restoreLatest() ?? Promise.resolve(false);
}

export function useReplayChartProjection(runtime: ReplayRuntime, trackId: string, interval: string, runId = "standalone",
  runRevealed = false, advancePending = false) {
  const dataManager = useReplayDataManager();
  // Only the source connection is pooled. Sharing a mutable paged SeriesWindowStore
  // would let one chart scrolling into history replace another chart's live edge.
  const projection = useMemo(() => new ReplayChartProjection(runtime.lifecycle, trackId, interval,
    undefined, undefined, dataManager?.replay, runId), [runtime.lifecycle, trackId, interval, dataManager, runId]);
  useEffect(() => { projection.setRunRevealed(runRevealed); }, [projection, runRevealed]);
  useEffect(() => { projection.setAdvancePending(advancePending); }, [projection, advancePending]);
  useEffect(() => projection.retain(), [projection]);
  const state = useSyncExternalStore(projection.subscribe, projection.getSnapshot, projection.getSnapshot);
  const subscribeSeries = useCallback((notify: () => void) => {
    const release = projection.seriesStore.subscribe(notify);
    return () => { release(); };
  }, [projection]);
  const seriesVersion = useCallback(() => projection.seriesStore.version, [projection]);
  useSyncExternalStore(subscribeSeries, seriesVersion, seriesVersion);
  return { ...state,
    ...(runtime.store.sessionConfig?.source_kind === "agg_trade" ? { tapeObservation: state.tapeObservation ?? null } : {}),
    seriesStore: projection.seriesStore, retry: projection.retry, restoreLatest: projection.restoreLatest };
}
