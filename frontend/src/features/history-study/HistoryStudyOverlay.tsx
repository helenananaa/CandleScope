import { hasScheduledMarketClosures } from "../market-data/klineSeriesIdentity.js";
import { MAX_PLUGIN_CHART_BARS, observePluginBar, usePluginChartSource } from "../plugins/unifiedChartContext.js";
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { Badge, Button, InlineAlert, Input } from "../../components/ui/index.js";
import { useChartSurfaceRuntime } from "../../chart-adapter/useChartSurfaceRuntime.js";
import { useControlCommands } from "../app-control/useControlCommands.js";
import { indicatorSignature, type ControlCellObservation } from "../app-control/controlModel.js";
import { historyStudyCommands } from "./historyStudyCommands.js";
import { ChartErrorBoundary } from "../../app/AppProviders.js";
import SingleChartPanes from "../../components/SingleChartPanes.js";
import { chartIndicatorSelection } from "../indicators/chartIndicatorInput.js";
import { capturedSyntheticSource } from "../market-data/synthetic/capturedSyntheticSource.js";
import { t } from "../../i18n/index.js";
import { useLocale } from "../../i18n/useLocale.js";
import { normalizeMainChartType } from "../../shared/mainChartTypes.js";
import { formatUtcDateTimeInput, parseUtcDateTimeInput } from "../../utils/utcDateTimeInput.js";
import type { IndicatorDefinition } from "../indicators/indicatorTypes.js";
import { providedBarsIndicatorSupport, useProvidedBarsIndicatorRuntime } from "../indicators/useProvidedBarsIndicatorRuntime.js";
import type { ChartDataCommitMeta } from "../market-data/useChartDataRuntime.js";
import type { MarketDataManager } from "../market-data/manager/marketDataManager.js";
import type { QuickReplayChartStyle } from "../trading-accounts/QuickReplayOverlay.js";
import { formatDateTime } from "../trading-accounts/tradingFormat.js";
import type { HistoryStudyPlayback } from "./historyStudyPlayback.js";
import type { StudyNote } from "./historyStudyTypes.js";
import StudyNoteEditor from "./StudyNoteEditor.js";
import { studyInputHasChanged } from "./historyStudyCorrections.js";
import { useHistoryStudyJournal } from "./useHistoryStudyJournal.js";
import type { ChartAccountOverlaySettings } from "../chart-workspace/chartAccountOverlaySettings.js";
import type { ChartLinkCoordinator } from "../chart-workspace/chartLinkCoordinator.js";
import { useChartViewportLink } from "../chart-workspace/useChartViewportLink.js";
import { useChartTimeNavigation } from "../market-data/useChartTimeNavigation.js";
import ChartTimeNavigationDialog from "../market-data/ChartTimeNavigationDialog.js";
import { locateStudyViewportTime } from "./historyStudyNavigation.js";
import { createStudyLinkSurface } from "./historyStudyLinkSurface.js";
import type { ChartStudyClockIssue } from "../chart-workspace/chartStudyClockLinks.js";
import "./historyStudy.css";

export default function HistoryStudyOverlay({ cellId, revision, workspaceId, linkCoordinator, accountOverlay, drawingsHidden, onControlObservation, playback, manager, style, indicators: definitions, active, busy, error, onMove, onAutomaticMove, onRetry, onEditingChanged, onFollowReady, onPlayStart, cursorLinkIssue, onRetryCursorLink }: {
  cellId: string; revision: number;
  onControlObservation?: ((cellId: string, observation: ControlCellObservation | null) => void) | undefined;
  accountOverlay?: ChartAccountOverlaySettings | undefined;
  drawingsHidden?: boolean;
  workspaceId: string; linkCoordinator: ChartLinkCoordinator;
  playback: HistoryStudyPlayback; manager: MarketDataManager; style: QuickReplayChartStyle;
  indicators: readonly IndicatorDefinition[]; active: boolean; busy: boolean; error: unknown;
  onMove(cursorMs: number, active?: boolean): Promise<boolean>; onRetry(): void;
  onAutomaticMove(cursorMs: number): Promise<boolean>;
  onEditingChanged(editing: boolean): void; cursorLinkIssue: ChartStudyClockIssue | null; onRetryCursorLink(): void;
  onFollowReady(pause: (() => void) | null): void; onPlayStart(): void;
}) {
  useLocale();
  const { input, store, cursorMs } = playback;
  const series = input.series;
  const sourceSeries = input.sourceSeries ?? series;
  const journal = useHistoryStudyJournal(manager.historyStudy, accountOverlay, series, cursorMs);
  const surface = useChartSurfaceRuntime();
  const controlAbort = useRef<AbortController | null>(null);
  useLayoutEffect(() => {
    const controller = new AbortController(); controlAbort.current = controller;
    return () => { controller.abort(); if (controlAbort.current === controller) controlAbort.current = null; };
  }, [input.id]);
  const [playing, setPlaying] = useState(false);
  const [value, setValue] = useState(() => formatUtcDateTimeInput(cursorMs));
  const [invalid, setInvalid] = useState(false);
  const [refreshNotes, setRefreshNotes] = useState(0);
  const [loaded, setLoaded] = useState<{ cursor: number; notes: StudyNote[] } | null>(null);
  const [notesError, setNotesError] = useState(false);
  const [editor, setEditor] = useState<{ marketMs: number; note: StudyNote | null } | null>(null);
  const pause = useCallback(() => setPlaying(false), []);
  useLayoutEffect(() => { onFollowReady(pause); return () => onFollowReady(null); }, [onFollowReady, pause]);
  const changePlaying = useCallback((next: boolean) => {
    if (next && busy) return;
    if (next) onPlayStart();
    setPlaying(next);
  }, [busy, onPlayStart]);
  useLayoutEffect(() => {
    onEditingChanged(editor !== null);
    return () => onEditingChanged(false);
  }, [editor, onEditingChanged]);
  const [changed, setChanged] = useState(false);
  useEffect(() => { setValue(formatUtcDateTimeInput(cursorMs)); }, [cursorMs]);
  useEffect(() => {
    const controller = new AbortController(); setNotesError(false);
    manager.historyStudy.notes(input.id, cursorMs, controller.signal).then(result => {
      if (!controller.signal.aborted) setLoaded({ cursor: cursorMs, notes: result.notes });
    }).catch(() => { if (!controller.signal.aborted) setNotesError(true); });
    return () => controller.abort();
  }, [cursorMs, input.id, manager, refreshNotes]);
  // An old response is absent immediately when rewinding, before effects run.
  const notes = loaded?.cursor === cursorMs ? loaded.notes : [];
  useEffect(() => {
    // Compare any currently known rows as well as later admitted corrections.
    if (studyInputHasChanged(input.rows, manager.read(sourceSeries).rows)) setChanged(true);
    return manager.cache.subscribe(sourceSeries, change => { if (studyInputHasChanged(input.rows, change.rows)) setChanged(true); });
  }, [input.rows, manager, sourceSeries]);
  useEffect(() => {
    if (!playing || editor) return;
    let cancelled = false;
    const timer = window.setTimeout(() => {
      if (cursorMs >= playback.maximumMs) { setPlaying(false); return; }
      void onAutomaticMove(playback.stepTarget(1)).then(ok => { if (!cancelled && !ok) setPlaying(false); });
    }, 700);
    return () => { cancelled = true; window.clearTimeout(timer); };
  }, [cursorMs, editor, onAutomaticMove, playback, playing]);
  useEffect(() => {
    if (!active || editor) return;
    const handler = (event: KeyboardEvent) => {
      if (event.defaultPrevented || event.isComposing || event.repeat || event.altKey || event.ctrlKey || event.metaKey
        || (event.target instanceof Element && event.target.closest("input,textarea,select,[contenteditable=true],[role=dialog],dialog"))) return;
      if (event.key === "ArrowRight" || event.key === "ArrowLeft") {
        event.preventDefault(); event.stopPropagation(); setPlaying(false);
        void onMove(playback.stepTarget(event.key === "ArrowRight" ? 1 : -1));
      } else if (event.key === " ") { event.preventDefault(); event.stopPropagation(); changePlaying(!playing); }
    };
    window.addEventListener("keydown", handler, true);
    return () => window.removeEventListener("keydown", handler, true);
  }, [active, changePlaying, editor, onMove, playback, playing]);
  const version = Number(store.version);
  const rows = store.snapshot();
  usePluginChartSource(`${workspaceId}:${cellId}`, !busy && !error && rows.length ? {
    observe: () => Number(store.version) === version ? {
      mode: "history-study", runId: input.id, trackId: cellId, seriesId: store.seriesKey ?? `study:${input.id}`,
      symbol: series.symbol, interval: series.interval,
      dataRevision: `${input.id}:${revision}:${version}`, visibleThroughMs: cursorMs,
    } : null,
    bars: ({ visibleThroughMs }) => rows.slice(-MAX_PLUGIN_CHART_BARS).flatMap(bar => {
      const open = Number(bar.time) * 1000;
      const end = open + (store.intervalSeconds ?? 0) * 1000 - 1;
      return end <= visibleThroughMs && bar.is_closed === true ? observePluginBar(open, end, true, bar) : [];
    }),
    subscribe: listener => store.subscribe(listener),
  } : null);

  const renderedVersion = useRef(version);
  useLayoutEffect(() => { renderedVersion.current = version; }, [version]);
  const linkedSurface = useMemo(() => createStudyLinkSurface(playback, () => renderedVersion.current, surface.actions), [playback, surface.actions]);
  useEffect(() => linkCoordinator.register(cellId, linkedSurface, workspaceId), [cellId, linkCoordinator, linkedSurface, workspaceId]);
  const linkedViewport = useChartViewportLink(linkCoordinator, cellId, `history-study:${input.id}`);
  const seekToTime = useCallback(async (timeMs: number) => locateStudyViewportTime({ store,
    interval: series.interval, minimumMs: playback.minimumMs, cursorMs: playback.cursorMs }, timeMs), [playback, series.interval, store]);
  const navigationSource = useMemo(() => ({ actions: { seekToTime } }), [seekToTime]);
  const navigation = useChartTimeNavigation({ active, enabled: true, cellId, workspaceId,
    sessionKey: `history-study:${input.id}:${cursorMs}`, marketData: navigationSource, surface: surface.actions, links: linkCoordinator });
  const dataMeta = useMemo<ChartDataCommitMeta>(() => ({ version, status: "ready", source: "history-study",
    seriesKey: store.seriesKey, bars: rows.length, firstTime: rows[0]?.time ?? null, lastTime: rows.at(-1)?.time ?? null,
    coverage: { from: rows[0]?.time ?? null, to: rows.at(-1)?.time ?? null, bars: rows.length },
    committedAt: null, optimistic: false, historyComplete: true, dataRevision: input.id }), [input.id, rows, store.seriesKey, version]);
  const persistence = useMemo(() => ({ controlled: true, load: () => definitions.map(item => ({ ...item })), save: () => undefined }), [definitions]);
  const unsupported = definitions.map(indicator => ({ indicator, support: providedBarsIndicatorSupport(indicator) })).filter(item => !item.support.supported);
  const indicators = useProvidedBarsIndicatorRuntime({
    chart: chartIndicatorSelection(capturedSyntheticSource(series, store.seriesKey, `study:${input.id}`, cursorMs), store, { chartType: normalizeMainChartType(style.chartType) }), bars: rows, chartDataMeta: dataMeta, datasetKey: input.id,
    exchange: series.exchange, marketType: series.marketType, symbol: series.symbol, interval: series.interval,
    persistence, seriesReady: version, sourceOrdinal: cursorMs, sourceScopeKey: input.id,
    visibleThroughSeconds: rows.at(-1)?.time ?? null, candleUpColor: style.upColor, candleDownColor: style.downColor });
  useControlCommands(() => historyStudyCommands({ cellId, playback, revision, busy: busy || editor !== null, playing,
    renderedVersion: version, indicators, surface, data: manager.historyStudy, move: onMove, play: changePlaying, journal,
    signal: () => controlAbort.current?.signal ?? null }));
  useLayoutEffect(() => {
    onControlObservation?.(cellId, { mode: "history-study", study: { id: input.id, cursorMs, revision }, session: series,
      indicatorSignature: indicatorSignature(indicators.view.activeIndicators),
      marketReady: true, indicatorsReady: !indicators.status.computing && indicators.view.activeIndicators.every(item =>
        !item.error && (item.visible === false || item.lines?.some(line => line.data.length > 0))),
      barCount: rows.length, loading: busy, initialHistoryPending: false, loadingMoreLeft: false,
      paused: !playing, computing: indicators.status.computing, indicatorErrors: indicators.view.activeIndicators.flatMap(item => item.error ? [item.error] : []),
      indicatorOutputPoints: indicators.view.activeIndicators.map(item => item.lines?.reduce((n, line) => n + line.data.length, 0) ?? 0),
      error: error ? String(error) : null });
  }, [busy, cellId, cursorMs, error, indicators.status.computing, indicators.view.activeIndicators, input.id, onControlObservation, playing, revision, rows.length, series]);
  useLayoutEffect(() => () => onControlObservation?.(cellId, null), [cellId, onControlObservation]);
  async function jump() {
    const target = parseUtcDateTimeInput(value);
    if (target === null || target < playback.minimumMs || target > playback.maximumMs) { setInvalid(true); return; }
    setInvalid(false); setPlaying(false); await onMove(target);
  }
  return <div className="quick-replay history-study" role="region" aria-label={t("study.title")}
    data-study-id={input.id} data-study-cursor-ms={cursorMs}>
    <header className="quick-replay-banner"><Badge tone="warning">{t("study.title")}</Badge>
      <strong>{series.symbol}</strong><span>{series.interval}</span><time>{formatDateTime(cursorMs)}</time>
      <span className="quick-replay-spacer" /><span role="status">{t(busy ? "study.saving" : "study.saved")}</span>
      <Button size="sm" disabled={busy || editor !== null}
        onClick={() => { setPlaying(false); void onMove(cursorMs, false); }}>{t("study.exit")}</Button></header>
    <div className="quick-replay-body"><div className="quick-replay-chart">
      {(error || notesError) ? <InlineAlert tone="danger" className="quick-replay-notice"
        {...(error ? { action: <Button size="sm" onClick={onRetry}>{t("study.retry")}</Button> } : {})}>{t("study.error")}</InlineAlert> : null}
      <ChartErrorBoundary><SingleChartPanes ref={surface.ref} seriesStore={store} symbol={series.symbol} interval={series.interval}
        sessionBased={hasScheduledMarketClosures(series)}
        backendSyntheticSource={capturedSyntheticSource(series, store.seriesKey, `study:${input.id}`, cursorMs)}
        drawingKeyBase={`history-study:${input.id}`} drawingReadOnly drawingsHidden={drawingsHidden ?? false}
        loading={false} dataMeta={dataMeta} datasetKey={input.id} upColor={style.upColor} downColor={style.downColor}
        {...(style.chartType === undefined ? {} : { chartType: normalizeMainChartType(style.chartType) })}
        theme={style.theme} customBg={style.customBg} inheritApplicationTheme={style.inheritApplicationTheme ?? true}
        timezone={style.timezone ?? "Local"}
        followLatest canLoadMoreLeft={false} canRestoreLatestWindow={false}
        mainOverlayLines={indicators.view.mainOverlayLines} subPanes={indicators.view.subPanes}
        indicatorDrawings={indicators.view.drawings}
        indicatorMarkers={indicators.view.markers} indicatorFills={indicators.view.fills}
        onCrosshairMove={value => linkCoordinator.scheduleCrosshair(cellId, typeof value?.time === "number" ? value.time : null)}
        onUserViewportRangeChange={linkedViewport}
        indicatorHlines={indicators.view.hlines} indicatorBgcolors={indicators.view.bgcolors} indicatorBarcolors={indicators.view.barcolors} /></ChartErrorBoundary>
    </div><aside className="quick-replay-side" aria-label={t("study.notes")}>
      <h3>{t("study.fixed")}</h3><p className="trading-help">{t("study.savedAt", { time: formatDateTime(input.capturedAtMs) })}</p>
      <p className="trading-help">{t(input.sourceSeries ? "study.fineProjection" : "study.closedOnly", { interval: sourceSeries.interval })}</p>
      {playback.missingBuckets.length > 0 && <p role="status">{t("study.missingFine", { count: playback.missingBuckets.length })}</p>}
      {changed && <p role="status">{t("study.changed")}</p>}
      {(unsupported.length > 0 || indicators.view.activeIndicators.some(item => item.error)) && <section aria-label={t("study.indicatorUnavailable")}>
        <h3>{t("study.indicatorUnavailable")}</h3><ul>
          {unsupported.map(({ indicator, support }) => <li key={indicator.id}>{indicator.name ?? indicator.id}: {support.reason}</li>)}
          {indicators.view.activeIndicators.filter(item => item.error).map(indicator => <li key={indicator.id}>{indicator.name ?? indicator.id}: {indicator.error}</li>)}
        </ul>
      </section>}
      <h3>{t("study.notes")}</h3>{!notes.length && <p>{t("study.noNotes")}</p>}
      <ul className="trading-quick-notes">{notes.map(note => <li key={note.id}>
        <time>{t("study.noteMarketTime", { time: formatDateTime(note.marketTimeMs) })}</time>
        <time>{t("study.noteWriteTime", { time: formatDateTime(note.updatedAtMs) })}</time>
        <p>{note.fields.entryBasis}</p><small>{t("study.noteVersions", { count: note.revisionCount })}</small>
        <Button size="sm" disabled={busy || editor !== null}
          onClick={() => { setPlaying(false); setEditor({ marketMs: note.marketTimeMs, note }); }}>{t("study.noteEdit")}</Button>
      </li>)}</ul>
      <Button size="sm" disabled={busy || editor !== null}
        onClick={() => { setPlaying(false); setEditor({ marketMs: cursorMs, note: null }); }}>{t("study.noteNew")}</Button>
      {editor && <StudyNoteEditor key={`${input.id}:${editor.note?.id ?? editor.marketMs}`} manager={manager.historyStudy}
        studyId={input.id} marketMs={editor.marketMs} note={editor.note}
        onChanged={() => setRefreshNotes(n => n + 1)} onClose={() => setEditor(null)} />}
      <section aria-label={t("study.sourceNotes")}><h3>{t("study.sourceNotes")}</h3>
        {!journal.enabled || !journal.accountId ? <p className="trading-help">{t("study.sourceNotesHint")}</p> : <>
          <p>{t("study.sourceAccount", { name: journal.accountName ?? journal.accountId })}</p>
          {journal.loading && <p role="status">{t("study.sourceNotesLoading")}</p>}
          {journal.error && <InlineAlert tone="danger" action={<Button size="sm" onClick={journal.retry}>{t("shell.retry")}</Button>}>{journal.error}</InlineAlert>}
          {journal.hasMore && <p>{t("study.sourceNotesLimit")}</p>}
          {!journal.loading && !journal.original.length && !journal.reviews.length && <p>{t("trading.replay.noNotes")}</p>}
          <ul className="trading-quick-notes">{[...journal.original, ...journal.reviews].sort((a, b) => a.marketTimeMs - b.marketTimeMs).map(note => <li key={note.id}>
            {note.reviewNote && <strong>{t("trading.journal.reviewNote")}</strong>}
            <time>{t("study.noteMarketTime", { time: formatDateTime(note.marketTimeMs) })}</time>
            <time>{t("study.noteWriteTime", { time: formatDateTime(note.savedAtMs) })}</time>
            <small>{t("study.sourceVersion", { revision: note.revision })}</small>
            <p>{note.historyUnavailable ? t("trading.replay.noteHistoryUnavailable") : note.textUnavailable
              ? t("study.sourceTextLimit") : note.body || Object.values(note.fields).filter(Boolean).join("\n")}</p>
          </li>)}</ul>
        </>}
      </section>
    </aside></div>
    <footer className="history-study-controls"><Button size="sm" disabled={busy || !!editor || cursorMs <= playback.minimumMs}
      onClick={() => { setPlaying(false); void onMove(playback.stepTarget(-1)); }}>{t("study.previous")}</Button>
      <Button size="sm" disabled={busy || !!editor || cursorMs >= playback.maximumMs}
        onClick={() => changePlaying(!playing)}>{t(playing ? "study.pause" : "study.play")}</Button>
      <Button size="sm" disabled={busy || !!editor || cursorMs >= playback.maximumMs}
        onClick={() => { setPlaying(false); void onMove(playback.stepTarget(1)); }}>{t("study.next")}</Button>
      <Button size="sm" onClick={() => navigation.setOpen(true)}>{t("study.viewDate")}</Button>
      <label>{t("study.cursor")}<Input size="sm" type="datetime-local" step="1" value={value} disabled={!!editor}
        onChange={e => setValue(e.target.value)} /></label>
      <Button size="sm" disabled={!!editor} onClick={() => { void jump(); }}>{t("study.seek")}</Button>
      {invalid && <span role="alert">{t("study.invalidRange")}</span>}
      {cursorLinkIssue && <p role="alert">{t(cursorLinkIssue.operation === "mode" ? "study.modeLinkFailed" : "study.cursorLinkFailed", { count: cursorLinkIssue.failed.length })}
        <Button size="sm" disabled={busy || !!editor} onClick={onRetryCursorLink}>{t(cursorLinkIssue.operation === "mode" ? "study.modeLinkRetry" : "study.cursorLinkRetry")}</Button>
      </p>}
    </footer>
    {navigation.open && <ChartTimeNavigationDialog cellId={cellId} onClose={() => navigation.setOpen(false)}
      displayTimezone={style.timezone ?? "Local"}
      onSubmit={navigation.submit} initialTimeMs={(rows.at(-1)?.time ?? cursorMs / 1000) * 1000}
      hint={t("study.viewDateHint")} />}
  </div>;
}
