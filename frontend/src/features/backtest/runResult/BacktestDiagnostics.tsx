import { useId, useMemo, useRef, useState, type ReactNode } from "react";
import { Icon } from "../../../components/icons/Icon.js";
import { Button, Disclosure, IconButton, OptionButton, Tabs, tabId, tabPanelId } from "../../../components/ui/index.js";
import { t } from "../../../i18n/index.js";
import { useLocale } from "../../../i18n/useLocale.js";
import { formatIntervalLabel } from "../../../utils/intervals.js";
import { diagnosticFlags, refusalKind, type DiagnosticReport, type Rejection } from "./diagnosticsModel.js";
import { BackToOverview } from "./StrategyPerformance.js";
import type { ReportNavigation } from "./useReportNavigation.js";
import { tradeFee, tradeQuantity } from "./tradeReviewModel.js";

const tabs = ["orders", "env", "cost", "output", "tech"] as const;
type View = typeof tabs[number];
type Check = keyof ReturnType<typeof diagnosticFlags>;
const target = { bars: "env", execution: "output", orders: "orders", fees: "cost", slippage: "cost" } as const;
const firstCheck = { orders: "orders", env: "bars", cost: "fees", output: "execution", tech: null } as const;
const costNames: Record<string, Parameters<typeof t>[0]> = {
  BASELINE: "native.cost.baseline", COSTS_PLUS_25_PERCENT: "native.cost.plus25", COSTS_PLUS_50_PERCENT: "native.cost.plus50",
  LATENCY_PLUS_ONE_TIER: "native.cost.latency", PARTICIPATION_DOWN_ONE_TIER: "native.cost.participation",
};

function orderWarning(report: DiagnosticReport) {
  return report.rejected ? t("strategyDock.refused", { count: report.rejected }) : t("strategyDock.noOrders");
}

function feeWarning(report: DiagnosticReport) {
  return report.unchargedLimits ? [t("replay.wb.maker"), t("strategyDock.free"), t("chartTester.result.staleGuidanceTitle")].join(" · ")
    : t("strategyDock.free");
}

export function DiagnosticNotice({ report, nav }: { report: DiagnosticReport; nav: ReportNavigation }) {
  const flags = diagnosticFlags(report);
  const notes = [
    flags.orders && orderWarning(report), flags.fees && feeWarning(report), flags.slippage && t("ux.slippage") + " 0%",
    flags.execution && t("strategyDock.output") + " (" + report.messages + ")",
    flags.bars && t("strategyDock.bars"),
  ].filter(Boolean).join(" · ");
  if (!notes) return null;
  return <Button variant="ghost" size="sm" className="bt-check-notice" title={notes} onClick={() => nav.open("diagnostics")}>
    <Icon name="warning" size={15} /><span>{notes}</span><b>{t("strategyDock.reasons")}</b><Icon name="chevron-right" size={13} />
  </Button>;
}

function Tip({ warning, title, children, action }: { warning: boolean; title: string; children?: ReactNode; action?: ReactNode }) {
  return <div className="bt-check-tip" data-warning={warning}><Icon name={warning ? "warning" : "check"} size={17} />
    <div><strong>{title}</strong>{children && <div>{children}</div>}</div>{action}</div>;
}

function reasonText(row: Rejection) {
  const kind = refusalKind(row.reason);
  return kind === "other" ? row.reason || "—" : t(`strategyDock.${kind}`);
}

function Facts({ rows }: { rows: Array<[string, ReactNode]> }) {
  return <dl className="bt-check-facts">{rows.map(([label, value]) => <div key={label}><dt>{label}</dt><dd>{value}</dd></div>)}</dl>;
}

interface ReviewProps {
  report: DiagnosticReport;
  nav: ReportNavigation;
  canAnalyze: boolean;
  onLocate?: ((ms: number) => void) | undefined;
  adjustment?: ReactNode;
  onTrades?: (() => void) | undefined;
  output: ReactNode;
  technical: ReactNode;
  environment?: ReactNode;
}

function OrderChecks({ report, onLocate, adjustment, onTrades }: ReviewProps) {
  const locale = useLocale();
  const formatter = new Intl.DateTimeFormat(locale, { timeZone: "UTC", dateStyle: "short", timeStyle: "medium" });
  const [chosen, setChosen] = useState<number | null>(null);
  const [page, setPage] = useState(0);
  const rows = report.refusals;
  const pages = Math.ceil(rows.length / 50), current = Math.min(page, Math.max(0, pages - 1));
  const missingTime = rows.some(r => r.anchor == null);
  const showTime = rows.some(r => r.time != null);
  const showSide = rows.some(r => r.side);
  const showQuantity = rows.some(r => r.quantity);
  const showCount = !showTime || rows.some(r => r.count > 1);
  const canLocate = onLocate && rows.some(r => r.anchor != null);
  const single = rows[0] && rows.every(row => row.reason === rows[0]!.reason) && rows.reduce((n, r) => n + r.count, 0) === report.rejected;
  const empty = !report.fills && !report.closed;
  const accepted = !empty && !report.rejected;
  const first = single && rows[0];
  const title = accepted ? t("strategyDock.noReject") : first ? reasonText(first) : orderWarning(report);
  const explanation = first && refusalKind(first.reason) === "cash"
    ? t("native.marginRejections", { count: report.rejected })
    : first ? orderWarning(report) : empty && report.rejected ? t("chartTester.result.rejectedNoTrades") : null;
  const table = useRef<HTMLDivElement>(null);
  function go(next: number) {
    setPage(next);
    if (table.current) table.current.scrollTop = 0;
  }
  return <>
    <Tip warning={!accepted} title={title} action={accepted
      ? onTrades && <Button size="sm" onClick={onTrades}>{t("strategyPanel.trades")}</Button> : adjustment}>
      {accepted ? t("chartTester.result.fills", { count: report.fills }) + " · " + t("chartTester.result.trades") + " " + report.closed
        : explanation}
    </Tip>
    {report.rejected > 0 && <>
      <div className="bt-check-caption"><strong>{t("strategyDock.log")}</strong>
        {pages > 1 && <><IconButton label={t("strategyReview.previous")} size="sm" icon={<Icon name="chevron-left" size={13} />}
          disabled={current === 0} onClick={() => go(current - 1)} />{current + 1} / {pages}
          <IconButton label={t("strategyReview.next")} size="sm" icon={<Icon name="chevron-right" size={13} />}
            disabled={current + 1 === pages} onClick={() => go(current + 1)} /></>}
      </div>
      {missingTime && <p>{t("strategyDock.noTime")}</p>}
      {rows.length > 0 ? <div className="bt-check-grid" ref={table}>
        <table><thead><tr>{showTime && <th>{t("drawing.editor.timeUtc")}</th>}{showSide && <th>{t("chartTester.result.side")}</th>}
          {showQuantity && <th>{t("trade.qty")}</th>}<th>{t("replay.integrity.reason")}</th>{showCount && <th>{t("common.state.rejected")}</th>}
          {canLocate && <th>{t("strategyPanel.locate")}</th>}</tr></thead>
          <tbody>{rows.slice(current * 50, (current + 1) * 50).map((row, i) => {
            const index = current * 50 + i;
            const locate = () => { if (onLocate && row.anchor != null) { setChosen(index); onLocate(row.anchor); } };
            return <tr key={index} data-active={chosen === index} data-linked={!!onLocate && row.anchor != null} onClick={locate}>
              {showTime && <td>{row.time == null ? "—" : formatter.format(row.time)}</td>}
              {showSide && <td>{row.side === "BUY" ? t("replay.paper.buy") : row.side === "SELL" ? t("replay.paper.sell") : row.side || "—"}</td>}
              {showQuantity && <td title={row.quantity}>{row.quantity ? tradeQuantity(row.quantity, locale) : "—"}</td>}
              <td title={row.reason}>{reasonText(row)}</td>{showCount && <td>{row.count}</td>}
              {canLocate && <td>{row.anchor == null ? "—" : <Button variant="ghost" size="sm"
                icon={<Icon name="external" size={12} />} onClick={event => { event.stopPropagation(); locate(); }}>
                {t("strategyPanel.locate")}</Button>}</td>}
            </tr>;
          })}</tbody></table></div> : <p>{t("report.unavailable")}</p>}
    </>}
  </>;
}

function Costs({ report, adjustment }: ReviewProps) {
  const locale = useLocale();
  const format = new Intl.NumberFormat(locale, { maximumFractionDigits: 8 });
  const display = (n: unknown) => n == null || n === "" || !Number.isFinite(Number(n)) ? "—" : format.format(Number(n));
  const flags = diagnosticFlags(report);
  const feeLabel = t("native.cost.fees");
  const sums: Array<[string, ReactNode]> = report.commission ? [
    [feeLabel + " · " + t("chartTester.result.fills", { count: report.fills }), tradeFee(report.fees, locale)],
    [feeLabel + " · " + t("chartTester.result.trades"), tradeFee(report.commission.closed_total, locale)],
  ] : [[feeLabel, tradeFee(report.fees, locale)]];
  const cases = report.cases.filter(row => row.status === "COMPLETED" && row.executed !== false);
  const label = [flags.fees && feeWarning(report), flags.slippage && t("ux.slippage") + " 0%"].filter(Boolean).join(" · ");
  return <>
    {label && <Tip warning title={label} action={adjustment}>{t("strategyDock.costHint")}</Tip>}
    <div className="bt-check-caption"><strong>{t("native.cost.title")}</strong>{!label && adjustment}</div>
    {cases.length > 1 ? <div className="bt-check-grid"><table>
      <thead><tr><th>{t("backtest.scenario")}</th><th>{t("native.cost.fills")}</th>
        <th>{t("native.cost.fees")}</th><th>{t("native.cost.equity")}</th></tr></thead>
      <tbody>{cases.map((row, idx) => <tr key={idx} data-active={row.name === "BASELINE"}>
        <td>{Object.hasOwn(costNames, row.name) ? t(costNames[row.name]!) : row.name}</td>
        <td>{display(row.metrics?.fill_count)}</td><td>{tradeFee(row.metrics?.fee_total == null ? null : String(row.metrics.fee_total), locale)}</td>
        <td>{display(row.metrics?.ending_equity)}</td></tr>)}</tbody>
    </table></div> : <p>{t("strategyDock.noCases")}</p>}
    <Facts rows={[...sums, [t("strategyCompare.condition.fees"), feeText(report, locale)],
      [t("ux.slippage"), report.slippage == null ? "—" : display(report.slippage / 100) + "%"]]} />
    {report.engine === "external" && cases.length > 1 && <p>{t("native.cost.help")}</p>}
  </>;
}

function feeText(report: DiagnosticReport, locale: string) {
  const fmt = (n: number) => n.toLocaleString(locale, { maximumFractionDigits: 8 });
  const fees = report.commission;
  if (fees?.basis === "strategy.commission.cash_per_order") return tradeFee(fees.rate, locale) + " / " + t("replay.shell.order");
  if (fees?.basis === "strategy.commission.cash_per_contract") return tradeFee(fees.rate, locale) + " / " + t("trade.qty");
  if (report.feeBps == null) return "—";
  if (report.makerBps != null && report.makerBps !== report.feeBps) {
    return "Maker " + fmt(report.makerBps / 100) + "% · Taker " + fmt(report.feeBps / 100) + "%";
  }
  return fmt(report.feeBps / 100) + "%";
}

function download(report: DiagnosticReport) {
  const anchor = document.createElement("a");
  const url = URL.createObjectURL(new Blob([JSON.stringify({ ...report, timeZone: "UTC", timeUnit: "ms" }, null, 2)],
    { type: "application/json" }));
  anchor.href = url;
  anchor.download = "CandleScope-diagnostics-" + report.id + ".json";
  anchor.click();
  setTimeout(() => URL.revokeObjectURL(url), 3000);
}

export function BacktestDiagnostics(props: ReviewProps) {
  const { nav, report, canAnalyze } = props;
  const locale = useLocale(), id = useId();
  const [expanded, setExpanded] = useState(false);
  const flags = diagnosticFlags(report);
  const count = Object.values(flags).filter(Boolean).length;
  const [section, setSection] = useState<Check | null>(() => flags.orders ? "orders" : flags.fees ? "fees" :
    flags.slippage ? "slippage" : flags.execution ? "execution" : flags.bars ? "bars" : "orders");
  const view: View = section ? target[section] : "tech";
  const range = useMemo(() => {
    const date = new Intl.DateTimeFormat(locale, { timeZone: "UTC", dateStyle: "medium" });
    return [report.start, report.end].map(ms => ms == null ? "—" : date.format(ms)).join(" – ") + " UTC";
  }, [locale, report.start, report.end]);
  const engine = report.engine === "host" ? "Python" : report.engine === "external" ? t("strategyExecution.candleScope") : t("strategyExecution.script");
  const checks: Array<[Check, string, string, boolean?]> = [
    ["bars", t("strategyDock.bars"), t("status.barCount", { count: report.bars }) + (report.truncated ? "+" : ""), !!report.truncated],
    ["execution", t("strategyDock.execution"), engine + (report.messages ? " · " + report.messages : "")],
    ["orders", t("strategyDock.orders"), report.rejected ? orderWarning(report) : t("chartTester.result.fills", { count: report.fills })],
    ["fees", t("native.cost.fees"), flags.fees ? feeWarning(report) : feeText(report, locale), report.feeBps == null && report.commission?.rate == null],
    ["slippage", t("ux.slippage"), report.slippage == null ? "—" : (report.slippage / 100).toLocaleString(locale, { maximumFractionDigits: 8 }) + "%", report.slippage == null],
  ];
  return <section className="bt-check" aria-label={t("strategyDock.diagnostics")}>
    <header className="bt-check-head"><BackToOverview nav={nav} /><strong>{t("strategyDock.diagnostics")}</strong>
      <span>{t("chartTester.result.completed")}</span><b>{report.symbol} · {formatIntervalLabel(report.interval)}</b><time>{range}</time></header>
    <div className="bt-check-body">
      <aside className="bt-check-list">
        <div className="bt-check-caption"><strong>{t("strategyDock.checks")}</strong><span data-warn={!!count}>
          {count ? t("strategyDock.attention", { count }) : t("strategyDock.clear")}</span></div>
        {checks.map(([key, label, note, unknown]) => <OptionButton variant="row" key={key}
          selected={section === key} data-warn={flags[key]} data-unknown={unknown} onClick={() => setSection(key)}>
          <Icon name={flags[key] ? "warning" : unknown ? "info" : "check"} size={16} />
          <span><b>{label}</b><small title={note}>{note}</small></span>
          <em>{flags[key] ? t("replay.severity.warning") : unknown ? t("account.unknown") : t("strategyDock.ok")}</em>
          <Icon name="chevron-right" size={13} />
        </OptionButton>)}
      </aside>
      <div className="bt-check-details">
        <Tabs id={id} label={t("strategyDock.diagnostics")} value={view}
          tabs={tabs.map(key => ({ value: key, label: t(key === "orders" ? "strategyDock.orders" : `strategyDock.${key}`),
            ...(key === "orders" && report.rejected ? { badge: report.rejected } : {}) }))}
          onChange={key => setSection(firstCheck[key])} />
        <div className="bt-check-view" key={view} role="tabpanel" id={tabPanelId(id, view)} aria-labelledby={tabId(id, view)}>
          {view === "orders" && <OrderChecks {...props} />}
          {view === "env" && <>
            <div className="bt-check-caption"><strong>{t("chartTester.tab.settings")}</strong>{props.adjustment}</div>
            <Facts rows={[[t("strategyCompare.condition.symbol"), report.symbol + " · " + formatIntervalLabel(report.interval)],
              [t("report.range"), range], [t("settings.diag.barCount"), checks[0]![2]],
              [t("strategyCompare.condition.engine"), engine], [t("strategyCompare.condition.fill"), report.fillModel],
              [t("native.external.initial_balance"), report.initial?.toLocaleString(locale, { maximumFractionDigits: 8 }) ?? "—"],
              [t("strategyCompare.condition.fees"), feeText(report, locale)], [t("ux.slippage"), checks[4]![2]]]} />
            {props.environment}
          </>}
          {view === "cost" && <Costs {...props} />}
          {view === "output" && props.output}
          {view === "tech" && <>{props.technical}<Disclosure open={expanded} onToggle={setExpanded} summary={t("strategyDock.checks") + " · JSON"}>
            {expanded && <pre className="native-source">{JSON.stringify(report, null, 2)}</pre>}</Disclosure></>}
        </div>
      </div>
    </div>
    <footer className="bt-check-foot"><span>{t("strategyDock.partial")}</span>
      <Button size="sm" variant="ghost" onClick={() => download(report)} icon={<Icon name="external" size={13} />}>{t("strategyDock.export")}</Button>
      <Button size="sm" variant="ghost" disabled={!canAnalyze} onClick={() => nav.open("performance")}>
        {t("strategyPanel.performance")}<Icon name="chevron-right" size={13} /></Button>
    </footer>
  </section>;
}
