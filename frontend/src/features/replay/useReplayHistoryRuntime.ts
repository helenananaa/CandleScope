import { useReplayOperations } from "./useReplayOperations.js";
import { describeError } from "../../i18n/serverErrors.js";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { t } from "../../i18n/index.js";
import type { LoadMoreLeft } from "../market-data/useChartLoadMoreLeft.js";
import type { SurfaceViewportSnapshot } from "../chart-representation/chartRepresentationTypes.js";
import type { ReplayDigest } from "./replayTypes.js";
import {
  ReplayHistoryProtocolError,
  applyReplayHistoryPage,
  replayHistoryFirstPageBeforeMs,
  replayHistoryRevealRepairBeforeMs,
  replayHistoryStoreBeforeMs,
  replayHistoryViewportTransferNeedsLatestWindow,
  replayHistoryViewportTransferUnavailable,
  replayHistoryViewportBeforeMs,
} from "./replayHistoryProvider.js";
import { createReplayHistoryProvider } from "./replayTapeHistoryProvider.js";
import type {
  ReplayHistoryIdentity,
  ReplayHistoryPolicy,
} from "./replayHistoryProvider.js";
import type { ReplayRuntime } from "./useReplayRuntime.js";
import {
  rebuildReplayViewerSeries,
  replayUsesAuthoritativeSourceBucketProjection,
  replaceReplayViewerSeriesFromServer,
} from "./replayViewerProjection.js";
import type { ReplayViewerRuntime } from "./useReplayViewerRuntime.js";
import { replayHistoryNeedsWarmup } from "./replayHistoryWarmup.js";
import { ReplayHistoryLoadGate } from "./replayHistoryTransport.js";
import { recordPerfEvent } from "../../runtime/performance/perfMarks.js";
import { CANONICAL_HISTORY_REFRESH } from "./replayCanonicalIndicators.js";
import { TAPE_VIEWER_COMMIT } from "./replayTapeViewer.js";
import { seekReplayViewportTime } from "./replayViewportNavigation.js";
import type { ChartTimeSeekResult } from "../market-data/chartTimeNavigation.js";


export interface ReplayHistoryRuntime {
  readonly loading: boolean;
  readonly hasMore: boolean;
  readonly canRestoreLatestWindow: boolean;
  readonly error: string | null;
  readonly historyEpoch: ReplayDigest | null;
  readonly boundaryMs: number | null;
  readonly policy: ReplayHistoryPolicy | null;
  readonly notice: string | null;
  readonly viewportTransferUnavailable: boolean;
  readonly loadMoreLeft: LoadMoreLeft;
  readonly restoreLatestWindow: () => Promise<boolean>;
  readonly seekToTime: (requestedTimeMs: number) => Promise<ChartTimeSeekResult>;
  readonly retryHistory: () => Promise<void>;
  readonly dismissNotice: () => void;
}

interface ReplayHistoryState {
  readonly key: string | null;
  readonly loading: boolean;
  readonly hasMore: boolean;
  readonly error: string | null;
  readonly historyEpoch: ReplayDigest | null;
  readonly boundaryMs: number | null;
  readonly policy: ReplayHistoryPolicy | null;
  readonly notice: string | null;
  readonly viewportTransferUnavailable: boolean;
}

// The /history maximum. Each page of a fixed-lookback run rebuilds the
// frozen window on the server, so restoring a long snapshot window takes as
// few pages as it can.
const SNAPSHOT_FILL_PAGE_BARS = 1_000;

function initialReplayHistoryState(key: string | null): ReplayHistoryState {
  return {
    key,
    loading: false,
    hasMore: true,
    error: null,
    historyEpoch: null,
    boundaryMs: null,
    policy: null,
    notice: null,
    viewportTransferUnavailable: false,
  };
}

export function useReplayHistoryRuntime(
  runtime: ReplayRuntime,
  viewer: ReplayViewerRuntime,
  viewportTransfer: SurfaceViewportSnapshot | null = null,
  warmupTargetBars = 0,
  runRevealed = false,
): ReplayHistoryRuntime {
  const { api, request: managedRequest } = useReplayOperations(viewer.viewerState?.run_id, "history");
  const retryRequestedRef = useRef(false);
  const navigationSequence = useRef(0);
  const [loadGate] = useState(() => new ReplayHistoryLoadGate());
  const tapeObservation = viewer.tapeObservation;
  const observedStore = tapeObservation === undefined ? runtime.store : { ...runtime.store,
    virtualTimeMs: tapeObservation?.virtualTimeMs ?? null, sourceSequence: tapeObservation?.sourceSequence ?? 0 };
  const storeRef = useRef(observedStore);
  storeRef.current = observedStore;
  const observedTimeMs = observedStore.virtualTimeMs;
  const displayReady = tapeObservation !== null;
  const config = runtime.store.sessionConfig;
  const sessionId = runtime.store.sessionId;
  const dataEpoch = runtime.store.dataEpoch;
  const runtimeGeneration = runtime.store.generation;
  const displayInterval = viewer.viewerState?.display_interval ?? null;
  const trackId = viewer.viewerState?.selected_track_id ?? null;
  const exchange = config?.exchange ?? null;
  const marketType = config?.market_type ?? null;
  const symbol = config?.symbol ?? null;
  const sourceKind = config?.source_kind ?? null;
  const baseInterval = config?.base_interval ?? null;
  const barStartRevealed = sourceKind === "bar" && (runRevealed || runtime.store.revealed);
  const usesSourceBucketProjection = replayUsesAuthoritativeSourceBucketProjection(
    sourceKind,
    baseInterval,
    displayInterval,
  );
  // Each authoritative coarse interval owns a different source-bucket
  // mapping. A source-lineage anchor from 1D therefore cannot be compared with
  // the lineage of 1W. Let the authoritative projection restore the latest
  // window, and reserve targeted viewport paging for timelines with a shared
  // identity.
  const historyViewportTransfer = usesSourceBucketProjection
    ? null
    : viewportTransfer;
  const identity = useMemo<ReplayHistoryIdentity | null>(() => (
    exchange === null || marketType === null || symbol === null
      || sourceKind === null || baseInterval === null || displayInterval === null
      ? null
      : ({
    exchange,
    market_type: marketType,
    symbol,
    source_kind: sourceKind === "agg_trade" ? "AGG_TRADE" : "BAR",
    base_interval: baseInterval,
    display_interval: displayInterval,
  })), [baseInterval, displayInterval, exchange, marketType, sourceKind, symbol]);
  const historyKey = useMemo(() => (
    sessionId === null || identity === null || dataEpoch === null || trackId === null
      ? null
      : JSON.stringify([
        runtimeGeneration,
        sessionId,
        trackId,
        dataEpoch,
        barStartRevealed,
        identity.exchange,
        identity.market_type,
        identity.symbol,
        identity.source_kind,
        identity.base_interval,
        identity.display_interval,
      ])
  ), [barStartRevealed, dataEpoch, identity, runtimeGeneration, sessionId, trackId]);
  const provider = useMemo(() => (
    !displayReady || historyKey === null || sessionId === null || identity === null || trackId === null
      ? null
      : createReplayHistoryProvider({ request: managedRequest, sessionId, trackId, identity, sourceSequence: () => storeRef.current.sourceSequence })
  ), [displayReady, historyKey, identity, managedRequest, sessionId, trackId]);
  const [historyState, setHistoryState] = useState<ReplayHistoryState>(() => (
    initialReplayHistoryState(historyKey)
  ));
  const [, setViewerSeriesRevision] = useState(0);
  const currentState = historyState.key === historyKey
    ? historyState
    : initialReplayHistoryState(historyKey);
  const currentHistoryRef = useRef({ key: historyKey, state: currentState });
  currentHistoryRef.current = { key: historyKey, state: currentState };
  const loadingRef = useRef<{ key: string | null; loading: boolean }>({
    key: historyKey,
    loading: false,
  });
  const repairAttemptsRef = useRef(new Set<number>());
  const viewportAttemptsRef = useRef(new Set<number>());
  const olderCursorRef = useRef<{ oldest: number | null; next: number } | null>(null);
  // Counts chart restarts (a rewind, a new dataset or a forward tail
  // snapshot). A page requested for an earlier window must not land in front
  // of the new one: it was checked against the old window's cursor.
  const chartWindowRef = useRef(0);
  const {
    loading,
    hasMore,
    error,
    historyEpoch,
    boundaryMs,
    policy,
    notice,
  } = currentState;

  useEffect(() => {
    retryRequestedRef.current = false;
    loadingRef.current = { key: historyKey, loading: false };
    repairAttemptsRef.current.clear();
    viewportAttemptsRef.current.clear();
    olderCursorRef.current = null;
    setHistoryState(initialReplayHistoryState(historyKey));
    return () => { navigationSequence.current += 1; provider?.cancel(); };
  }, [historyKey, provider]);

  useEffect(() => {
    if (!provider || !tapeObservation || provider.historyEpoch === tapeObservation.historyEpoch) return;
    provider.adoptEpoch(tapeObservation.historyEpoch);
    setHistoryState(current => current.key === historyKey ? { ...current,
      historyEpoch: tapeObservation.historyEpoch, boundaryMs: tapeObservation.historyBoundaryMs,
      policy: tapeObservation.historyPolicy, hasMore: tapeObservation.hasMore } : current);
  }, [historyKey, provider, tapeObservation]);

  useEffect(() => {
    const unsubscribe = viewer.seriesStore.subscribe((delta) => {
      if ((delta.source === CANONICAL_HISTORY_REFRESH || delta.source === TAPE_VIEWER_COMMIT) && provider
        && delta.sessionId === sessionId && delta.trackId === trackId && delta.dataEpoch === dataEpoch
        && typeof delta.historyEpoch === "string" && /^sha256:[0-9a-f]{64}$/.test(delta.historyEpoch)) {
        const reset = provider.historyEpoch !== delta.historyEpoch || delta.source === CANONICAL_HISTORY_REFRESH || delta.historyWindowReset === true;
        provider.adoptEpoch(delta.historyEpoch as ReplayDigest);
        if (reset) {
          repairAttemptsRef.current.clear();
          viewportAttemptsRef.current.clear();
          olderCursorRef.current = null;
        }
        setHistoryState(current => current.key === historyKey ? { ...current, error: null,
          historyEpoch: delta.historyEpoch as ReplayDigest,
          boundaryMs: typeof delta.historyBoundaryMs === "number" ? delta.historyBoundaryMs : null,
          policy: delta.historyPolicy as ReplayHistoryPolicy,
          ...(reset ? { hasMore: delta.hasMore === true, notice: null, viewportTransferUnavailable: false } : {}),
        } : current);
      }
      if ((delta.type === "clear" || delta.replayHistoryReset === true) && sourceKind === "bar") {
        // A rewind or a new dataset empties the chart, and a forward snapshot
        // that starts after it replaces it. What earlier pages learned about
        // older history (exhausted, a failed request, repaired seams)
        // belonged to the old window, so page again from the new one.
        chartWindowRef.current += 1;
        // A page still loading (or waiting out a pending download) holds the
        // load gate; abort it so the new window pages now. Keep the epoch.
        const epoch = provider?.historyEpoch ?? null;
        provider?.cancel();
        if (epoch !== null) provider?.adoptEpoch(epoch);
        repairAttemptsRef.current.clear();
        viewportAttemptsRef.current.clear();
        olderCursorRef.current = null;
        setHistoryState(current => current.key === historyKey
          ? { ...current, hasMore: true, error: null, notice: null }
          : current);
      }
      if (delta.type === "replace" || delta.type === "clear") {
        setViewerSeriesRevision((current) => current + 1);
      }
    });
    return () => { unsubscribe(); };
  }, [dataEpoch, historyKey, provider, sessionId, sourceKind, trackId, viewer.seriesStore]);

  const revealRepairBeforeMs = replayHistoryRevealRepairBeforeMs(
    viewer.seriesStore,
    runtime.store.replayStartMs,
    observedTimeMs,
    displayInterval,
    { allowInitialPartialRepair: !usesSourceBucketProjection },
  );
  const revealRepairPending = revealRepairBeforeMs !== null
    && !repairAttemptsRef.current.has(revealRepairBeforeMs);
  const viewportBeforeMs = historyViewportTransfer !== null
    && historyViewportTransfer.datasetKey !== viewer.seriesStore.seriesKey
    ? replayHistoryViewportBeforeMs(viewer.seriesStore, {
        anchorSourceTime: historyViewportTransfer.anchorSourceTime,
        displayInterval,
        revealedBoundaryMs: observedTimeMs,
      })
    : null;
  const viewportPagePending = viewportBeforeMs !== null
    && !viewportAttemptsRef.current.has(viewportBeforeMs);
  const initialContextPagePending = usesSourceBucketProjection
    && provider?.historyEpoch === null
    && runtime.store.replayStartMs !== null
    && replayHistoryFirstPageBeforeMs(viewer.seriesStore, runtime.store.replayStartMs,
      displayInterval, true, viewer.historyBootstrapBeforeMs ?? null) !== null;
  // A BAR snapshot with a closed-bar tail no longer carries the whole window.
  // Its target counts base bars. A BAR chart shows base bars unless its
  // interval differs, and then the server projection fills it instead.
  const snapshotTargetBars = usesSourceBucketProjection ? 0 : runtime.store.historyTargetBars;
  const fillTargetBars = Math.min(viewer.seriesStore.maxBars, Math.max(warmupTargetBars, snapshotTargetBars));
  const warmupPagePending = replayHistoryNeedsWarmup({
    barCount: viewer.seriesStore.barCount,
    targetBars: fillTargetBars,
    hasMore,
    loading,
    error,
    rightTruncated: viewer.seriesStore.rightTruncated,
  });
  // An automatic page tried before the chart had a row found no cursor.
  // Retry when its oldest row appears or moves.
  const oldestShownTime = viewer.seriesStore.first()?.time ?? null;
  const viewportNeedsLatestRestore = replayHistoryViewportTransferNeedsLatestWindow(
    viewer.seriesStore,
    historyViewportTransfer,
    {
      displayInterval,
      revealedBoundaryMs: observedTimeMs,
    },
  );

  const performLoadMoreLeft = useCallback(async (release: () => void, contiguous = false) => {
    const store = storeRef.current;
    const startedAt = performance.now();
    const recordPage = (outcome: string) => recordPerfEvent("chart.viewport.historyPage", {
      outcome, bars: viewer.seriesStore.barCount, durationMs: performance.now() - startedAt,
    });
    const targetViewportBeforeMs = historyViewportTransfer !== null
      && historyViewportTransfer.datasetKey !== viewer.seriesStore.seriesKey
      ? replayHistoryViewportBeforeMs(viewer.seriesStore, {
          anchorSourceTime: historyViewportTransfer.anchorSourceTime,
          displayInterval,
          revealedBoundaryMs: store.virtualTimeMs,
        })
      : null;
    // Fill the window behind a closed-bar tail first. A viewport page that
    // ended far before the tail could exhaust history and leave the bars in
    // between unfetched.
    const snapshotFillPending = !contiguous && hasMore && !viewer.seriesStore.rightTruncated
      && snapshotTargetBars > viewer.seriesStore.barCount;
    const pendingViewportBeforeMs = !contiguous && !snapshotFillPending && targetViewportBeforeMs !== null
      && !viewportAttemptsRef.current.has(targetViewportBeforeMs)
      ? targetViewportBeforeMs
      : null;
    const repairBeforeMs = replayHistoryRevealRepairBeforeMs(
      viewer.seriesStore,
      store.replayStartMs,
      store.virtualTimeMs,
      displayInterval,
      { allowInitialPartialRepair: !usesSourceBucketProjection },
    );
    // One page owns one purpose. A viewport page can end far before the
    // projection seam; validating/retiring the repair alongside it would
    // silently lose the independent tail-repair demand.
    const pendingRepairBeforeMs = !contiguous && pendingViewportBeforeMs === null && repairBeforeMs !== null
      && !repairAttemptsRef.current.has(repairBeforeMs)
      ? repairBeforeMs
      : null;
    if (provider === null
      || (loadingRef.current.key === historyKey && loadingRef.current.loading)
      || (!hasMore && !retryRequestedRef.current
        && pendingViewportBeforeMs === null
        && pendingRepairBeforeMs === null)
      || store.dataEpoch === null || store.virtualTimeMs === null
    ) {
      recordPage(provider === null ? "no-provider"
        : loadingRef.current.key === historyKey && loadingRef.current.loading ? "busy"
          : !hasMore ? "exhausted" : "no-source");
      return;
    }
    retryRequestedRef.current = false;
    // A page that fills the warm-up or snapshot target stays inside the store
    // budget. An overflowing before-page would move the chart into history
    // and stop it following the replay.
    const fillRoom = !contiguous && pendingViewportBeforeMs === null && pendingRepairBeforeMs === null
      && !viewer.seriesStore.rightTruncated && viewer.seriesStore.barCount < fillTargetBars
      ? viewer.seriesStore.maxBars - viewer.seriesStore.barCount
      : null;
    // Rows a closed-bar tail snapshot left out are in the frozen dataset.
    // Ask for exactly those, before the oldest row shown: a longer page can
    // reach past the frozen warmup into history that must be downloaded. A
    // seam repair with rows before it bridges that gap instead, whatever its
    // length.
    const repairOpensChart = pendingRepairBeforeMs !== null
      && Number(viewer.seriesStore.first()?.time) * 1_000 === pendingRepairBeforeMs;
    const snapshotMissing = !contiguous && pendingViewportBeforeMs === null
      && (pendingRepairBeforeMs === null || repairOpensChart) && !viewer.seriesStore.rightTruncated
      ? snapshotTargetBars - viewer.seriesStore.barCount
      : 0;
    // A repair that opens the chart has no rows before it, so it is a fill
    // page from the oldest row and stays inside the store budget the same way.
    const openingRoom = repairOpensChart && snapshotMissing > 0
      ? viewer.seriesStore.maxBars - viewer.seriesStore.barCount
      : 0;
    const pageRoom = fillRoom ?? (openingRoom > 0 ? openingRoom : null);
    // Context history belongs only to the display store. The frozen base store
    // remains the execution/broker cursor and is never expanded by scrolling.
    const storeBeforeMs = replayHistoryStoreBeforeMs(
      viewer.seriesStore,
    );
    const firstPageBeforeMs = replayHistoryFirstPageBeforeMs(
      viewer.seriesStore,
      store.replayStartMs,
      displayInterval,
      usesSourceBucketProjection,
      viewer.historyBootstrapBeforeMs ?? null,
    );
    // Source-bucket pages connect to the authoritative projection's exact
    // source phase. Other first pages retain the replay seam so history can
    // replace an overlapping partial warmup bucket. Later pages always
    // continue from the oldest display-owned row.
    const beforeMs = pendingViewportBeforeMs
      ?? pendingRepairBeforeMs
      ?? (provider.historyEpoch === null && firstPageBeforeMs !== null && snapshotMissing <= 0
        ? firstPageBeforeMs
        : olderCursorRef.current?.oldest === storeBeforeMs ? olderCursorRef.current.next : storeBeforeMs);
    if (beforeMs === null) { recordPage("no-cursor"); return; }
    if (pendingViewportBeforeMs !== null) {
      viewportAttemptsRef.current.add(pendingViewportBeforeMs);
    }
    loadingRef.current = { key: historyKey, loading: true };
    setHistoryState((current) => ({
      ...(current.key === historyKey ? current : initialReplayHistoryState(historyKey)),
      loading: true,
      error: null,
    }));
    const chartWindow = chartWindowRef.current;
    try {
      const page = await provider.loadBefore({
        beforeMs,
        revealedBoundaryMs: store.virtualTimeMs,
        dataEpoch: store.dataEpoch,
        limit: snapshotMissing > 0
          ? Math.min(SNAPSHOT_FILL_PAGE_BARS, pageRoom ?? SNAPSHOT_FILL_PAGE_BARS, snapshotMissing)
          : Math.min(500, fillRoom ?? 500),
      });
      const latest = storeRef.current;
      if (currentHistoryRef.current.key !== historyKey
        || latest.sessionId !== sessionId
        || latest.generation !== runtimeGeneration
        || latest.dataEpoch !== page.data_epoch
        || latest.virtualTimeMs === null
        || page.revealed_boundary_ms > latest.virtualTimeMs) { recordPage("stale-generation"); return; }
      if (chartWindowRef.current !== chartWindow) { recordPage("stale-window"); return; }
      // A display-interval switch can start a viewport/repair page while the
      // source-bucket projection is still in flight.  Once that authoritative
      // projection arrives it may already cover the requested anchor.  Do not
      // let the older page reconnect against a cursor that is no longer the
      // active gap; a fresh render will request a different target if one is
      // still needed.
      if (pendingViewportBeforeMs !== null) {
        const latestViewportBeforeMs = historyViewportTransfer !== null
          ? replayHistoryViewportBeforeMs(viewer.seriesStore, {
              anchorSourceTime: historyViewportTransfer.anchorSourceTime,
              displayInterval,
              revealedBoundaryMs: latest.virtualTimeMs,
            })
          : null;
        if (latestViewportBeforeMs !== pendingViewportBeforeMs) { recordPage("stale-viewport"); return; }
      }
      if (pendingRepairBeforeMs !== null) {
        const latestRepairBeforeMs = replayHistoryRevealRepairBeforeMs(
          viewer.seriesStore,
          latest.replayStartMs,
          latest.virtualTimeMs,
          displayInterval,
          { allowInitialPartialRepair: !usesSourceBucketProjection },
        );
        if (latestRepairBeforeMs !== pendingRepairBeforeMs) { recordPage("stale-repair"); return; }
      }
      // Live rows may have arrived during the request. Keep the newest rows
      // of a fill page that still fit; older history stays one scroll away.
      const room = pageRoom === null ? null : Math.max(0, viewer.seriesStore.maxBars - viewer.seriesStore.barCount);
      const fitted = room !== null && page.bars.length > room;
      applyReplayHistoryPage(viewer.seriesStore, fitted ? { ...page, bars: page.bars.slice(page.bars.length - room) } : page, {
        expectedBeforeMs: beforeMs,
        contextHistory: true,
      });
      recordPage("applied");
      if (pendingRepairBeforeMs !== null) {
        repairAttemptsRef.current.add(pendingRepairBeforeMs);
      }
      if (pendingViewportBeforeMs === null && pendingRepairBeforeMs === null) {
        olderCursorRef.current = page.bars.length === 0 && page.has_more && page.next_before_ms < beforeMs
          ? { oldest: storeBeforeMs, next: page.next_before_ms } : null;
      }
      const nextHasMore = page.has_more || fitted;
      // A gap can invalidate the whole target display bucket even when the
      // original fine-grained anchor itself is outside the excluded range.
      // The targeted page gets one attempt; actual post-apply coverage is the
      // authoritative terminal check, including empty/exhausted pages.
      const viewportTransferUnavailable = replayHistoryViewportTransferUnavailable(
        viewer.seriesStore,
        historyViewportTransfer,
        pendingViewportBeforeMs,
      );
      // A market closure is not a gap in the data (ADR-DATA-002 D2).
      const sourceGaps = page.excluded_ranges.filter((range) => range.reason !== "market_closed").length;
      const gapNotice = sourceGaps > 0
        ? t("replay.history.excludedGaps", { count: sourceGaps })
        : null;
      const nextNotice = !nextHasMore
        ? (page.history_policy.visible_history_lookback.mode === "DURATION"
          ? t("replay.history.oldRunBound", {
            count: page.history_policy.visible_history_rows,
            interval: config?.base_interval ?? t("replay.history.baseInterval"),
          })
          : t("replay.history.archiveStart"))
        : gapNotice;
      setHistoryState((current) => current.key === historyKey ? {
        ...current,
        hasMore: nextHasMore,
        historyEpoch: page.history_epoch,
        boundaryMs: page.history_boundary_ms,
        policy: page.history_policy,
        notice: nextNotice,
        viewportTransferUnavailable,
      } : current);
    } catch (cause) {
      recordPage(cause instanceof DOMException && cause.name === "AbortError" ? "aborted" : "error");
      if (cause instanceof DOMException && cause.name === "AbortError") return;
      if (chartWindowRef.current !== chartWindow) return;
      setHistoryState((current) => current.key === historyKey ? {
        ...current,
        error: cause instanceof ReplayHistoryProtocolError && cause.code === "HISTORY_DOWNLOAD_PENDING"
          ? t("replay.picker.downloading")
          : cause instanceof Error ? describeError(cause, cause.message) : t("replay.history.loadFailed"),
        hasMore: false,
        viewportTransferUnavailable: pendingViewportBeforeMs !== null,
      } : current);
    } finally {
      // Release before publishing loading=false: React can flush its next
      // warmup effect before this async function's promise has settled.
      release();
      if (loadingRef.current.key === historyKey) {
        loadingRef.current = { key: historyKey, loading: false };
      }
      setHistoryState((current) => current.key === historyKey
        ? { ...current, loading: false }
        : current);
    }
  }, [
    config?.base_interval,
    displayInterval,
    fillTargetBars,
    hasMore,
    historyKey,
    provider,
    runtimeGeneration,
    sessionId,
    snapshotTargetBars,
    usesSourceBucketProjection,
    viewer.seriesStore,
    viewer.historyBootstrapBeforeMs,
    historyViewportTransfer,
  ]);

  const performLoadRef = useRef(performLoadMoreLeft);
  performLoadRef.current = performLoadMoreLeft;
  const loadMoreLeft = useCallback<LoadMoreLeft>(async (oldestLoadedTime) => {
    if (typeof oldestLoadedTime === "number" && Number.isFinite(oldestLoadedTime)) {
      // An anchor/repair page may be correctly discarded after the source
      // projection arrives. Await it, then fulfill this separate contiguous
      // demand; joining that discarded page alone is not a successful fill.
      await loadGate.runAfterCurrent(historyKey, () => {
        const current = currentHistoryRef.current;
        const first = viewer.seriesStore.first()?.time;
        return current.key === historyKey && current.state.hasMore
          && current.state.error === null && first !== undefined && first >= oldestLoadedTime;
      }, (release) => performLoadRef.current(release, true));
    } else {
      await loadGate.run(historyKey, (release) => performLoadMoreLeft(release));
    }
  }, [historyKey, loadGate, performLoadMoreLeft, viewer.seriesStore]);

  useEffect(() => {
    if (
      provider === null
      || loading
      || error !== null
      || viewportNeedsLatestRestore
      || (!initialContextPagePending && !viewportPagePending && !revealRepairPending && !warmupPagePending)
      || runtime.store.dataEpoch === null
      || observedTimeMs === null
    ) return;
    void loadMoreLeft();
  }, [
    loadMoreLeft,
    loading,
    error,
    initialContextPagePending,
    provider,
    revealRepairBeforeMs,
    revealRepairPending,
    runtime.store.dataEpoch,
    observedTimeMs,
    oldestShownTime,
    viewportBeforeMs,
    viewportNeedsLatestRestore,
    viewportPagePending,
    warmupPagePending,
  ]);

  const restoreLatestWindow = useCallback(async (): Promise<boolean> => {
    if (
      (loadingRef.current.key === historyKey && loadingRef.current.loading)
      || config === null
      || displayInterval === null
      || !viewer.seriesStore.rightTruncated
    ) return false;
    provider?.cancel();
    if (sourceKind === "agg_trade" && viewer.actions.restoreLatestProjection) {
      return viewer.actions.restoreLatestProjection();
    }
    if (usesSourceBucketProjection
      && sessionId !== null
      && dataEpoch !== null
      && runtime.store.virtualTimeMs !== null
      && viewer.viewerState?.selected_track_id !== null
      && viewer.viewerState?.selected_track_id !== undefined) {
      const ticket = ++navigationSequence.current;
      const trackId = viewer.viewerState.selected_track_id;
      const generation = runtime.store.generation;
      // A step can commit while the user is returning from a historical
      // window. Re-read the new edge before clearing rightTruncated.
      for (let attempt = 0; ; attempt++) {
        const current = runtime.replayStore.getAuthoritySnapshot();
        const boundary = current.virtualTimeMs;
        if (boundary === null || current.sessionId !== sessionId || current.generation !== generation
          || storeRef.current.dataEpoch !== dataEpoch) return false;
        const response = await api.displayProjectionBySession(sessionId, {
          trackId, displayInterval, revealedBoundaryMs: boundary, dataEpoch,
        });
        const latest = runtime.replayStore.getAuthoritySnapshot();
        if (ticket !== navigationSequence.current || currentHistoryRef.current.key !== historyKey
          || latest.sessionId !== sessionId || storeRef.current.dataEpoch !== dataEpoch
          || latest.generation !== generation || !viewer.seriesStore.rightTruncated) return false;
        if (response.session_id !== sessionId || response.track_id !== trackId
          || response.data_epoch !== dataEpoch || response.display_interval !== displayInterval
          || response.revealed_boundary_ms !== boundary || response.identity.symbol !== config.symbol
          || response.identity.exchange !== config.exchange || response.identity.market_type !== config.market_type) {
          throw new Error("Replay latest projection identity changed");
        }
        if (latest.virtualTimeMs !== boundary) {
          if (attempt >= 2) return false;
          continue;
        }
        replaceReplayViewerSeriesFromServer(
          viewer.seriesStore, runtime.replayStore.seriesStore, displayInterval, response.bars, boundary,
        );
        break;
      }
    } else {
      rebuildReplayViewerSeries(
        viewer.seriesStore,
        runtime.replayStore.seriesStore,
        config.base_interval,
        displayInterval,
      );
    }
    loadingRef.current = { key: historyKey, loading: false };
    setHistoryState(initialReplayHistoryState(historyKey));
    return true;
  }, [historyKey, config, displayInterval, viewer.seriesStore, viewer.actions, viewer.viewerState?.selected_track_id, provider, sourceKind, usesSourceBucketProjection, sessionId, dataEpoch, runtime.store.generation, runtime.store.virtualTimeMs, runtime.replayStore, api]);

  useEffect(() => {
    if (!viewportNeedsLatestRestore) return;
    void restoreLatestWindow();
  }, [restoreLatestWindow, viewportNeedsLatestRestore]);

  const seekToTime = useCallback(async (requestedTimeMs: number): Promise<ChartTimeSeekResult> => {
    const ticket = ++navigationSequence.current;
    const runId = viewer.viewerState?.run_id;
    const captured = storeRef.current;
    const boundary = captured.virtualTimeMs;
    const capturedEpoch = captured.dataEpoch;
    if (!provider || !runId || boundary === null || capturedEpoch === null)
      return { status: "unavailable", requestedTimeMs };
    const current = () => ticket === navigationSequence.current
      && currentHistoryRef.current.key === historyKey
      && storeRef.current.sessionId === captured.sessionId
      && storeRef.current.generation === captured.generation
      && storeRef.current.dataEpoch === captured.dataEpoch
      && storeRef.current.virtualTimeMs === boundary
      && storeRef.current.sourceSequence === captured.sourceSequence;
    let result: ChartTimeSeekResult | null = null;
    await loadGate.runAfterCurrent(historyKey, () => result === null && current(), async release => {
      try {
        result = await seekReplayViewportTime({ requestedTimeMs, runId, provider, store: viewer.seriesStore,
          dataEpoch: capturedEpoch, revealedBoundaryMs: boundary, current,
          onApplied: page => {
            setViewerSeriesRevision(value => value + 1);
            setHistoryState(value => value.key === historyKey ? { ...value, error: null,
              historyEpoch: page.history_epoch, boundaryMs: page.history_boundary_ms, policy: page.history_policy,
              ...(viewer.seriesStore.first()?.time === page.next_before_ms / 1000 ? { hasMore: page.has_more } : {}),
            } : value);
          } });
      } finally { release(); }
    });
    return result ?? { status: "superseded", requestedTimeMs };
  }, [historyKey, loadGate, provider, viewer.seriesStore, viewer.viewerState?.run_id]);

  return {
    loading,
    hasMore,
    canRestoreLatestWindow: !loading
      && runtime.store.hasAuthoritativeSnapshot
      && runtime.store.connectionState === "connected"
      && viewer.seriesStore.rightTruncated,
    error,
    historyEpoch,
    boundaryMs,
    policy,
    notice,
    viewportTransferUnavailable: currentState.viewportTransferUnavailable,
    loadMoreLeft,
    restoreLatestWindow,
    seekToTime,
    retryHistory: async () => {
      retryRequestedRef.current = true;
      await loadMoreLeft();
    },
    dismissNotice: () => setHistoryState((current) => current.key === historyKey
      ? { ...current, notice: null }
      : current),
  };
}
