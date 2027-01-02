import { formatIntervalLabel } from "../../../utils/intervals.js";
import { strategyTradeFocus, type StrategyTradeFocus } from "../chart-tester/strategyTradeReview.js";
import { useEffect, useId, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { useControlCommands } from "../../app-control/useControlCommands.js";
import { command } from "../../app-control/commandRegistry.js";
import { bool, choice, empty, number as numeric, object } from "../../app-control/commandSchema.js";
import { publishControlFile } from "../../app-control/controlFiles.js";
import { Button, Disclosure, InlineAlert, Input, SegmentedControl, buttonClassName } from "../../../components/ui/index.js";
import { t } from "../../../i18n/index.js";
import { useLocale } from "../../../i18n/useLocale.js";
import { exportStrategyReport, type ReportExport } from "./nativeReportDownload.js";
import { nativeExportUrl, type NativeRun } from "./nativeBacktestApi.js";
import { NativeReplayControls, type NativeReplayRecord } from "./NativeReplayControls.js";
import { NativeDrawingScene } from "./NativeDrawingScene.js";
import { NativeSeriesScene } from "./NativeSeriesScene.js";

import { finishedAnalytics, reportTrade, reportInitialCapital, formatReportPercent } from "./nativeReportAnalytics.js";
import { fillBarLookup } from "./nativeReportTimeline.js";
import { BacktestDiagnostics, DiagnosticNotice } from "../runResult/BacktestDiagnostics.js";
import { tradeFee } from "../runResult/tradeReviewModel.js";
import { nativeDiagnostics } from "../runResult/diagnosticsModel.js";
import { StrategyPerformance } from "../runResult/StrategyPerformance.js";
import type { ReportNavigation } from "../runResult/useReportNavigation.js";
import { readSma } from "./nativeQuickSettings.js";
import { StrategyOverview, OverviewDetails } from "../runResult/StrategyOverview.js";
import type { RunResult } from "../runResult/runResult.js";
import { NativePerformanceChart } from "./NativePerformanceChart.js";
import BacktestSuspensions from "../BacktestSuspensions.js";
import { NativeCostSensitivity } from "./NativeCostSensitivity.js";
import { researchFidelityLabel } from "../research/researchLabels.js";
import { ContractPriceNotice } from "../../symbol-search/ContractPriceBadge.js";
import { nativeReportMarket } from "./nativeReportMarket.js";

/** The broker records failed attempts as diagnostics, not as orders.
 * A run can have both fills and rejections, so never infer a signal total. */
export function NativeMarginNotice({ run }: { run: NativeRun }) {
  const diagnostics = run.result?.diagnostics;
  const count = useMemo(() => diagnostics?.reduce<number>((total, item) =>
    item && typeof item === "object" && "code" in item && item.code === "E_STRATEGY_MARGIN"
      ? total + 1 : total, 0) ?? 0, [diagnostics]);
  if (!count || run.execution_mode === "CANDLESCOPE") return null;
  return <InlineAlert tone="warning">{t("native.marginRejections", { count })}</InlineAlert>;
}

interface NativeMarker { time: number; value: number; kind: "entry" | "exit" | "fill" }
const NO_MARKERS: NativeMarker[] = [];
const NO_ROWS: ReadonlyArray<Record<string, unknown>> = [];
export function NativeCurve({ points, title, markers = NO_MARKERS, onLocate }: { points: Array<{ time: number; value: number | null }>; title: string;
  markers?: NativeMarker[]; onLocate?: ((time: number) => void) | undefined }) {
  const locale = useLocale();
  const [selected, setSelected] = useState<number | null>(null);
  const chart = useMemo(() => {
    const finite = points.filter((point) => point.value !== null && Number.isFinite(point.value));
    if (!finite.length) return null;
    let min = Infinity, max = -Infinity;
    for (const point of finite) { min = Math.min(min, point.value!); max = Math.max(max, point.value!); }
    for (const marker of markers) { min = Math.min(min, marker.value); max = Math.max(max, marker.value); }
    const timeIndex = new Map<number, number>();
    if (markers.length) points.forEach((point, index) => timeIndex.set(point.time, index));
    const span = max - min || 1;
    const stride = Math.max(1, Math.ceil(points.length / 4000));
    const segments: string[] = [];
    let gap = true;
    for (let index = 0; index < points.length; index += stride) {
      const point = points[index]!;
      if (point.value === null || !Number.isFinite(point.value)) { gap = true; continue; }
      const x = 40 + 920 * index / Math.max(1, points.length - 1);
      const y = 160 - 140 * (point.value - min) / span;
      segments.push(`${gap ? "M" : "L"}${x.toFixed(2)},${y.toFixed(2)}`);
      gap = false;
    }
    const dots = markers.map((marker, index) => {
      const bar = timeIndex.get(marker.time);
      if (bar === undefined) return null;
      return <circle key={index} cx={40 + bar / Math.max(1, points.length - 1) * 920} cy={160 - 140 * (marker.value - min) / span}
        r="4" fill={marker.kind === "entry" ? "#22c55e" : "#fb7185"} onClick={() => onLocate?.(marker.time * 1000)}>
        <title>{`${t(marker.kind === "entry" ? "native.entry" : marker.kind === "exit" ? "native.exit" : "native.external.fill")} · ${new Date(marker.time * 1000).toLocaleString(locale)} · ${marker.value}`}</title>
      </circle>;
    });
    return { min, max, line: segments.join(" "), dots };
  }, [points, markers, onLocate, locale]);
  if (!chart) return null;
  const { min, max, line, dots } = chart;
  const point = selected === null ? null : points[selected];
  return <figure className="native-curve"><figcaption>{title} · {min.toFixed(2)} — {max.toFixed(2)}
    {point && <> · {new Date(point.time * 1000).toLocaleString(locale)} · {point.value ?? "—"}</>}</figcaption>
    <svg viewBox="0 0 1000 180" preserveAspectRatio="none" role="img" aria-label={title} onMouseLeave={() => setSelected(null)}
      onMouseMove={(event) => {
        const matrix = event.currentTarget.getScreenCTM();
        if (!matrix) return;
        const cursor = event.currentTarget.createSVGPoint();
        cursor.x = event.clientX; cursor.y = event.clientY;
        const x = cursor.matrixTransform(matrix.inverse()).x;
        setSelected(Math.max(0, Math.min(points.length - 1, Math.round((x - 40) / 920 * (points.length - 1)))));
      }}>
      <path d={line} fill="none" stroke="var(--accent, #38bdf8)" strokeWidth="2" vectorEffect="non-scaling-stroke" />
      {dots}
      {selected !== null && <line x1={40 + selected / Math.max(1, points.length - 1) * 920} x2={40 + selected / Math.max(1, points.length - 1) * 920} y1="10" y2="170" stroke="currentColor" opacity="0.4" vectorEffect="non-scaling-stroke" />}
    </svg></figure>;
}

function RawOutput({ run }: { run: NativeRun }) {
  const [open, setOpen] = useState(false);
  // Stringifying an entire script output can dwarf the rest of the report.
  const content = useMemo(() => open ? JSON.stringify(run.result?.raw_output, null, 2) : null, [open, run.result]);
  return <Disclosure className="native-report-disclosure" open={open} onToggle={setOpen}
    summary={t(run.execution_mode === "CANDLESCOPE" ? "native.external.raw" : "native.raw")}>
    {open && <pre className="native-source">{content}</pre>}
  </Disclosure>;
}

function DiagnosticLog({ rows }: { rows: unknown[] }) {
  const [open, setOpen] = useState(false);
  const content = useMemo(() => open ? JSON.stringify(rows, null, 2) : null, [open, rows]);
  return rows.length ? <Disclosure className="native-report-diagnostics" open={open} onToggle={setOpen}
    summary={t("strategyDock.diagnostics") + " (" + rows.length + ")"}>
    {open && <pre className="native-source">{content}</pre>}
  </Disclosure> : null;
}

function NativeOutputs({ run, onLocate }: { run: NativeRun; onLocate?: ((ms: number) => void) | undefined }) {
  const result = run.result!;
  const { markers, graphics, prices } = useMemo(() => {
    const findBar = run.execution_mode === "CANDLESCOPE" ? fillBarLookup(result.bars) : null;
    const markers = result.trades.flatMap((trade): NativeMarker[] => {
      if (run.execution_mode === "CANDLESCOPE") {
        const fillTime = Number(trade.event_time_ms) / 1000;
        const bar = findBar?.(fillTime);
        const price = Number(trade.price);
        return bar && Number.isFinite(price) ? [{ time: bar.time, value: price, kind: "fill" }] : [];
      }
      const entry = { time: Number(trade.entryTime ?? trade.entry_time), value: Number(trade.entryPrice ?? trade.entry_price), kind: "entry" as const };
      const exit = { time: Number(trade.exitTime ?? trade.exit_time), value: Number(trade.exitPrice ?? trade.exit_price), kind: "exit" as const };
      return [entry, exit].filter((marker) => Number.isFinite(marker.time) && Number.isFinite(marker.value));
    });
    const graphics = result.graphics.map((plot, index) => {
      const values = Array.isArray(plot.values) ? plot.values : null;
      const data = Array.isArray(plot.data) ? plot.data : null;
      const points = values ? values.map((value, i) => ({ time: result.bars[i]?.time ?? 0, value: typeof value === "number" ? value : null }))
        : data ? data.map((value: { time: number; value?: number }) => ({ time: value.time, value: value.value ?? null })) : [];
      return { title: String(plot.title ?? plot.name ?? `Plot ${index + 1}`), points };
    });
    return { markers, graphics,
      prices: result.bars.map(bar => ({ time: bar.time, value: bar.close })) };
  }, [result, run.execution_mode]);
  const messages = run.execution_mode === "CANDLESCOPE" ? [] : result.diagnostics.filter(row =>
    !(row && typeof row === "object" && "code" in row && row.code === "E_STRATEGY_MARGIN"));
  return <>
    {messages.slice(0, 5).map((row, i) => <p key={i}>{row && typeof row === "object" && "message" in row
      ? String(row.message) : JSON.stringify(row)}</p>)}
    <NativeCurve points={prices} title={t("native.price")} markers={markers} onLocate={onLocate} />
    {graphics.map((graphic, index) => <NativeCurve key={index} {...graphic} />)}
    <NativeDrawingScene result={result} />
    <NativeSeriesScene result={result} />
  </>;
}

function NativeReportExport({ target, label }: { target: ReportExport; label: string }) {
  return globalThis.window?.candlescopeDesktop
    ? <Button size="sm" onClick={() => void exportStrategyReport(target)}>{label}</Button>
    : <a className={buttonClassName({ size: "sm" })} href={nativeExportUrl(target.id, target.kind)} download>{label}</a>;
}

interface DockReportProps {
  adjustment?: ReactNode;
  onTrades?: (() => void) | undefined;
  navigation?: ReportNavigation | undefined;
  shared?: RunResult | undefined;
}

export function NativeStrategyReport({ run, navigation, shared, adjustment, onTrades, position, onLocate, onReviewTrade, active = true, view = "all", stale = false }: DockReportProps & { position?: RunResult["open_position"] | undefined; stale?: boolean; active?: boolean; onReviewTrade?: ((trade: StrategyTradeFocus | null) => void) | undefined; view?: "all" | "overview" | "trades"; run: NativeRun; onLocate?: ((time: number) => void) | undefined }) {
  const [replay, setReplay] = useState<NativeReplayRecord | null>(null);
  const [localReplay, setLocalReplay] = useState(!run.result);
  const replayView = navigation ? navigation.screen === "replay" : localReplay;
  const setReplayView = (enabled: boolean) => navigation ? navigation.open(enabled ? "replay" : "overview") : setLocalReplay(enabled);
  const canReplay = run.execution_mode !== "CANDLESCOPE" || run.replay_contract === "candlescope.external-replay/1";
  const controlId = useId();
  useControlCommands(() => ({ id: `native-report-view:${controlId}`, title: "Native report mode", context: () => ({ runId: run.run_id, replayView, active }), snapshot: () => ({ runId: run.run_id, replayView, active, executionMode: run.execution_mode }), commands: [
    command("replayView", "Switch between analysis and native incremental replay.", object({ enabled: bool }), ({ enabled }) => setReplayView(enabled), { available: () => active && canReplay }),
  ] }));
  const overview = view === "overview" && !replayView && !!run.result;
  const replayButton = canReplay && <Button size="sm" variant="ghost" aria-pressed={replayView} onClick={() => setReplayView(!replayView)}>{t(replayView ? "report.analysis" : "report.replay")}</Button>;
  return <>
    {stale && <InlineAlert tone="warning" title={t("chartTester.result.stale")}>{t("chartTester.result.staleGuidanceTitle")}</InlineAlert>}
    {canReplay && !overview && <div className="native-report-view-switch">{replayButton}{replayView && <span>{t(run.execution_mode === "CANDLESCOPE" ? "report.replay" : "native.replay.title")}</span>}</div>}
    <NativeResultBody adjustment={adjustment} onTrades={onTrades} navigation={navigation} shared={shared} overview={overview} replayButton={replayButton} position={position} key={`${replayView ? replay?.replay_id ?? "replay" : "analysis"}:${run.run_id}`} run={replayView ? { ...run, commission: null, result: replay?.result ?? null } : run} onLocate={stale ? undefined : onLocate} view={view} onReviewTrade={stale ? undefined : onReviewTrade} active={active && !stale}
      controls={replayView && canReplay ? <NativeReplayControls runId={run.run_id} replay={replay} onChange={setReplay}
        onBatch={() => setReplayView(false)} hostAccount={run.execution_mode === "CANDLESCOPE"} /> : null}
      exportTarget={replayView && replay ? { kind: "REPLAY", id: replay.replay_id }
        : { kind: run.execution_mode ?? "NATIVE", id: run.run_id }} /></>
}

function NativeResultBody({ run, navigation, shared, adjustment, onTrades, onLocate, exportTarget, view, controls, onReviewTrade, active, overview, replayButton, position }: DockReportProps & { overview: boolean; replayButton: ReactNode; position: RunResult["open_position"] | undefined; active: boolean; onReviewTrade: ((trade: StrategyTradeFocus | null) => void) | undefined; controls: ReactNode; view: "all" | "overview" | "trades"; run: NativeRun; onLocate?: ((time: number) => void) | undefined; exportTarget: ReportExport }) {
  const locale = useLocale();
  const [localDetails, setDetails] = useState(false);
  const details = navigation ? navigation.screen === "diagnostics" : localDetails;
  const docked = !!navigation;
  const diagnostic = useMemo(() => overview && docked ? nativeDiagnostics(run) : null, [overview, docked, run]);
  const detailArea = useRef<HTMLDivElement>(null);
  useLayoutEffect(() => {
    if (!localDetails) return;
    const target = detailArea.current;
    const panel = target?.closest(".native-dock-scroll");
    if (panel && target) panel.scrollTop += target.getBoundingClientRect().top - panel.getBoundingClientRect().top - 36;
  }, [localDetails]);
  const [section, setSection] = useState<"trades" | "orders" | "closed_trades">("trades");
  const [positions, setPositions] = useState<Record<typeof section, { page: number; selectedIndex: number | null }>>({
    trades: { page: 0, selectedIndex: null }, orders: { page: 0, selectedIndex: null }, closed_trades: { page: 0, selectedIndex: null },
  });
  const { page, selectedIndex } = positions[section];
  const setPage = (next: number) => setPositions((current) => ({ ...current, [section]: { ...current[section], page: next } }));
  const scrollPositions = useRef({ trades: 0, orders: 0, closed_trades: 0 });
  const table = useRef<HTMLDivElement>(null);
  useLayoutEffect(() => {
    if (table.current && active && view !== "overview") table.current.scrollTop = scrollPositions.current[section];
  }, [section, active, view]);
  const selectedRow = selectedIndex === null ? undefined : run.result?.[section]?.[selectedIndex];
  const focus = useMemo(() => selectedRow ? strategyTradeFocus(selectedRow, `${run.run_id}:${section}:${selectedIndex}`) : null, [selectedRow, run.run_id, section, selectedIndex]);
  useEffect(() => {
    if (!active) return;
    onReviewTrade?.(focus);
    return () => onReviewTrade?.(null);
  }, [active, focus, onReviewTrade]);
  const selectRow = (index: number, focusRow = false) => {
    if (!run.result?.[section]?.[index]) return;
    setPositions((current) => ({ ...current, [section]: { selectedIndex: index, page: Math.floor(index / 50) } }));
    if (!onReviewTrade) {
      const row = run.result?.[section]?.[index];
      const target = row ? strategyTradeFocus(row, String(index)) : null;
      if (target) onLocate?.(target.entryTimeMs);
    }
    requestAnimationFrame(() => {
      const row = table.current?.querySelector<HTMLElement>('[data-selected="true"]');
      row?.scrollIntoView({ block: "nearest" });
      if (focusRow) row?.focus({ preventScroll: true });
    });
  };
  const result = run.result;
  const controlId = useId();
  useControlCommands(() => ({ id: `native-report:${controlId}`, title: "Native report review and export", context: () => ({ runId: run.run_id, section, positions, active, view }),
    snapshot: () => ({ runId: run.run_id, section, positions, active, view, counts: { trades: result?.trades.length ?? 0, orders: result?.orders.length ?? 0 }, hasResult: !!result }), commands: [
      command("rows", "Read a bounded report table page.", object({ section: choice(["trades", "orders"]), offset: numeric(0, 1e9, true), limit: numeric(1, 500, true) }), ({ section, offset, limit }) => result?.[section].slice(offset, offset + limit) ?? [], { readOnly: true }),
      command("section", "Select the report table.", object({ section: choice(["trades", "orders"]) }), ({ section }) => setSection(section), { available: () => active && !!result && view !== "overview" }),
      command("page", "Select an existing report page.", object({ page: numeric(0, 1e9, true) }), ({ page }) => { if (!result || page >= Math.max(1, Math.ceil((result[section]?.length ?? 0) / 50))) throw new Error("REPORT_PAGE_INVALID"); setPage(page); }, { available: () => active && !!result && view !== "overview" }),
      command("selectRow", "Select a row and focus it through the existing chart review callback.", object({ index: numeric(0, 1e9, true) }), ({ index }) => { if (!result?.[section]?.[index]) throw new Error("REPORT_ROW_UNAVAILABLE"); selectRow(index); }, { available: () => active && !!result && view !== "overview" }),
      command("export", "Export the active analysis/replay report to a window-bound file.", empty, async () => { const response = await fetch(nativeExportUrl(exportTarget.id, exportTarget.kind)); if (!response.ok) throw new Error(`REPORT_EXPORT_${response.status}`); return publishControlFile(await response.blob(), `${run.run_id}.report.json`); }, { available: () => !!result }),
    ] }));
  const analytics = useMemo(() => {
    if (!result) return null;
    const data = finishedAnalytics(result, run.execution_mode === "CANDLESCOPE");
    return run.commission ? { ...data, fees: Number(run.commission.total) } : data;
  }, [result, run.execution_mode, run.commission]);
  const grouped = section === "closed_trades" || (section === "trades" && run.execution_mode !== "CANDLESCOPE");
  const rows = result?.[section] ?? NO_ROWS;
  const columns = useMemo(() => {
    if (grouped) return [];
    const sourceColumns = [...new Set(rows.flatMap((row) => Object.keys(row)))].filter((column) => !["entryBarIndex", "exitBarIndex"].includes(column));
    const preferred = ["side", "direction", "entryTime", "entry_time", "entry_time_ms", "entryPrice", "entry_price", "exitTime", "exit_time", "exit_time_ms", "exitPrice", "exit_price", "qty", "quantity", "profit", "net_pnl"];
    return [...preferred.filter((key) => sourceColumns.includes(key)), ...sourceColumns.filter((key) => !preferred.includes(key))];
  }, [grouped, rows]);
  const exportButton = <NativeReportExport target={exportTarget}
    label={t(run.execution_mode === "CANDLESCOPE" ? "native.external.export" : "native.export")} />;
  const withFees = !!run.commission && (grouped || (section === "orders" && run.execution_mode !== "CANDLESCOPE" && !columns.includes("fee")));
  if (!result || !analytics) return <section className="native-report" data-view={view}>
    <div className="native-report-toolbar">{controls}</div>
    <p className="native-report-caption" role="status">{t("native.replay.empty")}</p>
  </section>;
  const sma = run.config && readSma(run.config.source);
  const initial = reportInitialCapital(run);
  const meta = run.config?.context?.metadata;
  const currency = (run.execution_mode === "CANDLESCOPE" || sma) && meta && typeof meta === "object"
    && "currency" in meta && typeof meta.currency === "string" ? meta.currency : undefined;
  const number = new Intl.NumberFormat(locale, { maximumFractionDigits: 2 });
  const display = (value: number | null) => value == null ? "—" : value === Infinity ? "∞" : number.format(value);
  const percent = (value: number | null) => formatReportPercent(value, locale);
  const labels: Record<string, string> = {
    fee: t("chartTester.result.fees"), pine_comment: t("native.orderComment"), pine_alert_message: t("native.orderAlertMessage"),
    pine_alert_enabled: t("native.orderAlertEnabled"), pine_fill_role: t("native.orderFillRole"),
    side: t("chartTester.result.side"), direction: t("chartTester.result.side"), entry_time_ms: t("backtest.openTime"), exit_time_ms: t("backtest.closeTime"),
    entry_price: t("chartTester.result.entry"), exit_price: t("chartTester.result.exit"), net_pnl: t("strategyDock.pnl"),
    entryTime: t("backtest.openTime"), entry_time: t("backtest.openTime"),
    exitTime: t("backtest.closeTime"), exit_time: t("backtest.closeTime"),
    time: t("trade.time"), event_time_ms: t("trade.time"), price: t("trade.price"),
    qty: t("plugin.live.quantity"), quantity: t("plugin.live.quantity"), profit: t("strategyDock.pnl"),
    entryPrice: `${t("native.entry")} · ${t("trade.price")}`, exitPrice: `${t("native.exit")} · ${t("trade.price")}`,
  };
  const formatCell = (column: string, value: unknown): string => {
    if (value == null) return "—";
    if (column === "fee") return tradeFee(String(value), locale);
    if (["entryTime", "entry_time", "exitTime", "exit_time", "time", "event_time_ms", "entry_time_ms", "exit_time_ms"].includes(column)) {
      const date = new Date(Number(value) * (column.endsWith("_ms") ? 1 : 1000));
      return Number.isFinite(date.getTime()) ? date.toLocaleString(locale) : String(value);
    }
    if (typeof value === "number") return new Intl.NumberFormat(locale, { maximumFractionDigits: 8 }).format(value);
    return typeof value === "object" ? JSON.stringify(value) : String(value);
  };
  const context = <div className="native-report-context"><span>{run.config?.context?.symbol ?? "—"} · {run.config?.interval ?? run.config?.context?.timeframe ?? "—"}</span><span>{t("report.range")} · {analytics.equity.length ? `${new Date(analytics.equity[0]!.time * 1000).toLocaleDateString(locale)} — ${new Date(analytics.equity.at(-1)!.time * 1000).toLocaleDateString(locale)}` : "—"}</span><span>{t("report.sample")} · {display(analytics.baseline)}</span></div>;
  return <section className="native-report" data-view={view} data-overview={overview}>
    {!overview && context}
    <ContractPriceNotice market={nativeReportMarket(run)} />
    {diagnostic && navigation?.screen === "overview" ? <DiagnosticNotice report={diagnostic} nav={navigation} />
      : !diagnostic || navigation?.screen === "performance" ? <NativeMarginNotice run={run} /> : null}
    {controls && <div className="native-report-toolbar">{controls}</div>}
    {result.account_model === "SPOT_CASH_V1" && <p className="native-report-caption">{t("ux.spotCashHint")}</p>}

    {overview && <>
      <BacktestSuspensions suspensions={run.suspensions} />
      {navigation?.screen === "performance"
        ? <StrategyPerformance nav={navigation} result={shared} initial={initial} currency={currency} symbol={run.config?.context?.symbol} />
        : navigation && details && diagnostic
          ? <BacktestDiagnostics report={diagnostic} nav={navigation} canAnalyze={!!shared}
            onLocate={onLocate} onTrades={onTrades} adjustment={adjustment}
            environment={<p>{t(run.execution_mode === "CANDLESCOPE" ? "native.external.authority" : "native.authority")}</p>}
            output={<NativeOutputs run={run} onLocate={onLocate} />}
            technical={<>
              <div className="native-report-toolbar">
                <strong>{result.account_authority}</strong>
                <span>{run.runtime_identity.engine.package} · {run.runtime_identity.engine.version}</span>
                {exportButton}
              </div>
              <p>{result.fill_model} · {result.evaluation_contract} {result.fidelity && researchFidelityLabel(result.fidelity)}</p>
              {run.config && <code>{JSON.stringify(run.config.parameters)}</code>}
              {result.fidelity === "BOOK_DEPTH" && <p>{t("native.external.depthHint")}</p>}
              {result.fidelity === "BOOK_SAMPLED" && <p>{t("native.external.sampledHint")}</p>}
              {run.execution_mode === "CANDLESCOPE" && result.raw_output.entry_allocation != null && <p>{t("native.external.allocationHint")}</p>}
              <DiagnosticLog rows={result.diagnostics} />
              {run.execution_mode === "CANDLESCOPE" && <NativeCostSensitivity matrix={result.cost_sensitivity} />}
              <RawOutput run={run} />
            </>} />
          : <StrategyOverview data={analytics} position={position} initial={initial}
            onPerformance={shared && navigation ? () => navigation.open("performance") : undefined}
            action={!navigation && <>{replayButton}<Button size="sm" variant="ghost" aria-expanded={details}
              onClick={() => setDetails(!details)}>{t("strategyDock.diagnostics")}</Button></>} />}
    </>}
    {(!navigation || !overview) && <div className="native-report-extra" ref={detailArea} hidden={overview && !details}>
    {overview && <>
      {context}
      <OverviewDetails data={analytics} />
    </>}
    <div hidden={view === "trades"}>
    {!overview && <>
    <div className="native-report-metrics">
      <div><span>{t("report.change")}</span><strong className={analytics.equityChange == null ? undefined : analytics.equityChange < 0 ? "negative" : "positive"}>{display(analytics.equityChange)} <em>{percent(analytics.series.at(-1)?.returnPercent ?? null)}</em></strong><small>{t("report.closedPnl")} {display(analytics.netProfit)}</small></div>
      <div title={t("report.drawdownBasis")}><span>{t("chartTester.result.maxDrawdown")}</span><strong>{percent(analytics.maxDrawdownPercent)}</strong><small>{display(analytics.maxDrawdown)} · {t("report.drawdownBasis")}</small></div>
      <div><span>{t("report.winRate")}</span><strong>{percent(analytics.winRate)}</strong><small>{analytics.wins} / {analytics.closedCount} · {t("report.wins")}</small></div>
      <div title={t("report.factorBasis")}><span>{t("report.factor")}</span><strong>{display(analytics.profitFactor)}</strong><small>{t("report.factorBasis")}</small></div>
    </div>
    <BacktestSuspensions suspensions={run.suspensions} />
    <NativePerformanceChart data={analytics} />
    </>}
    {run.execution_mode === "CANDLESCOPE" && <NativeCostSensitivity matrix={result.cost_sensitivity} />}
    <Disclosure className="native-report-disclosure" defaultOpen={view === "all"} summary={t("native.price")}>
    {(!overview || details) && <NativeOutputs run={run} onLocate={onLocate} />}
    </Disclosure>
    </div>
    {view !== "overview" && <div className="native-trade-view">
    {grouped && <p className="native-report-caption">{t("report.tradeBasis")}</p>}
    <div className="native-trade-controls">
    <SegmentedControl size="sm" label={t("strategyReview.navigation")} value={section} onChange={setSection}
      options={[
        { value: "trades" as const, label: `${t(run.execution_mode === "CANDLESCOPE" ? "native.external.fill" : "native.trades")} (${result.trades.length})` },
        ...(run.execution_mode === "CANDLESCOPE" && result.closed_trades ? [{ value: "closed_trades" as const, label: `${t("native.trades")} (${result.closed_trades.length})` }] : []),
        { value: "orders" as const, label: `${t("native.orders")} (${result.orders.length})` },
      ]} />
    <div className="strategy-trade-navigation" aria-label={t("strategyReview.navigation")}>
      <Button size="sm" disabled={!rows.length || selectedIndex === 0} onClick={() => selectRow(selectedIndex === null ? 0 : selectedIndex - 1)}>{t("strategyReview.previous")}</Button>
      <form className="native-trade-jump" onSubmit={(event) => {
        event.preventDefault();
        const value = Number(new FormData(event.currentTarget).get("trade"));
        if (Number.isInteger(value) && value >= 1 && value <= rows.length) selectRow(value - 1);
      }}>
        <Input size="sm" key={`${section}:${selectedIndex}`} name="trade" type="number" min={1} max={rows.length || 1} step={1}
          defaultValue={selectedIndex === null ? "" : selectedIndex + 1} placeholder="—" disabled={!rows.length}
          aria-label={t("strategyReview.jump")} title={t("strategyReview.jump")} />
        <span aria-hidden="true">/ {rows.length}</span>
        <Button size="sm" type="submit" disabled={!rows.length}>{t("strategyReview.go")}</Button>
      </form>
      <Button size="sm" disabled={!rows.length || selectedIndex === rows.length - 1} onClick={() => selectRow(selectedIndex === null ? 0 : selectedIndex + 1)}>{t("strategyReview.next")}</Button>
    </div>
    <div className="native-trade-pages">
      <Button size="sm" variant="ghost" aria-label={t("strategyReview.previousPage")} disabled={page === 0} onClick={() => setPage(page - 1)}>←</Button>
      <span>{page + 1} / {Math.max(1, Math.ceil(rows.length / 50))}</span>
      <Button size="sm" variant="ghost" aria-label={t("strategyReview.nextPage")} disabled={(page + 1) * 50 >= rows.length} onClick={() => setPage(page + 1)}>→</Button>
    </div>
    </div>
    <div className="native-table" ref={table} onScroll={(event) => { if (active) scrollPositions.current[section] = event.currentTarget.scrollTop; }}><table><thead><tr>{grouped ? <><th>{t("report.trade")}</th><th>{t("report.entryExit")}</th><th>{t("trade.price")}</th><th>{t("plugin.live.quantity")}</th><th>{t("report.pnl")}</th><th>{t("report.duration")}</th></> : columns.map((column) => <th key={column}>{labels[column] ?? column}</th>)}
      {withFees && <th>{t("chartTester.result.fees")}</th>}</tr></thead>
      <tbody>{rows.slice(page * 50, page * 50 + 50).map((row, index) => {
        const absolute = page * 50 + index;
        const fee = grouped ? run.commission?.trades[absolute]?.fees : run.commission?.fills[absolute];
        const trade = reportTrade(row, grouped && result.account_authority === "pine-compat-runtime" ? result.orders : []);
        const date = (time: number | null | undefined) => time == null ? "—" : new Date(time).toLocaleString(locale);
        const duration = trade.duration == null ? "—" : `${number.format(trade.duration / 3600000)} h`;
        return <tr key={absolute} tabIndex={0} aria-selected={selectedIndex === absolute} data-selected={selectedIndex === absolute}
          onClick={() => selectRow(absolute)} onKeyDown={(event) => {
            if (event.key === "Enter" || event.key === " ") { event.preventDefault(); selectRow(absolute); }
            if (event.key === "ArrowUp" || event.key === "ArrowDown") { event.preventDefault(); selectRow(Math.max(0, Math.min(rows.length - 1, absolute + (event.key === "ArrowUp" ? -1 : 1))), true); }
          }}>{grouped ? <>
            <td><strong>#{absolute + 1} · {String(row.id ?? "—")}</strong><small className={trade.side === "short" ? "negative" : trade.side === "long" ? "positive" : undefined}>{t(trade.side === "long" ? "report.long" : trade.side === "short" ? "report.short" : "report.unknownSide")}</small></td>
            <td><span>{t("chartTester.result.entry")} · {date(trade.focus?.entryTimeMs)}</span><small>{t("chartTester.result.exit")} · {date(trade.focus?.exitTimeMs)}</small></td>
            <td><span>{formatCell("price", trade.focus?.entryPrice)}</span><small>{formatCell("price", trade.focus?.exitPrice)}</small></td>
            <td>{formatCell("qty", trade.quantity)}</td>
            <td className={trade.profit == null ? undefined : trade.profit < 0 ? "negative" : "positive"}><strong>{display(trade.profit)}</strong><small title={trade.derivedReturn ? t("report.notionalReturn") : undefined}>{percent(trade.returnPercent)}{trade.derivedReturn && "*"}</small></td>
            <td>{duration}</td>
          </> : columns.map((column) => <td key={column} className={["profit", "net_pnl"].includes(column) ? Number(row[column]) < 0 ? "negative" : "positive" : undefined}>{formatCell(column, row[column])}</td>)}
          {withFees && <td title={fee}>{tradeFee(fee, locale)}</td>}</tr>;
      })}</tbody></table></div>
    </div>}
    <Disclosure className="native-report-disclosure" defaultOpen={overview} summary={t(overview ? "strategyDock.diagnostics" : "report.details")}><div className="native-report-toolbar">
    <Disclosure className="native-report-method" summary={t("native.mode")}>
    <p><strong>{result.account_authority}</strong> · {run.execution_mode === "CANDLESCOPE" && run.runtime_identity.engine.package} {run.runtime_identity.engine.version} · {result.fill_model}{result.fidelity && <> · {researchFidelityLabel(result.fidelity)}</>}</p>
    {result.evaluation_contract && <p><code>{result.evaluation_contract}</code></p>}
    {run.config?.context && <p>{run.config.context.symbol} · {formatIntervalLabel(run.config.interval ?? "")} · {JSON.stringify(run.config.parameters)}</p>}
    <p>{t(run.execution_mode === "CANDLESCOPE" ? "native.external.authority" : "native.authority")}</p>
    {result.fidelity === "BOOK_DEPTH" && <p>{t("native.external.depthHint")}</p>}
    {result.fidelity === "BOOK_SAMPLED" && <p>{t("native.external.sampledHint")}</p>}
    {run.execution_mode === "CANDLESCOPE" && result.raw_output.entry_allocation != null && <p>{t("native.external.allocationHint")}</p>}
    </Disclosure>
    {exportButton}
    {result.diagnostics.length > 0 && <Disclosure className="native-report-diagnostics" summary={`${t("strategyDock.diagnostics")} (${result.diagnostics.length})`}><pre className="native-source">{JSON.stringify(result.diagnostics, null, 2)}</pre></Disclosure>}
    </div></Disclosure>
    {view !== "trades" && <RawOutput run={run} />}
    </div>}
  </section>;
}
