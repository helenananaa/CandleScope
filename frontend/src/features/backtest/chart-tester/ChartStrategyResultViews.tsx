import { StrategyPerformance, BackToOverview } from "../runResult/StrategyPerformance.js";
import type { ReportNavigation } from "../runResult/useReportNavigation.js";
import { reportNumber } from "../native/nativeReportAnalytics.js";
import { BacktestDiagnostics, DiagnosticNotice } from "../runResult/BacktestDiagnostics.js";
import { hostDiagnostics } from "../runResult/diagnosticsModel.js";
import { StrategyOverview } from "../runResult/StrategyOverview.js";
import type { RunResult } from "../runResult/runResult.js";
import { hostOverview } from "./hostOverview.js";
import { useTradeViewport } from "./useTradeViewport.js";
import { Button, Dialog, Disclosure, InlineAlert, OptionButton, buttonClassName } from "../../../components/ui/index.js";
import { strategyResearchModeHref } from "../research/backtestResearchModes.js";
import { researchStateLabel } from "../research/researchLabels.js";
import { formatIntervalLabel } from "../../../utils/intervals.js";
import { strategyTradeFocus, type StrategyTradeFocus } from "./strategyTradeReview.js";
import { useControlCommands } from "../../app-control/useControlCommands.js";
import { command } from "../../app-control/commandRegistry.js";
import { number, object } from "../../app-control/commandSchema.js";
import {
  useEffect,
  useId,
  useMemo,
  useState,
} from "react";

import ResultRejections from "../BacktestRejections.js";
import ResultSuspensions from "../BacktestSuspensions.js";
import BacktestEquityCurve from "../BacktestEquityCurve.js";
import { t } from "../../../i18n/index.js";
import { useLocale } from "../../../i18n/useLocale.js";
import type {
  RecentRunCompareV1,
  TradeExplanationV1,
} from "../backtestTypes.js";
import type { ChartStrategyResultBundle } from "./chartStrategyResultCache.js";
import {
  CHART_STRATEGY_TRADE_ROW_HEIGHT,
  chartStrategyMaxDrawdown,
  chartStrategyDrawdownDetailKey,
  sampledReportDrawdown,
  chartStrategyMetricValue,
  formatChartStrategyNumber,
  chartStrategyTradeFocusTimeMs,
  chartStrategyWinRate,
  dateTime,
  signedClass,
  chartStrategyPricePrecision,
} from "./chartStrategyResultModel.js";

/** A trade's side in the reader's language; report trades carry LONG or SHORT. */
function tradeSideLabel(side: string | undefined): string {
  if (side === "LONG") return t("report.long");
  if (side === "SHORT") return t("report.short");
  return side ?? "—";
}

function fidelityLabel(value: string): string {
  if (value === "BAR_APPROX") return t("chartTester.result.fidelityFast");
  if (value === "AGG_TRADE_EXECUTION") return t("chartTester.result.fidelityPrecise");
  return value;
}


export interface TradeExplanationSelection {
  id: string;
  title: string;
  items: Array<{ label: string; explanation: TradeExplanationV1 }>;
}

function explanationVariable(value: TradeExplanationV1["variables"][string]): string {
  if (value.kind === "null") return "—";
  if (value.kind === "boolean") return value.value ? t("chartTester.explain.true") : t("chartTester.explain.false");
  return value.value;
}

export function TradeExplanationPopover({
  selection,
  onClose,
}: {
  selection: TradeExplanationSelection;
  onClose(): void;
}) {
  return (
    <Dialog open onClose={onClose} size="md" title={selection.title} description={t("chartTester.explain.eyebrow")}>
      <div className="chart-strategy-explain" data-testid="trade-explanation-popover" aria-label={t("chartTester.explain.title")}>
          {selection.items.map(({ label, explanation }) => (
            <article key={`${selection.id}:${label}:${explanation.evidenceHash}`}>
              <div className="chart-strategy-explain-summary">
                <strong>{label}</strong>
                <span className={`state-${explanation.completeness.toLowerCase()}`}>
                  {explanation.completeness}
                </span>
              </div>
              {explanation.completeness === "UNAVAILABLE" ? (
                <p className="chart-strategy-explain-unavailable">
                  {t("chartTester.explain.unavailable")}
                </p>
              ) : (
                <>
                  <dl className="chart-strategy-explain-facts">
                    <div><dt>{t("chartTester.explain.strategyReason")}</dt><dd>{explanation.reasonLabel ?? explanation.reasonCode ?? "—"}</dd></div>
                    <div><dt>{t("chartTester.explain.source")}</dt><dd>{explanation.source.line == null ? "—" : t("chartTester.explain.line", { line: explanation.source.line })}</dd></div>
                    <div><dt>{t("chartTester.explain.hostResult")}</dt><dd>{researchStateLabel(explanation.execution.state)}</dd></div>
                    <div><dt>{t("chartTester.explain.hostReason")}</dt><dd>{explanation.execution.reasonCode ?? "—"}</dd></div>
                  </dl>
                  {explanation.conditions.length > 0 && (
                    <div className="chart-strategy-explain-block">
                      <strong>{t("chartTester.explain.conditions")}</strong>
                      {explanation.conditions.map((condition) => (
                        <div key={condition.id}>
                          <code>{condition.label}</code>
                          <span>{condition.result === null ? "—" : condition.result ? t("chartTester.explain.true") : t("chartTester.explain.false")}</span>
                        </div>
                      ))}
                    </div>
                  )}
                  {Object.keys(explanation.variables).length > 0 && (
                    <div className="chart-strategy-explain-block">
                      <strong>{t("chartTester.explain.variables")}</strong>
                      {Object.entries(explanation.variables).map(([name, value]) => (
                        <div key={name}><code>{name}</code><span>{explanationVariable(value)}</span></div>
                      ))}
                    </div>
                  )}
                </>
              )}
              <Disclosure className="chart-strategy-explain-technical" summary={t("chartTester.explain.technical")}>
                <dl>
                  <div><dt>{t("chartTester.explain.decisionId")}</dt><dd>{explanation.decisionId}</dd></div>
                  <div><dt>{t("chartTester.explain.orderId")}</dt><dd>{explanation.orderId ?? "—"}</dd></div>
                  <div><dt>{t("chartTester.explain.fillId")}</dt><dd>{explanation.fillId ?? "—"}</dd></div>
                  <div><dt>{t("chartTester.explain.evidenceHash")}</dt><dd>{explanation.evidenceHash}</dd></div>
                </dl>
              </Disclosure>
            </article>
          ))}
      </div>
    </Dialog>
  );
}

export function ChartStrategyResultContextBar({
  result,
  locale,
  stale,
  onOpenAdvanced,
}: {
  result: ChartStrategyResultBundle;
  locale: string;
  stale: boolean;
  onOpenAdvanced?: () => void;
}) {
  const { config, chart, run } = result;
  const rangeLabel = config.chart_range_mode === "ALL_AVAILABLE"
    ? t("chartTester.settings.allAvailable")
    : t("chartTester.settings.selectedRange");
  const rangeBounds = t("chartTester.settings.dateAbsolute", {
    start: dateTime(config.start_time_ms, locale, chart.interval),
    end: dateTime(config.end_time_ms, locale, chart.interval),
  });
  const fee = t("chartTester.result.feeValue", {
    source: String(config.fee_source ?? "—"),
    taker: String(config.taker_fee_bps ?? "—"),
    maker: String(config.maker_fee_bps ?? "—"),
    slippage: String(config.slippage_bps ?? "—"),
  });
  return (
    <div
      className={stale ? "chart-strategy-result-context stale" : "chart-strategy-result-context"}
      data-testid="chart-strategy-result-context"
      data-result-run-id={run.run_id}
      data-result-cache-key={result.cacheKey}
    >
      <strong>{stale ? t("chartTester.result.stale") : t("chartTester.result.completed")}</strong>
      <span>{chart.symbol} · {formatIntervalLabel(chart.interval)}</span>
      <span title={rangeBounds}>{rangeLabel} · {rangeBounds}</span>
      <span>{fidelityLabel(run.fidelity_mode)}</span>
      <span title={fee}>{fee}</span>
      {config.market_rules === "CN_A_SHARE_V1" && (
        <span title={t("chartTester.result.aShareRulesDetail")} data-testid="chart-strategy-market-rules">
          {t("chartTester.result.aShareRules")}
        </span>
      )}
      {onOpenAdvanced ? (
        <Button size="sm" variant="ghost" onClick={onOpenAdvanced}>
          {t("chartTester.result.credibility")}
        </Button>
      ) : (
        <a className={buttonClassName({ variant: "ghost", size: "sm" })} href={strategyResearchModeHref("precise", { run: run.run_id })}>
          {t("chartTester.result.credibility")}
        </a>
      )}
    </div>
  );
}

/** `signed` marks a profit or loss: it takes the up or down colour. Counts, rates and balances do not. */
export function ResultMetric({ label, value, detail = "", detailTitle = detail, rawValue = value, signed = false }: {
  label: string; value: string; detail?: string; detailTitle?: string; rawValue?: string; signed?: boolean;
}) {
  return (
    <div className="chart-strategy-result-metric">
      <span>{label}</span>
      <strong title={rawValue} className={signed ? signedClass(rawValue) : undefined}>{value}</strong>
      {detail && <small title={detailTitle}>{detail}</small>}
    </div>
  );
}

export function ChartStrategyResultOverview({
  docked = false,
  onLocate,
  onSettings,
  navigation,
  shared,
  position,
  result,
  stale,
  comparison,
  onOpenTrades,
  onOpenAdvanced,
  advancedLabel,
  onOpenCompare,
}: {
  result: ChartStrategyResultBundle;
  stale: boolean;
  comparison?: RecentRunCompareV1 | null;
  docked?: boolean;
  onLocate?: ((ms: number) => void) | undefined;
  onSettings?: () => void;
  navigation?: ReportNavigation;
  shared?: RunResult | undefined;
  position?: RunResult["open_position"] | undefined;
  onOpenTrades(): void;
  onOpenAdvanced?: () => void;
  /** What the advanced action opens, where it is not the research tool (the research workspace's run details). */
  advancedLabel?: string;
  /** Where the full comparison opens, if not with the advanced action. */
  onOpenCompare?: () => void;
}) {
  const { report, chart, run } = result;
  const projection = useMemo(() => docked ? hostOverview(report, chart) : null, [docked, report, chart]);
  const details = navigation?.screen === "diagnostics";
  const diagnostic = useMemo(() => docked ? hostDiagnostics(result, shared) : null, [docked, result, shared]);
  const initial = reportNumber(report.account?.initial_balance);
  const reportedQuote = report.data_quality?.quote_asset;
  const currency = typeof reportedQuote === "string" && /^[A-Z0-9][A-Z0-9._-]{0,31}$/.test(reportedQuote)
    ? reportedQuote : undefined;
  const quote = currency ?? "USDT";
  const locale = useLocale();
  const trades = report.trades ?? [];
  const latest = trades.at(-1) ?? null;
  const equity = report.performance?.equity_daily ?? chart.equity_curve;
  const drawdown = report.performance?.drawdown_daily ?? sampledReportDrawdown(report)?.curve ?? [];
  const credibility = report.credibility;
  const directComparison = comparison?.comparison?.directComparisonAllowed
    ? comparison.comparison
    : null;
  const netPnlDelta = directComparison?.tradeDiff.netPnl?.delta ?? null;
  const maxDrawdownDelta = directComparison?.tradeDiff.maxDrawdown?.delta ?? null;
  const tradeCountDelta = directComparison?.tradeDiff.tradeCount?.delta ?? null;
  const advancedHref = strategyResearchModeHref("precise", { run: run.run_id, compare: comparison?.baselineRunId });
  const showMore = !projection || details;
  const output = showMore && <>
      {comparison && (
        <section className="chart-strategy-run-comparison" data-testid="chart-strategy-run-comparison">
          <div className="chart-strategy-run-comparison-head">
            <div>
              <strong>{t("chartTester.compare.title")}</strong>
              <span>{comparison.baselineRunId
                ? directComparison
                  ? t("chartTester.compare.compatible")
                  : t("chartTester.compare.incompatible")
                : t("chartTester.compare.noBaseline")}</span>
            </div>
            {onOpenCompare ?? onOpenAdvanced
              ? <Button size="sm" variant="ghost" onClick={onOpenCompare ?? onOpenAdvanced}>{t("chartTester.compare.full")}</Button>
              : <a className={buttonClassName({ variant: "ghost", size: "sm" })} href={advancedHref}>{t("chartTester.compare.full")}</a>}
          </div>
          {directComparison && (
            <div className="chart-strategy-run-comparison-grid">
              <ResultMetric label={t("chartTester.compare.netPnlDelta")} value={formatChartStrategyNumber(netPnlDelta)} rawValue={netPnlDelta ?? "—"} signed />
              <ResultMetric label={t("chartTester.compare.drawdownDelta")} value={maxDrawdownDelta ?? "—"} />
              <ResultMetric label={t("chartTester.compare.tradeCountDelta")} value={tradeCountDelta ?? "—"} />
              <ResultMetric
                label={t("chartTester.compare.tradeChanges")}
                value={directComparison.fingerprintDiff.available
                  ? t("chartTester.compare.addRemove", {
                    added: directComparison.fingerprintDiff.addedCount ?? 0,
                    removed: directComparison.fingerprintDiff.removedCount ?? 0,
                  })
                  : t("chartTester.compare.alignmentUnavailable")}
              />
            </div>
          )}
        </section>
      )}
      <div className="chart-strategy-result-lower" data-interactive={!!projection}>
        {!projection && <section className="chart-strategy-equity-card">
          <div>
            <strong>{t("chartTester.result.equity")}</strong>
            <span>{t("chartTester.result.equityDetail")}</span>
          </div>
          <BacktestEquityCurve data={equity} drawdown={drawdown} compact />
        </section>}
        <aside className="chart-strategy-latest-trade">
          <strong>{latest ? t("chartTester.result.latestTrade", {
            side: tradeSideLabel(latest.side),
            price: formatChartStrategyNumber(latest.exit_price ?? latest.entry_price, "price", chartStrategyPricePrecision(chart)),
          }) : t("chartTester.result.zeroTrades")}</strong>
          <span>{latest
            ? t("chartTester.result.latestTradeDetail")
            : t(report.metrics.rejected_order_count ? "chartTester.result.rejectedNoTrades" : "chartTester.result.zeroTradesDetail")}</span>
          <Button size="sm" variant="ghost" onClick={onOpenTrades} disabled={trades.length === 0}>
            {t("chartTester.result.openTrades")}
          </Button>
        </aside>
      </div>
  </>;
  const technical = showMore && <>
      <Disclosure className="chart-strategy-credibility-details" summary={t("chartTester.result.credibilityDetails")}>
        <dl>
          <div><dt>{t("chartTester.result.credibilityLevel")}</dt><dd>{credibility?.level ?? "—"}</dd></div>
          <div><dt>{t("chartTester.result.sampleRole")}</dt><dd>{credibility?.sample_role ?? report.identity?.sample_role ?? "—"}</dd></div>
          <div><dt>{t("chartTester.result.profitGuarantee")}</dt><dd>{credibility?.profit_guarantee === false ? t("chartTester.result.no") : "—"}</dd></div>
          <div><dt>{t("chartTester.result.reportHash")}</dt><dd title={result.reportHash}>{result.reportHash.slice(0, 18)}…</dd></div>
        </dl>
        {onOpenAdvanced
          ? <Button size="sm" variant="ghost" onClick={onOpenAdvanced}>{advancedLabel ?? t("chartTester.openAdvanced")}</Button>
          : <a className={buttonClassName({ variant: "ghost", size: "sm" })} href={advancedHref}>{t("chartTester.openAdvanced")}</a>}
      </Disclosure>
  </>;
  return (
    <div className="chart-strategy-result-overview" data-interactive={!!projection || navigation?.screen === "performance"} data-testid="chart-strategy-result-overview">
      {stale && (
        <InlineAlert tone="warning" title={t("chartTester.result.staleGuidanceTitle")}>{t("chartTester.result.staleGuidance")}</InlineAlert>
      )}
      {navigation?.screen === "overview" && diagnostic && <DiagnosticNotice report={diagnostic} nav={navigation} />}
      {navigation?.screen === "performance"
        ? <StrategyPerformance nav={navigation} result={shared} initial={initial} currency={currency} symbol={chart.symbol} />
        : navigation && details && diagnostic ? <BacktestDiagnostics report={diagnostic} nav={navigation} canAnalyze={!!shared}
          onLocate={stale ? undefined : onLocate} onTrades={onOpenTrades}
          adjustment={onSettings && !stale && <Button size="sm" onClick={onSettings}>{t("chartTester.tab.settings")}</Button>}
          output={output} technical={technical} environment={<p>{report.report_label}</p>} />
        : projection ? <StrategyOverview data={projection} position={position} initial={initial}
          onPerformance={navigation && shared ? () => navigation.open("performance") : undefined} />
        : <div className="chart-strategy-result-metrics">
        <ResultMetric
          label={t("chartTester.result.realizedPnl")}
          value={`${formatChartStrategyNumber(report.metrics.realized_net_pnl)} ${quote}`}
          rawValue={chartStrategyMetricValue(report.metrics.realized_net_pnl)}
          signed
          detail={report.report_label === "APPROXIMATE" ? t("chartTester.result.fidelityFast") : report.report_label}
        />
        <ResultMetric
          label={t("chartTester.result.maxDrawdown")}
          value={chartStrategyMaxDrawdown(report)}
          detail={t(chartStrategyDrawdownDetailKey(report))}
        />
        <ResultMetric
          label={t("chartTester.result.trades")}
          value={String(report.metrics.trade_count ?? trades.length)}
          detail={t("chartTester.result.fills", { count: report.metrics.fill_count ?? chart.fills.length })}
        />
        <ResultMetric
          label={t("chartTester.result.winRate")}
          value={Number(report.metrics.trade_count ?? trades.length) === 0 ? "—" : chartStrategyWinRate(report.metrics.win_rate, locale)}
          rawValue={chartStrategyMetricValue(report.metrics.win_rate)}
          detail={t("chartTester.result.runShort", { run: run.run_id.slice(-8) })}
        />
      </div>}
      {(!navigation || navigation.screen === "performance") && <ResultRejections report={report} wholeLots={result.config.market_rules === "CN_A_SHARE_V1"} />}
      <ResultSuspensions suspensions={report.data_quality?.suspensions} />
      {!projection && !details && navigation?.screen !== "performance" && <>
      {output}
      {technical}
      </>}
    </div>
  );
}

/** Where a trade was entered or left: its price, with the time below. */
export function TradeSide({ price, time, precision }: { price: string | undefined; time: string | null; precision?: number | undefined }) {
  return <span title={`${price ?? "—"} · ${time ?? "—"}`}>{formatChartStrategyNumber(price, "price", precision)}{time && <small>{time}</small>}</span>;
}

export function ChartStrategyTradeList({
  active = true,
  onReviewTrade,
  result,
  locale,
  onLocateTrade,
  onSelectExplanation,
}: {
  active?: boolean;
  onReviewTrade?(trade: StrategyTradeFocus | null): void;
  result: ChartStrategyResultBundle;
  locale: string;
  onLocateTrade(timeMs: number): void;
  onSelectExplanation?(selection: TradeExplanationSelection): void;
}) {
  const { report } = result;
  const trades = report.trades ?? [];
  const pricePrecision = chartStrategyPricePrecision(result.chart);
  const { viewportRef, window, onScroll, revealTrade } = useTradeViewport(trades.length);
  const [selectedTradeId, setSelectedTradeId] = useState<string | null>(null);
  const selectedIndex = trades.findIndex((trade, index) => (trade.trade_id ?? `trade-${index + 1}`) === selectedTradeId);
  const selectedTrade = trades[selectedIndex];
  const focus = useMemo(() => selectedTrade ? strategyTradeFocus(selectedTrade as unknown as Record<string, unknown>, selectedTradeId!) : null, [selectedTrade, selectedTradeId]);
  useEffect(() => {
    if (!active) return;
    onReviewTrade?.(focus);
    return () => onReviewTrade?.(null);
  }, [active, focus, onReviewTrade]);
  const selectTrade = (index: number, focusRow = false) => {
    const trade = trades[index];
    if (!trade) return;
    setSelectedTradeId(trade.trade_id ?? `trade-${index + 1}`);
    if (focusRow) requestAnimationFrame(() => viewportRef.current?.querySelector<HTMLElement>('[aria-selected="true"]')?.focus({ preventScroll: true }));
    const time = chartStrategyTradeFocusTimeMs(trade);
    if (!onReviewTrade && time !== null) onLocateTrade(time);
    revealTrade(index);
  };
  const visible = trades.slice(window.start, window.end);
  const controlId = useId();
  useControlCommands(() => ({ id: `host-trade-review:${controlId}`, title: "Host strategy trade review", context: () => ({ runId: result.report.runId, selectedTradeId, active }), snapshot: () => ({ count: trades.length, selectedTradeId, selectedIndex, active }), commands: [
    command("rows", "Read a bounded trade report page.", object({ offset: number(0, 1e9, true), limit: number(1, 500, true) }), ({ offset, limit }) => trades.slice(offset, offset + limit), { readOnly: true }),
    command("select", "Select a trade and navigate the chart using the existing review callback.", object({ index: number(0, 1e9, true) }), ({ index }) => { if (!trades[index]) throw new Error("TRADE_UNAVAILABLE"); selectTrade(index); }, { available: () => active }),
  ] }));
  const timeLabel = (value: string | number | undefined) => {
    const time = Number(value ?? Number.NaN);
    return Number.isFinite(time) ? dateTime(time, locale, result.run.fidelity_mode === "AGG_TRADE_EXECUTION" ? undefined : result.chart.interval) : null;
  };
  if (trades.length === 0) {
    return (
      <div className="chart-strategy-result-empty" data-testid="chart-strategy-zero-trades">
        <strong>{t("chartTester.result.zeroTrades")}</strong>
        <ResultRejections report={report} wholeLots={result.config.market_rules === "CN_A_SHARE_V1"} />
        <span>{t(report.metrics.rejected_order_count ? "chartTester.result.rejectedNoTrades" : "chartTester.result.zeroTradesDetail")}</span>
      </div>
    );
  }
  return (
    <div className="chart-strategy-trades" data-testid="chart-strategy-trades" data-trade-count={trades.length}>
      <div className="strategy-trade-navigation" aria-label={t("strategyReview.navigation")}>
        <Button size="sm" disabled={selectedIndex === 0} onClick={() => selectTrade(Math.max(0, selectedIndex - 1))}>{t("strategyReview.previous")}</Button>
        <span role="status">{selectedIndex < 0 ? t("strategyReview.select") : `${selectedIndex + 1} / ${trades.length}`}</span>
        <Button size="sm" disabled={selectedIndex === trades.length - 1} onClick={() => selectTrade(selectedIndex + 1)}>{t("strategyReview.next")}</Button>
      </div>
      <div className="chart-strategy-trade-head" aria-hidden="true">
        <span>{t("chartTester.result.trade")}</span><span>{t("chartTester.result.side")}</span>
        <span>{t("chartTester.result.entry")}</span><span>{t("chartTester.result.exit")}</span>
        <span>{t("chartTester.result.netPnl")}</span><span>{t("chartTester.result.fees")}</span>
      </div>
      <div
        ref={viewportRef}
        className="chart-strategy-trade-viewport"
        role="grid"
        aria-rowcount={trades.length}
        onScroll={onScroll}
      >
        <div className="chart-strategy-trade-spacer" style={{ height: `${window.totalHeight}px` }}>
          <div style={{ transform: `translateY(${window.offsetTop}px)` }}>
            {visible.map((trade, offset) => {
              const absoluteIndex = window.start + offset;
              const tradeId = trade.trade_id ?? `trade-${absoluteIndex + 1}`;
              return (
                <OptionButton
                  key={`${tradeId}:${absoluteIndex}`}
                  variant="row"
                  role="row"
                  aria-rowindex={absoluteIndex + 1}
                  aria-selected={selectedTradeId === tradeId}
                  onKeyDown={(event) => { if (event.key === "ArrowDown" || event.key === "ArrowUp") { event.preventDefault(); selectTrade(Math.max(0, Math.min(trades.length - 1, absoluteIndex + (event.key === "ArrowDown" ? 1 : -1))), true); } }}
                  className={selectedTradeId === tradeId ? "chart-strategy-trade-row selected" : "chart-strategy-trade-row"}
                  style={{ height: `${CHART_STRATEGY_TRADE_ROW_HEIGHT}px` }}
                  onClick={() => {
                    selectTrade(absoluteIndex);
                    const items = [
                      ...(trade.entry_explanation
                        ? [{ label: t("chartTester.explain.entry"), explanation: trade.entry_explanation }]
                        : []),
                      ...(trade.exit_explanation
                        ? [{ label: t("chartTester.explain.exit"), explanation: trade.exit_explanation }]
                        : []),
                    ];
                    if (items.length > 0) {
                      onSelectExplanation?.({
                        id: tradeId,
                        title: t("chartTester.explain.tradeTitle", { trade: tradeId }),
                        items,
                      });
                    }
                  }}
                >
                  <span>{tradeId}</span>
                  <span>{tradeSideLabel(trade.side)}</span>
                  <TradeSide price={trade.entry_price} time={timeLabel(trade.entry_time_ms)} precision={pricePrecision} />
                  <TradeSide price={trade.exit_price} time={timeLabel(trade.exit_time_ms)} precision={pricePrecision} />
                  <span title={trade.net_pnl ?? "—"} className={signedClass(trade.net_pnl ?? "")}>{formatChartStrategyNumber(trade.net_pnl)}</span>
                  <span title={trade.fees ?? "—"}>{formatChartStrategyNumber(trade.fees)}</span>
                </OptionButton>
              );
            })}
          </div>
        </div>
      </div>
    </div>
  );
}
