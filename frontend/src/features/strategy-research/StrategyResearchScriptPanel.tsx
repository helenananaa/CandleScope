import { BrowserDesktopLink, desktopReleaseUrl } from "../../app/BrowserDesktopLink.js";
import {
  lazy,
  Suspense,
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from "react";

import { Button, Field, Select, TabPanel, Tabs } from "../../components/ui/index.js";
import { t } from "../../i18n/index.js";
import { StrategyLanguageControls } from "../backtest/chart-tester/StrategyLanguageControls.js";
import { strategyLanguageLabel } from "../backtest/chart-tester/strategyLanguageLabel.js";
import type { RetiredStrategyDraft } from "../backtest/chart-tester/retiredPyneStrategy.js";
import { useControlCommands } from "../app-control/useControlCommands.js";
import { command } from "../app-control/commandRegistry.js";
import { choice, empty, nullable, number, object, optional, record, text } from "../app-control/commandSchema.js";
import { StrategyConditionsEditor } from "../backtest/chart-tester/StrategyConditionsEditor.js";
import { StrategyParametersEditor } from "../backtest/chart-tester/StrategyParametersEditor.js";
import {
  DEFAULT_STRATEGY_RUN_SETTINGS, validStrategyRunSettings, type StrategyExecutionOverrides, type StrategyRunSettings,
} from "../../shared/strategyRunSettings.js";
import type { ChartSession } from "../chart-session/chartSessionTypes.js";
import {
  diagnoseChartStrategyDraft,
  type ChartStrategyRunRequest,
} from "../backtest/chart-tester/chartStrategyTesterUiModel.js";
import {
  createChartStrategyDraftId,
  getChartStrategyDraftStore,
  strategyDraftContentRevision,
} from "../backtest/chart-tester/chartStrategyTesterDrafts.js";
import { chartStrategyQuickPresetIdForMarket } from "../backtest/chart-tester/chartStrategyRunRequest.js";
import {
  pendingStrategyDraftSave,
  type SaveStrategyDraftInput,
  type StrategyDraftCursor,
  type StrategyDraftRecord,
} from "../backtest/chart-tester/StrategyDraftStore.js";
import type { ResearchSourceKind } from "../research-data/researchDataTypes.js";
import { RESEARCH_STRATEGY_TEMPLATES } from "./strategyTemplateDraft.js";
import { browserHost } from "../../app/browserHost.js";

const StrategyScriptWorkspace = lazy(() => import("../backtest/chart-tester/StrategyScriptWorkspace.js"));

async function flushStrategyResearchDraft(
  pending: {
    draft: StrategyDraftRecord | null;
    source: string;
    cursor: StrategyDraftCursor | null;
  },
  save: (input: SaveStrategyDraftInput) => Promise<StrategyDraftRecord>,
  pendingOperation: Promise<StrategyDraftRecord> | null,
): Promise<void> {
  const input = pendingStrategyDraftSave(pending);
  if (input !== null) {
    await save(input);
    return;
  }
  await pendingOperation;
}

export function StrategyResearchScriptPanel({
  cellScope,
  session,
  sourceKind,
  draftId,
  barOnly,
  capitalAsset,
  executionDefaults,
  runStatus,
  needsData,
  onDraftId,
  onDraftRevision,
  onRun,
  onConfirmNeedsData,
  onOpenAdvanced,
  configuration = DEFAULT_STRATEGY_RUN_SETTINGS,
  onConfigure,
  batchControls,
  robustnessControls,
  languageFixed = false,
  requestedPane,
  batchSession,
  marketBatchAvailable,
}: {
  cellScope: string;
  session: ChartSession | null;
  sourceKind: ResearchSourceKind | null;
  draftId: string | null;
  barOnly: boolean;
  capitalAsset?: string | undefined;
  executionDefaults?: StrategyExecutionOverrides | undefined;
  runStatus: string;
  needsData: boolean;
  onDraftId(draftId: string | null): void;
  onDraftRevision(revision: number): void;
  onRun(request: ChartStrategyRunRequest): void;
  onConfirmNeedsData(): void;
  /** Leaves for the research tool; the research workspace has none (its tools are its fields, ADR-BACKTEST-015 P5c4). */
  onOpenAdvanced?(): void;
  /** A pane the page asks for (`?mode=precise` names run settings); a new nonce asks again. */
  requestedPane?: { pane: "parameters" | "code" | "conditions"; nonce: number } | undefined;
  configuration?: StrategyRunSettings | undefined;
  onConfigure?(settings: StrategyRunSettings): void;
  batchControls?(request: ChartStrategyRunRequest | null): ReactNode;
  /** The robustness check of this strategy, given the same request as the batch controls. */
  robustnessControls?(request: ChartStrategyRunRequest | null): ReactNode;
  /**
   * ADR-BACKTEST-015 P5c4: the page's strategies are named by language (as on the chart, P4c2). This panel is
   * the Python strategy: no language switch, and its recent drafts and templates are Python. A Pine draft
   * already open here still opens and runs.
   */
  languageFixed?: boolean;
  batchSession?: ChartSession | null;
  marketBatchAvailable?: boolean;
}) {
  const editorSession = session ?? batchSession;
  const draftStore = useMemo(() => getChartStrategyDraftStore(), []);
  const [draft, setDraft] = useState<StrategyDraftRecord | null>(null);
  const [source, setSource] = useState("");
  const [pythonApproval, setPythonApproval] = useState<string | null>(null);
  const approvalKey = JSON.stringify([draftId, source]);
  const pythonTrustedConfirmed = pythonApproval === approvalKey;
  const [cursor, setCursor] = useState<StrategyDraftCursor | null>(null);
  const [openEditor, setOpenEditor] = useState(false);
  const [pane, setPane] = useState<"parameters" | "code" | "conditions">(() => requestedPane?.pane ?? "parameters");
  const requestedPaneNonce = requestedPane?.nonce;
  useEffect(() => {
    if (requestedPane) setPane(requestedPane.pane);
    // Only a new request moves the pane.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [requestedPaneNonce]);
  const [recentDrafts, setRecentDrafts] = useState<StrategyDraftRecord[]>([]);
  // Pyne drafts from builds before PR #105 are listed as retired and cannot be chosen.
  const [retiredDrafts, setRetiredDrafts] = useState<RetiredStrategyDraft[]>([]);
  useEffect(() => {
    let cancelled = false;
    void draftStore.recent(20).then((records) => {
      if (!cancelled) setRecentDrafts(languageFixed ? records.filter((record) => record.language === "python" || record.id === draftId) : records);
    });
    void draftStore.retired().then((records) => { if (!cancelled) setRetiredDrafts(records); }, () => undefined);
    return () => { cancelled = true; };
  }, [draftId, draftStore, languageFixed]);
  const templates = languageFixed ? RESEARCH_STRATEGY_TEMPLATES.filter((template) => template.language === "python") : RESEARCH_STRATEGY_TEMPLATES;
  const restoreGenerationRef = useRef(0);
  const restorePromiseRef = useRef<Promise<void> | null>(null);
  const pendingSavePromiseRef = useRef<Promise<StrategyDraftRecord> | null>(null);
  const pendingSaveRef = useRef<{
    draft: StrategyDraftRecord | null;
    source: string;
    cursor: StrategyDraftCursor | null;
  }>({ draft: null, source: "", cursor: null });

  useLayoutEffect(() => {
    pendingSaveRef.current = { draft, source, cursor };
  }, [cursor, draft, source]);

  useEffect(() => {
    if (draft === null) {
      if (draftId === null) onDraftRevision(0);
      return;
    }
    onDraftRevision(strategyDraftContentRevision(source));
  }, [draft, draftId, onDraftRevision, source]);

  const saveDraft = useCallback((input: SaveStrategyDraftInput) => {
    const operation = draftStore.save(input);
    pendingSavePromiseRef.current = operation;
    void operation.then(() => {
      if (pendingSavePromiseRef.current === operation) pendingSavePromiseRef.current = null;
    }, () => {
      if (pendingSavePromiseRef.current === operation) pendingSavePromiseRef.current = null;
    });
    return operation;
  }, [draftStore]);

  const flushPendingDraft = useCallback(async () => {
    await flushStrategyResearchDraft(
      pendingSaveRef.current,
      saveDraft,
      pendingSavePromiseRef.current,
    );
  }, [saveDraft]);

  useEffect(() => {
    const generation = restoreGenerationRef.current + 1;
    restoreGenerationRef.current = generation;
    const previousPending = pendingSaveRef.current;
    const previousOperation = pendingSavePromiseRef.current;
    if (draftId === null) {
      restorePromiseRef.current = null;
      setDraft(null);
      setSource("");
      setCursor(null);
      setOpenEditor(false);
      void flushStrategyResearchDraft(previousPending, saveDraft, previousOperation).catch(() => undefined);
      return undefined;
    }
    let cancelled = false;
    const restore = flushStrategyResearchDraft(previousPending, saveDraft, previousOperation)
      .then(() => draftStore.load(draftId))
      .then((view) => {
        if (cancelled || restoreGenerationRef.current !== generation) return;
        if (view.record === null) {
          setDraft(null);
          setSource("");
          setCursor(null);
          setOpenEditor(false);
          onDraftId(null);
          return;
        }
        setDraft(view.record);
        setSource(view.record.source);
        setCursor(view.record.cursor);
        setOpenEditor(true);
      });
    restorePromiseRef.current = restore;
    void restore.catch(() => undefined);
    const unsubscribe = draftStore.subscribe((id, view) => {
      if (
        cancelled
        || restoreGenerationRef.current !== generation
        || id !== draftId
        || view.record === null
      ) return;
      const pending = pendingSaveRef.current;
      const dirty = pendingStrategyDraftSave(pending) !== null;
      setDraft(view.record);
      if (!dirty) {
        setSource(view.record.source);
        setCursor(view.record.cursor);
      }
    });
    return () => {
      cancelled = true;
      unsubscribe();
      if (restoreGenerationRef.current === generation) restoreGenerationRef.current += 1;
      if (restorePromiseRef.current === restore) restorePromiseRef.current = null;
    };
  }, [draftId, draftStore, onDraftId, saveDraft]);

  useEffect(() => {
    const input = pendingStrategyDraftSave({ draft, source, cursor });
    if (input === null) return undefined;
    const timer = window.setTimeout(() => {
      void saveDraft(input).catch(() => undefined);
    }, 550);
    return () => window.clearTimeout(timer);
  }, [cursor, draft, saveDraft, source]);

  useEffect(() => {
    const flush = () => {
      void flushPendingDraft().catch(() => undefined);
    };
    window.addEventListener("beforeunload", flush);
    return () => {
      window.removeEventListener("beforeunload", flush);
      flush();
    };
  }, [flushPendingDraft]);

  const startDraft = useCallback(async (templateId: string) => {
    const template = RESEARCH_STRATEGY_TEMPLATES.find((item) => item.id === templateId);
    if (!template || !editorSession) return;
    const generation = restoreGenerationRef.current + 1;
    restoreGenerationRef.current = generation;
    const record = await saveDraft({
      id: createChartStrategyDraftId(),
      displayName: template.displayName,
      language: template.language,
      source: template.source,
      cursor: { line: 1, column: 1 },
    });
    if (restoreGenerationRef.current !== generation) return;
    setDraft(record);
    setSource(record.source);
    setCursor(record.cursor);
    setOpenEditor(true);
    onDraftId(record.id);
  }, [editorSession, onDraftId, saveDraft]);

  const openAdvanced = useCallback(async () => {
    try {
      await restorePromiseRef.current;
      if (draftId !== null && pendingSaveRef.current.draft?.id !== draftId) return;
      await flushPendingDraft();
    } catch {
      return;
    }
    onOpenAdvanced?.();
  }, [draftId, flushPendingDraft, onOpenAdvanced]);

  const preciseBlocked = barOnly && configuration.fidelityPreference === "PRECISE";
  const runRequest = useMemo<ChartStrategyRunRequest | null>(() => {
    if (draft === null || !editorSession || (preciseBlocked && !marketBatchAvailable) || !validStrategyRunSettings(configuration)) return null;
    return {
      cellScope,
      session: editorSession,
      draftId: draft.id,
      draftContentRevision: strategyDraftContentRevision(source),
      displayName: draft.displayName,
      language: draft.language,
      pythonTrustedConfirmed,
      source,
      attachment: {
        schemaVersion: 1,
        strategyDraftId: draft.id,
        strategyRevisionId: null,
        displayName: draft.displayName,
        language: draft.language,
        parameters: {},
        fidelityPreference: "FAST",
        quickPresetId: chartStrategyQuickPresetIdForMarket(editorSession.marketType),
        autoRun: false,
        ...configuration,
      },
    };
  }, [cellScope, configuration, draft, editorSession, marketBatchAvailable, preciseBlocked, source, pythonTrustedConfirmed]);

  const run = useCallback(() => {
    if (browserHost()) {
      window.open(desktopReleaseUrl, "_blank", "noopener,noreferrer");
      return;
    }
    if (!runRequest || !session || preciseBlocked) { setPane("conditions"); return; }
    onRun(runRequest);
  }, [onRun, preciseBlocked, runRequest, session]);

  const controlReady = () => !!editorSession && !["RUNNING", "QUEUED", "RESOLVING"].includes(runStatus);
  useControlCommands(() => ({ id: `host-strategy:${cellScope}`, title: "Host strategy editor and saved drafts", context: () => ({ session, sourceKind, draftId, source, configuration, runStatus }),
    snapshot: () => ({ session, sourceKind, draft, source, configuration, runStatus, needsData, recentDrafts, retiredDrafts, templates, pane, openEditor }), commands: [
      command("template", "Create a saved draft from an existing template.", object({ templateId: text(128) }), ({ templateId }) => { if (!templates.some((row) => row.id === templateId)) throw new Error("TEMPLATE_UNAVAILABLE"); return startDraft(templateId); }, { available: controlReady }),
      command("selectDraft", "Select a currently listed draft.", object({ draftId: nullable(text(128)) }), ({ draftId }) => { if (draftId && !recentDrafts.some((row) => row.id === draftId)) throw new Error("DRAFT_UNAVAILABLE"); onDraftId(draftId); }, { available: controlReady }),
      command("source", "Edit the saved strategy source; flush separately to verify persistence.", object({ source: text(48000, 0) }), ({ source }) => setSource(source), { available: () => controlReady() && !!draft }),
      command("flush", "Flush the existing strategy draft persistence workflow.", empty, () => flushPendingDraft(), { available: () => !!draft }),
      command("configure", "Edit known host run settings using the same validation as the UI.", object({ rangeMode: choice(["ALL_AVAILABLE", "CUSTOM"]), customRange: nullable(object({ startMs: number(0, 1e15, true), endMs: number(0, 1e15, true) })), parameters: optional(record), fidelityPreference: optional(choice(["FAST", "PRECISE"])), executionOverrides: optional(object({ initialBalance: text(64), equityPercent: text(64), leverage: text(64), feeBps: text(64), slippageBps: text(64) })) }), (value) => { if (!validStrategyRunSettings(value) || (barOnly && !marketBatchAvailable && value.fidelityPreference === "PRECISE") || !onConfigure) throw new Error("RUN_SETTINGS_INVALID"); onConfigure(value); }, { available: () => controlReady() && !!onConfigure }),
      command("pane", "Select editor pane.", object({ pane: choice(["parameters", "code", "conditions"]) }), ({ pane }) => { setPane(pane); setOpenEditor(true); }),
      command("run", "Start the host strategy through its draft/session/attachment ownership workflow.", empty, () => run(), { available: () => controlReady() && session !== null && !preciseBlocked && runRequest !== null }),
      command("prepare", "Confirm the current missing-data preparation workflow.", empty, () => onConfirmNeedsData(), { available: () => controlReady() && session !== null && !preciseBlocked && needsData && runRequest !== null }),
      command("openAdvanced", "Flush the draft and open advanced research.", empty, () => openAdvanced(), { available: () => !!onOpenAdvanced }),
    ] }));
  if (!editorSession) {
    return <><p className="strategy-research-note" data-testid="strategy-research-script-empty">{t("strategy.scriptSlot")}</p>
      {marketBatchAvailable && batchControls?.(null)}
    </>;
  }

  const paneTabsId = `strategy-research-pane-${cellScope}`;
  return (
    <section className="strategy-research-script-panel" data-testid="strategy-research-script-panel">
      <h3 className="strategy-research-script-title">{draft?.displayName ?? t("strategy.scriptSlot")}</h3>
      {(recentDrafts.length > 0 || retiredDrafts.length > 0) && <Field label={t("chartTester.recentTitle")}
        {...(retiredDrafts.length > 0 ? { hint: t("strategyCollection.pyneRetired") } : {})}>
        <Select size="sm" value={draftId ?? ""} onChange={(event) => onDraftId(event.target.value || null)}>
          <option value="">{t("chartTester.templateTitle")}</option>
          {recentDrafts.map((record) => <option key={record.id} value={record.id}>{record.displayName}</option>)}
          {retiredDrafts.map((record) => <option key={record.id} value={record.id} disabled data-retired="true">
            {`${record.displayName} · ${t("strategyCollection.retiredBadge")}`}
          </option>)}
        </Select>
      </Field>}
      {barOnly ? (
        <p className="strategy-research-note" data-testid="strategy-research-bar-only">
          {t("research.capability.tapeDenied")}
        </p>
      ) : null}
      {draft === null ? (
        <div className="strategy-research-template-list" data-testid="strategy-research-templates">
          {templates.map((template) => (
            <Button
              key={template.id}
              fullWidth
              data-testid={`strategy-research-template-${template.id}`}
              onClick={() => void startDraft(template.id)}
            >
              {strategyLanguageLabel(template.language)} · {t(template.nameKey)}
            </Button>
          ))}
          {onOpenAdvanced && <Button
            variant="ghost"
            size="sm"
            data-testid="strategy-research-open-advanced"
            onClick={() => void openAdvanced()}
          >
            {t("strategy.advanced")}
          </Button>}
        </div>
      ) : (
        <>
          <StrategyLanguageControls language={draft.language} languageFixed={languageFixed} confirmed={pythonTrustedConfirmed} onConfirm={(value) => setPythonApproval(value ? approvalKey : null)} onLanguage={(language) => {
            setPythonApproval(null);
            void saveDraft({ ...draft, language, source, cursor });
          }} />
          <Tabs
            id={paneTabsId}
            label={t("strategy.scriptSlot")}
            value={pane}
            onChange={setPane}
            tabs={[
              { value: "parameters", label: t("ux.parameters") },
              { value: "code", label: t("chartTester.tab.script") },
              { value: "conditions", label: t("chartTester.tab.settings") },
            ]}
          />
          <TabPanel tabsId={paneTabsId} value={pane} className="strategy-research-pane">
            {pane === "parameters" && <StrategyParametersEditor source={source} onChange={setSource} />}
            {pane === "conditions" && onConfigure && <StrategyConditionsEditor settings={configuration} marketType={editorSession.marketType} capitalAsset={capitalAsset} executionDefaults={executionDefaults} preciseAvailable={!barOnly || !!marketBatchAvailable} preciseArchiveHint={sourceKind === "CURRENT_CHART" || sourceKind === "EXCHANGE_SERIES"}
              rangeFixed={sourceKind === "EXCHANGE_SERIES"} onChange={onConfigure} />}
            {openEditor && pane === "code" ? (
              <Suspense fallback={<p className="strategy-research-note">{t("strategy.scriptSlot")}</p>}>
                <StrategyScriptWorkspace
                  source={source}
                  language={draft.language}
                  cursor={cursor}
                  issues={diagnoseChartStrategyDraft(source, { language: draft.language })}
                  focusIssue={null}
                  focusOnMount={false}
                  onSourceChange={setSource}
                  onCursorChange={setCursor}
                  onRun={run}
                />
              </Suspense>
            ) : null}
          </TabPanel>
          <div className="strategy-research-run-actions">
            {browserHost() ? <BrowserDesktopLink feature="strategy" className="ui-btn ui-btn-primary" /> : <Button
              variant="primary"
              fullWidth
              data-testid="strategy-research-run"
              disabled={!session || preciseBlocked || (draft.language === "python" && !pythonTrustedConfirmed) || !runRequest || runStatus === "RUNNING" || runStatus === "QUEUED" || runStatus === "RESOLVING"}
              onClick={needsData ? onConfirmNeedsData : run}
            >
              {t(needsData ? "chartTester.prepareDataRun" : "chartTester.run")}
            </Button>}
            {onOpenAdvanced && <Button
              variant="ghost"
              size="sm"
              data-testid="strategy-research-open-advanced"
              onClick={() => void openAdvanced()}
            >
              {t("strategy.advanced")}
            </Button>}
          </div>
        </>
      )}
      {batchControls?.(runRequest && !runRequest.attachment.pythonBarExecution
        && (runRequest.language !== "python" || pythonTrustedConfirmed) ? runRequest : null)}
      {robustnessControls?.(runRequest && !runRequest.attachment.pythonBarExecution
        && (runRequest.language !== "python" || pythonTrustedConfirmed) ? runRequest : null)}
    </section>
  );
}
