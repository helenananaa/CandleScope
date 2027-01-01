import { reportAnalytics, reportNumber } from "../native/nativeReportAnalytics.js";
import type { ChartStrategyResultBundle } from "./chartStrategyResultCache.js";
import { chartStrategyMaxDrawdownRatio, chartStrategyMetricValue } from "./chartStrategyResultModel.js";

// Market bars use seconds, while report and account events use milliseconds.
// Keep host metrics authoritative, including explicitly unavailable ratios.
export function hostOverview(report: ChartStrategyResultBundle["report"], chart: ChartStrategyResultBundle["chart"]) {
  const samples = report.equity_curve?.length ? report.equity_curve : chart.equity_curve.length ? chart.equity_curve : report.performance?.equity_daily;
  if (!samples?.length) return null;
  const equity = samples.flatMap(p => {
    const ms = reportNumber(p.event_time_ms), value = reportNumber(p.equity);
    return ms == null || value == null ? [] : [{ time: ms / 1000, value }];
  });
  if (!equity.length) return null;
  const initial = reportNumber(report.account?.initial_balance);
  const data = reportAnalytics({ equity, bars: chart.bars, trades: report.trades ?? [] }, false,
    initial != null && initial > 0 ? initial : undefined);
  const maxDrawdown = chartStrategyMaxDrawdownRatio(report);
  const trades = report.metrics.trade_count;
  const rate = chartStrategyMetricValue(report.metrics.win_rate);
  const ratio = rate.endsWith("%") ? Number(rate.slice(0, -1)) / 100 : Number(rate);
  const factor = report.performance?.trading?.profit_factor;
  const complete = data.closedCount === trades;
  return {
    ...data, closedCount: trades, wins: report.metrics.winning_trade_count,
    maxDrawdownPercent: maxDrawdown == null ? null : maxDrawdown * 100,
    winRate: trades > 0 && ratio >= 0 && ratio <= 1 ? ratio * 100 : null,
    netProfit: reportNumber(chartStrategyMetricValue(report.metrics.realized_net_pnl)),
    grossProfit: complete ? data.grossProfit : null,
    grossLoss: complete ? data.grossLoss : null,
    averageDuration: complete ? data.averageDuration : null,
    profitFactor: factor === undefined ? (complete ? data.profitFactor : null) : reportNumber(chartStrategyMetricValue(factor)),
    fees: reportNumber(chartStrategyMetricValue(report.performance?.execution?.fees)),
  };
}
