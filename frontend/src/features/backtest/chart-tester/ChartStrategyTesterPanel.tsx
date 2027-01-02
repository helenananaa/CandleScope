import { BrowserDesktopLink, desktopReleaseUrl } from "../../../app/BrowserDesktopLink.js";
import { strategyResearchModeHref } from "../research/backtestResearchModes.js";
import { Button, Checkbox, Disclosure, EmptyState, Field, IconButton, InlineAlert, Menu, OptionButton, SegmentedControl, Select, Tabs, buttonClassName, tabId, tabPanelId } from "../../../components/ui/index.js";
import { useNativeAvailability, resolveAvailableStrategyMode } from "../native/useNativeAvailability.js";
import { resolveStrategyTesterMode } from "./chartStrategyMode.js";
import { useControlCommands } from "../../app-control/useControlCommands.js";
import { command } from "../../app-control/commandRegistry.js";
import { bool, choice, empty, nullable, number, object, optional, record, text } from "../../app-control/commandSchema.js";
import type { NativeStrategyCollection } from "../native/nativeStrategyCollection.js";
import { retiredStrategyName, type RetiredStrategyDraft, type RetiredStrategyRecord } from "./retiredPyneStrategy.js";
import { RetiredStrategyDraftList } from "./RetiredStrategyDraftList.js";
import type { StrategyTradeFocus } from "./strategyTradeReview.js";
import {
  Suspense,
  lazy,
  useCallback,
  useEffect,
  useId,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type CSSProperties,
  type KeyboardEvent,
  type PointerEvent as ReactPointerEvent,
} from "react";

import type { ChartSession } from "../../chart-session/chartSessionTypes.js";
import type { ChartStrategyAttachmentRecord } from "../../chart-workspace/chartWorkspaceTypes.js";
import type { ChartContextResolution } from "../backtestApi.js";
import type { RecentRunCompareV1 } from "../backtestTypes.js";
import { t } from "../../../i18n/index.js";
import { PineLibraryInputs } from "../../indicators/PineLibraryInputs.js";
import { NativeAdvancedInputs } from "../native/NativeAdvancedInputs.js";
import { restoreAdvancedInputs } from "../native/nativeInputs.js";
import { StrategyLanguageControls } from "./StrategyLanguageControls.js";
import { strategyLanguageLabel } from "./strategyLanguageLabel.js";
import { StrategyConditionsEditor } from "./StrategyConditionsEditor.js";
import { StrategyParametersEditor } from "./StrategyParametersEditor.js";
import { bpsToPercent } from "../conditions/costUnits.js";
import { validStrategyRunSettings, type StrategyRunSettings } from "../../../shared/strategyRunSettings.js";
import { useLocale } from "../../../i18n/useLocale.js";
import {
  type StrategyDraftAutoSaveState,
  type StrategyDraftCursor,
  type StrategyDraftRecord,
  type StrategyDraftStore,
} from "./StrategyDraftStore.js";
import {
  openPythonStrategyDraft,
  createChartStrategyDraftEditor,
  createChartStrategyDraftId,
  strategyDraftContentRevision,
} from "./chartStrategyTesterDrafts.js";
import { chartStrategyDataErrorCode, chartStrategyQuickPresetIdForMarket } from "./chartStrategyRunRequest.js";
import {
  CHART_STRATEGY_TEMPLATES,
  diagnoseChartStrategyDraft,
  type ChartStrategyDraftIssue,
  type ChartStrategyRunRequest,
  type ChartStrategyTesterEntryState,
} from "./chartStrategyTesterUiModel.js";
import type {
  ChartStrategyTesterState,
  ChartStrategyTesterStatus,
} from "./chartStrategyTesterState.js";
import { resultMatchesChart, type ChartStrategyResultBundle } from "./chartStrategyResultCache.js";
import type { ChartStrategyAutoRunPauseReason } from "./chartStrategyAutoRunCoordinator.js";
import {
  ChartStrategyResultContextBar,
  ChartStrategyResultOverview,
  ChartStrategyTradeList,
  TradeExplanationPopover,
  type TradeExplanationSelection,
} from "./ChartStrategyResultViews.js";
import {
  CHART_STRATEGY_MAX_PANEL_HEIGHT,
  CHART_STRATEGY_MIN_PANEL_HEIGHT,
  clampChartStrategyPanelHeight,
  loadChartStrategyPanelPreferences,
  loadDetachedChartStrategy,
  resolveChartStrategyRunMode,
  saveDetachedChartStrategy,
  saveChartStrategyPanelPreferences,
  type ChartStrategyPanelTab,
} from "./chartStrategyPanelPreferences.js";

import { chartStrategyPricePrecision } from "./chartStrategyResultModel.js";
import { Icon } from "../../../components/icons/Icon.js";
import {
  nativeStrategySwitcherActions,
  nativeStrategySwitcherItems,
  nativeStrategySwitcherRetired,
  useNativeStrategyCollection,
} from "../native/useNativeStrategyCollection.js";

import StrategyDock from "./StrategyDock.js";
import { StrategyDockPane, StrategyDockSlot } from "./StrategyDockSlots.js";
import { StrategySwitcher, type RetiredStrategySwitcherItem, type StrategySwitcherItem } from "./StrategySwitcher.js";

const StrategyScriptWorkspace = lazy(() => import("./StrategyScriptWorkspace.js"));
const NativeStrategyPanel = lazy(() => import("../native/NativeStrategyPanel.js"));
const ContinuousStrategyPanel = lazy(() => import("../continuous/ContinuousStrategyPanel.js"));
import { overlayRunForNative, shownOverlayRun, type ShownRunResult, type StrategyOverlayRun } from "../runResult/useStrategyRunOverlay.js";
import { useReportNavigation } from "../runResult/useReportNavigation.js";
import { RunResultTradeList } from "../runResult/RunResultViews.js";
import { ContractPriceNotice } from "../../symbol-search/ContractPriceBadge.js";
import { CHART_RUN_RESULT_VIEWS_ENABLED, CHART_STRATEGY_FOLLOW_ENABLED } from "./chartStrategyTesterFeature.js";
import { chartFollowStatusLabel, chartFollowStatusTone, type ChartFollowStatus } from "./chartStrategyFollowStatus.js";
import type { SeriesWindowView } from "../../market-data/window/seriesWindowView.js";
import type { ContinuousMode } from "../continuous/continuousTypes.js";
import { forwardSupport } from "../continuous/forwardPine.js";
import { browserHost } from "../../../app/browserHost.js";

type PanelTab = ChartStrategyPanelTab;
const PANEL_TABS: readonly PanelTab[] = ["overview", "trades", "script", "settings"];

const MIN_PANEL_HEIGHT = CHART_STRATEGY_MIN_PANEL_HEIGHT;
const MAX_PANEL_HEIGHT = CHART_STRATEGY_MAX_PANEL_HEIGHT;

function clampPanelHeight(value: number): number {
  return clampChartStrategyPanelHeight(value);
}

function attachmentForDraft(
  record: StrategyDraftRecord,
  session: ChartSession,
): ChartStrategyAttachmentRecord {
  return {
    schemaVersion: 1,
    strategyDraftId: record.id,
    strategyRevisionId: null,
    displayName: record.displayName,
    language: record.language,
    parameters: {},
    rangeMode: "ALL_AVAILABLE",
    customRange: null,
    fidelityPreference: "FAST",
    quickPresetId: chartStrategyQuickPresetIdForMarket(session.marketType),
    autoRun: record.language !== "python",
  };
}

function issueCopy(issue: ChartStrategyDraftIssue): { title: string; detail: string } {
  if (issue.code === "EMPTY_SOURCE") {
    return { title: t("chartTester.issue.emptyTitle"), detail: t("chartTester.issue.emptyDetail") };
  }
  if (issue.code === "UNDECLARED_TARGET") {
    return {
      title: t("chartTester.issue.location", { line: issue.line, column: issue.column }),
      detail: t("chartTester.issue.unknownVariable", { variable: issue.variable ?? "target" }),
    };
  }
  if (issue.code === "SERVER_DIAGNOSTIC") {
    return {
      title: t("chartTester.issue.location", { line: issue.line, column: issue.column }),
      detail: issue.message || t("chartTester.issue.serverDetail"),
    };
  }
  return {
    title: t("chartTester.issue.location", { line: issue.line, column: issue.column }),
    detail: t("chartTester.issue.delimiter", { delimiter: issue.variable ?? "?" }),
  };
}

function runStatusKey(status: ChartStrategyTesterStatus) {
  switch (status) {
    case "DETACHED": return "chartTester.status.detached" as const;
    case "RESOLVING": return "chartTester.status.resolving" as const;
    case "NEEDS_DATA": return "chartTester.status.needs_data" as const;
    case "READY": return "chartTester.status.ready" as const;
    case "QUEUED": return "chartTester.status.queued" as const;
    case "RUNNING": return "chartTester.status.running" as const;
    case "COMPLETED": return "chartTester.status.completed" as const;
    case "STALE": return "chartTester.status.stale" as const;
    case "FAILED": return "chartTester.status.failed" as const;
    case "UNSUPPORTED": return "chartTester.status.unsupported" as const;
  }
}

function autoRunPauseKey(reason: ChartStrategyAutoRunPauseReason) {
  switch (reason) {
    case "FLAG_DISABLED": return "chartTester.autoRun.pause.flag" as const;
    case "USER_DISABLED": return "chartTester.autoRun.pause.user" as const;
    case "WAITING_DEBOUNCE": return "chartTester.autoRun.pause.debounce" as const;
    case "WORKSPACE_QUEUE": return "chartTester.autoRun.pause.queue" as const;
    case "PRECISE_REQUIRES_MANUAL": return "chartTester.autoRun.pause.precise" as const;
    case "NEEDS_DATA_CONFIRMATION": return "chartTester.autoRun.pause.data" as const;
    case "UNSUPPORTED_CONTEXT": return "chartTester.autoRun.pause.unsupported" as const;
    case "BACKEND_BUSY": return "chartTester.autoRun.pause.busy" as const;
    case "PYTHON_CONFIRMATION": return "backtest.trusted" as const;
    case "DRAFT_UNAVAILABLE": return "chartTester.autoRun.pause.draft" as const;
  }
}

export interface ChartStrategyEditorInput {
  cellScope: string;
  draftId: string;
  language: StrategyDraftRecord["language"];
  source: string;
  pythonTrustedConfirmed: boolean;
}

export interface ChartStrategyTesterPanelProps {
  onEditorInput?(input: ChartStrategyEditorInput | null): void;
  signalChart?: import("../../../shared/strategyRunSettings.js").ChartSignalDefinition | undefined;
  cellScope: string;
  session: ChartSession;
  attachment: ChartStrategyAttachmentRecord | null;
  /** A Pyne strategy this chart had attached before PR #105: listed as retired, never run. */
  retiredAttachment?: RetiredStrategyRecord | undefined;
  onRemoveRetiredAttachment?(): void;
  nativeStrategies?: NativeStrategyCollection | undefined;
  strategyTesterMode?: "NATIVE" | "CANDLESCOPE" | undefined;
  onStrategyTesterModeChange?(value: "NATIVE" | "CANDLESCOPE"): void;
  onNativeStrategiesChange?(value: NativeStrategyCollection): void;
  draftStore: StrategyDraftStore;
  onAttachmentChange(attachment: ChartStrategyAttachmentRecord | null): void;
  onEntryStateChange(state: ChartStrategyTesterEntryState): void;
  onRunRequest(request: ChartStrategyRunRequest): void;
  runState: ChartStrategyTesterState;
  resolution: ChartContextResolution | null;
  sourceDiagnostics: Array<Record<string, unknown>>;
  pendingDataDraftRevision: number | null;
  /** A run waits for the chart to finish loading this session's first window (RC 34). */
  waitingForChartData?: boolean;
  result?: ChartStrategyResultBundle | null;
  resultLoading?: boolean;
  resultError?: string | null;
  comparison?: RecentRunCompareV1 | null;
  autoRunPauseReason?: ChartStrategyAutoRunPauseReason | null;
  selectedExplanation?: TradeExplanationSelection | null;
  onSelectExplanation?(selection: TradeExplanationSelection): void;
  onCloseExplanation?(): void;
  onLocateTrade?(timeMs: number): void;
  continuousChartActive?: boolean;
  /** The chart's market has live bars at its interval (ADR-DATA-002 D2c). */
  liveBarsAvailable?: boolean | undefined;
  continuousMarketWindow?: SeriesWindowView | null;
  onRunModeChange?(mode: ContinuousMode): void;
  /** The continuous panel's forward run, for the bridge to overlay in the continuous run modes. */
  onContinuousOverlayRunChange?(run: StrategyOverlayRun | null): void;
  /** The run the chart overlay shows: the native panel's in native mode, otherwise the CandleScope-mode run. */
  onOverlayRunChange?(run: StrategyOverlayRun | null): void;
  /** The CandleScope-mode run to overlay, supplied by the cell bridge: the visible fixed-history result, or the forward run. */
  candleScopeOverlayRun?: StrategyOverlayRun | null;
  /** The run result the bridge loaded for the overlay; shared result views read it (behind a flag). */
  overlayResult?: ShownRunResult | null;
  /**
   * ADR-BACKTEST-015 P4c: the chart keeps its strategy current (FOLLOW) and forward tracking is opened
   * explicitly, instead of choosing among historical, history + live and live only. Off: the run-mode select.
   */
  liveFollow?: boolean;
  /** What the live run keeping the shown result current is doing, when the chart follows one. */
  followStatus?: ChartFollowStatus | null;
  active?: boolean;
  onReviewTrade?(trade: StrategyTradeFocus | null): void;
  onPrepareData(): void;
  onStopObserving(): void;
  onResumeObserving(): void;
  onSourceDirty(): void;
  onClose(): void;
  onOpenAdvanced?(): void;
  onOpenBatchStudy?(): void;
  /** Hand the strategy to the research workspace; `mode` opens a field there (ADR-BACKTEST-015 P5d). */
  onOpenWorkspace?(draft: StrategyDraftRecord, settings?: StrategyRunSettings, mode?: "precise" | "robust"): void | Promise<void>;
}

const HOST_STRATEGY_ID = "__candlescope_host__";
const RETIRED_ATTACHMENT_ID = "__retired_attachment__";

export default function ChartStrategyTesterPanel(props: ChartStrategyTesterPanelProps) {
  const [localMode, setMode] = useState(() => resolveStrategyTesterMode(props.strategyTesterMode, !!props.attachment));
  const availability = useNativeAvailability();
  const [modeChosen, setModeChosen] = useState(false);
  const mode = resolveAvailableStrategyMode(props.strategyTesterMode ?? localMode, availability, modeChosen);
  const [visited, setVisited] = useState(() => new Set([mode]));
  const strategies = useNativeStrategyCollection(props.nativeStrategies, props.onNativeStrategiesChange, props.cellScope);
  useControlCommands(() => ({ id: `strategy-mode:${props.cellScope}`, title: "Chart strategy engine mode", context: () => ({ session: props.session, mode }), snapshot: () => ({ mode }), commands: [
    command("mode", "Switch strategy mode and mount its existing panel.", object({ mode: choice(["NATIVE", "CANDLESCOPE"]) }), ({ mode }) => { setMode(mode); props.onStrategyTesterModeChange?.(mode); setVisited((items) => new Set([...items, mode])); }),
  ] }));
  useLocale();
  const onOverlayRunChange = props.onOverlayRunChange;
  const openingPython = useRef<symbol | null>(null);
  useLayoutEffect(() => () => { openingPython.current = null; }, [props.cellScope, props.attachment, mode]);
  const [nativeOverlayRun, setNativeOverlayRun] = useState<StrategyOverlayRun | null>(null);
  const handleNativeRunChange = useCallback((run: Parameters<typeof overlayRunForNative>[0]) => {
    setNativeOverlayRun(overlayRunForNative(run));
  }, []);
  // B-333b: a Pine strategy in the native list that tracks forward shows its forward run instead.
  const [nativeForwardRun, setNativeForwardRun] = useState<StrategyOverlayRun | null>(null);
  const shown = shownOverlayRun(mode, nativeForwardRun ?? nativeOverlayRun, props.candleScopeOverlayRun ?? null);
  useEffect(() => { onOverlayRunChange?.(shown); }, [onOverlayRunChange, shown]);
  const switchMode = (next: typeof mode) => {
    setModeChosen(true);
    setMode(next);
    props.onStrategyTesterModeChange?.(next);
    setVisited((items) => new Set([...items, mode, next]));
  };
  // ADR-BACKTEST-015 P4c: one list of the chart's strategies, each named by its language; the engine follows from it.
  const strategyList = props.liveFollow ?? CHART_STRATEGY_FOLLOW_ENABLED;
  const items: StrategySwitcherItem[] = [
    ...nativeStrategySwitcherItems(strategies),
    {
      id: HOST_STRATEGY_ID,
      ...(strategyList ? {
        name: props.attachment?.displayName ?? t("strategyList.python"),
        meta: props.attachment ? strategyLanguageLabel(props.attachment.language) : "",
      } : {
        // The host-matching tester is one more strategy on this chart, not a separate mode to learn.
        name: props.attachment?.displayName ?? t("native.hostMode"),
        meta: props.attachment ? t("native.hostMode") : "",
      }),
      running: ["RESOLVING", "QUEUED", "RUNNING"].includes(props.runState.status),
    },
  ];
  const actions = nativeStrategySwitcherActions(strategies)
    .filter((action) => mode === "NATIVE" || action.id === "add" || action.id === "compare")
    .map((action) => ({ ...action, ...(strategyList && action.id === "add" ? { label: t("strategyList.addPine") } : {}),
      onSelect: () => { switchMode("NATIVE"); action.onSelect(); } }));
  const retired: RetiredStrategySwitcherItem[] = [
    ...nativeStrategySwitcherRetired(strategies),
    ...(props.retiredAttachment ? [{
      id: RETIRED_ATTACHMENT_ID,
      name: retiredStrategyName(props.retiredAttachment) || t("strategyCollection.default"),
      ...(props.onRemoveRetiredAttachment ? { onRemove: props.onRemoveRetiredAttachment } : {}),
    }] : []),
  ];
  const identity = <StrategySwitcher items={items} retired={retired} actions={actions}
    activeId={mode === "NATIVE" ? strategies.collection.activeId : HOST_STRATEGY_ID}
    onSelect={(id) => {
      if (id === HOST_STRATEGY_ID) { switchMode("CANDLESCOPE"); return; }
      strategies.select(id);
      switchMode("NATIVE");
    }}
    renaming={mode === "NATIVE" && strategies.renaming} onRename={strategies.rename} />;
  return <StrategyDock key={props.cellScope} identity={identity} onClose={props.onClose}>
    {(mode === "NATIVE" || visited.has("NATIVE")) && <StrategyDockPane hidden={mode !== "NATIVE"}>
      <Suspense fallback={<p className="strategy-dock-empty">{t("native.loading")}</p>}>
        <NativeStrategyPanel key={`${props.session.exchange}:${props.session.marketType}:${props.session.symbol}:${props.session.interval}`} {...props}
          strategyList={strategyList}
          {...(strategyList ? {} : { onSelectPython: () => {
            const operation = Symbol();
            openingPython.current = operation;
            void openPythonStrategyDraft(props.draftStore, props.attachment?.strategyDraftId ?? null).then((record) => {
              if (openingPython.current !== operation) return;
              props.onAttachmentChange(attachmentForDraft(record, props.session));
              switchMode("CANDLESCOPE");
            });
          } })}
          strategies={strategies} active={props.active !== false && mode === "NATIVE"} shownOnChart={mode === "NATIVE"} docked
          {...(onOverlayRunChange ? { onRunChange: handleNativeRunChange, onForwardOverlayRunChange: setNativeForwardRun } : {})} />
      </Suspense>
    </StrategyDockPane>}
    {(mode === "CANDLESCOPE" || visited.has("CANDLESCOPE")) && <StrategyDockPane hidden={mode !== "CANDLESCOPE"}>
      {availability === "error" && <StrategyDockSlot name="notice"><InlineAlert>{t(browserHost() ? "browser.scripts.desktopOnly" : "indicator.editor.runtimeUnavailableHelp")}</InlineAlert></StrategyDockSlot>}
      {availability === "unavailable" && <StrategyDockSlot name="notice"><InlineAlert>{t("native.platformHelp")}</InlineAlert></StrategyDockSlot>}
      <CandleScopeStrategyTesterPanel {...props} active={props.active !== false && mode === "CANDLESCOPE"}
        continuousChartActive={mode === "CANDLESCOPE" && !!props.continuousChartActive} />
    </StrategyDockPane>}
  </StrategyDock>;
}

export function CandleScopeStrategyTesterPanel({
  cellScope,
  session,
  attachment,
  draftStore,
  onAttachmentChange,
  onEntryStateChange,
  onRunRequest,
  runState,
  resolution,
  sourceDiagnostics,
  pendingDataDraftRevision,
  waitingForChartData = false,
  result: loadedResult = null,
  resultLoading = false,
  resultError = null,
  comparison = null,
  autoRunPauseReason = null,
  selectedExplanation = null,
  onSelectExplanation = () => undefined,
  onCloseExplanation = () => undefined,
  onLocateTrade = () => undefined,
  continuousChartActive,
  liveBarsAvailable,
  continuousMarketWindow,
  onRunModeChange,
  onContinuousOverlayRunChange,
  onReviewTrade,
  active = true,
  onPrepareData,
  onStopObserving,
  onResumeObserving,
  onSourceDirty,
  onEditorInput,
  onClose,
  onOpenAdvanced,
  onOpenBatchStudy,
  onOpenWorkspace,
  overlayResult = null,
  liveFollow = CHART_STRATEGY_FOLLOW_ENABLED,
  followStatus = null,
}: ChartStrategyTesterPanelProps) {
  const locale = useLocale();
  // A stale report from another market must not offer location or review actions.
  const result = loadedResult && resultMatchesChart(loadedResult, session) ? loadedResult : null;
  // ADR-BACKTEST-015 P1c: the shared views show the host run only when the loaded result is this run's,
  // or the FOLLOW run that keeps it current (P4b).
  const sharedResult = CHART_RUN_RESULT_VIEWS_ENABLED
    && (overlayResult?.run.family === "host" || overlayResult?.run.family === "follow") ? overlayResult : null;
  const sharedRunId = sharedResult?.run.followsRunId ?? sharedResult?.run.runId ?? null;
  const [focusMode, setFocusMode] = useState(false);
  const [moreOpen, setMoreOpen] = useState(false);
  const moreRef = useRef<HTMLButtonElement>(null);
  const tabsId = `chart-strategy-tabs-${useId().replace(/:/g, "")}`;
  const [runModePreference, setRunModePreference] = useState(() => loadChartStrategyPanelPreferences(cellScope));
  const runMode = resolveChartStrategyRunMode(runModePreference, attachment);
  useLayoutEffect(() => { onRunModeChange?.(runMode); }, [onRunModeChange, runMode]);
  const chooseRunMode = (next: ContinuousMode) => {
    setRunModePreference((current) => ({ ...current, runMode: next,
      ...(attachment?.strategyDraftId ? { runModeDraftId: attachment.strategyDraftId } : {}),
      ...(next !== "HISTORY" ? { forwardStart: next } : {}) }));
  };
  const [height, setHeight] = useState(() => loadChartStrategyPanelPreferences(cellScope).height);
  const [activeTab, setActiveTab] = useState<PanelTab>(() => (
    attachment ? loadChartStrategyPanelPreferences(cellScope).activeTab : "script"
  ));
  const reportData = sharedRunId === result?.run.run_id ? sharedResult?.result : undefined;
  // A Python FOLLOW run continues the fixed report. Its separate stream ID
  // must not close a view the user opened while live data was connecting.
  const navigation = useReportNavigation(result?.run.run_id, setActiveTab);
  const currentAttachment = attachment;
  const [detachedAttachment, setDetachedAttachment] = useState(() => loadDetachedChartStrategy(cellScope));
  const [restorePending, setRestorePending] = useState(false);
  const [restoreError, setRestoreError] = useState(false);
  const attachmentContext = useRef<object | null>(null);
  useLayoutEffect(() => {
    attachmentContext.current = {};
    return () => { attachmentContext.current = null; };
  }, [active, cellScope, currentAttachment, runMode, session]);
  const [draft, setDraft] = useState<StrategyDraftRecord | null>(null);
  const activeDraft = draft?.id === currentAttachment?.strategyDraftId ? draft : null;
  const forward = forwardSupport(activeDraft?.language, currentAttachment?.signalChart);
  const [source, setSource] = useState("");
  const [pythonApproval, setPythonApproval] = useState<string | null>(null);
  const approvalKey = JSON.stringify([activeDraft?.id, activeDraft?.language, source]);
  const pythonTrustedConfirmed = pythonApproval === approvalKey;
  const editorId = activeDraft?.id;
  const editorLanguage = activeDraft?.language;
  useLayoutEffect(() => {
    if (!editorId || !editorLanguage || !onEditorInput) return;
    onEditorInput({ cellScope, draftId: editorId, language: editorLanguage, source, pythonTrustedConfirmed });
    return () => onEditorInput(null);
  }, [cellScope, editorId, editorLanguage, onEditorInput, pythonTrustedConfirmed, source]);
  const [cursor, setCursor] = useState<StrategyDraftCursor | null>(null);
  const [saveState, setSaveState] = useState<StrategyDraftAutoSaveState>("IDLE");
  const [issues, setIssues] = useState<ChartStrategyDraftIssue[]>([]);
  const [focusIssue, setFocusIssue] = useState<ChartStrategyDraftIssue | null>(null);
  const [focusOnMount, setFocusOnMount] = useState(false);
  const [runReady, setRunReady] = useState(false);
  const [recentDrafts, setRecentDrafts] = useState<StrategyDraftRecord[]>([]);
  // Pyne drafts from builds before PR #105: listed as retired, never opened or run; the user may delete them.
  const [retiredDrafts, setRetiredDrafts] = useState<RetiredStrategyDraft[]>([]);
  const [retiredDeleteFailed, setRetiredDeleteFailed] = useState(false);
  const resizeCleanupRef = useRef<(() => void) | null>(null);
  const editorRef = useRef<ReturnType<typeof createChartStrategyDraftEditor> | null>(null);
  const failedCreation = useRef<StrategyDraftRecord | null>(null);
  const editSource = useCallback((value: string) => {
    if (!editorRef.current?.edit(value)) return;
    setRunReady(false);
    onSourceDirty();
  }, [onSourceDirty]);
  const moveCursor = useCallback((value: StrategyDraftCursor) => {
    editorRef.current?.setCursor(value);
    setCursor(value);
  }, []);

  useEffect(() => () => resizeCleanupRef.current?.(), []);
  useEffect(() => {
    saveChartStrategyPanelPreferences(cellScope, { ...runModePreference, height, activeTab });
  }, [activeTab, cellScope, height, runModePreference]);
  const resultCacheKey = result?.cacheKey ?? null;
  useEffect(() => {
    if (!resultCacheKey) return undefined;
    const timer = window.setTimeout(() => setActiveTab("overview"), 0);
    return () => window.clearTimeout(timer);
  }, [resultCacheKey]);
  useLayoutEffect(() => {
    const draftId = currentAttachment?.strategyDraftId;
    setPythonApproval(null);
    if (!draftId) return undefined;
    const unsaved = failedCreation.current?.id === draftId ? failedCreation.current : null;
    if (unsaved) failedCreation.current = null;
    const editor = createChartStrategyDraftEditor(draftStore, draftId, (view, text, position) => {
      setDraft(view.record);
      setSource(text);
      setCursor(position);
      setSaveState(view.saveState);
      const key = JSON.stringify([view.record?.id, view.record?.language, text]);
      setPythonApproval((approval) => approval === key ? approval : null);
    }, unsaved?.source);
    editorRef.current = editor;
    const flush = () => { void editor.flush()?.catch(() => undefined); };
    window.addEventListener("beforeunload", flush);
    return () => {
      window.removeEventListener("beforeunload", flush);
      editorRef.current = null;
      editor.close();
    };
  }, [cellScope, currentAttachment?.strategyDraftId, draftStore]);

  useEffect(() => {
    if (!activeDraft) return undefined;
    const timer = window.setTimeout(() => setIssues(diagnoseChartStrategyDraft(source, { language: activeDraft.language })), 320);
    return () => window.clearTimeout(timer);
  }, [activeDraft, source]);

  const serverIssues = useMemo<ChartStrategyDraftIssue[]>(() => sourceDiagnostics.map((item) => ({
    code: "SERVER_DIAGNOSTIC",
    line: Math.max(1, Number(item.line ?? 1)),
    column: Math.max(1, Number(item.column ?? 1)),
    endColumn: Math.max(2, Number(item.column ?? 1) + 1),
    variable: null,
    message: String(item.message ?? t("chartTester.issue.serverDetail")),
  })), [sourceDiagnostics]);
  const visibleIssues = activeDraft ? [...issues, ...serverIssues] : [];

  useEffect(() => {
    const primaryServerIssue = serverIssues[0];
    if (!primaryServerIssue) return;
    const timer = window.setTimeout(() => {
      setActiveTab("script");
      setFocusIssue(primaryServerIssue);
    }, 0);
    return () => window.clearTimeout(timer);
  }, [serverIssues]);

  useEffect(() => {
    if (!currentAttachment) onEntryStateChange("unattached");
    else if (visibleIssues.length > 0 || runState.status === "FAILED" || runState.status === "UNSUPPORTED") {
      onEntryStateChange("error");
    }
    else if (saveState === "SAVING") onEntryStateChange("saving");
    else if (runReady || runState.status === "COMPLETED") onEntryStateChange("ready");
    else onEntryStateChange("editing");
  }, [currentAttachment, onEntryStateChange, runReady, runState.status, saveState, visibleIssues.length]);

  const refreshRecent = useCallback(() => {
    // In the strategy list this is the Python strategy: Pine strategies are their own list entries (P4c).
    void draftStore.recent(8).then((records) => setRecentDrafts(liveFollow ? records.filter((record) => record.language === "python") : records))
      .catch(() => setRecentDrafts([]));
    void draftStore.retired().then(setRetiredDrafts, () => setRetiredDrafts([]));
  }, [draftStore, liveFollow]);

  const deleteRetiredDraft = useCallback((id: string) => {
    setRetiredDeleteFailed(false);
    void draftStore.removeRetired(id)
      .catch(() => setRetiredDeleteFailed(true))
      .finally(refreshRecent);
  }, [draftStore, refreshRecent]);

  useEffect(() => {
    refreshRecent();
  }, [refreshRecent]);

  const attachRecord = useCallback((
    record: StrategyDraftRecord,
    shouldFocus: boolean,
    restoredAttachment?: ChartStrategyAttachmentRecord,
  ) => {
    const nextAttachment = restoredAttachment ?? attachmentForDraft(record, session);
    setActiveTab("script");
    setFocusOnMount(shouldFocus);
    setRunReady(false);
    onAttachmentChange(nextAttachment);
  }, [onAttachmentChange, session]);

  const changeLanguage = (language: StrategyDraftRecord["language"]) => {
    const editor = editorRef.current;
    setPythonApproval(null);
    void editor?.flush(language)?.then((record) => {
      if (editorRef.current === editor) attachRecord(record, false);
    }, () => undefined);
  };

  const creating = useRef<string | null>(null);
  const createDraft = useCallback(async (
    displayName: string,
    sourceText: string,
    shouldFocus: boolean,
    language: StrategyDraftRecord["language"] = "python",
  ) => {
    const context = attachmentContext.current;
    const id = createChartStrategyDraftId();
    creating.current = id;
    const ownsAttachment = () => context && attachmentContext.current === context && creating.current === id;
    try {
      const record = await draftStore.save({
        id,
        displayName,
        language,
        source: sourceText,
        cursor: { line: 1, column: 1 },
      });
      if (ownsAttachment()) attachRecord(record, shouldFocus);
    } catch {
      if (!ownsAttachment()) return;
      const failed = draftStore.snapshot(id);
      if (failed.record) {
        failedCreation.current = failed.record;
        attachRecord(failed.record, shouldFocus);
      }
    }
  }, [attachRecord, draftStore]);

  const run = useCallback(() => {
    if (browserHost()) {
      window.open(desktopReleaseUrl, "_blank", "noopener,noreferrer");
      return;
    }
    if (!activeDraft || !currentAttachment) return;
    if (activeDraft.language === "python" && !pythonTrustedConfirmed) return;
    if (!validStrategyRunSettings({ ...currentAttachment, rangeMode: currentAttachment.rangeMode === "VISIBLE" ? "CUSTOM" : currentAttachment.rangeMode })) {
      setActiveTab("settings");
      return;
    }
    const nextIssues = diagnoseChartStrategyDraft(source, { language: activeDraft.language, requireSource: true });
    setIssues(nextIssues);
    setRunReady(false);
    if (nextIssues[0]) {
      setActiveTab("script");
      setFocusIssue(nextIssues[0]);
      onEntryStateChange("error");
      return;
    }
    onRunRequest({
      cellScope,
      session: { ...session },
      draftId: activeDraft.id,
      draftContentRevision: strategyDraftContentRevision(source),
      displayName: activeDraft.displayName,
      language: activeDraft.language,
      pythonTrustedConfirmed,
      source,
      attachment: {
        ...currentAttachment,
        parameters: { ...currentAttachment.parameters },
        quickPresetId: chartStrategyQuickPresetIdForMarket(session.marketType),
      },
    });
    setRunReady(true);
    onEntryStateChange("ready");
  }, [activeDraft, cellScope, currentAttachment, onEntryStateChange, onRunRequest, session, source, pythonTrustedConfirmed]);

  const retrySave = useCallback(() => {
    void editorRef.current?.retry()?.catch(() => undefined);
  }, []);

  const persistCurrentDraft = useCallback(async () => {
    if (!activeDraft) throw new Error("DRAFT_UNAVAILABLE");
    const record = await (editorRef.current?.retry() ?? draftStore.waitForSave(activeDraft.id));
    if (!record) throw new Error("DRAFT_UNAVAILABLE");
    return record;
  }, [activeDraft, draftStore]);

  async function detachStrategy() {
    if (!currentAttachment || !activeDraft) throw new Error(t("continuous.draftUnavailable"));
    const context = attachmentContext.current;
    const editor = editorRef.current;
    const edit = editor?.source;
    const position = editor?.cursor;
    await persistCurrentDraft();
    if (!context || attachmentContext.current !== context) return;
    if (edit !== editor?.source || position !== editor?.cursor) throw new Error(t("continuous.detachChanged"));
    if (!saveDetachedChartStrategy(cellScope, currentAttachment)) throw new Error(t("continuous.storage"));
    setDetachedAttachment(currentAttachment);
    setRestoreError(false);
    setPythonApproval(null);
    onAttachmentChange(null);
  }

  async function restoreStrategy() {
    const id = detachedAttachment?.strategyDraftId;
    if (!id || restorePending) return;
    const context = attachmentContext.current;
    setRestorePending(true);
    setRestoreError(false);
    try {
      const view = await draftStore.load(id);
      if (!context || attachmentContext.current !== context) return;
      if (view.record?.id !== id || view.record.language !== detachedAttachment.language) {
        setRestoreError(true);
        return;
      }
      setPythonApproval(null);
      attachRecord(view.record, false, detachedAttachment);
    } catch {
      if (attachmentContext.current === context) setRestoreError(true);
    } finally {
      setRestorePending(false);
    }
  }

  const handoffOperation = useRef<Promise<void> | null>(null);
  const openWorkspace = useCallback((settings?: StrategyRunSettings, mode?: "precise" | "robust"): Promise<void> => {
    if (handoffOperation.current) return handoffOperation.current;
    if (!activeDraft || !onOpenWorkspace) return Promise.reject(new Error("DRAFT_UNAVAILABLE"));
    const operation = persistCurrentDraft().then((saved) => onOpenWorkspace(saved, settings, mode));
    handoffOperation.current = operation;
    void operation.catch(() => setSaveState("ERROR")).finally(() => {
      if (handoffOperation.current === operation) handoffOperation.current = null;
    });
    return operation;
  }, [activeDraft, onOpenWorkspace, persistCurrentDraft]);
  // Research opens in the workspace with this strategy and its result (ADR-BACKTEST-015 P5d); the research tool is gone.
  const openAdvanced = onOpenWorkspace && activeDraft ? () => { void openWorkspace(undefined, "precise").catch(() => undefined); } : onOpenAdvanced;
  const openBatchStudy = onOpenWorkspace && activeDraft ? () => { void openWorkspace(undefined, "robust").catch(() => undefined); } : onOpenBatchStudy;

  const beginResize = useCallback((event: ReactPointerEvent<HTMLDivElement>) => {
    event.preventDefault();
    const startY = event.clientY;
    const startHeight = height;
    const handleMove = (moveEvent: PointerEvent) => {
      setHeight(clampPanelHeight(startHeight + startY - moveEvent.clientY));
    };
    const finish = () => {
      window.removeEventListener("pointermove", handleMove);
      window.removeEventListener("pointerup", finish);
      resizeCleanupRef.current = null;
    };
    resizeCleanupRef.current?.();
    resizeCleanupRef.current = finish;
    window.addEventListener("pointermove", handleMove);
    window.addEventListener("pointerup", finish, { once: true });
  }, [height]);

  const handleResizeKey = useCallback((event: KeyboardEvent<HTMLDivElement>) => {
    const delta = event.key === "ArrowUp" ? 16 : event.key === "ArrowDown" ? -16 : 0;
    if (delta !== 0) {
      event.preventDefault();
      setHeight((current) => clampPanelHeight(current + delta));
    } else if (event.key === "Home") {
      event.preventDefault();
      setHeight(MIN_PANEL_HEIGHT);
    } else if (event.key === "End") {
      event.preventDefault();
      setHeight(clampPanelHeight(MAX_PANEL_HEIGHT));
    }
  }, []);

  const saveLabel = useMemo(() => {
    if (!currentAttachment) return t("chartTester.autosave.none");
    if (saveState === "ERROR") return t("chartTester.autosave.error");
    if (saveState === "SAVING") return t("chartTester.autosave.saving");
    if (activeDraft && activeDraft.source !== source) return t("chartTester.autosave.editing");
    return t("chartTester.autosave.saved");
  }, [activeDraft, currentAttachment, saveState, source]);

  const panelStyle = { "--chart-strategy-panel-height": `${height}px` } as CSSProperties;
  const showEditor = activeTab === "script" && activeDraft !== null;
  const runBusy = ["RESOLVING", "QUEUED", "RUNNING"].includes(runState.status);
  const pendingDataMatchesSource = runState.status === "NEEDS_DATA"
    && (activeDraft?.language !== "python" || pythonTrustedConfirmed)
    && pendingDataDraftRevision === strategyDraftContentRevision(source);
  useControlCommands(() => ({ id: `host-chart-strategy:${cellScope}`, title: "Chart host strategy draft and run", context: () => ({ session, attachment, draftId: activeDraft?.id, source, runState, active }),
    snapshot: () => ({ session, attachment, draftId: activeDraft?.id, source, saveState, issues, runState, resolution, activeTab, height, focusMode, active, pendingDataMatchesSource, waitingForChartData, recentDrafts: recentDrafts.map((item) => ({ id: item.id, displayName: item.displayName, language: item.language })), retiredDrafts }), commands: [
      command("view", "Select host editor/tab and focus preference.", object({ tab: optional(choice(["script", "overview", "trades", "settings"])), focused: optional(bool), height: optional(number(0, 4096)) }), (input) => { if (input.tab) setActiveTab(input.tab); if (input.focused !== undefined) setFocusMode(input.focused); if (input.height !== undefined) setHeight(clampPanelHeight(input.height)); }),
      command("createDraft", "Create a persisted host strategy draft using the UI draft store.", object({ name: text(128), source: text(48000, 0) }), ({ name, source }) => createDraft(name, source, false), { available: () => !runBusy && active }),
      command("template", "Create a draft from a known host template.", object({ templateId: text(128) }), ({ templateId }) => { const item = CHART_STRATEGY_TEMPLATES.find((item) => item.id === templateId); if (!item) throw new Error("TEMPLATE_UNAVAILABLE"); return createDraft(item.displayName, item.source, false); }, { available: () => !runBusy && active }),
      command("selectDraft", "Attach a listed recent host draft.", object({ draftId: text(128) }), ({ draftId }) => { const item = recentDrafts.find((item) => item.id === draftId); if (!item) throw new Error("DRAFT_UNAVAILABLE"); attachRecord(item, false); }, { available: () => !runBusy && active }),
      command("source", "Edit source through autosave and invalidate the previous run input.", object({ source: text(48000, 0) }), ({ source }) => editSource(source), { available: () => !!activeDraft && !runBusy && active }),
      command("save", "Retry saving the current host draft.", empty, retrySave, { available: () => !!activeDraft }),
      command("configure", "Edit validated host run settings while preserving draft attachment identity.", object({ rangeMode: choice(["ALL_AVAILABLE", "CUSTOM"]), customRange: nullable(object({ startMs: number(0, 1e15, true), endMs: number(0, 1e15, true) })), parameters: optional(record), fidelityPreference: optional(choice(["FAST", "PRECISE"])), autoRun: optional(bool), executionOverrides: optional(object({ initialBalance: text(64), equityPercent: text(64), leverage: text(64), feeBps: text(64), slippageBps: text(64) })) }), (value) => { if (!currentAttachment || !validStrategyRunSettings(value)) throw new Error("RUN_SETTINGS_INVALID"); const { executionOverrides: _previous, ...base } = currentAttachment; void _previous; onAttachmentChange({ ...base, ...value }); }, { available: () => !!activeDraft && !runBusy && active }),
      command("run", "Run the current draft using the UI diagnostics/session ownership path.", empty, run, { available: () => !!activeDraft && !runBusy && active }),
      command("prepare", "Confirm preparation for the current matching missing-data draft.", empty, onPrepareData, { available: () => pendingDataMatchesSource && active }),
      command("stopObserving", "Stop observing a server run through the UI lifecycle action.", empty, onStopObserving, { interrupt: true }),
      command("resumeObserving", "Resume server-run observation.", empty, onResumeObserving),
      command("openAdvanced", "Open this strategy in the research workspace (run settings and details).", empty, () => openAdvanced?.(), { available: () => !!openAdvanced }),
      command("openBatchStudy", "Open this strategy's robustness check in the research workspace.", empty, () => openBatchStudy?.(), { available: () => !!openBatchStudy }),
      command("openWorkspace", "Save the current code and open an independent research experiment.", empty, () => openWorkspace(), { available: () => runMode === "HISTORY" && !!onOpenWorkspace && !!activeDraft && active }),
      command("forward", "Open forward tracking from a past date (HISTORY_LIVE) or from now (LIVE_ONLY), or go back to the chart (null).", object({ start: nullable(choice(["HISTORY_LIVE", "LIVE_ONLY"])) }), ({ start }) => chooseRunMode(start ?? "HISTORY"), { available: () => liveFollow && !!activeDraft && forward.supported && active }),
      command("close", "Close the host strategy panel.", empty, onClose),
    ] }));
  const runLabel = waitingForChartData
    ? t("chartTester.run.waitingForChart")
    : pendingDataMatchesSource
    ? t("chartTester.prepareDataRun")
    : runState.status === "RESOLVING"
      ? t("chartTester.run.resolving")
      : runState.status === "QUEUED"
        ? t("chartTester.run.queued")
        : runState.status === "RUNNING"
          ? t("chartTester.run.running")
          : t("chartTester.run");
  const canResume = Boolean(runState.activeRunId)
    && !runBusy
    && runState.status !== "COMPLETED";
  const costPreset = resolution?.cost_preset;
  const accountPreset = resolution?.account_execution_preset;
  const rangeText = resolution?.coverage.requested_start_ms != null
    && resolution.coverage.requested_end_ms != null
    ? t("chartTester.settings.dateAbsolute", {
      start: new Date(resolution.coverage.requested_start_ms).toLocaleDateString(locale),
      end: new Date(resolution.coverage.requested_end_ms).toLocaleDateString(locale),
    })
    : currentAttachment?.rangeMode === "ALL_AVAILABLE"
      ? t("chartTester.settings.allAvailable")
      : t("chartTester.settings.selectedRange");
  const actionableCopy = useMemo(() => {
    const code = runState.actionableError?.code ?? "";
    if (!code) return null;
    if (code.includes("FEE") || code.includes("PRESET")) {
      return { message: t("chartTester.error.fee"), action: t("chartTester.error.action.settings") };
    }
    if (code.includes("INTERVAL")) {
      return { message: t("chartTester.error.interval"), action: t("chartTester.error.action.interval") };
    }
    if (code.includes("FIDELITY")) {
      return { message: t("chartTester.error.fidelity"), action: t("chartTester.error.action.fast") };
    }
    if (code.includes("PROVIDER") || code.includes("SMOKE")) {
      return { message: t("chartTester.error.strategy"), action: t("chartTester.error.action.strategy") };
    }
    if (chartStrategyDataErrorCode(code)) {
      return { message: t("chartTester.error.data"), action: t("chartTester.error.action.retry") };
    }
    if (code.includes("BUDGET") || code === "RUN_CAPACITY_EXCEEDED") {
      return { message: t("chartTester.error.busy"), action: t("chartTester.error.action.wait") };
    }
    return { message: t("chartTester.error.backend"), action: t("chartTester.error.action.retry") };
  }, [runState.actionableError?.code]);

  const stale = runState.status === "STALE" || !runState.projectionVisible;
  const saveVisible = currentAttachment !== null && (saveState === "ERROR" || saveState === "SAVING"
    || (activeDraft !== null && activeDraft.source !== source));
  const showStatus = !["READY", "DETACHED", "COMPLETED", "STALE"].includes(runState.status);

  return (
    <section
      id="chart-strategy-tester-panel"
      className="chart-strategy-tester-panel"
      style={panelStyle}
      aria-label={t("chartTester.panelAria")}
      data-chart-strategy-panel
      data-focus-mode={focusMode ? "true" : "false"}
      onKeyDownCapture={(event) => {
        if (event.key === "Escape") {
          event.preventDefault();
          onClose();
        }
      }}
    >
      <div
        className="chart-strategy-resize-handle"
        role="separator"
        tabIndex={0}
        aria-label={t("chartTester.resize")}
        aria-orientation="horizontal"
        aria-valuemin={MIN_PANEL_HEIGHT}
        aria-valuemax={MAX_PANEL_HEIGHT}
        aria-valuenow={height}
        onPointerDown={beginResize}
        onKeyDown={handleResizeKey}
      />
      {!liveFollow && <div className="continuous-mode">
        <Field label={t("continuous.mode")}>
          <Select size="sm" value={runMode} onChange={(event) => {
            const next = event.target.value as ContinuousMode;
            setRunModePreference({ height, activeTab, runMode: next,
              ...(currentAttachment?.strategyDraftId ? { runModeDraftId: currentAttachment.strategyDraftId } : {}) });
          }}>
            <option value="HISTORY">{t("continuous.history")}</option><option value="HISTORY_LIVE">{t("continuous.historyLive")}</option><option value="LIVE_ONLY">{t("continuous.liveOnly")}</option>
          </Select>
        </Field>
      </div>}
      {liveFollow && runMode !== "HISTORY" && currentAttachment && <div className="continuous-mode strategy-forward-bar" data-testid="strategy-forward-bar">
        <strong>{t("strategyForward.title")}</strong>
        <SegmentedControl size="sm" label={t("strategyForward.start")} value={runMode}
          options={[{ value: "HISTORY_LIVE", label: t("strategyForward.fromDate") }, { value: "LIVE_ONLY", label: t("strategyForward.fromNow") }]}
          onChange={(value) => chooseRunMode(value)} />
        <Button size="sm" variant="ghost" onClick={() => chooseRunMode("HISTORY")}>{t("strategyForward.back")}</Button>
      </div>}
      {runMode === "HISTORY" || !currentAttachment ? <>
      {currentAttachment && <StrategyDockSlot name="tabs">
        <Tabs id={tabsId} className="strategy-dock-view-tabs" label={t("chartTester.tabsAria")} value={activeTab} onChange={tab => { navigation.leave(); setActiveTab(tab); }}
          tabs={PANEL_TABS.map((tab) => ({ value: tab, label: t(tab === "trades" ? "strategyPanel.trades" : `chartTester.tab.${tab}`) }))} />
      </StrategyDockSlot>}
      <StrategyDockSlot name="actions">
        <div className="strategy-dock-run">
          {result && followStatus && (
            <span role="status" className="strategy-run-status" data-status={chartFollowStatusTone(followStatus.state)}
              data-follow-state={followStatus.state} data-testid="chart-strategy-follow-status">
              <i aria-hidden="true" />{chartFollowStatusLabel(followStatus)}
            </span>
          )}
          {saveVisible && <span className={`chart-strategy-autosave state-${saveState.toLowerCase()}`}>{saveLabel}</span>}
          {saveState === "ERROR" && (
            <Button size="sm" variant="ghost" onClick={retrySave}>{t("chartTester.retrySave")}</Button>
          )}
          {currentAttachment && showStatus && (
            <span role="status" className="strategy-run-status" data-status={runState.status.toLowerCase()} data-testid="chart-strategy-run-status"
              data-waiting-for-chart={waitingForChartData ? "true" : undefined}>
              <i aria-hidden="true" />{waitingForChartData ? t("chartTester.run.waitingForChart") : t(runStatusKey(runState.status))}
            </span>
          )}
          {runBusy && (runState.activeRunId || waitingForChartData) && (
            <Button size="sm" variant="ghost" data-testid="chart-strategy-stop-observing" onClick={onStopObserving}>
              {t("chartTester.stopObserving")}
            </Button>
          )}
          {canResume && (
            <Button size="sm" variant="ghost" onClick={onResumeObserving}>{t("chartTester.resumeObserving")}</Button>
          )}
          {currentAttachment && (browserHost()
            ? <BrowserDesktopLink feature="strategy" className="ui-btn ui-btn-primary ui-btn-sm" /> :
            <Button
              size="sm"
              variant="primary"
              className="chart-strategy-run-button"
              icon={<Icon name="play" size={11} filled />}
              disabled={runBusy || (activeDraft?.language === "python" && !pythonTrustedConfirmed)}
              data-run-status={runState.status}
              onClick={pendingDataMatchesSource ? onPrepareData : run}
            >
              {runLabel}
            </Button>
          )}
          {currentAttachment && (
            <>
              <IconButton ref={moreRef} size="sm" label={t("report.more")} aria-haspopup="menu" aria-expanded={moreOpen}
                icon={<Icon name="more" size={14} />} onClick={() => setMoreOpen((open) => !open)} />
              <Menu open={moreOpen} onClose={() => setMoreOpen(false)} anchorRef={moreRef} label={t("report.more")} placement="bottom-end"
                items={[
                  ...(result ? [
                    { id: "performance", label: t("strategyPanel.performance"), disabled: !reportData, onSelect: () => navigation.open("performance") },
                    { id: "diagnostics", label: t("strategyDock.diagnostics"), onSelect: () => navigation.open("diagnostics") },
                  ] : []),
                  ...(onOpenWorkspace ? [{ id: "workspace", label: t("ux.openWorkspace"), disabled: !activeDraft || !active,
                    onSelect: () => { void openWorkspace().catch(() => undefined); } }] : []),
                  ...(openAdvanced ? [{ id: "advanced", label: t("chartTester.openAdvanced"), onSelect: openAdvanced }] : []),
                  // Forward tracking keeps its own record from its start; the chart itself follows live bars.
                  // B-333b: Python, or Pine on this chart's own bars; a disabled item says why.
                  ...(liveFollow ? [{ id: "forward", label: t("strategyForward.title"), disabled: !forward.supported || !active,
                    ...(!forward.supported && forward.reason === "PINE_SIGNAL_CHART" ? { hint: t("strategyForward.pineSignalChart") } : {}),
                    onSelect: () => chooseRunMode(runModePreference.forwardStart ?? "HISTORY_LIVE") }] : []),
                  { id: "focus", label: t("chartTester.focusMode"), ...(focusMode ? { icon: <Icon name="check" size={13} /> } : {}),
                    onSelect: () => setFocusMode((focused) => !focused) },
                ]} />
            </>
          )}
        </div>
      </StrategyDockSlot>
      <StrategyDockSlot name="notice">
        {currentAttachment && autoRunPauseReason && (
          <div data-auto-run-pause={autoRunPauseReason}>
            <InlineAlert tone="warning" title={t("chartTester.autoRun.paused")}>{t(autoRunPauseKey(autoRunPauseReason))}</InlineAlert>
          </div>
        )}
        {!result && resultLoading && (
          <InlineAlert>{t("chartTester.result.loading")}</InlineAlert>
        )}
        {!result && resultError && (
          <InlineAlert tone="danger" title={t("chartTester.result.unavailable")}>{resultError}</InlineAlert>
        )}
      </StrategyDockSlot>

      <div className="chart-strategy-tester-body"
        {...(currentAttachment ? { role: "tabpanel", id: tabPanelId(tabsId, activeTab), "aria-labelledby": tabId(tabsId, activeTab) } : {})}>
        {!currentAttachment && (
          <div className="chart-strategy-start">
            <p className="chart-strategy-start-lead">{t("chartTester.startLead", { symbol: session.symbol, interval: session.interval })}</p>
            {detachedAttachment && <div>
              <Button size="sm" disabled={restorePending} onClick={() => { void restoreStrategy(); }}>
                {t("continuous.restoreAttachment", { name: detachedAttachment.displayName })}
              </Button>
            </div>}
            {restoreError && <InlineAlert tone="danger">{t("continuous.draftUnavailable")}</InlineAlert>}
            <div className="chart-strategy-start-columns">
              <section aria-label={t("chartTester.templateTitle")}>
                <h3>{t("chartTester.start.template")}</h3>
                <div className="chart-strategy-start-list">
                  {CHART_STRATEGY_TEMPLATES.map((template) => (
                    <OptionButton key={template.id} variant="row" className="chart-strategy-start-row" onClick={() => void createDraft(template.displayName, template.source, false, template.language)}>
                      <strong>{t(template.nameKey)}</strong>
                      <span>{t(template.descriptionKey)}</span>
                    </OptionButton>
                  ))}
                </div>
              </section>
              <section aria-label={t("chartTester.recentTitle")}>
                <h3>{t("chartTester.start.recent")}</h3>
                {recentDrafts.length === 0 ? (
                  <p className="chart-strategy-start-empty">{t("chartTester.recentEmpty")}</p>
                ) : (
                  <div className="chart-strategy-start-list">
                    {recentDrafts.map((record) => (
                      <OptionButton key={record.id} variant="row" className="chart-strategy-start-row" onClick={() => attachRecord(record, false)}>
                        <strong>{record.displayName}</strong>
                        <span>
                          {strategyLanguageLabel(record.language)}
                          {" · "}
                          <time dateTime={new Date(record.updatedAt).toISOString()}>{new Date(record.updatedAt).toLocaleString(locale)}</time>
                        </span>
                      </OptionButton>
                    ))}
                  </div>
                )}
                <RetiredStrategyDraftList drafts={retiredDrafts} locale={locale} deleteFailed={retiredDeleteFailed}
                  onDelete={deleteRetiredDraft} />
              </section>
            </div>
            <footer className="chart-strategy-start-footer">
              <Button size="sm" icon={<Icon name="plus" size={12} />} onClick={() => void createDraft(t("chartTester.untitled"), "", true)}>
                {t("chartTester.start.paste")}
              </Button>
              <p className="chart-strategy-privacy">{t("chartTester.privacy")}</p>
              {openAdvanced ? (
                <Button size="sm" variant="ghost" onClick={openAdvanced}>{t("chartTester.openAdvanced")}</Button>
              ) : (
                <a href={strategyResearchModeHref("precise")} className={buttonClassName({ variant: "ghost", size: "sm" })}>{t("chartTester.openAdvanced")}</a>
              )}
            </footer>
          </div>
        )}

        {showEditor && activeDraft && (
          <div className="chart-strategy-editor-layout">
            <section className="chart-strategy-editor-shell" aria-label={t("chartTester.editorAria")}>
              <Suspense fallback={<div className="chart-strategy-editor-loading">{t("chartTester.editorLoading")}</div>}>
                <StrategyScriptWorkspace
                  source={source}
                  language={activeDraft.language}
                  cursor={cursor}
                  issues={visibleIssues}
                  focusIssue={focusIssue}
                  focusOnMount={focusOnMount}
                  onSourceChange={editSource}
                  onCursorChange={moveCursor}
                  onRun={run}
                />
              </Suspense>
            </section>
            <aside className="chart-strategy-problems" aria-label={t("chartTester.problemsAria")}>
              <StrategyLanguageControls language={activeDraft.language} languageFixed={liveFollow} confirmed={pythonTrustedConfirmed} onConfirm={(value) => setPythonApproval(value ? approvalKey : null)} onLanguage={changeLanguage} />
              <StrategyParametersEditor source={source} onChange={editSource} />
              <div className="chart-strategy-problems-head">{t("chartTester.problems")}</div>
              <div className="chart-strategy-problems-body">
                {runState.status === "NEEDS_DATA" && resolution && (
                  <p className="chart-strategy-run-detail">{t("chartTester.status.needsDataDetail", {
                    bars: resolution.materialize.estimated_bars ?? t("chartTester.unknown"),
                  })}</p>
                )}
                {actionableCopy && runState.status === "FAILED" && (
                  <p className="chart-strategy-run-detail" data-tone="error">{actionableCopy.message} <small>{actionableCopy.action}</small></p>
                )}
                {visibleIssues.length === 0 ? (
                  <p className="chart-strategy-no-problems">
                    {runReady ? t("chartTester.readyForRun") : t("chartTester.noProblems")}
                  </p>
                ) : (
                  <>
                    <strong className="chart-strategy-problem-count">
                      {t("chartTester.problemCount", { count: visibleIssues.length })}
                    </strong>
                    {visibleIssues.map((issue, index) => {
                      const copy = issueCopy(issue);
                      return (
                        <div className="chart-strategy-problem" key={`${issue.code}:${issue.line}:${issue.column}:${index}`}>
                          <strong>{copy.title}</strong>
                          <p>{copy.detail}</p>
                          <Button size="sm" variant="ghost" onClick={() => setFocusIssue({ ...issue })}>
                            {t("chartTester.goToLine", { line: issue.line })}
                          </Button>
                        </div>
                      );
                    })}
                  </>
                )}
              </div>
            </aside>
          </div>
        )}

        {currentAttachment && activeTab === "overview" && (
          result ? (
            <>
              {navigation.screen === "overview" && <ChartStrategyResultContextBar
                result={result}
                locale={locale}
                stale={stale}
                {...(openAdvanced ? { onOpenAdvanced: openAdvanced } : {})}
              />}
              <ChartStrategyResultOverview docked key={result.run.run_id}
                navigation={navigation} shared={reportData} position={reportData?.open_position} onLocate={onLocateTrade}
                onSettings={() => { navigation.leave(); setActiveTab("settings"); }}
                result={result}
                stale={stale}
                comparison={comparison}
                onOpenTrades={() => { navigation.leave(); setActiveTab("trades"); }}
                {...(openAdvanced ? { onOpenAdvanced: openAdvanced } : {})}
              />
            </>
          ) : (
            <div className="chart-strategy-run-overview" data-testid="chart-strategy-run-overview">
              <h2>{t(runStatusKey(runState.status))}</h2>
              <p>{runState.status === "COMPLETED"
                ? t("chartTester.result.loading")
                : runState.status === "NEEDS_DATA" && resolution
                  ? t("chartTester.status.needsDataDetail", { bars: resolution.materialize.estimated_bars ?? t("chartTester.unknown") })
                : t("chartTester.overview.pendingDetail")}</p>
              {runState.status === "NEEDS_DATA" && (
                <div className="chart-strategy-data-recovery">
                  <p>{t("chartTester.settings.date")}: {rangeText}</p>
                  <Button size="sm" variant="primary" onClick={onPrepareData} disabled={!pendingDataMatchesSource}>
                    {t("chartTester.prepareDataRun")}
                  </Button>
                </div>
              )}
              {actionableCopy && (
                <InlineAlert tone="danger" title={actionableCopy.message}>
                  <p>{actionableCopy.action}</p>
                  <Disclosure summary={t("chartTester.error.details")}><code>{runState.actionableError?.code}</code></Disclosure>
                </InlineAlert>
              )}
            </div>
          )
        )}

        {activeTab === "settings" && currentAttachment && (
          <div className="chart-strategy-settings" data-testid="chart-strategy-quick-settings">
            <StrategyConditionsEditor
              settings={{ ...currentAttachment, rangeMode: currentAttachment.rangeMode === "VISIBLE" ? "CUSTOM" : currentAttachment.rangeMode }}
              marketType={session.marketType}
              executionDefaults={accountPreset && costPreset ? {
                initialBalance: accountPreset.initial_cash ?? "10000", equityPercent: accountPreset.equity_percent ?? "10",
                leverage: accountPreset.leverage ?? "1", feeBps: costPreset.fee_bps ?? (session.marketType === "spot" ? "10" : "4"),
                slippageBps: costPreset.slippage_bps ?? "1",
              } : undefined}
              onChange={(settings) => { const { executionOverrides: _previous, ...base } = currentAttachment; void _previous; onAttachmentChange({ ...base, ...settings }); }}
            >
            {activeDraft?.language === "pine" && <NativeAdvancedInputs
              value={restoreAdvancedInputs(currentAttachment.parameters.__pineInputs)}
              language="pine" disabled={false} exchange={session.exchange} native={false} contextsOnly
              onChange={(value) => { setRunReady(false); onSourceDirty();
                onAttachmentChange({ ...currentAttachment, parameters: { ...currentAttachment.parameters, __pineInputs: value } });
              }} />}
            {activeDraft?.language === "pine" && <PineLibraryInputs
              value={typeof currentAttachment.parameters.__pineLibrariesText === "string"
                ? currentAttachment.parameters.__pineLibrariesText
                : JSON.stringify(currentAttachment.parameters.__pineLibraries ?? {}, null, 2)}
              readOnly={false}
              onChange={(value) => {
                setRunReady(false);
                onSourceDirty();
                onAttachmentChange({ ...currentAttachment,
                  parameters: { ...currentAttachment.parameters, __pineLibrariesText: value } });
              }} />}
            <section className="strategy-settings-section">
              <Checkbox
                checked={currentAttachment.autoRun}
                onChange={(event) => onAttachmentChange({
                  ...currentAttachment,
                  autoRun: event.currentTarget.checked,
                })}
                label={t("chartTester.autoRun.label")}
                description={currentAttachment.autoRun
                  ? t(currentAttachment.fidelityPreference === "FAST"
                    ? "chartTester.autoRun.enabled"
                    : "chartTester.autoRun.preciseManual")
                  : t("chartTester.autoRun.disabled")}
              />
            </section>
            <Disclosure className="strategy-settings-resolved" summary={t("ux.resolvedConditions")}>
              <dl className="chart-strategy-quick-settings">
                <div><dt>{t("chartTester.settings.capital")}</dt><dd>{accountPreset?.initial_cash ?? "10,000"} USDT</dd></div>
                <div><dt>{t("chartTester.settings.position")}</dt><dd>{t("chartTester.settings.positionValue", {
                  percent: accountPreset?.equity_percent ?? "10",
                  leverage: accountPreset?.leverage ?? "1",
                })}</dd></div>
                <div><dt>{t("chartTester.settings.fee")}</dt><dd>{costPreset?.fee_bps
                  ? t("chartTester.settings.fee") + " " + bpsToPercent(costPreset.fee_bps) + "% · " + t("ux.slippage") + " "
                    + (costPreset.slippage_bps != null ? bpsToPercent(costPreset.slippage_bps) + "%" : "—")
                  : t("chartTester.settings.feePending")}</dd></div>
                <div><dt>{t("chartTester.settings.date")}</dt><dd>{rangeText}</dd></div>
                <div><dt>{t("chartTester.settings.fidelity")}</dt><dd>{currentAttachment.fidelityPreference === "FAST"
                  ? t("chartTester.settings.fast")
                  : t("chartTester.settings.precise")}</dd></div>
              </dl>
              {openBatchStudy && (
                <Button size="sm" variant="ghost" onClick={openBatchStudy}>
                  {t("chartTester.settings.batchStudy")}
                </Button>
              )}
            </Disclosure>
            </StrategyConditionsEditor>
          </div>
        )}

        <div className="chart-strategy-trade-tab" hidden={!currentAttachment || activeTab !== "trades"}>{result && sharedResult && sharedRunId === result.run.run_id
            ? <div className="chart-strategy-trade-report" data-testid="run-result-views">
              <ContractPriceNotice market={session} />
              <RunResultTradeList key={result.run.run_id + (navigation.slice ? ":slice" : "")}
                navigation={navigation} result={sharedResult.result} locale={locale}
                pricePrecision={chartStrategyPricePrecision(result.chart)}
                active={active && activeTab === "trades"} onLocateTrade={onLocateTrade}
                {...(onReviewTrade ? { onReviewTrade } : {})} onSelectExplanation={onSelectExplanation} />
            </div>
            : result
            ? <ChartStrategyTradeList key={result.run.run_id} active={active && activeTab === "trades"}
              result={result}
              locale={locale}
              onLocateTrade={onLocateTrade}
              {...(onReviewTrade ? { onReviewTrade } : {})}
              onSelectExplanation={onSelectExplanation}
            />
            : (
              <EmptyState compact className="chart-strategy-placeholder" title={t("chartTester.tab.trades")}
                description={resultError ?? t("chartTester.placeholder.trades")} />
            )
        }</div>
      </div>
      {selectedExplanation && (
        <TradeExplanationPopover
          selection={selectedExplanation}
          onClose={onCloseExplanation}
        />
      )}
      </> : <Suspense fallback={<p className="strategy-dock-empty">{t("continuous.loading")}</p>}>
        <ContinuousStrategyPanel key={JSON.stringify([cellScope, activeDraft?.id, session, runMode])}
          signalChart={currentAttachment?.signalChart}
          scope={JSON.stringify([cellScope, activeDraft?.id])} session={session} mode={runMode} source={source}
          language={activeDraft?.language ?? ""} parameters={currentAttachment?.parameters ?? {}} trusted={pythonTrustedConfirmed} active={active}
          chartActive={!!continuousChartActive} marketWindow={continuousMarketWindow ?? null} onLocateTrade={onLocateTrade}
          liveBars={liveBarsAvailable}
          {...(onContinuousOverlayRunChange ? { onOverlayRunChange: onContinuousOverlayRunChange } : {})}
          {...(onOpenWorkspace && activeDraft ? { onOpenWorkspace: openWorkspace } : {})}
          saveDraft={async () => { await persistCurrentDraft(); }}
          onDetach={detachStrategy}
          {...(currentAttachment && activeDraft?.language === "python" ? {
            onParameterChange(name: string, value: string | number | boolean) {
              onAttachmentChange({ ...currentAttachment, parameters: { ...currentAttachment.parameters, [name]: value } });
            },
            literalParameters(disabled: boolean) {
              return <StrategyParametersEditor source={source} disabled={disabled} onChange={editSource} />;
            },
          } : {})}
          {...(currentAttachment.executionOverrides ? { initialExecution: currentAttachment.executionOverrides } : {})}
          {...(currentAttachment.initialization ? { initialization: currentAttachment.initialization,
            ...(currentAttachment.customRange ? { initialFromMs: currentAttachment.customRange.startMs } : {}) } : {})}
          editor={(initialize) => activeDraft ? <>
            <StrategyLanguageControls language={activeDraft.language} languageFixed={liveFollow} confirmed={pythonTrustedConfirmed} onConfirm={(value) => setPythonApproval(value ? approvalKey : null)} onLanguage={changeLanguage} />
            <StrategyScriptWorkspace source={source} language={activeDraft.language} cursor={cursor} issues={visibleIssues} focusIssue={focusIssue}
              focusOnMount={false} onSourceChange={editSource} onCursorChange={moveCursor} onRun={initialize} />
          </> : null} />
      </Suspense>}
    </section>
  );
}
