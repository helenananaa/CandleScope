import { sameChartSignalInput } from "../chart-tester/chartStrategySignalInput.js";
import { pineContractMetadata } from "../../indicators/pineContractMetadata.js";
import { formatIntervalLabel } from "../../../utils/intervals.js";
import { diagnosticLocation, nativeRunFeedback, type NativeFeedbackStatus } from "./nativeDiagnostics.js";
import NativeStrategyComparison from "./NativeStrategyComparison.js";
import { recordStrategyRun, strategyRunIds, strategyInstanceScope, type NativeStrategyInstance } from "./nativeStrategyCollection.js";
import { Suspense, lazy, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, useSyncExternalStore, type KeyboardEvent } from "react";
import type { ChartStrategyTesterPanelProps } from "../chart-tester/ChartStrategyTesterPanel.js";
import type { ChartContextResolution } from "../backtestApi.js";
import { t } from "../../../i18n/index.js";
import { useLocale } from "../../../i18n/useLocale.js";
import { buildSeriesWindowKey } from "../../market-data/window/seriesWindowKey.js";
import { followBindings, nativeChartFollow, type ChartRangeMode } from "./nativeChartFollow.js";
import { loadShownNativeRun, nativeApi, nativeExportUrl, nativeTerminal, nativeTimeframe, type NativeCapabilities, type NativeRun } from "./nativeBacktestApi.js";
import { NativeMarginNotice, NativeStrategyReport } from "./NativeStrategyReport.js";
import { useStrategyDataManager } from "../../market-data/useStrategyDataManager.js";
import { CHART_STRATEGY_FOLLOW_ENABLED } from "../chart-tester/chartStrategyTesterFeature.js";
import {
  fixedIntervalMs, latestClosedBarOpenMs, loadedChartRange, ScriptFollowController, type FollowRange, type ScriptFollowBase,
} from "../follow/scriptFollow.js";
import { chartFollowStatusLabel, chartFollowStatusTone, type ChartFollowStatus } from "../chart-tester/chartStrategyFollowStatus.js";
import type { StrategyDataManager } from "../../market-data/manager/strategyDataManager.js";
import "./nativeStrategy.css";
import { NativeAdvancedInputs } from "./NativeAdvancedInputs.js";
import { NativePreparationContexts } from "./NativePreparationContexts.js";
import { restorePreparationContexts, restorePreparationDate, type NativePreparationContext } from "./nativePreparationInputs.js";
import { automaticHostExecution, bookFileRequired, emptyAdvancedInputs, executionInputs, freezeAdvancedInputs, restoreAdvancedInputs, type AdvancedInputs, type InputDataset } from "./nativeInputs.js";
import { PreparationApiError, preparationRequest, waitForPreparation, type PreparationJob, type PreparationCapabilities } from "../../data-preparation/api.js";
import PreparationWaiting from "../../data-preparation/PreparationWaiting.js";
import { Icon } from "../../../components/icons/Icon.js";
import { Button, Checkbox, Disclosure, EmptyState, Field, FileDrop, IconButton, InlineAlert, Input, OptionButton, SegmentedControl, Select, Tabs, Textarea } from "../../../components/ui/index.js";
import { historyRows, manualHistoryItem, type HistoryItem } from "./nativeRunHistory.js";
import { NativeHistoryTable } from "./NativeHistoryTable.js";
import { chartContextStatusLabel } from "../research/researchLabels.js";
import { HistoricalConditions, NativeParameterForm, NativeQuickControls, StrategyActions } from "./NativeQuickControls.js";
import { defaultSma, manualBounds, readSma, seedExecutionMode, smaSource, type QuickChange } from "./nativeQuickSettings.js";
import { useNativeStrategyCollection, nativeStrategySwitcherActions, nativeStrategySwitcherItems, nativeStrategySwitcherRetired, type NativeStrategyController } from "./useNativeStrategyCollection.js";
import { StrategyDockPane, StrategyDockSlot } from "../chart-tester/StrategyDockSlots.js";
import { StrategySwitcher } from "../chart-tester/StrategySwitcher.js";
import { strategyLanguageLabel } from "../chart-tester/strategyLanguageLabel.js";
import { useReportNavigation } from "../runResult/useReportNavigation.js";
import { RunResultTradeList } from "../runResult/RunResultViews.js";
import { ContractPriceNotice } from "../../symbol-search/ContractPriceBadge.js";
import { CHART_RUN_RESULT_VIEWS_ENABLED } from "../chart-tester/chartStrategyTesterFeature.js";
import { datasetIdentityChanged, defaultExecutionDraft, executionSettingsChanged, restoreExecutionDraft, sameExecutionData, type NativeExecutionDraft } from "./nativeExecutionSettings.js";
import { WorkbenchAccountSettings } from "./WorkbenchAccountSettings.js";
import { defaultWorkbenchAccount, parseAccountData, workbenchAccountError, type AccountInputState, type FrozenAccountData } from "./workbenchAccountInputs.js";

const StrategyScriptWorkspace = lazy(() => import("../chart-tester/StrategyScriptWorkspace.js"));
const ContinuousStrategyPanel = lazy(() => import("../continuous/ContinuousStrategyPanel.js"));
import { pineForwardRefusal, usePineForwardSupport } from "../continuous/usePineForwardSupport.js";
import { parsePineLibraries } from "../../indicators/pineLibraryModel.js";
import type { StrategyOverlayRun } from "../runResult/useStrategyRunOverlay.js";
import { useControlCommands } from "../../app-control/useControlCommands.js";
import { command, contextReference } from "../../app-control/commandRegistry.js";
import { array, bool, choice, empty, nullable, number as controlNumber, object, optional, record, text } from "../../app-control/commandSchema.js";
import { readControlFile, publishControlFile } from "../../app-control/controlFiles.js";
import { browserHost } from "../../../app/browserHost.js";
import { klineSeriesIdentityField } from "../../market-data/klineSeriesIdentity.js";

const NATIVE_TEMPLATES = { pine: smaSource(defaultSma) };
const SESSION_TABS = ["overview", "trades", "script", "settings", "history"] as const;
const ignoreCursor = () => undefined;


function preparationError(reason: unknown): string {
  return reason instanceof PreparationApiError ? `${reason.code}: ${reason.message}` : String(reason);
}

type NativeStrategyPanelProps = Pick<ChartStrategyTesterPanelProps, "session" | "cellScope" | "onClose" | "onLocateTrade" | "onReviewTrade" | "active" | "nativeStrategies" | "onNativeStrategiesChange" | "overlayResult" | "continuousMarketWindow" | "liveBarsAvailable"> & {
  signalChart?: import("../../../shared/strategyRunSettings.js").ChartSignalDefinition | undefined;
  dataset?: { datasetId: string; dataEpoch: string } | undefined;
  onRunChange?: (run: NativeRun | null) => void;
  onStatusChange?: (status: NativeFeedbackStatus) => void;
  externalReport?: boolean;
  docked?: boolean;
  /** The chart shows this panel's runs (the dock's other strategy may be shown instead); only then does it follow live bars. */
  shownOnChart?: boolean;
  /**
   * ADR-BACKTEST-015 P4c: this is one strategy in the chart's strategy list. Its language is fixed (Python strategies
   * are their own list entries), and CandleScope matching is a fills-and-account setting, not an engine.
   */
  strategyList?: boolean;
  /** The research workspace's exchange history (ADR-BACKTEST-015 P5a) fixes the range `[startMs, endMs)`: no date inputs. */
  fixedRange?: { startMs: number; endMs: number } | undefined;
  onSelectPython?(): void;
  /** Supplied by the chart dock, which shows the strategy list in its header. */
  strategies?: NativeStrategyController;
  /** A page with its own data manager (the research page) passes it; charts use the workspace's. */
  manager?: StrategyDataManager | null;
  /** The forward run a Pine strategy in the chart's list is tracking (B-333b), for the chart overlay. */
  onForwardOverlayRunChange?(run: StrategyOverlayRun | null): void;
};
export default function NativeStrategyPanel(props: NativeStrategyPanelProps) {
  useLocale();
  const own = useNativeStrategyCollection(props.nativeStrategies, props.onNativeStrategiesChange, props.cellScope);
  const strategies = props.strategies ?? own;
  const { collection, comparing } = strategies;
  const onStatusChange = props.onStatusChange;
  useEffect(() => {
    if (comparing || !collection.items.length) onStatusChange?.("idle");
  }, [comparing, collection.items.length, onStatusChange]);
  const contextParts = [props.session.exchange, props.session.marketType, props.session.symbol, props.session.interval];
  const context = JSON.stringify(contextParts);
  useControlCommands(() => ({ id: `strategies:${props.cellScope}`, title: "Native strategy collection",
    context: () => ({ session: props.session, collection }),
    snapshot: () => ({ collection, storageError: strategies.storageError }), commands: [
      command("select", "Select a saved strategy instance.", object({ id: text(128) }), ({ id }) => {
        if (!collection.items.some((item) => item.id === id)) throw new Error("STRATEGY_UNAVAILABLE");
        strategies.select(id);
      }),
      command("add", "Create a strategy instance.", empty, () => strategies.add(false)),
      command("copy", "Copy the selected strategy and drafts.", empty, () => strategies.add(true), { available: () => !!strategies.selected }),
      command("rename", "Rename the selected strategy.", object({ name: text(80) }), ({ name }) => strategies.rename(name), { available: () => !!strategies.selected }),
      command("remove", "Remove an idle strategy instance.", empty, strategies.remove, { available: () => !!strategies.selected && !strategies.isBusy(strategies.selected.id) }),
      command("comparison", "Show or hide strategy comparison.", object({ visible: bool }), ({ visible }) => strategies.setComparing(visible)),
    ] }), props.active !== false);

  return <>
    {!props.strategies && <div className="native-strategy-collection">
      <StrategySwitcher items={nativeStrategySwitcherItems(strategies)} retired={nativeStrategySwitcherRetired(strategies)} activeId={collection.activeId} onSelect={strategies.select}
        actions={nativeStrategySwitcherActions(strategies)} renaming={strategies.renaming} onRename={strategies.rename} />
    </div>}
    {strategies.storageError && <InlineAlert tone="danger">{strategies.storageError}</InlineAlert>}
    <StrategyDockPane hidden={!comparing}>
      <StrategyDockSlot name="tabs"><strong className="strategy-dock-view-title">{t("strategyCompare.title")}</strong></StrategyDockSlot>
      <StrategyDockSlot name="actions"><Button size="sm" variant="ghost" onClick={() => strategies.setComparing(false)}>{t("chartTester.close")}</Button></StrategyDockSlot>
      <NativeStrategyComparison items={collection.items} manager={props.manager}
        context={contextParts}
        saved={collection.comparisons?.[context]}
        onSave={(selection) => strategies.update((value) => ({ ...value, comparisons: { ...value.comparisons, [context]: selection } }))}
        onOpen={strategies.select} />
    </StrategyDockPane>
    {!collection.items.length && !comparing && <div className="strategy-dock-empty">
      <p>{t("strategyDock.empty")}</p>
      <Button size="sm" variant="primary" icon={<Icon name="plus" size={13} />} onClick={() => strategies.add(false)}>{t("strategyCollection.add")}</Button>
    </div>}
    {collection.items.map((item) => <StrategyDockPane key={item.id} hidden={comparing || item.id !== collection.activeId}>
      <NativeStrategyInstancePanel {...props} instance={item} onInstanceChange={strategies.updateInstance} onInstanceBusy={strategies.setInstanceBusy}
        cellScope={strategyInstanceScope(props.cellScope, item.id)} active={props.active !== false && !comparing && item.id === collection.activeId} />
    </StrategyDockPane>)}
  </>;
}
type InstanceProps = NativeStrategyPanelProps & {
  instance: NativeStrategyInstance;
  onInstanceChange(id: string, change: Partial<NativeStrategyInstance>): void;
  onInstanceBusy(id: string, busy: boolean): void;
};
function NativeStrategyInstancePanel(props: InstanceProps) {
  const [selectedMode, setMode] = useState<"NATIVE" | "CANDLESCOPE">(props.instance.executionMode ?? "NATIVE");
  const mode = props.signalChart ? "CANDLESCOPE" : selectedMode;
  const [visited, setVisited] = useState(() => new Set([mode]));
  const switchMode = (next: typeof mode) => { if (props.signalChart && next === "NATIVE") return; props.onInstanceChange(props.instance.id, { executionMode: next }); setMode(next); setVisited((items) => new Set([...items, next])); };
  return <>{([...new Set([...visited, mode])]).map((item) => <StrategyDockPane key={item} hidden={mode !== item}>
    <NativeStrategySession {...props} active={(props.active ?? true) && mode === item} executionMode={item} onExecutionModeChange={switchMode} />
  </StrategyDockPane>)}</>;
}
function NativeStrategySession(props: InstanceProps & { executionMode: "NATIVE" | "CANDLESCOPE"; onExecutionModeChange(mode: "NATIVE" | "CANDLESCOPE"): void }) {
  const locale = useLocale();
  const strategyManager = useStrategyDataManager(props.manager);
  // Runs go through the strategy data manager, never the run endpoints (ADR-BACKTEST-015 P2c).
  const requireStrategyManager = () => {
    if (!strategyManager) throw new Error(t("chartTester.error.backend"));
    return strategyManager;
  };
  const tabStorageKey = `candlescope.native-tab:${props.cellScope}:${props.executionMode}`;
  const [tab, setTab] = useState<"script" | "settings" | "overview" | "trades" | "history">(() => {
    try { const saved = localStorage.getItem(tabStorageKey) ?? localStorage.getItem(`candlescope.native-tab:${props.cellScope}`); return saved === "settings" || saved === "overview" || saved === "trades" || saved === "history" ? saved : "script"; } catch { return "script"; }
  });
  const navigationRevision = useRef(0);
  const pendingOverview = useRef<number | null>(null);
  const selectTab = useCallback((next: typeof tab) => {
    navigationRevision.current += 1;
    setTab(next);
    try { localStorage.setItem(tabStorageKey, next); } catch { /* Best effort. */ }
  }, [tabStorageKey]);
  const scrollPane = useRef<HTMLDivElement>(null);
  const scrollPositions = useRef<Partial<Record<typeof tab, number>>>({});
  useLayoutEffect(() => {
    if (scrollPane.current) scrollPane.current.scrollTop = scrollPositions.current[tab] ?? 0;
  }, [tab]);
  // A strategy has one selected language. Both execution panes stay mounted;
  // separate local selections let a hidden pane disagree with the switcher and
  // resurrect a different language when its mode becomes visible.
  const language = props.instance.language;
  const mode = props.executionMode;
  const importedDatasetId = props.dataset?.datasetId;
  const [hostSettings, setHostSettings] = useState(() => defaultExecutionDraft().hostSettings);
  const [fidelity, setFidelity] = useState("BAR_APPROX");
  const [fillRecalculation, setFillRecalculation] = useState(false);
  const [costSensitivityMode, setCostSensitivityMode] = useState<"AUTO" | "SKIP">("AUTO");
  const [accountDraft, setAccountDraft] = useState(defaultWorkbenchAccount);
  const [accountData, setAccountData] = useState<FrozenAccountData | null>(null);
  const [accountDataState, setAccountDataState] = useState<AccountInputState>("ready");
  const [accountInputKey, setAccountInputKey] = useState(0);
  const accountUpload = useRef(0);
  const [executionData, setExecutionData] = useState<unknown>(null);
  const [executionOrigin, setExecutionOrigin] = useState("");
  const [executionDataState, setExecutionDataState] = useState<"ready" | "loading" | "invalid" | "missing">("ready");
  const executionUpload = useRef(0);
  const [executionInputKey, setExecutionInputKey] = useState(0);
  const [source, setSource] = useState(NATIVE_TEMPLATES.pine);
  const [advanced, setAdvanced] = useState<AdvancedInputs>(emptyAdvancedInputs);
  const [parameters, setParameters] = useState("{}");
  // B-333b: forward tracking of this Pine strategy, from a past date or from now; null shows the fixed-history views.
  const [forwardStart, setForwardStart] = useState<"HISTORY_LIVE" | "LIVE_ONLY" | null>(null);
  const [capabilities, setCapabilities] = useState<NativeCapabilities | null>(null);
  const [run, setRun] = useState<NativeRun | null>(null);
  const [previousRun, setPreviousRun] = useState<NativeRun | null>(null);
  const [history, setHistory] = useState<HistoryItem[]>([]);
  const [allHistory, setAllHistory] = useState(false);
  const [historicalRun, setHistoricalRun] = useState<NativeRun | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [errorFocus, setErrorFocus] = useState<{ line: number; column: number } | null>(null);
  const [resolution, setResolution] = useState<ChartContextResolution | null>(null);
  const [automatic, setAutomatic] = useState(false);
  const [automaticContexts, setAutomaticContexts] = useState<NativePreparationContext[]>([]);
  const [preparation, setPreparation] = useState<PreparationJob | null>(null);
  const [rangeMode, setRangeMode] = useState<ChartRangeMode>("loaded");
  const [historyStart, setHistoryStart] = useState(() => new Date(Date.now() - 7 * 86400000).toISOString().slice(0, 10));
  const [historyEnd, setHistoryEnd] = useState(() => new Date().toISOString().slice(0, 10));
  const preparationObserver = useRef<AbortController | null>(null);
  const preparationSubmission = useRef<{ body: string; key: string } | null>(null);
  const alive = useRef(true);
  const legacyStorageKey = `candlescope.native-draft:${props.cellScope}:${language}`;
  const storageKey = `${legacyStorageKey}:${mode}`;
  const executionDraftKey = `execution:${language}:${mode}`;
  const onRunChange = props.onRunChange;
  // While it tracks forward, the chart shows the forward run instead (onForwardOverlayRunChange).
  useEffect(() => { if (props.active !== false) onRunChange?.(forwardStart ? null : historicalRun ?? run); }, [forwardStart, historicalRun, run, onRunChange, props.active]);
  const instanceRef = useRef(props.instance);
  instanceRef.current = props.instance;
  const patchInstance = useRef(props.onInstanceChange);
  patchInstance.current = props.onInstanceChange;
  useEffect(() => {
    const draft = restoreExecutionDraft(instanceRef.current.drafts[executionDraftKey]);
    setHostSettings(draft.hostSettings); setFidelity(draft.fidelity); setFillRecalculation(draft.fillRecalculation);
    setCostSensitivityMode(draft.costSensitivityMode ?? "AUTO");
    setAccountDraft(draft.account ?? defaultWorkbenchAccount());
    accountUpload.current += 1;
    setAccountInputKey((key) => key + 1);
    setAccountData(null); setAccountDataState(draft.account?.uploaded ? "missing" : "ready");
    executionUpload.current += 1;
    setExecutionInputKey((key) => key + 1);
    setExecutionData(null); setExecutionDataState(draft.uploaded ? "missing" : "ready");
  }, [executionDraftKey]);
  const saveExecution = (change: Partial<NativeExecutionDraft>) => {
    const draft: NativeExecutionDraft = { hostSettings, fidelity, fillRecalculation, account: accountDraft, costSensitivityMode,
      uploaded: executionData !== null || executionDataState !== "ready", ...change };
    patchInstance.current(instanceRef.current.id, { drafts: { [executionDraftKey]: JSON.stringify(draft) } });
  };
  const uploadAccount = (file: File | null) => {
    const upload = ++accountUpload.current;
    const next = { ...accountDraft, uploaded: !!file };
    setAccountDraft(next); saveExecution({ account: next });
    setAccountData(null); setAccountDataState(file ? "loading" : "ready");
    if (!file) { setAccountInputKey((key) => key + 1); return; }
    if (file.size > 64 * 1024 * 1024) { setAccountDataState("invalid"); setError(t("native.account.invalidData")); return; }
    void file.text().then((text) => {
      if (upload !== accountUpload.current || !alive.current) return;
      setAccountData(parseAccountData(text)); setAccountDataState("ready"); setError("");
    }).catch((reason) => {
      if (upload !== accountUpload.current || !alive.current) return;
      setAccountDataState("invalid"); setError(String(reason));
    });
  };
  const accountOptions = { language, account: accountDraft, accountData, costSensitivityMode };
  const accountError = mode === "CANDLESCOPE" ? workbenchAccountError(accountDraft, accountData, accountDataState,
    language, fidelity, fillRecalculation, props.session.marketType) : "";
  const runContext = JSON.stringify([mode, props.session.exchange, props.session.marketType, props.session.symbol, props.session.interval]);
  const { onInstanceBusy } = props;
  const instanceId = props.instance.id;
  useEffect(() => { onInstanceBusy(`${instanceId}:${mode}`, busy); return () => onInstanceBusy(`${instanceId}:${mode}`, false); }, [busy, onInstanceBusy, instanceId, mode]);
  const bindingsKey = `follow:${runContext}`;
  const followSession = CHART_STRATEGY_FOLLOW_ENABLED && props.docked && !props.dataset ? props.session : null;
  const receiveRun = useCallback((value: NativeRun, restoredFollow = false) => {
    const item = instanceRef.current;
    if (!restoredFollow && (item.runs[runContext] !== value.run_id || !item.runHistory?.[runContext]?.includes(value.run_id))) patchInstance.current(item.id, recordStrategyRun(item, runContext, value.run_id));
    setRun(value); setBusy(!nativeTerminal(value.state));
    if (nativeTerminal(value.state)) {
      if (!restoredFollow) {
        const row = manualHistoryItem(value);
        setHistory(items => [row, ...items.filter(item => item.run_id !== value.run_id)]);
      }
      if (value.state === "COMPLETED" && pendingOverview.current === navigationRevision.current) selectTab("overview");
      pendingOverview.current = null;
    }
  }, [selectTab, runContext]);
  useEffect(() => {
    const saved = instanceRef.current.runs[runContext];
    if (!saved) return;
    setBusy(true);
    const abort = new AbortController();
    if (!strategyManager) { setError(t("chartTester.error.backend")); setBusy(false); return; }
    // The newest of the user's own runs here, in case the shown FOLLOW result is no longer kept.
    const historyIds = instanceRef.current.runHistory?.[runContext];
    const own = historyIds?.[0] ?? saved;
    void loadShownNativeRun((runId) => strategyManager.loadNativeRun(mode, runId, abort.signal), saved, own)
      .then((value) => {
        if (abort.signal.aborted) return;
        // Older builds sometimes put a previously restored rebuild in history.
        const baseId = value.follow && value.run_id === own ? historyIds?.[1] : own;
        if (baseId && followSession) {
          const base = nativeChartFollow(value, baseId, followSession, mode, strategyManager, instanceRef.current.drafts[bindingsKey]);
          if (base) pendingFollow.current = { runId: value.run_id, baseId, base };
        }
        receiveRun(value, value.run_id !== baseId);
      })
      .catch((reason) => { if (!abort.signal.aborted) { setError(String(reason)); setBusy(false); } });
    return () => abort.abort();
  }, [runContext, mode, receiveRun, strategyManager, followSession, bindingsKey]);
  useEffect(() => {
    alive.current = true;
    void nativeApi<NativeCapabilities>("/native/capabilities").then(setCapabilities).catch((reason) => setError(String(reason)));
    void preparationRequest<PreparationCapabilities>("/capabilities").then((value) => { if (alive.current) setAutomatic(value.enabled); }).catch(() => {});
    return () => { alive.current = false; preparationObserver.current?.abort(); };
  }, []);
  useEffect(() => {
    const abort = new AbortController();
    if (!strategyManager) return;
    void strategyManager.listNativeRuns(mode, strategyRunIds(instanceRef.current, mode), abort.signal).then((runs) => {
      if (abort.signal.aborted) return;
      const rows = historyRows(runs);
      setHistory(items => [...new Map([...rows, ...items].map(item => [item.run_id, item])).values()]
        .sort((a, b) => b.created_at_ms - a.created_at_ms));
    })
      .catch((reason) => { if (!abort.signal.aborted) setError(String(reason)); });
    return () => abort.abort();
  }, [mode, strategyManager]);
  useEffect(() => {
    const defaultStart = new Date(Date.now() - 7 * 86400000).toISOString().slice(0, 10);
    const defaultEnd = new Date().toISOString().slice(0, 10);
    try {
      // Seed a new execution mode from the current script and date choices.
      // Existing per-mode drafts, including legacy storage, always win.
      const drafts = instanceRef.current.drafts;
      const own = drafts[`${language}:${mode}`] ?? localStorage.getItem(storageKey) ?? localStorage.getItem(legacyStorageKey);
      const other = drafts[`${language}:${mode === "NATIVE" ? "CANDLESCOPE" : "NATIVE"}`];
      const seed = !own && other ? seedExecutionMode(other, mode, drafts[`execution:${language}:CANDLESCOPE`]) : null;
      const saved = own ?? seed?.raw;
      const draft: unknown = saved ? JSON.parse(saved) : null;
      if (saved && !drafts[`${language}:${mode}`]) {
        if (seed?.account) setHostSettings(seed.account.hostSettings);
        patchInstance.current(instanceRef.current.id, { drafts: { [`${language}:${mode}`]: saved,
          ...(seed?.account ? { [executionDraftKey]: JSON.stringify(seed.account) } : {}) } });
      }
      setSource(draft && typeof draft === "object" && "source" in draft && typeof draft.source === "string" ? draft.source : NATIVE_TEMPLATES[language]);
      setParameters(draft && typeof draft === "object" && "parameters" in draft && typeof draft.parameters === "string" ? draft.parameters : "{}");
      setAutomaticContexts(restorePreparationContexts(draft && typeof draft === "object" && "automaticContexts" in draft ? draft.automaticContexts : null));
      setRangeMode(draft && typeof draft === "object" && "rangeMode" in draft && draft.rangeMode === "manual" ? "manual" : "loaded");
      setHistoryStart(restorePreparationDate(draft && typeof draft === "object" && "historyStart" in draft ? draft.historyStart : null, defaultStart));
      setHistoryEnd(restorePreparationDate(draft && typeof draft === "object" && "historyEnd" in draft ? draft.historyEnd : null, defaultEnd));
      setExecutionOrigin(draft && typeof draft === "object" && "executionOrigin" in draft && draft.executionOrigin === "binance-futures"
        && "executionOriginDataset" in draft && draft.executionOriginDataset === importedDatasetId ? draft.executionOrigin : "");
      setAdvanced(restoreAdvancedInputs(draft && typeof draft === "object" && "advanced" in draft ? draft.advanced : null));
    } catch { setSource(NATIVE_TEMPLATES[language]); setParameters("{}"); setAutomaticContexts([]); setRangeMode("loaded"); setHistoryStart(defaultStart); setHistoryEnd(defaultEnd); setExecutionOrigin(""); setAdvanced(emptyAdvancedInputs()); }
  }, [storageKey, legacyStorageKey, language, mode, importedDatasetId, executionDraftKey]);
  useEffect(() => { setResolution(null); }, [props.session.exchange, props.session.marketType, props.session.symbol, props.session.interval]);
  const save = (text: string, params: string, contexts = automaticContexts, start = historyStart, end = historyEnd, origin = executionOrigin, advancedInputs = advanced, dates = rangeMode) => {
    setSource(text); setParameters(params);
    const draft = JSON.stringify({ source: text, parameters: params, automaticContexts: contexts, rangeMode: dates, historyStart: start, historyEnd: end,
      executionOrigin: origin, executionOriginDataset: importedDatasetId, advanced: advancedInputs });
    const item = instanceRef.current;
    patchInstance.current(item.id, { drafts: { [`${language}:${mode}`]: draft } });
    try { localStorage.setItem(storageKey, draft); } catch { setError(t("native.saveFailed")); }
  };
  // One commit-driven watch per unfinished run; header changes do not restart it.
  const watchedRun = useRef(run);
  useLayoutEffect(() => { watchedRun.current = run; }, [run]);
  const watchedRunId = run && !nativeTerminal(run.state) ? run.run_id : null;
  useEffect(() => {
    const current = watchedRun.current;
    if (watchedRunId === null || !current || current.run_id !== watchedRunId) return;
    const controller = new AbortController();
    if (!strategyManager) { setError(t("chartTester.error.backend")); setBusy(false); return; }
    void strategyManager.followNativeRun(current, (value) => { if (!controller.signal.aborted) receiveRun(value); }, controller.signal)
      .catch((reason) => { if (!controller.signal.aborted) { setError(String(reason)); setBusy(false); } });
    return () => controller.abort();
  }, [watchedRunId, receiveRun, strategyManager]);
  // Start following the chart only after the user's base run completes.
  const pendingFollow = useRef<{ runId: string; baseId: string; base: ScriptFollowBase<NativeRun> } | null>(null);
  const receiveFollowRun = useRef<(value: NativeRun) => void>(() => undefined);
  // What the panel says about following (P4c): the end the shown rebuild covers, and whether the last rebuild failed.
  const [followed, setFollowed] = useState<{ baseId: string; loadedStart?: number; endMs: number; failed: boolean } | null>(null);
  useLayoutEffect(() => {
    receiveFollowRun.current = (value: NativeRun) => {
      // A FOLLOW result moves the cell's latest-run pointer; the run history keeps the user's own runs.
      const item = instanceRef.current;
      if (item.runs[runContext] !== value.run_id) patchInstance.current(item.id, { runs: { ...item.runs, [runContext]: value.run_id } });
      setRun(value); setBusy(false); setError("");
    };
  });
  const [follow] = useState(() => new ScriptFollowController<NativeRun>((value, range) => {
    setFollowed(current => ({ baseId: current?.baseId ?? value.run_id, ...(current?.loadedStart != null ? { loadedStart: range.start_time_ms } : {}),
      endMs: range.end_time_ms, failed: false }));
    receiveFollowRun.current(value);
  }, (failure) => {
    setFollowed((current) => current && { ...current, failed: true });
    setError(preparationError(failure));
  }));
  useEffect(() => { follow.resume(); return () => follow.dispose(); }, [follow]);
  useEffect(() => { follow.setBase(null); pendingFollow.current = null; setFollowed(null); }, [follow, runContext]);
  useEffect(() => {
    const pending = pendingFollow.current;
    if (!pending || run?.run_id !== pending.runId || !nativeTerminal(run.state)) return;
    pendingFollow.current = null;
    if (run.state === "COMPLETED") {
      follow.setBase(pending.base);
      setFollowed({ baseId: pending.baseId, ...(pending.base.loadedRange ? { loadedStart: pending.base.startMs } : {}),
        endMs: pending.base.coveredEndMs, failed: false });
    }
  }, [follow, run]);
  const strategyList = props.strategyList ?? (CHART_STRATEGY_FOLLOW_ENABLED && !!props.docked);
  const chartDates = !!props.docked && !props.fixedRange && !props.dataset && props.continuousMarketWindow !== undefined;
  const useLoaded = chartDates && rangeMode === "loaded";
  const chartWindow = chartDates ? props.continuousMarketWindow ?? null : null;
  const followWindow = CHART_STRATEGY_FOLLOW_ENABLED && props.shownOnChart !== false && useLoaded ? chartWindow : null;
  const selectRange = (dates: ChartRangeMode, start = historyStart, end = historyEnd) => {
    setRangeMode(dates); setHistoryStart(start); setHistoryEnd(end); setResolution(null);
    save(source, parameters, automaticContexts, start, end, executionOrigin, advanced, dates);
  };
  const followIntervalMs = fixedIntervalMs(props.session.interval);
  const subscribeFollowWindow = useCallback((change: () => void) => {
    const release = chartWindow?.subscribe(change);
    return () => { release?.(); };
  }, [chartWindow]);
  const seriesKey = buildSeriesWindowKey(props.session);
  const rangeKey = useSyncExternalStore(subscribeFollowWindow, () => {
    if (!chartWindow || (chartWindow.seriesKey && chartWindow.seriesKey !== seriesKey)) return null;
    const bounds = loadedChartRange(chartWindow, props.session.interval);
    return bounds && JSON.stringify(bounds);
  }, () => null);
  const chartRange = useMemo(() => rangeKey ? JSON.parse(rangeKey) as FollowRange : null, [rangeKey]);
  const loaded = useLoaded ? chartRange : null;
  useEffect(() => {
    // Several pages can arrive during one drag. Wait for a quiet edge before submitting.
    follow.setLoadedRange(null);
    if (!followWindow || !loaded) return;
    const timer = setTimeout(() => follow.setLoadedRange(loaded), 300);
    return () => clearTimeout(timer);
  }, [follow, followWindow, loaded]);
  useEffect(() => { setResolution(null); }, [loaded]);
  const closedBar = useSyncExternalStore(subscribeFollowWindow, () => followWindow && !followWindow.rightTruncated
    && (followWindow.intervalSeconds ?? 0) * 1000 === followIntervalMs ? latestClosedBarOpenMs(followWindow) : null, () => null);
  useEffect(() => { follow.setClosedBar(closedBar); }, [follow, closedBar]);
  // One bar behind is the rebuild in flight for the bar that just closed; more is the first catch-up after the run.
  const followBehind = closedBar !== null && followIntervalMs !== null && followed !== null
    && closedBar - (followed.endMs + 1) >= followIntervalMs;
  const rebuildingHistory = !!followWindow && !!loaded && followed?.loadedStart != null
    && followed.loadedStart !== loaded.start_time_ms && !followed.failed;
  const followStatus: ChartFollowStatus | null = followWindow && followed && followIntervalMs !== null
    ? followed.failed ? { state: "stopped", latestBarMs: followed.endMs + 1 - followIntervalMs }
      : followBehind ? { state: "connecting", latestBarMs: null }
        : { state: "live", latestBarMs: followed.endMs + 1 - followIntervalMs } : null;
  const start = async (prepare = false, change: QuickChange = {}) => {
    // A quick edit saves its draft and submits that same snapshot in one click.
    const script = change.source ?? source;
    const settings = change.hostSettings ?? hostSettings;
    const dates = change.range?.mode ?? rangeMode;
    const bounds = chartDates && dates === "loaded" ? chartRange : null;
    // A restored uploaded input requires an explicit re-selection or clearing,
    // including the automatic preparation entry point.
    if (mode === "CANDLESCOPE" && fidelity !== "BAR_APPROX" && executionDataState !== "ready") return;
    if (accountError || (chartDates && dates === "loaded" && !bounds)) return;
    // A new run replaces what the chart follows.
    follow.setBase(null); pendingFollow.current = null; setFollowed(null);
    pendingOverview.current = !run?.result && !previousRun?.result ? navigationRevision.current : null;
    if (run?.result) setPreviousRun(run);
    setHistoricalRun(null); setBusy(true); setError(""); setRun(null); setPreparation(null); setResolution(null);
    try {
      let params: unknown;
      try { params = JSON.parse(parameters); } catch { throw new Error(t("native.parametersInvalid")); }
      if (!params || Array.isArray(params) || typeof params !== "object") throw new Error(t("native.parametersInvalid"));
      const context = props.session;
      const pineMetadata = language === "pine" ? pineContractMetadata(advanced) : undefined;
      const execution = executionInputs(mode, settings, fidelity, fillRecalculation, executionData, accountOptions);
      const automaticExecution = automaticHostExecution(mode, settings, fidelity, fillRecalculation, executionData, accountOptions);
      const prepareRun = async (route: string, submission: Record<string, unknown>) => {
        const body = JSON.stringify({ route, submission });
        if (preparationSubmission.current?.body !== body) preparationSubmission.current = { body, key: crypto.randomUUID() };
        preparationObserver.current?.abort();
        const observer = new AbortController();
        preparationObserver.current = observer;
        let initial = await preparationRequest<PreparationJob>(route, {
          method: "POST", headers: { "Content-Type": "application/json" }, signal: observer.signal,
          body: JSON.stringify({ ...submission, idempotency_key: preparationSubmission.current.key }),
        });
        if (["FAILED", "BLOCKED_STORAGE"].includes(initial.state)) {
          initial = await preparationRequest<PreparationJob>(`/${initial.id}/retry`, { method: "POST", signal: observer.signal });
        }
        if (initial.state === "CANCELLED") preparationSubmission.current = null;
        const ready = await waitForPreparation(initial, setPreparation, observer.signal);
        if (!ready.result?.native_run) throw new Error("Prepared strategy is missing its run");
        preparationSubmission.current = null;
        return ready.result.native_run;
      };
      const startTime = bounds?.start_time_ms ?? props.fixedRange?.startMs ?? Date.parse(`${change.range?.start ?? historyStart}T00:00:00Z`);
      const endTime = bounds ? bounds.end_time_ms + 1 : props.fixedRange?.endMs ?? Date.parse(`${change.range?.end ?? historyEnd}T00:00:00Z`);
      if ((chartDates || canPrepare) && (!Number.isFinite(startTime) || !Number.isFinite(endTime) || endTime <= startTime)) {
        throw new Error("INVALID_RANGE: select an increasing UTC date range");
      }
      if (canPrepare && automaticExecution !== undefined) {
        // One submission for a range: the user's run and every FOLLOW rebuild (P4a) prepare the same input.
        const submissionFor = async (range: FollowRange) => {
          const inputs = await freezeAdvancedInputs(advanced, language, { ...range, exchange: context.exchange, market_type: context.marketType });
          return { ...(props.signalChart ? { signal_chart: props.signalChart } : {}), language, source: script, parameters: params, libraries: inputs.libraries, host_inputs: inputs.host_inputs,
            ...("currency_rates" in inputs ? { currency_rates: inputs.currency_rates } : {}),
            ...(pineMetadata ? { chart_metadata: pineMetadata } : {}),
            ...(automaticExecution === null ? {} : { execution: automaticExecution }),
            contexts: automaticContexts.map((row) => ({ ...row, binding_symbol: row.binding_symbol.trim() || undefined })),
            context: { exchange: context.exchange, market_type: context.marketType, symbol: context.symbol,
              interval: context.interval, range_mode: "CUSTOM", fidelity_preference: "FAST", ...range,
              ...klineSeriesIdentityField(context.exchange, context) } };
        };
        const range = { start_time_ms: startTime, end_time_ms: endTime - 1 };
        const prepared = await prepareRun("/native-strategy", await submissionFor(range));
        if (alive.current && CHART_STRATEGY_FOLLOW_ENABLED && props.docked) {
          const bindings = followBindings(context, prepared.run_id, { route: "prepare", rangeMode: dates, contexts: automaticContexts,
            executionKeys: Object.keys(automaticExecution ?? {}) });
          const base = nativeChartFollow(prepared, prepared.run_id, context, mode, requireStrategyManager(), bindings);
          if (base) pendingFollow.current = { runId: prepared.run_id, baseId: prepared.run_id, base };
          patchInstance.current(instanceId, { drafts: { [bindingsKey]: bindings } });
        }
        if (alive.current) receiveRun(prepared);
        return;
      }
      if (props.dataset) {
        const catalog = await nativeApi<{ datasets: Array<{ dataset_id: string; data_epoch: string; first_open_ms: number; last_close_ms: number }> }>("/datasets");
        const dataset = catalog.datasets.find((item) => item.dataset_id === props.dataset!.datasetId && item.data_epoch === props.dataset!.dataEpoch);
        if (!dataset) throw new Error("DATA_SNAPSHOT_MISMATCH: imported dataset changed");
        const prepareTrades = automatic && mode === "CANDLESCOPE" && fidelity === "TRADE_TAPE" && executionData === null;
        if (prepareTrades && context.exchange === "local" && executionOrigin !== "binance-futures") {
          throw new Error(t("native.external.originRequired"));
        }
        const market = prepareTrades && context.exchange === "local"
          ? { exchange: "binance", market_type: "futures" } : { exchange: context.exchange, market_type: context.marketType };
        const data = { dataset_id: dataset.dataset_id, data_epoch: dataset.data_epoch, start_time_ms: dataset.first_open_ms,
          end_time_ms: dataset.last_close_ms, interval: context.interval, ...market };
        const snapshot = await nativeApi<{ snapshot_hash: string }>("/datasets/snapshot", data);
        const inputs = await freezeAdvancedInputs(advanced, language, data);
        const payload = { ...(props.signalChart ? { signal_chart: props.signalChart } : {}), ...data, ...inputs, ...execution, snapshot_hash: snapshot.snapshot_hash,
          language, source: script, parameters: params, context: { symbol: context.symbol, timeframe: nativeTimeframe(context.interval), ...(pineMetadata ? { metadata: pineMetadata } : {}) } };
        if (prepareTrades) { const prepared = await prepareRun("/external-strategy", { run: payload }); if (alive.current) receiveRun(prepared); return; }
        const result = await requireStrategyManager().createNativeRun(mode, payload, crypto.randomUUID());
        if (alive.current) receiveRun(result);
        return;
      }
      const frozen = prepare && resolution ? await nativeApi<ChartContextResolution>("/chart-context/materialize", {
        resolution_token: resolution.resolution_token, user_confirmed: true, idempotency_key: crypto.randomUUID(),
      }) : await nativeApi<ChartContextResolution>("/chart-context/resolve", {
        exchange: context.exchange, market_type: context.marketType, symbol: context.symbol,
        interval: context.interval, fidelity_preference: "FAST",
        ...(chartDates ? { range_mode: "CUSTOM", start_time_ms: startTime, end_time_ms: endTime - 1 } : { range_mode: "ALL_AVAILABLE" }),
        ...klineSeriesIdentityField(context.exchange, context),
      });
      if (!alive.current) return;
      setResolution(frozen);
      if (frozen.status !== "READY") { setBusy(false); return; }
      // One payload for the chart's history over a range: the manual run and every FOLLOW rebuild (P4a) use it.
      const chartRunPayload = async (resolved: ChartContextResolution, range: FollowRange) => {
        const inputs = await freezeAdvancedInputs(advanced, language, { ...range, exchange: context.exchange, market_type: context.marketType });
        return { ...(props.signalChart ? { signal_chart: props.signalChart } : {}), ...inputs, ...execution,
          language, source: script, parameters: params, dataset_id: resolved.dataset_id, data_epoch: resolved.data_epoch,
          snapshot_hash: resolved.snapshot_hash, ...range,
          interval: context.interval, exchange: context.exchange, market_type: context.marketType,
          context: { symbol: `${context.exchange.toUpperCase()}:${context.symbol}`, timeframe: nativeTimeframe(context.interval), ...(pineMetadata ? { metadata: pineMetadata } : {}) },
        };
      };
      const range = { start_time_ms: frozen.coverage.requested_start_ms ?? frozen.coverage.available_start_ms!,
        end_time_ms: frozen.coverage.requested_end_ms ?? frozen.coverage.available_end_ms! };
      const manager = requireStrategyManager();
      const result = await manager.createNativeRun(mode, await chartRunPayload(frozen, range), crypto.randomUUID());
      if (alive.current && CHART_STRATEGY_FOLLOW_ENABLED && props.docked) {
        const bindings = followBindings(context, result.run_id, { route: "chart", rangeMode: dates,
          advanced: { contexts: advanced.contexts, magnifier: advanced.magnifier } });
        const base = nativeChartFollow(result, result.run_id, context, mode, manager, bindings);
        if (base) pendingFollow.current = { runId: result.run_id, baseId: result.run_id, base };
        patchInstance.current(instanceId, { drafts: { [bindingsKey]: bindings } });
      }
      if (alive.current) receiveRun(result);
    } catch (reason) { if (alive.current) { setError(preparationError(reason)); setBusy(false); } }
  };
  const ownedRunIds = strategyRunIds(props.instance, mode);
  const showHistoricalRun = (value: NativeRun) => {
    pendingOverview.current = null;
    setError("");
    setHistoricalRun(value);
    const row = manualHistoryItem(value);
    setHistory(items => items.map(item => item.run_id === row.run_id ? row : item));
    selectTab("overview");
  };
  const visibleHistory = allHistory ? history : history.filter((item) => ownedRunIds.has(item.run_id));
  const reportRun = historicalRun ?? (run?.result ? run : previousRun);
  // ADR-BACKTEST-015 P1c: in the dock, the trades view reads the shared run result when it is this run's.
  const sharedResult = CHART_RUN_RESULT_VIEWS_ENABLED && props.docked && props.overlayResult
    && props.overlayResult.run.family !== "host" && props.overlayResult.run.runId === reportRun?.run_id ? props.overlayResult : null;
  const navigation = useReportNavigation(reportRun?.run_id, selectTab, historicalRun ? undefined : followed?.baseId);
  const performanceOpen = tab === "overview" && navigation.screen === "performance";
  const changeTab = (next: typeof tab) => { navigation.leave(); selectTab(next); };
  useLayoutEffect(() => {
    if (tab === "overview" && scrollPane.current) scrollPane.current.scrollTop = 0;
  }, [tab, navigation.screen]);
  const executionDataMatches = useMemo(() => executionDataState === "ready"
    && sameExecutionData(reportRun?.config?.execution_data, executionData), [executionDataState, reportRun?.config?.execution_data, executionData]);
  const accountDataMatches = useMemo(() => accountDataState === "ready"
    && sameExecutionData(reportRun?.config?.account_data, accountData), [accountDataState, reportRun?.config?.account_data, accountData]);
  let parametersChanged = false;
  try { parametersChanged = JSON.stringify(reportRun?.config?.parameters ?? {}) !== JSON.stringify(JSON.parse(parameters)); } catch { parametersChanged = true; }
  const range = { mode: useLoaded ? "loaded" as const : "manual" as const, start: historyStart, end: historyEnd };
  const manual = chartDates && !useLoaded ? manualBounds(range) : null;
  const dateChanged = chartDates && !useLoaded && (!manual || manual.start_time_ms !== reportRun?.config?.start_time_ms || manual.end_time_ms !== reportRun?.config?.end_time_ms);
  const resultStale = !!reportRun && (dateChanged || reportRun !== run || reportRun.config?.source !== source || reportRun.config?.language !== language || parametersChanged || !sameChartSignalInput(reportRun.config?.signal_chart, props.signalChart)
    || datasetIdentityChanged(reportRun.config, props.dataset)
    || (mode === "CANDLESCOPE" && (!reportRun.config || executionSettingsChanged(reportRun.config,
      { hostSettings, fidelity, fillRecalculation: fillRecalculation && (language === "pine" || fidelity !== "BAR_APPROX"),
        uploaded: executionData !== null, account: accountDraft, costSensitivityMode: language === "pine" ? costSensitivityMode : "AUTO" }, executionDataMatches, accountDataMatches))));
  const available = capabilities?.engines.find((item) => item.language === language);
  const engineReady = mode === "NATIVE" ? available?.available : available?.external_available;
  const bookFileNeeded = bookFileRequired(mode, fidelity, executionData);
  const canPrepare = automatic && automaticHostExecution(mode, hostSettings, fidelity, fillRecalculation, executionData, accountOptions) !== undefined
    && !props.dataset && !advanced.contexts.length && !advanced.magnifier;
  const blockRun = busy || !!accountError || (mode === "CANDLESCOPE" && fidelity !== "BAR_APPROX" && executionDataState !== "ready")
    || bookFileNeeded || !engineReady;
  const runDisabled = blockRun || (useLoaded && !loaded);
  const feedbackRun = historicalRun ?? run;
  const { status, errorDetails } = nativeRunFeedback({ current: run, historical: historicalRun,
    error, busy, preparationState: preparation?.state, needsData: !!resolution && resolution.status !== "READY" });
  const onStatusChange = props.onStatusChange;
  useEffect(() => {
    if (props.active !== false) onStatusChange?.(status);
  }, [onStatusChange, props.active, status]);
  const inputLimit = /STRATEGY_INPUT_LIMIT: .*requires (\d+) rows \(limit (\d+)\)/.exec(errorDetails);
  const errorLocation = !historicalRun || (historicalRun.config?.source === source && historicalRun.config?.language === language)
    ? diagnosticLocation(errorDetails, source) : null;
  const sma = useMemo(() => readSma(source), [source]);
  const [tradeVisited, setTradeVisited] = useState(tab === "trades");
  useEffect(() => { if (tab === "trades") setTradeVisited(true); }, [tab]);
  const [codeVisited, setCodeVisited] = useState(!props.docked || tab === "script");
  useEffect(() => { if (tab === "script") setCodeVisited(true); }, [tab]);
  const applyQuick = (change: QuickChange) => {
    if (blockRun || (change.range ? change.range.mode === "loaded" && !chartRange : runDisabled)) return;
    if (change.range) selectRange(change.range.mode, change.range.start, change.range.end);
    if (change.source !== undefined) save(change.source, parameters);
    if (change.hostSettings) {
      setHostSettings(change.hostSettings);
      saveExecution({ hostSettings: change.hostSettings });
    }
    if (tab !== "trades") selectTab("overview");
    void start(false, change);
  };
  const runNow = () => { if (!runDisabled) void start(); };
  // B-333b: a Pine strategy in the chart's list tracks forward only in the close-bar order subset; the backend
  // compiles the code to say so, and the disabled entry names what the script uses instead.
  const forwardOffered = strategyList && language === "pine" && CHART_STRATEGY_FOLLOW_ENABLED;
  const forwardLibraries = useMemo(() => { try { return parsePineLibraries(advanced.libraries); } catch { return null; } }, [advanced.libraries]);
  const forwardParameters = useMemo(() => {
    try {
      const value: unknown = JSON.parse(parameters);
      return value && typeof value === "object" && !Array.isArray(value) ? value as Record<string, unknown> : null;
    } catch { return null; }
  }, [parameters]);
  const forwardCheck = usePineForwardSupport(strategyManager?.continuous, source, forwardLibraries,
    forwardOffered && !props.signalChart && props.active !== false);
  const forwardRefusal = !forwardOffered ? null : props.signalChart ? t("strategyForward.pineSignalChart")
    : forwardParameters === null ? t("native.parametersInvalid")
    : forwardLibraries === null ? `${t("strategyForward.pineCheckFailed")} ${t("native.inputs.libraries")}`
    : pineForwardRefusal(forwardCheck);
  useControlCommands(() => ({ id: `native:${props.cellScope}:${mode}`, title: "Native strategy draft, run and report",
    context: () => ({ session: props.session, dataset: props.dataset, mode, language, source, parameters, hostSettings, fidelity, fillRecalculation,
      rangeMode, loaded, historyStart, historyEnd, automaticContexts, executionOrigin, advanced: contextReference(advanced), executionData: contextReference(executionData), runId: run?.run_id, historicalRunId: historicalRun?.run_id, allHistory, busy, executionDataState }),
    snapshot: () => ({ session: props.session, dataset: props.dataset, mode, language, source, parameters, hostSettings, fidelity, fillRecalculation,
      rangeMode, loaded, historyStart, historyEnd, automaticContexts, executionOrigin, advanced, busy, error, capabilities, resolution, preparation, resultStale, tab,
      run: run ? { runId: run.run_id, state: run.state, runtimeIdentity: run.runtime_identity, error: run.error, reportHash: run.result?.report_hash,
        trades: run.result?.trades.length, orders: run.result?.orders.length } : null,
      allHistory, historicalRunId: historicalRun?.run_id ?? null, visibleHistory: visibleHistory.slice(0, 100).map((item) => item.run_id), history: history.slice(0, 100).map((item) => ({ runId: item.run_id, state: item.state, createdAt: item.created_at_ms })) }), commands: [
      command("draft", "Edit/save the active source and JSON parameters through the existing draft persistence action.",
        object({ source: optional(text(48000)), parameters: optional(record) }), (input) => save(input.source ?? source, input.parameters === undefined ? parameters : JSON.stringify(input.parameters)), { available: () => !busy }),
      command("language", "Switch draft language; saved language drafts are restored.", object({ language: choice(["pine"]) }), ({ language }) => props.onInstanceChange(props.instance.id, { language }), { available: () => !busy }),
      command("mode", "Switch native/external simulation execution mode.", object({ mode: choice(["NATIVE", "CANDLESCOPE"]) }), ({ mode }) => props.onExecutionModeChange(mode), { available: () => !busy }),
      command("range", "Set an increasing UTC preparation date range.", object({ start: text(10), end: text(10) }), ({ start, end }) => {
        const valid = (date: string) => /^\d{4}-\d{2}-\d{2}$/.test(date) && Number.isFinite(Date.parse(`${date}T00:00:00Z`)) && new Date(`${date}T00:00:00Z`).toISOString().slice(0, 10) === date;
        if (!valid(start) || !valid(end) || end <= start) throw new Error("INVALID_RANGE");
        selectRange("manual", start, end);
      }, { available: () => !busy && automatic && mode === "NATIVE" && !props.dataset }),
      command("hostSettings", "Configure external simulation account and fees.", object({ initial_balance: optional(controlNumber(0)), slippage_bps: optional(controlNumber(0)), taker_fee_bps: optional(controlNumber(0)), price_tick: optional(controlNumber(0)) }),
        (patch) => { const next = { ...hostSettings, ...patch }; setHostSettings(next); saveExecution({ hostSettings: next }); }, { available: () => !busy && mode === "CANDLESCOPE" }),
      command("datasets", "Read the current native input dataset catalog.", empty, () => nativeApi<{ datasets: InputDataset[] }>("/datasets"), { readOnly: true }),
      command("advancedInputs", "Select existing additional datasets by ID/epoch and edit Pine library source mapping. Run retains snapshot revalidation.", object({ contexts: array(object({ datasetId: text(128), dataEpoch: text(128), symbol: text(128) }), 16), magnifier: nullable(object({ datasetId: text(128), dataEpoch: text(128) })), libraries: record }), async ({ contexts, magnifier, libraries }) => {
        if (Object.values(libraries).some((item) => typeof item !== "string") || (language !== "pine" && (magnifier || Object.keys(libraries).length)) || (mode !== "NATIVE" && (magnifier || Object.keys(libraries).length))) throw new Error("NATIVE_INPUT_UNSUPPORTED");
        const { datasets } = await nativeApi<{ datasets: InputDataset[] }>("/datasets");
        const select = ({ datasetId, dataEpoch }: { datasetId: string; dataEpoch: string }) => { const item = datasets.find((row) => row.dataset_id === datasetId && row.data_epoch === dataEpoch); if (!item) throw new Error("DATA_SNAPSHOT_MISMATCH"); return item; };
        const selected = contexts.map((row) => ({ dataset: select(row), symbol: row.symbol.trim() }));
        if (new Set(selected.map((row) => `${row.symbol}@${nativeTimeframe(row.dataset.interval)}`)).size !== selected.length) throw new Error("DUPLICATE_CONTEXT");
        setAdvanced({ contexts: selected, magnifier: magnifier ? select(magnifier) : null, libraries: JSON.stringify(libraries) });
      }, { available: () => !busy }),
      command("preparationContexts", "Edit typed automatic data-preparation contexts and save the draft.", object({ contexts: array(object({ exchange: text(96), market_type: text(96), symbol: text(96), interval: text(24), binding_symbol: text(128, 0), warmup_bars: optional(controlNumber(0, 5000, true)) }), 16) }), ({ contexts }) => { setAutomaticContexts(contexts); save(source, parameters, contexts); }, { available: () => !busy && automatic && mode === "NATIVE" && !props.dataset }),
      command("fidelity", "Set the external simulation execution fidelity and fill recalculation; clears previous run exactly as the UI does.", object({ fidelity: choice(["BAR_APPROX", "TRADE_TAPE", "BOOK_ASSISTED", "BOOK_DEPTH", "BOOK_SAMPLED"]), fillRecalculation: bool }), ({ fidelity, fillRecalculation }) => { setFidelity(fidelity); setFillRecalculation(fillRecalculation); saveExecution({ fidelity, fillRecalculation }); setRun(null); setPreviousRun(null); }, { available: () => !busy && mode === "CANDLESCOPE" }),
      command("executionFile", "Load bounded JSON execution data through the same upload state and engine-side validation.", object({ fileRef: nullable(text(96)) }), async ({ fileRef }) => {
        const upload = ++executionUpload.current; setExecutionData(null); setExecutionDataState(fileRef ? "loading" : "ready"); saveExecution({ uploaded: !!fileRef });
        if (!fileRef) return;
        try { const value: unknown = JSON.parse(await (await readControlFile(fileRef)).text()); if (upload === executionUpload.current) { setExecutionData(value); setExecutionDataState("ready"); setError(""); } }
        catch (reason) { if (upload === executionUpload.current) { setExecutionDataState("invalid"); setError(String(reason)); } throw reason; }
      }, { available: () => !busy && mode === "CANDLESCOPE" && fidelity !== "BAR_APPROX" }),
      command("executionOrigin", "Choose the execution-data origin through the persisted draft flow.", object({ origin: choice(["", "binance-futures"]) }), ({ origin }) => {
        setExecutionOrigin(origin); save(source, parameters, automaticContexts, historyStart, historyEnd, origin);
      }, { available: () => !busy && automatic && !!props.dataset && props.session.exchange === "local" && fidelity === "TRADE_TAPE" && executionData === null }),
      command("historyScope", "Include all existing strategy run history or only this instance's history.", object({ all: bool }), ({ all }) => setAllHistory(all)),
      command("selectHistory", "Open an existing visible history run report.", object({ runId: nullable(text(128)) }), async ({ runId }) => {
        if (!runId) { setHistoricalRun(null); return; } if (!visibleHistory.some((row) => row.run_id === runId)) throw new Error("HISTORY_UNAVAILABLE");
        showHistoricalRun(await requireStrategyManager().loadNativeRun(mode, runId));
      }, { available: () => !busy }),
      command("exportReport", "Export the current native/external report through its existing backend export endpoint to a fileRef.", empty, async () => {
        if (!reportRun?.result) throw new Error("REPORT_UNAVAILABLE"); const response = await fetch(nativeExportUrl(reportRun.run_id, reportRun.execution_mode));
        if (!response.ok) throw new Error(`REPORT_EXPORT_FAILED:${response.status}`); return publishControlFile(await response.blob(), "strategy-report.json");
      }, { available: () => !!reportRun?.result }),
      command("run", "Start the existing run/preparation flow. Poll inspect for busy, error, resolution and run.state; acknowledgement does not mean completion.", empty,
        () => { void start(); return { submitted: true }; }, { available: () => !busy && !(mode === "CANDLESCOPE" && fidelity !== "BAR_APPROX" && executionDataState !== "ready") && !bookFileNeeded && !!(mode === "NATIVE" ? available?.available : available?.external_available) }),
      command("prepare", "Materialize the inspected missing-data resolution and start the run.", empty, () => { void start(true); return { submitted: true }; }, { available: () => !busy && !!resolution && resolution.status !== "READY" }),
      command("cancelRun", "Cancel the current strategy run.", empty, async () => receiveRun(await requireStrategyManager().cancelNativeRun(mode, run!.run_id)), { available: () => !!run && !nativeTerminal(run.state), interrupt: true }),
      command("cancelPreparation", "Cancel the current data preparation job.", empty, async () => {
        const value = await preparationRequest<PreparationJob>(`/${preparation!.id}/cancel`, { method: "POST" }); preparationSubmission.current = null; setPreparation(value);
      }, { available: () => !!preparation && !["READY", "CANCELLED"].includes(preparation.state) && preparation.stage !== "STARTING" && !preparation.cancel_requested, interrupt: true }),
      command("forward", "Track this Pine strategy forward from a past date (HISTORY_LIVE) or from now (LIVE_ONLY), or go back (null).", object({ start: nullable(choice(["HISTORY_LIVE", "LIVE_ONLY"])) }),
        ({ start }) => setForwardStart(start), { available: () => forwardOffered && (forwardStart !== null || forwardRefusal === null) }),
      command("tab", "Select the strategy editor/settings/report/history tab.", object({ tab: choice(["script", "settings", "overview", "trades", "history"]) }), ({ tab }) => selectTab(tab)),
      command("report", "Read a bounded page of the current report; authority, stale status and hashes are retained.", object({ section: choice(["trades", "orders", "equity", "bars", "graphics"]), offset: optional(controlNumber(0, 1e9, true)), limit: optional(controlNumber(1, 500, true)) }),
        ({ section, offset = 0, limit = 100 }) => ({ runId: reportRun?.run_id, stale: resultStale, authority: reportRun?.result?.account_authority,
          reportHash: reportRun?.result?.report_hash, total: reportRun?.result?.[section].length ?? 0, items: reportRun?.result?.[section].slice(offset, offset + limit) ?? [] }), { readOnly: true }),
    ] }), props.active !== false);
  if (forwardStart) return <section className={`native-strategy-panel${props.docked ? " native-strategy-docked" : ""}`}
    aria-label={t("strategyForward.title")} data-testid="native-strategy-forward-view">
    <div className="continuous-mode strategy-forward-bar" data-testid="strategy-forward-bar">
      <strong>{t("strategyForward.title")}</strong>
      <SegmentedControl size="sm" label={t("strategyForward.start")} value={forwardStart}
        options={[{ value: "HISTORY_LIVE", label: t("strategyForward.fromDate") }, { value: "LIVE_ONLY", label: t("strategyForward.fromNow") }]}
        onChange={setForwardStart} />
      <Button size="sm" variant="ghost" onClick={() => setForwardStart(null)}>{t("strategyForward.back")}</Button>
    </div>
    <div className="native-dock-scroll">
      <Suspense fallback={<p className="strategy-dock-empty">{t("continuous.loading")}</p>}>
        <ContinuousStrategyPanel key={JSON.stringify([props.cellScope, props.session, forwardStart])}
          {...(props.signalChart ? { signalChart: props.signalChart } : {})}
          scope={JSON.stringify([props.cellScope, "native-forward"])} session={props.session} mode={forwardStart}
          source={source} language="pine" parameters={{ ...forwardParameters, __pineLibrariesText: advanced.libraries }}
          trusted={false} active={props.active !== false} chartActive={props.active !== false && props.shownOnChart !== false}
          marketWindow={props.continuousMarketWindow ?? null} liveBars={props.liveBarsAvailable}
          {...(props.onLocateTrade ? { onLocateTrade: props.onLocateTrade } : {})}
          {...(props.onForwardOverlayRunChange ? { onOverlayRunChange: props.onForwardOverlayRunChange } : {})}
          editor={(startForward) => <div className="native-code-editor native-forward-source">
            <Suspense fallback={<div className="chart-strategy-editor-loading">{t("chartTester.editorLoading")}</div>}>
              <StrategyScriptWorkspace source={source} language="pine" cursor={null} issues={[]} focusIssue={null} focusOnMount={false}
                readOnly ariaLabel={t("native.source")} onSourceChange={ignoreCursor} onCursorChange={ignoreCursor} onRun={startForward} />
            </Suspense>
          </div>} />
      </Suspense>
    </div>
  </section>;
  return <section className={`native-strategy-panel${props.docked ? " native-strategy-docked" : ""}`} aria-label={t("native.title")}
    {...(followWindow ? { "data-follow-closed-bar": closedBar ?? "", "data-follow-covered-end": follow.coveredEndMs ?? "" } : {})}>
    {!props.docked && <header><strong>{t(mode === "NATIVE" ? "native.title" : "native.external.title")}</strong><span>{props.session.symbol} · {formatIntervalLabel(props.session.interval)}</span><IconButton size="sm" label={t("backtest.close")} icon={<Icon name="close" size={14} />} onClick={props.onClose} /></header>}
    {props.docked && <StrategyDockSlot name="tabs"><Tabs className="strategy-dock-view-tabs" label={t("chartTester.tabsAria")} value={tab} onChange={changeTab}
      tabs={SESSION_TABS.filter(item => item !== "settings" || tab === item).map((item) => ({ value: item,
        label: t(item === "history" ? "ux.history" : item === "trades" ? "strategyPanel.trades" : `chartTester.tab.${item}`) }))} /></StrategyDockSlot>}
    <StrategyDockSlot name="actions"><div className="strategy-dock-run">
      {status !== "idle" && !(followStatus && !historicalRun && status === "completed") && <span role="status" className="strategy-run-status" data-status={status}><i aria-hidden="true" />{t(`strategyReview.status.${status}`)}</span>}
      {followStatus && !historicalRun && <span role="status" className="strategy-run-status" data-status={rebuildingHistory ? "running" : chartFollowStatusTone(followStatus.state)}
        data-follow-state={rebuildingHistory ? "recalculating" : followStatus.state} data-testid="native-strategy-follow-status" title={chartFollowStatusLabel(followStatus)}><i aria-hidden="true" />
        {rebuildingHistory ? t("strategyReview.status.running") : followStatus.state === "live" && reportRun?.result?.bars.length
          ? `${t("export.bg.auto")} · ${t("status.barCount", { count: reportRun.result.bars.length })}` : chartFollowStatusLabel(followStatus)}</span>}
      {run && !nativeTerminal(run.state) && <Button size="sm" variant="ghost" icon={<Icon name="stop" size={11} filled />}
        onClick={() => void requireStrategyManager().cancelNativeRun(mode, run.run_id).then(receiveRun).catch((reason) => setError(String(reason)))}>
        {t("native.cancel")}</Button>}
      <Button size="sm" variant="primary" icon={<Icon name="play" size={11} filled />} disabled={runDisabled} onClick={runNow}
        title={t(mode === "NATIVE" ? "native.run" : "native.external.run")}>
        {t("chartTester.run")}</Button>
      {props.docked && <StrategyActions navigate={changeTab} trades={sharedResult?.result.trades}
        run={props.externalReport ? null : reportRun} navigation={navigation}
        forward={forwardOffered ? () => setForwardStart("HISTORY_LIVE") : undefined} refusal={forwardRefusal} />}
    </div></StrategyDockSlot>
    <StrategyDockSlot name="notice">
      {preparation && !["READY", "CANCELLED"].includes(preparation.state) && <InlineAlert
        title={`${t("preparation.title")} · ${preparation.completed}/${preparation.total}`}
        action={<Button size="sm" variant="ghost" disabled={preparation.stage === "STARTING" || preparation.cancel_requested} onClick={() => void preparationRequest<PreparationJob>(`/${preparation.id}/cancel`, { method: "POST" }).then((value) => { preparationSubmission.current = null; setPreparation(value); }).catch((reason) => setError(String(reason)))}>{t("preparation.cancel")}</Button>}>
        <PreparationWaiting job={preparation} />
      </InlineAlert>}
      {resolution && resolution.status !== "READY" && <InlineAlert tone="warning" title={t("strategyReview.status.needsData")}
        action={<Button size="sm" disabled={runDisabled} onClick={() => void start(true)}>{t("native.prepare")}</Button>}>
        {chartContextStatusLabel(resolution.status)}
      </InlineAlert>}
      {errorDetails && <InlineAlert tone="danger" title={t("strategyReview.status.failed")}
        action={errorLocation ? <Button size="sm" variant="ghost" onClick={() => {
          selectTab("script");
          setErrorFocus({ line: errorLocation.line, column: errorLocation.column });
        }}>{t("native.jumpToError", { line: errorLocation.line, column: errorLocation.column })}</Button> : undefined}>
        <p>{inputLimit ? t("native.inputLimit", { count: inputLimit[1]!, limit: inputLimit[2]! })
          : errorDetails.includes(t("native.parametersInvalid")) ? t("native.parametersInvalid")
          : errorDetails.includes(t("native.external.originRequired")) ? t("native.external.originRequired") : t("native.executionErrorHelp")}</p>
        <Disclosure summary={t("plugin.techDetails")}><pre className="strategy-dock-detail">{errorDetails}</pre></Disclosure>
      </InlineAlert>}
      {capabilities && !engineReady && <InlineAlert>
        <p>{browserHost() ? t("browser.scripts.desktopOnly") : `${t("indicator.editor.runtimeUnavailableHelp")} ${t("native.platformHelp")}`}</p>
        {available?.reason && <Disclosure summary={t("plugin.techDetails")}><p>{available.reason}</p></Disclosure>}
      </InlineAlert>}
      {historicalRun && !props.docked && <InlineAlert title={t("strategyHistory.viewing")}
        action={<Button size="sm" variant="ghost" onClick={() => setHistoricalRun(null)}>{t("strategyHistory.latest")}</Button>}>
        <code>{historicalRun.run_id}</code>
      </InlineAlert>}
    </StrategyDockSlot>
    {performanceOpen ? null : props.docked && historicalRun && (tab === "overview" || tab === "trades")
      ? <HistoricalConditions run={historicalRun} onClose={() => setHistoricalRun(null)} />
      : props.docked && <NativeQuickControls session={props.session} busy={busy} settingsOpen={tab === "settings"}
      range={!props.fixedRange && (chartDates || canPrepare) ? range : null} loaded={chartRange} allowLoaded={chartDates}
      sma={sma} host={mode === "CANDLESCOPE" ? hostSettings : null} blockRun={blockRun} runDisabled={runDisabled}
      apply={applyQuick} navigate={selectTab} allowNative={!props.signalChart} onMode={props.onExecutionModeChange} />}
    <div className="native-dock-scroll" ref={scrollPane} onScroll={(event) => { scrollPositions.current[tab] = event.currentTarget.scrollTop; }}>
    <div hidden={props.docked && tab !== "script"} className="native-code">
      <div className="native-code-editor">
        {codeVisited && <Suspense fallback={<div className="chart-strategy-editor-loading">{t("chartTester.editorLoading")}</div>}>
          <StrategyScriptWorkspace key={language} source={source} language={language} cursor={errorFocus} issues={[]} focusIssue={null} focusOnMount={errorFocus !== null}
            readOnly={busy} ariaLabel={t("native.source")} onSourceChange={(value) => save(value, parameters)} onCursorChange={ignoreCursor} onRun={runNow} />
        </Suspense>}
      </div>
      <aside className="native-code-side">
        {!strategyList && <SegmentedControl size="sm" label={t("native.language")} value={language}
          options={[
            { value: "pine", label: t("chartTester.language.pine"), disabled: busy },
            ...(props.onSelectPython ? [{ value: "python", label: strategyLanguageLabel("python"), disabled: busy }] : []),
          ]}
          onChange={(value) => {
            if (value === "python") props.onSelectPython?.();
            else props.onInstanceChange(props.instance.id, { language: "pine" });
          }} />}
        {props.docked && sma && <NativeParameterForm key={source + JSON.stringify(hostSettings)}
          sma={sma} host={mode === "CANDLESCOPE" ? hostSettings : null} runDisabled={runDisabled} apply={applyQuick} />}
        <Field label={t("native.parameters")}>
          <Textarea className="native-parameters" value={parameters} disabled={busy} spellCheck={false} onChange={(event) => save(source, event.target.value)} />
        </Field>
      </aside>
    </div>
    <div hidden={props.docked && tab !== "settings"} className="native-dock-settings">
      <section className="strategy-settings-section">
        <h3>{t(strategyList ? "strategyExecution.title" : "native.mode")}</h3>
        <div className="strategy-engine-options" role="radiogroup" aria-label={t(strategyList ? "strategyExecution.title" : "native.mode")}>
          {(["NATIVE", "CANDLESCOPE"] as const).map((engine) => <OptionButton key={engine} variant="card" className="strategy-engine-option" role="radio" selected={mode === engine} disabled={busy || (!!props.signalChart && engine === "NATIVE")}
            onClick={() => { if (mode !== engine) props.onExecutionModeChange(engine); }}>
            <strong>{t(strategyList ? (engine === "NATIVE" ? "strategyExecution.script" : "strategyExecution.candleScope")
              : engine === "NATIVE" ? "native.title" : "native.external.title")}</strong>
            <span>{t(engine === "NATIVE" ? "native.description" : "native.external.description")}</span>
          </OptionButton>)}
        </div>
      </section>
      {(chartDates || canPrepare) && <section className="strategy-settings-section">
        <h3>{t("chartTester.settings.date")}</h3>
        {chartDates && <SegmentedControl size="sm" label={t("chartTester.settings.date")} value={rangeMode}
          options={[{ value: "loaded", label: t("native.loadedRange"), disabled: busy }, { value: "manual", label: t("ux.customRange"), disabled: busy }]}
          onChange={(value: ChartRangeMode) => selectRange(value)} />}
        {useLoaded && <small>{loaded ? t("chartTester.settings.dateAbsolute", {
          start: new Date(loaded.start_time_ms).toLocaleString(locale, { timeZone: "UTC" }),
          end: new Date(loaded.end_time_ms).toLocaleString(locale, { timeZone: "UTC" }),
        }) + " UTC" : t("chartTester.run.waitingForChart")}</small>}
        {!props.fixedRange && !useLoaded && <div className="strategy-settings-grid">
          <Field label={t("preparation.startDate")}><Input size="sm" type="date" disabled={busy} value={historyStart} onChange={(event) => { setHistoryStart(event.target.value); save(source, parameters, automaticContexts, event.target.value, historyEnd); }} /></Field>
          <Field label={t("preparation.endDate")}><Input size="sm" type="date" disabled={busy} value={historyEnd} onChange={(event) => { setHistoryEnd(event.target.value); save(source, parameters, automaticContexts, historyStart, event.target.value); }} /></Field>
        </div>}
        {canPrepare && <NativePreparationContexts
          value={automaticContexts} onChange={(value) => { setAutomaticContexts(value); save(source, parameters, value); }} disabled={busy}
          exchange={props.session.exchange} marketType={props.session.marketType} symbol={props.session.symbol} />}
      </section>}
      {mode === "CANDLESCOPE" && <section className="strategy-settings-section">
        <h3>{t("chartTester.settings.fee")}</h3>
        <div className="strategy-settings-grid">{(["initial_balance", "slippage_bps", "taker_fee_bps", "price_tick"] as const).filter((field) => field !== "price_tick" || accountDraft.accountModel !== "LINEAR_PERP_ONE_WAY_V2").map((field) => <Field key={field} label={t(`native.external.${field}`)}>
          <Input size="sm" type="number" min="0" step="any" disabled={busy} value={hostSettings[field]} onChange={(event) => {
            const next = { ...hostSettings, [field]: Number(event.target.value) }; setHostSettings(next); saveExecution({ hostSettings: next });
          }} />
        </Field>)}</div>
      </section>}
      {mode === "CANDLESCOPE" && <section className="strategy-settings-section">
        <h3>{t("native.external.fidelity")}</h3>
        <div className="strategy-settings-grid">
          <Field label={t("native.external.fidelity")}><Select size="sm" disabled={busy} value={fidelity} onChange={(event) => { setFidelity(event.target.value); saveExecution({ fidelity: event.target.value }); }}>
            <option value="BAR_APPROX">BAR_APPROX</option><option value="TRADE_TAPE">TRADE_TAPE</option><option value="BOOK_ASSISTED">BOOK_ASSISTED</option><option value="BOOK_DEPTH">BOOK_DEPTH</option>
            <option value="BOOK_SAMPLED">{t("native.external.sampledLabel")}</option>
          </Select></Field>
          {automatic && props.dataset && props.session.exchange === "local" && fidelity === "TRADE_TAPE" && executionData === null &&
            <Field label={t("native.external.executionOrigin")}><Select size="sm" disabled={busy} value={executionOrigin} onChange={(event) => {
              setExecutionOrigin(event.target.value); save(source, parameters, automaticContexts, historyStart, historyEnd, event.target.value);
            }}><option value="">{t("native.external.originRequired")}</option><option value="binance-futures">{t("native.external.binanceUsdm")}</option></Select></Field>}
          {fidelity !== "BAR_APPROX" && <FileDrop key={executionInputKey} compact label={t("native.external.executionData")} hint=".json" accept="application/json,.json" disabled={busy} onFiles={([file]) => {
            const upload = ++executionUpload.current;
            setExecutionData(null);
            setExecutionDataState(file ? "loading" : "ready");
            saveExecution({ uploaded: !!file });
            if (file) void file.text().then((text) => {
              if (upload !== executionUpload.current) return;
              setExecutionData(JSON.parse(text)); setExecutionDataState("ready"); setError("");
            }).catch((reason) => {
              if (upload !== executionUpload.current) return;
              setExecutionDataState("invalid"); setError(String(reason));
            });
          }} />}
        </div>
        {fidelity !== "BAR_APPROX" && executionDataState === "missing" && <p role="status">{t("native.external.uploadMissing")}</p>}
        {bookFileNeeded && executionDataState === "ready" && <p role="status" data-testid="native-book-file-required">{t("strategyExecution.bookFileRequired")}</p>}
        {fidelity !== "BAR_APPROX" && (executionData !== null || executionDataState !== "ready") && <Button size="sm" variant="ghost" className="strategy-settings-action" disabled={busy} onClick={() => {
          executionUpload.current += 1; setExecutionInputKey((key) => key + 1); setExecutionData(null); setExecutionDataState("ready"); setError(""); saveExecution({ uploaded: false });
        }}>{t("native.external.clearUpload")}</Button>}
        {fidelity === "BOOK_DEPTH" && <p>{t("native.external.depthHint")}</p>}
        {fidelity === "BOOK_SAMPLED" && <p>{t("native.external.sampledHint")}</p>}
        {(fidelity !== "BAR_APPROX" || language === "pine") && <><Checkbox disabled={busy} checked={fillRecalculation} onChange={(event) => { setFillRecalculation(event.target.checked); saveExecution({ fillRecalculation: event.target.checked }); }}
          label={t("native.external.fillRecalculation")} description={t("native.external.fillHint")} />{fidelity !== "BOOK_SAMPLED" && fidelity !== "BAR_APPROX" && <p>{t("native.external.dataHint")}</p>}</>}
      </section>}
      {mode === "CANDLESCOPE" && language === "pine" && <WorkbenchAccountSettings value={accountDraft} data={accountData}
        state={accountDataState} inputKey={accountInputKey} disabled={busy} error={accountError}
        onChange={(value) => { setAccountDraft(value); saveExecution({ account: value }); }} onFile={uploadAccount} />}
      {mode === "CANDLESCOPE" && language === "pine" && <section className="strategy-settings-section">
        <Checkbox checked={costSensitivityMode === "AUTO"} disabled={busy}
          onChange={(event) => { const value = event.target.checked ? "AUTO" : "SKIP"; setCostSensitivityMode(value); saveExecution({ costSensitivityMode: value }); }}
          label={t("native.cost.enable")} description={t("native.cost.enableHelp")} />
      </section>}
      <Disclosure className="strategy-settings-advanced" summary={t("replay.hub.sectionAdvanced")}>
        <NativeAdvancedInputs native={mode === "NATIVE"} value={advanced} onChange={(next) => {
          setAdvanced(next);
          save(source, parameters, automaticContexts, historyStart, historyEnd, executionOrigin, next);
        }} language={language} disabled={busy} exchange={props.session.exchange} />
      </Disclosure>
    </div>
    <div className="native-dock-report" data-view={tab} hidden={props.docked && tab !== "overview" && tab !== "trades"}>
      {resultStale && !historicalRun && (sharedResult && tab === "trades" || !reportRun?.result) && <InlineAlert tone="warning" title={t("chartTester.result.staleGuidanceTitle")}
        action={<Button size="sm" disabled={runDisabled} onClick={runNow}>{t("chartTester.run")}</Button>} />}
      {!reportRun?.result && props.docked && <div className="strategy-dock-empty">
        <p>{t("strategyDock.empty")}</p>
        <Button size="sm" variant="primary" icon={<Icon name="play" size={11} filled />} disabled={runDisabled} onClick={runNow}>{t("chartTester.run")}</Button>
      </div>}
      {sharedResult && (tab === "trades" || tradeVisited) && <div hidden={tab !== "trades"} className="chart-strategy-trade-report" data-testid="run-result-views">
        <ContractPriceNotice market={props.session} />
        {reportRun && <NativeMarginNotice run={reportRun} />}
        <RunResultTradeList key={sharedResult.run.runId + (navigation.slice ? ":slice" : "")} result={sharedResult.result}
          navigation={navigation} locale={locale}
          active={props.active !== false && tab === "trades"} onLocateTrade={props.onLocateTrade ?? (() => undefined)}
          {...(props.onReviewTrade ? { onReviewTrade: props.onReviewTrade } : {})} />
      </div>}
      {reportRun?.result && !props.externalReport && <div className="native-report-holder" hidden={!!sharedResult && tab === "trades"}>
        <NativeStrategyReport key={reportRun.run_id} run={reportRun} position={sharedResult?.result.open_position}
          navigation={props.docked && tab === "overview" ? navigation : undefined} shared={sharedResult?.result}
          onLocate={props.onLocateTrade} onReviewTrade={props.onReviewTrade}
          active={!historicalRun && props.active !== false && (!props.docked || (!sharedResult && tab === "trades"))}
        stale={(!historicalRun && resultStale) || datasetIdentityChanged(reportRun.config, props.dataset)}
          view={props.docked ? (!sharedResult && tab === "trades" ? "trades" : "overview") : "all"} />
      </div>}
    </div>
    <div hidden={props.docked && tab !== "history"} className="native-history">
      <div className="native-history-head">
        <Checkbox checked={allHistory} onChange={(event) => setAllHistory(event.target.checked)} label={t("strategyHistory.all")} description={t("strategyHistory.ownership")} />
      </div>
      {!visibleHistory.length && <EmptyState compact title={t("strategyHistory.empty")} />}
      {visibleHistory.length > 0 && <NativeHistoryTable rows={visibleHistory} active={reportRun?.run_id} busy={busy}
        label={t(mode === "NATIVE" ? "native.history" : "native.external.history")}
        onShow={id => void requireStrategyManager().loadNativeRun(mode, id).then(showHistoricalRun).catch(reason => setError(String(reason)))} />}
      {feedbackRun?.config?.source && <Disclosure summary={t("native.source")}><pre className="native-source">{feedbackRun.config.source}</pre></Disclosure>}
    </div>
    </div>
  </section>;
}
