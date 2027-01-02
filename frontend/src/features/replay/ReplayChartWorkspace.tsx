import { Button, ControlButton, IconButton, InlineAlert } from "../../components/ui/index.js";
import ChartNoteFilterFields from "../chart-workspace/ChartNoteFilterFields.js";
import { normalizeChartAccountOverlay } from "../chart-workspace/chartAccountOverlaySettings.js";
import { applicationSettingsPatch, buildAppearanceTargets, cellsWithAppearanceOverride, hasCellAppearanceOverride, nextCellChartSettings } from "../chart-workspace/chartWorkspaceChartSettings.js";
import { resolveChartLinkTargetsForChannel } from "../chart-workspace/chartWorkspaceLinkModel.js";
import ChartAppearanceSection from "../../components/settings/ChartAppearanceSection.js";
import { normalizeSettings, useCellChartTheme } from "../settings/chartAppearanceSettings.js";
import { useReplayOperations } from "./useReplayOperations.js";
import { PageDrawingExportRegistry } from "../export/pageDrawingExport.js";
import { ReplayIntervalViewportTransfers } from "./replayIntervalViewportTransfers.js";
import { applyChartLinkGroupPolicyUpdate } from "../chart-workspace/chartWorkspaceLinkModel.js";
import { useChartAiControl } from "../ai-control/useChartAiControl.js";
import { replayEffectiveTrainingState, replayOwnsController } from "./replayUiModel.js";
import { intervalsSemanticallyEquivalent } from "../../utils/intervals.js";
import { createContext, useCallback, useContext, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import type { ReactNode, RefObject } from "react";
import MarketPageFrame from "../../app/MarketPageFrame.js";
import MarketChartWorkspace from "../../app/MarketChartWorkspace.js";
import { useChartSurfaceRuntime } from "../../chart-adapter/useChartSurfaceRuntime.js";
import type { MainSeriesCrosshairValue } from "../../chart-adapter/chartAdapterTypes.js";
import type { ChartSession } from "../chart-session/chartSessionTypes.js";
import { useChartWorkspaceRuntime } from "../chart-workspace/useChartWorkspaceRuntime.js";
import { useControlCommands } from "../app-control/useControlCommands.js";
import { workspaceCommands } from "../app-control/workspaceCommands.js";
import { replayIntegrityCommands } from "../app-control/replayIntegrityCommands.js";
import { replayCommands } from "../app-control/replayCommands.js";
import type { ChartWorkspaceRuntime } from "../chart-workspace/useChartWorkspaceRuntime.js";
import WorkspaceLayoutTree from "../chart-workspace/WorkspaceLayoutTree.js";
import WorkspacePanel from "../chart-workspace/WorkspacePanel.js";
import WorkspaceCellLayoutMenu from "../chart-workspace/WorkspaceCellLayoutMenu.js";
import { useChartViewportLink } from "../chart-workspace/useChartViewportLink.js";
import { ChartLinkCoordinator } from "../chart-workspace/chartLinkCoordinator.js";
import { chartCellDrawingScopeBase } from "../chart-workspace/chartWorkspaceDrawingLink.js";
import { writeChartCellDragData } from "../chart-workspace/chartWorkspaceDrag.js";
import type { ChartCellState } from "../chart-workspace/chartWorkspaceTypes.js";
import type { ChartSettingsRuntime } from "../settings/chartAppearanceSettings.js";
import type { ActiveIndicatorPersistence } from "../indicators/activeIndicatorStore.js";
import { createReplayChartWorkspaceRepository } from "./replayChartWorkspaceRepository.js";
import { useSharedReplayChartRuntime } from "./replayChartRuntimePool.js";
import type { ReplayChartResourcePool } from "./replayChartRuntimePool.js";
import type { ReplayRuntime, ReplayRuntimeLifecycle } from "./useReplayRuntime.js";
import { replayCommandAdvancesCursor, type ReplayViewerRuntime } from "./useReplayViewerRuntime.js";
import { ChartCalendarContext, chartCalendar } from "../market-data/chartCalendar.js";
import { replayCalendarOffset } from "./replayViewportNavigation.js";
import { useReplayChartProjection } from "./replayChartProjection.js";
import { loadReplayOrderFlowPreferences, useReplaySharedIndicatorRuntime } from "./useReplaySharedIndicatorRuntime.js";
import { KLINE_ORDER_FLOW_INDICATOR_DEFINITIONS } from "../indicators/klineOrderFlowStudy.js";
import type { MarketStudyControl } from "../indicators/marketStudySettings.js";
import { useReplayIntegrityRuntime } from "./useReplayIntegrityRuntime.js";
import type { ReplayIntegrityRuntime } from "./useReplayIntegrityRuntime.js";
import ReplayTrainingPageShell from "./ReplayTrainingPageShell.js";
import type { ReplayChartPageFrameProps } from "./ReplayTrainingPageShell.js";
import type { ReplayTrainingMarketTrack } from "./replayV2Types.js";
import { t } from "../../i18n/index.js";
import { useReplayCellViewport } from "./useReplayCellViewport.js";
import { useReplayWorkspacePreferences } from "./replayWorkspacePreferences.js";
import { replayWorkspaceDrawingCharts, useReplayWorkspaceDrawings } from "./useReplayWorkspaceDrawings.js";
import { replayRejectedDrawingsMessage } from "./replayDrawingRejections.js";
import { Icon } from "../../components/icons/Icon.js";
import { replayWorkspaceSelectionCommand } from "./replayWorkspaceSelection.js";
import { ContractPriceTag } from "../symbol-search/ContractPriceBadge.js";

type HostName = "topBar" | "intervalSelector" | "toolbar" | "rightRail" | "featureSurfaces" | "statusBar";
const HOST_NAMES: HostName[] = ["topBar", "intervalSelector", "toolbar", "rightRail", "featureSurfaces", "statusBar"];
type Hosts = Record<HostName, HTMLDivElement | null>;
const CellFrameContext = createContext<{ active: boolean; hosts: Hosts } | null>(null);

/** Cell canvases stay mounted; only the active cell supplies shared page controls. */
function ReplayCellFrame(props: ReplayChartPageFrameProps) {
  const context = useContext(CellFrameContext)!;
  return <>
    {props.workspace}
    {context.active && (Object.keys(context.hosts) as HostName[]).map((name) => {
      const host = context.hosts[name];
      return host ? createPortal(props[name], host, name) : null;
    })}
  </>;
}

function sameMarket(cell: ChartCellState, track: ReplayTrainingMarketTrack) {
  return cell.session.exchange === track.exchange && cell.session.marketType === track.market_type
    && cell.session.symbol === track.symbol;
}

interface CellProps {
  pageExportRef: RefObject<HTMLDivElement | null>;
  pageDrawingExports: PageDrawingExportRegistry;
  exportVisible: boolean;
  runId: string;
  cell: ChartCellState;
  track: ReplayTrainingMarketTrack;
  workspace: ChartWorkspaceRuntime;
  controller: ReplayViewerRuntime;
  pool: ReplayChartResourcePool<ReplayRuntimeLifecycle>;
  globalSettings: ChartSettingsRuntime;
  integrity: ReplayIntegrityRuntime;
  links: ChartLinkCoordinator;
  intervalTransfers: ReplayIntervalViewportTransfers;
  hosts: Hosts;
  controls: ReactNode;
  preferences: ReturnType<typeof useReplayWorkspacePreferences>;
  noteRevision: number;
  onNoteSaved(): void;
  onOpenTrack(trackId: string, target: "current" | "new"): Promise<void>;
}

function ReplayChartCell({ runId, cell, track, workspace, controller, pool, globalSettings,
  integrity, links, intervalTransfers, hosts, controls, preferences, noteRevision, onNoteSaved, onOpenTrack, pageExportRef, pageDrawingExports, exportVisible }: CellProps) {
  const runtime = useSharedReplayChartRuntime(pool, track.adapter_session_id!);
  // Only the selected adapter receives the reveal event.
  const runRevealed = integrity.integrity?.run_id === runId && integrity.integrity.revealed;
  const offsetMs = replayCalendarOffset(runRevealed, integrity.integrity?.effective_time_disclosure_policy,
    integrity.integrity?.start_selection.public_start.timeline_ms, runtime.store.replayStartMs);
  const calendar = useMemo(() => chartCalendar(offsetMs), [offsetMs]);
  const projection = useReplayChartProjection(runtime, track.track_id, cell.session.interval, runId, runRevealed,
    replayCommandAdvancesCursor(controller.controlPending?.type));
  const active = workspace.view.activeCellId === cell.id;
  const scope = `replay:${runId}:${workspace.view.activeWorkspaceId}:${cell.id}`;
  const surface = useChartSurfaceRuntime();
  useEffect(() => exportVisible ? pageDrawingExports.register(cell.id, surface.actions) : undefined,
    [cell.id, exportVisible, pageDrawingExports, surface.actions]);
  const preparePageDrawingExport = useCallback<import("../export/pageDrawingExport.js").PreparePageDrawingExport>(
    (lease, options) => pageDrawingExports.prepare(cell.id, lease, options), [cell.id, pageDrawingExports]);
  const saveViewport = useReplayCellViewport(`${scope}:${track.track_id}:${cell.session.interval}`, surface.actions,
    `${scope}:${track.track_id}`);
  const bound = controller.viewerState?.selected_track_id === track.track_id;
  const tradeAuthority = useRef({ active, bound, controller, reviewing: integrity.review !== null });
  tradeAuthority.current = { active, bound, controller, reviewing: integrity.review !== null };
  const assertTradeAuthority = useCallback(() => {
    const current = tradeAuthority.current;
    if (!current.active || !current.bound || current.reviewing || current.controller.viewerPending || current.controller.controlPending) {
      throw new Error("Wait for the selected trading market to be ready");
    }
    return current.controller;
  }, []);
  const viewer = useMemo<ReplayViewerRuntime>(() => ({
    ...controller,
    viewerState: controller.viewerState === null ? null : {
      ...controller.viewerState, selected_track_id: track.track_id, display_interval: cell.session.interval,
    },
    seriesStore: projection.seriesStore,
    ...(projection.tapeObservation === undefined ? {} : { tapeObservation: projection.tapeObservation }),
    historyBootstrapBeforeMs: projection.historyBootstrapBeforeMs ?? null,
    loading: projection.loading,
    error: projection.error ?? controller.error,
    viewerPending: controller.viewerPending || (active && !bound),
    actions: {
      ...controller.actions,
      ...(projection.tapeObservation === undefined ? {} : { restoreLatestProjection: projection.restoreLatest }),
      setDisplayInterval: async (interval) => {
        intervalTransfers.prepare(workspace.view.document, cell.id, interval);
        workspace.actions.updateCellSession(cell.id, { ...cell.session, interval });
        return null;
      },
      selectTrack: async (trackId) => {
        // Keep the active chart aligned when position management selects a market.
        await onOpenTrack(trackId, "current");
        return controller.actions.selectTrack(trackId);
      },
      openTrack: onOpenTrack,
      submitTrade: async (type, payload) => {
        return assertTradeAuthority().actions.submitTrade(type, payload);
      },
      previewOrder: async (...args) => assertTradeAuthority().actions.previewOrder(...args),
      orderCapacity: async (...args) => assertTradeAuthority().actions.orderCapacity(...args),
    },
  }), [active, bound, cell, controller, onOpenTrack, projection.error, projection.loading, projection.seriesStore, projection.historyBootstrapBeforeMs, projection.tapeObservation, projection.restoreLatest, track.track_id, workspace.actions, workspace.view.document, intervalTransfers, assertTradeAuthority]);
  const persistence = useMemo<ActiveIndicatorPersistence>(() => ({
    controlled: true,
    load: () => cell.indicators,
    save: (indicators) => workspace.actions.updateCellIndicators(cell.id, indicators),
  }), [cell.id, cell.indicators, workspace.actions]);
  const marketControl = useMemo<MarketStudyControl>(() => {
    const legacy = cell.marketStudies === undefined ? loadReplayOrderFlowPreferences(scope) : null;
    const items = cell.marketStudies ?? KLINE_ORDER_FLOW_INDICATOR_DEFINITIONS.flatMap(({ id, key }) =>
      legacy?.[key].added ? [{ id, visible: legacy[key].visible }] : []);
    return {
      items,
      edit: (action) => workspace.actions.updateCellMarketStudies(cell.id, action),
      layout: cell.indicatorPaneLayout,
    };
  }, [cell.id, cell.marketStudies, cell.indicatorPaneLayout, scope, workspace.actions]);
  useEffect(() => {
    if (cell.marketStudies === undefined && marketControl.items.length) {
      marketControl.edit({ kind: "initialize", items: marketControl.items });
    }
  }, [cell.marketStudies, marketControl]);
  const indicators = useReplaySharedIndicatorRuntime(runtime, viewer, scope, persistence, {
    ...globalSettings.settings, ...cell.chartSettings,
  }, marketControl, runRevealed);
  const resolvedTheme = useCellChartTheme(cell.chartSettings.theme, globalSettings.resolvedTheme);
  const settings = useMemo<ChartSettingsRuntime>(() => ({
    ...globalSettings,
    appearanceScope: "chart",
    appearanceTargets: buildAppearanceTargets({
      application: globalSettings.settings,
      setApplication: globalSettings.setSettings,
      cell: cell.chartSettings,
      setCell: (next) => workspace.actions.updateCellChartSettings(cell.id, next),
      // Each chart sets its own appearance in its header menu; Settings only counts and resets them.
      workspace: {
        overrides: cellsWithAppearanceOverride(workspace.view.document, workspace.view.layoutCellIds).length,
        resetAll: workspace.actions.resetCellAppearance,
      },
    }),
    inheritApplicationTheme: cell.chartSettings.theme === undefined,
    settings: { ...globalSettings.settings, ...cell.chartSettings },
    resolvedTheme,
    setSettings: (update) => {
      const current = { ...globalSettings.settings, ...cell.chartSettings };
      const next = normalizeSettings(typeof update === "function" ? update(current) : update);
      workspace.actions.updateCellChartSettings(cell.id, nextCellChartSettings(cell.chartSettings, current, next));
      const applicationPatch = applicationSettingsPatch(current, next);
      if (Object.keys(applicationPatch).length) globalSettings.setSettings(previous => ({ ...previous, ...applicationPatch }));
    },
  }), [cell.chartSettings, cell.id, globalSettings, workspace.actions, workspace.view.document, workspace.view.layoutCellIds, resolvedTheme]);
  const cellIntegrity = useMemo<ReplayIntegrityRuntime>(() => integrity.review === null ? integrity : ({
    ...integrity,
    review: {
      ...integrity.review,
      projection: { ...integrity.review.projection,
        viewer_state: { ...integrity.review.projection.viewer_state,
          selected_track_id: track.track_id, display_interval: cell.session.interval },
      },
      // A legacy drawing document is bound to the recorded selected market.
      drawing_document: integrity.review.drawing_document?.documentSchemaVersion === 2
        ? { ...integrity.review.drawing_document, scopeKey: `replay-run:${runId}`,
          charts: replayWorkspaceDrawingCharts(integrity.review.drawing_document, runId) }
        : integrity.review.projection.viewer_state.selected_track_id === track.track_id
          ? integrity.review.drawing_document : null,
    },
  }), [integrity, track.track_id, cell.session.interval, runId]);
  useEffect(() => links.register(cell.id, surface.actions), [cell.id, links, surface.actions]);
  const linkUserViewport = useChartViewportLink(links, cell.id, scope);
  const cellOptions = useMemo(() => ({
    cellId: cell.id, workspaceId: `replay:${runId}:${workspace.view.activeWorkspaceId}`, links,
    scope,
    drawingScope: chartCellDrawingScopeBase(`replay:${runId}:${workspace.view.activeWorkspaceId}`, workspace.view.document, cell.id),
    drawingsHidden: cell.drawingsHidden === true,
    onDrawingsHiddenChange: (hidden: boolean) => workspace.actions.setCellDrawingsHidden(cell.id, hidden),
    active, integrity: cellIntegrity, projectionBoundaryMs: projection.boundaryMs, frame: ReplayCellFrame, controls, controlViewer: viewer, preferences,
    priceScale: cell.priceScale, noteRevision, onNoteSaved,
    ...(cell.accountOverlay ? { accountOverlay: cell.accountOverlay } : {}),
    onPriceScaleChange: (value: ChartCellState["priceScale"]) => workspace.actions.updateCellPriceScale(cell.id, value),
    onCrosshairMove: (value: MainSeriesCrosshairValue | null) => {
      runtime.marketData.actions.onCrosshairMove(value);
      if (active) links.scheduleCrosshair(cell.id, value === null ? null : Number(value.time));
    },
    onVisibleRangeChange: saveViewport,
    onUserViewportRangeChange: linkUserViewport,
    subscribeIntervalChange: (prepare: (interval: string) => void) => intervalTransfers.register(cell.id, prepare),
  }), [scope, runId, workspace.view.activeWorkspaceId, workspace.view.document, workspace.actions, cell.id, cell.drawingsHidden, cell.priceScale, cell.accountOverlay, noteRevision, onNoteSaved, active, cellIntegrity, projection.boundaryMs, controls, viewer, links, runtime.marketData.actions, saveViewport, linkUserViewport, preferences, intervalTransfers]);
  const frame = useMemo(() => ({ active, hosts }), [active, hosts]);
  return <CellFrameContext.Provider value={frame}>
    <span hidden data-replay-cell-diagnostics={cell.id} data-replay-track-id={track.track_id}
      data-replay-boundary-ms={projection.boundaryMs ?? ""} data-replay-cell-bars={projection.seriesStore.barCount}
      data-replay-cell-interval={cell.session.interval} data-replay-cell-error={projection.error ?? ""} />
    {projection.loading && <div role="status" className="replay-chart-loading">{t("replay.opening")}</div>}
    {projection.error && <InlineAlert tone="danger" className="replay-chart-error"
      action={<Button size="sm" onClick={projection.retry}>{t("replay.retry")}</Button>}>{projection.error}</InlineAlert>}
    <ChartCalendarContext.Provider value={calendar}>
      <ReplayTrainingPageShell runtime={runtime} viewer={viewer} indicators={indicators}
        chartSurfaceRef={surface.ref} chartSurfaceActions={surface.actions}
        pageExportRef={pageExportRef} preparePageDrawingExport={preparePageDrawingExport}
        chartSettingsRuntime={settings} cell={cellOptions} />
    </ChartCalendarContext.Provider>
  </CellFrameContext.Provider>;
}

export interface ReplayChartWorkspaceProps {
  runId: string;
  initialSession: ChartSession;
  runtime: ReplayRuntime;
  viewer: ReplayViewerRuntime;
  pool: ReplayChartResourcePool<ReplayRuntimeLifecycle>;
  chartSettingsRuntime: ChartSettingsRuntime;
}

export default function ReplayChartWorkspace({ runId, initialSession, runtime, viewer, pool, chartSettingsRuntime }: ReplayChartWorkspaceProps) {
  const { api } = useReplayOperations(runId, "viewer");
  const pageExportRef = useRef<HTMLDivElement | null>(null);
  const [pageDrawingExports] = useState(() => new PageDrawingExportRegistry());
  const [repository] = useState(() => createReplayChartWorkspaceRepository(runId, initialSession));
  const workspace = useChartWorkspaceRuntime({ repository, workspaceBus: null });
  useControlCommands(() => workspaceCommands(workspace));
  const preferences = useReplayWorkspacePreferences(runId);
  const [noteRevision, setNoteRevision] = useState(0);
  const onNoteSaved = useCallback(() => setNoteRevision(revision => revision + 1), []);
  const [links] = useState(() => new ChartLinkCoordinator(workspace.view.document));
  const [intervalTransfers] = useState(() => new ReplayIntervalViewportTransfers());
  const panelWorkspace = useMemo<ChartWorkspaceRuntime>(() => ({
    ...workspace,
    actions: {
      ...workspace.actions,
      updateLinkGroupPolicy: (groupId, relationship, patch) => {
        const before = workspace.view.document;
        const after = applyChartLinkGroupPolicyUpdate(before, groupId, relationship, patch);
        intervalTransfers.prepareDocumentChange(before, after);
        workspace.actions.updateLinkGroupPolicy(groupId, relationship, patch);
      },
    },
  }), [workspace, intervalTransfers]);
  const [panelOpen, setPanelOpen] = useState(false);
  const focusStart = useRef<{ id: string; started: number } | null>(null);
  const [focusTiming, setFocusTiming] = useState<{ id: string; durationMs: number } | null>(null);
  const focusCell = useCallback((id: string) => {
    if (id !== workspace.view.activeCellId && focusStart.current?.id !== id && import.meta.env.DEV) {
      focusStart.current = { id, started: performance.now() };
    }
    workspace.actions.setActiveCell(id);
  }, [workspace.actions, workspace.view.activeCellId]);
  useLayoutEffect(() => {
    const pending = focusStart.current;
    if (!pending || pending.id !== workspace.view.activeCellId) return;
    let second = 0;
    const first = requestAnimationFrame(() => { second = requestAnimationFrame(() => {
      if (focusStart.current !== pending) return;
      focusStart.current = null;
      setFocusTiming({ id: pending.id, durationMs: performance.now() - pending.started });
    }); });
    return () => { cancelAnimationFrame(first); cancelAnimationFrame(second); };
  }, [workspace.view.activeCellId]);
  const [error, setError] = useState<string | null>(null);
  const [hosts, setHosts] = useState<Hosts>({ topBar: null, intervalSelector: null, toolbar: null,
    rightRail: null, featureSurfaces: null, statusBar: null });
  const hostRefs = useMemo(() => Object.fromEntries(HOST_NAMES.map((name) => [name,
    (element: HTMLDivElement | null) => setHosts((current) => current[name] === element ? current : { ...current, [name]: element }),
  ])) as Record<HostName, (element: HTMLDivElement | null) => void>, []);
  const lastTracks = useRef(viewer.marketTracks);
  const lastView = useRef(viewer.viewerState);
  if (viewer.marketTracks !== null) lastTracks.current = viewer.marketTracks;
  if (viewer.viewerState !== null) lastView.current = viewer.viewerState;
  const marketTracks = viewer.marketTracks ?? lastTracks.current;
  const tracks = useMemo(() => marketTracks?.tracks ?? [], [marketTracks]);
  const activeTrack = tracks.find((track) => sameMarket(workspace.view.activeCell, track));
  const selectionCommand = replayWorkspaceSelectionCommand(viewer.viewerState, activeTrack?.track_id,
    workspace.view.activeCell.session.interval);
  const adapterPending = viewer.marketTracks?.tracks.find((track) => track.track_id === viewer.viewerState?.selected_track_id)?.adapter_session_id !== runtime.store.sessionId;
  const controller = useMemo(() => ({ ...viewer,
    marketTracks,
    viewerState: viewer.viewerState ?? lastView.current,
    viewerPending: viewer.viewerPending || viewer.viewerState === null
      || adapterPending || selectionCommand !== null,
    actions: { ...viewer.actions,
      setDisplayInterval: async (interval: string) => {
        // The active chart owns its display period. The selection coordinator
        // commits that period to the shared controller without moving time.
        intervalTransfers.prepare(workspace.view.document, workspace.view.activeCellId, interval);
        workspace.actions.updateCellSession(workspace.view.activeCellId, {
          ...workspace.view.activeCell.session, interval,
        });
        return null;
      },
    },
  }), [viewer, marketTracks, adapterPending, selectionCommand, intervalTransfers, workspace]);
  useControlCommands(() => replayCommands(runId, controller));
  const integrity = useReplayIntegrityRuntime(runtime, controller, true, true, () => ({
    document: workspace.view.document, windowId: workspace.view.window.id,
    workspaceId: workspace.view.activeWorkspaceId,
  }));
  useControlCommands(() => replayIntegrityCommands(integrity));
  const drawings = useReplayWorkspaceDrawings(runId, workspace.view.activeWorkspaceId, workspace.view.document, integrity);
  const selectionPending = useRef(false);
  const [selectionRevision, setSelectionRevision] = useState(0);
  const [selectionAttempt, setSelectionAttempt] = useState(0);
  const failedSelection = useRef<string | null>(null);
  const controlClock = controller.marketTracks?.global_clock;
  const controlState = replayEffectiveTrainingState(controlClock?.state, runtime.store.state, runtime.store.controllerClientId) ?? "UNAVAILABLE";
  const aiControlBusy = controller.viewerPending || viewer.controlPending !== null || runtime.pendingCommand !== null
    || integrity.review !== null || runtime.store.connectionState !== "connected" || !runtime.store.hasAuthoritativeSnapshot;
  useChartAiControl(workspace, "replay", {
    key: `${runId}:${runtime.store.sessionId}:${runtime.store.revision}:${controlState}:${aiControlBusy}:${controller.viewerState?.semantic_view_revision}`,
    revision: runtime.store.revision, state: controlState, busy: aiControlBusy,
    execute: async (viewId, action) => {
      if (aiControlBusy || !replayOwnsController(runtime.store, runtime.clientInstanceId)) throw Object.assign(new Error("REPLAY_CONTROL_UNAVAILABLE"), { code: "REPLAY_CONTROL_UNAVAILABLE" });
      if (workspace.view.activeCellId !== viewId || !activeTrack || controller.viewerState?.selected_track_id !== activeTrack.track_id
        || !intervalsSemanticallyEquivalent(controller.viewerState.display_interval, workspace.view.activeCell.session.interval)) {
        throw Object.assign(new Error("REPLAY_TARGET_NOT_ACTIVE"), { code: "REPLAY_TARGET_NOT_ACTIVE" });
      }
      if (action === "pause" && controlState === "PAUSED") return;
      if (action === "next_bar" && (controlState !== "PAUSED" || !controlClock?.supported_bases.includes("DISPLAY_BAR"))) {
        throw Object.assign(new Error("REPLAY_ADVANCE_UNAVAILABLE"), { code: "REPLAY_ADVANCE_UNAVAILABLE" });
      }
      const result = await viewer.actions.submitControl(action === "pause" ? "pause" : "advance",
        action === "pause" ? {} : { basis: "DISPLAY_BAR", count: 1 });
      const authority = runtime.replayStore.getAuthoritySnapshot();
      if (authority.sessionId !== result.session_id || authority.revision < result.revision) {
        throw Object.assign(new Error("CONTROL_OUTCOME_UNKNOWN_READ_VIEW"), { code: "CONTROL_OUTCOME_UNKNOWN_READ_VIEW" });
      }
    },
  });
  useLayoutEffect(() => links.updateDocument(workspace.view.document,
    `replay:${runId}:${workspace.view.activeWorkspaceId}`), [links, runId, workspace.view.activeWorkspaceId, workspace.view.document]);
  useEffect(() => {
    if (integrity.review !== null) return;
    if (runtime.phase !== "ACTIVE" || !runtime.store.hasAuthoritativeSnapshot || runtime.store.sessionId === null || runtime.store.virtualTimeMs === null) return;
    if (!selectionCommand || selectionPending.current || adapterPending || viewer.viewerPending || viewer.controlPending || runtime.pendingCommand) return;
    const requestKey = `${selectionCommand.key}:${selectionAttempt}`;
    if (failedSelection.current === requestKey) return;
    selectionPending.current = true;
    const request = selectionCommand.type === "select_track"
      ? viewer.actions.selectTrack(selectionCommand.value)
      : viewer.actions.setDisplayInterval(selectionCommand.value);
    void request.then(() => {
      setError(null);
    }).catch((reason: unknown) => { failedSelection.current = requestKey; setError(String(reason)); })
      .finally(() => {
        selectionPending.current = false;
        // Reconcile the latest active chart after releasing the previous request.
        setSelectionRevision((revision) => revision + 1);
      });
  }, [selectionCommand, viewer, adapterPending, integrity.review, selectionAttempt, selectionRevision, runtime.pendingCommand, runtime.phase, runtime.store.hasAuthoritativeSnapshot, runtime.store.sessionId, runtime.store.virtualTimeMs]);
  // A visible chart requires an advancing track. The server independently pins
  // positions/orders FULL, so hiding a chart never suspends financial processing.
  useEffect(() => {
    if (integrity.review !== null) return;
    if (runtime.phase !== "ACTIVE" || !runtime.store.hasAuthoritativeSnapshot || runtime.store.sessionId === null || runtime.store.virtualTimeMs === null) return;
    if (controller.viewerPending || viewer.controlPending || selectionPending.current) return;
    const needed = tracks.find((track) => track.subscription_tier !== "FULL"
      && workspace.view.layoutCellIds.some((id) => sameMarket(workspace.view.document.cells[id]!, track)));
    if (!needed) return;
    void viewer.actions.setSubscriptionTier(needed.track_id, "FULL").catch((reason: unknown) => setError(String(reason)));
  }, [tracks, viewer, controller.viewerPending, integrity.review, workspace.view.document, workspace.view.layoutCellIds, runtime.phase, runtime.store.hasAuthoritativeSnapshot, runtime.store.sessionId, runtime.store.virtualTimeMs]);
  const openTrack = useCallback(async (trackId: string, target: "current" | "new") => {
    const track = tracks.find((value) => value.track_id === trackId)
      ?? (await api.tracksRun(runId)).tracks.find((value) => value.track_id === trackId);
    if (!track) throw new Error("Replay market is unavailable");
    const session = {
      ...workspace.view.activeCell.session, exchange: track.exchange, marketType: track.market_type, symbol: track.symbol,
    };
    if (target === "new") {
      if (workspace.view.layoutLocked || workspace.view.layoutCellIds.length >= workspace.view.maxCellsPerWindow) {
        throw new Error(t("replay.workspace.splitUnavailable"));
      }
      workspace.actions.splitCell(workspace.view.activeCellId, "columns", "copy", session);
    } else workspace.actions.updateCellSession(workspace.view.activeCellId, session);
  }, [api, runId, tracks, workspace.actions, workspace.view.activeCell.session, workspace.view.activeCellId, workspace.view.layoutCellIds.length, workspace.view.layoutLocked, workspace.view.maxCellsPerWindow]);
  const controls = <ControlButton onClick={() => setPanelOpen((value) => !value)}>
    {t("workspace.tab.workspaces")} · {workspace.view.layoutCellIds.length}
  </ControlButton>;
  return <>
    {import.meta.env.DEV && focusTiming && <span hidden data-replay-focus-cell={focusTiming.id} data-replay-focus-ms={focusTiming.durationMs} />}
    <MarketPageFrame
      skipToChart
      rootRef={pageExportRef}
      topBar={<div ref={hostRefs.topBar} className="replay-workspace-host" />}
      intervalSelector={<div ref={hostRefs.intervalSelector} className="replay-workspace-host" />}
      workspace={<MarketChartWorkspace
        toolbar={<div ref={hostRefs.toolbar} className="replay-workspace-host" />}
        exportOverlay={null}
        rightRail={<div ref={hostRefs.rightRail} className="replay-workspace-host" />}
        chart={<WorkspaceLayoutTree tree={workspace.view.window.layoutTree}
          maximizedCellId={workspace.view.window.maximizedCellId} disabled={workspace.view.layoutLocked}
          onSplitRatioChange={workspace.actions.setLayoutRatio} onCellDrop={workspace.actions.swapCells}
          renderCell={(id, _role, obscured) => {
            const cell = workspace.view.document.cells[id]!;
            const track = tracks.find((value) => sameMarket(cell, value));
            const overlay = normalizeChartAccountOverlay(cell.accountOverlay);
            return <section className={`multi-chart-cell replay-chart-cell${workspace.view.activeCellId === id ? " active" : ""}`}
              data-chart-cell-id={id} data-replay-track-id={track?.track_id} data-obscured={obscured}
              onDragOver={(event) => {
                if (event.dataTransfer.types.includes("application/x-candlescope-replay-track")) {
                  event.preventDefault(); event.stopPropagation(); event.dataTransfer.dropEffect = "copy";
                }
              }}
              onDrop={(event) => {
                const trackId = event.dataTransfer.getData("application/x-candlescope-replay-track");
                if (!trackId) return;
                event.preventDefault(); event.stopPropagation();
                const dropped = tracks.find((candidate) => candidate.track_id === trackId);
                if (!dropped) return;
                workspace.actions.updateCellSession(id, { ...cell.session,
                  exchange: dropped.exchange, marketType: dropped.market_type, symbol: dropped.symbol });
                workspace.actions.setActiveCell(id);
              }}
              tabIndex={0} onPointerDown={() => focusCell(id)} onFocus={() => focusCell(id)}>
              <header className="multi-chart-cell-header" draggable={!workspace.view.layoutLocked}
                onDragStart={(event) => writeChartCellDragData(event.dataTransfer, id)}>
                <strong>{cell.session.symbol}</strong>{track?.contract_price && <ContractPriceTag />}<span>{cell.session.interval}</span>
                <IconButton size="sm" className="multi-chart-cell-drawing-visibility"
                  label={t(cell.drawingsHidden ? "drawing.showAll" : "drawing.hideAll")}
                  icon={<Icon name={cell.drawingsHidden ? "eye-off" : "eye"} size={14} />}
                  pressed={cell.drawingsHidden === true}
                  onPointerDown={event => event.stopPropagation()}
                  onFocus={event => event.stopPropagation()}
                  onClick={() => workspace.actions.setCellDrawingsHidden(id, cell.drawingsHidden !== true)} />
                <IconButton size="sm" className="multi-chart-cell-maximize"
                  label={t(workspace.view.window.maximizedCellId === id ? "chart.restore" : "chart.maximize")}
                  icon={<Icon name={workspace.view.window.maximizedCellId === id ? "minimize" : "maximize"} size={14} />}
                  onClick={() => workspace.actions.toggleMaximize(id)} />
                <WorkspaceCellLayoutMenu portal cellId={id} layoutCellIds={workspace.view.layoutCellIds}
                  appearance={<ChartAppearanceSection targets={buildAppearanceTargets({
                    application: chartSettingsRuntime.settings,
                    setApplication: chartSettingsRuntime.setSettings,
                    cell: cell.chartSettings,
                    setCell: (next) => workspace.actions.updateCellChartSettings(id, next),
                    linkedCharts: resolveChartLinkTargetsForChannel(workspace.view.document, id, "chartStyle").length,
                  })} />}
                  customized={hasCellAppearanceOverride(cell.chartSettings)}
                  maxCellsPerWindow={workspace.view.maxCellsPerWindow} disabled={workspace.view.layoutLocked}
                  onSplit={workspace.actions.splitCell} onClose={workspace.actions.closeCell} onSwap={workspace.actions.swapCells}>
                  <fieldset>
                    <legend>{t("trading.overlay.linkTrades")}</legend>
                    <label>
                      <input type="checkbox" checked={overlay.trades}
                        onChange={event => workspace.actions.updateCellAccountOverlay(id, { ...overlay, trades: event.target.checked })} />
                      {t("trading.overlay.trades")}
                    </label>
                    <label>
                      <input type="checkbox" checked={overlay.positions}
                        onChange={event => workspace.actions.updateCellAccountOverlay(id, { ...overlay, positions: event.target.checked })} />
                      {t("trading.overlay.positions")}
                    </label>
                  </fieldset>
                  <fieldset className="replay-note-filter-settings">
                    <legend>{t("trading.overlay.linkNotes")}</legend>
                    <label>
                      <input type="checkbox" checked={overlay.notes}
                        onChange={event => workspace.actions.updateCellAccountOverlay(id, { ...overlay, notes: event.target.checked })} />
                      {t("trading.overlay.notes")}
                    </label>
                    <ChartNoteFilterFields value={overlay}
                      onChange={value => workspace.actions.updateCellAccountOverlay(id, value)} />
                  </fieldset>
                </WorkspaceCellLayoutMenu>
              </header>
              {track?.adapter_session_id ? <ReplayChartCell key={`${id}:${track.track_id}`} runId={runId} cell={cell} track={track}
                pageExportRef={pageExportRef} pageDrawingExports={pageDrawingExports} exportVisible={!obscured}
                workspace={workspace} controller={controller} pool={pool} globalSettings={chartSettingsRuntime}
                integrity={integrity} links={links} intervalTransfers={intervalTransfers} hosts={hosts} controls={controls} preferences={preferences} noteRevision={noteRevision} onNoteSaved={onNoteSaved} onOpenTrack={openTrack} />
                : <div className="replay-chart-cell-fallback" role="status">{cell.session.symbol} — {tracks.length === 0 ? t("replay.opening") : t("replay.watchlist.noCover")}
                  {tracks.filter((candidate) => candidate.adapter_session_id).map((candidate) => <Button key={candidate.track_id}
                    size="sm" onClick={() => workspace.actions.updateCellSession(id, { ...cell.session,
                      exchange: candidate.exchange, marketType: candidate.market_type, symbol: candidate.symbol })}>
                    {candidate.symbol}
                  </Button>)}
                </div>}
            </section>;
          }} />}
      />}
      featureSurfaces={<><div ref={hostRefs.featureSurfaces} className="replay-workspace-host" />
        {drawings.error && <InlineAlert tone="danger" className="replay-workspace-error"
          action={<Button size="sm" onClick={drawings.retry}>{t("replay.retry")}</Button>}>{drawings.error}</InlineAlert>}
        {drawings.rejected.length > 0 && <InlineAlert tone="warning" className="replay-workspace-error">
          {replayRejectedDrawingsMessage(drawings.rejected)}</InlineAlert>}
        {error && <InlineAlert tone="danger" className="replay-workspace-error"
          action={<Button size="sm" onClick={() => { setError(null); setSelectionAttempt((attempt) => attempt + 1); }}>{t("replay.retry")}</Button>}>{error}</InlineAlert>}
      </>}
      statusBar={<div ref={hostRefs.statusBar} className="replay-workspace-host" />}
    />
    <WorkspacePanel isOpen={panelOpen} onClose={() => setPanelOpen(false)} runtime={panelWorkspace}
      desktop={{ mode: "web", multiWindowEnabled: false, displayCount: 1, error: null }} viewportIssue={links.getViewportIssue()} />
  </>;
}
