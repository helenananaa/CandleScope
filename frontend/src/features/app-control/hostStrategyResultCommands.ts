import type { MetricValue } from "../backtest/backtestTypes.js";
import type { ChartStrategyResultBundle } from "../backtest/chart-tester/chartStrategyResultCache.js";
import { chartStrategyMaxDrawdownRatio } from "../backtest/chart-tester/chartStrategyResultModel.js";
import { command, type ControlCommandGroup } from "./commandRegistry.js";
import { choice, number, object, optional } from "./commandSchema.js";

export const HOST_STRATEGY_RESULT_TABS = ["overview", "trades", "details"] as const;
export type HostStrategyResultTab = typeof HOST_STRATEGY_RESULT_TABS[number];
const REPORT_SECTIONS = ["trades", "fills", "orders", "rejectedOrders", "equity"] as const;
type ReportSection = typeof REPORT_SECTIONS[number];

/** What the research page's result panel shows, and its own tab action. */
export interface HostStrategyResultRuntime {
  scope: string;
  result: ChartStrategyResultBundle | null;
  runStatus: string;
  error: string | null;
  stale: boolean;
  staleReasons: readonly string[];
  tab: HostStrategyResultTab;
  /** The tabs the panel offers now; details needs the run manager. */
  tabs: readonly HostStrategyResultTab[];
  selectTab(tab: HostStrategyResultTab): void;
}

function metric(value: MetricValue | undefined): MetricValue | null {
  return value && typeof value === "object" ? { value: value.value ?? null, reason: value.reason ?? null } : null;
}

/**
 * The overview's figures as the report states them. Ratios stay ratios (0.042 is 4.2%) and amounts
 * stay decimal strings in `quoteAsset`; a missing figure is null, or keeps the report's reason.
 */
export function hostStrategyResultSummary(result: ChartStrategyResultBundle) {
  const { run, report, chart } = result;
  const performance = report.performance;
  const quote = report.data_quality?.quote_asset;
  const risk = performance?.risk ?? {};
  const reportedDrawdown = risk.max_drawdown ?? risk.max_drawdown_percent ?? risk.maximum_drawdown;
  const maxDrawdown = chartStrategyMaxDrawdownRatio(report);
  return {
    runId: run.run_id,
    state: run.state,
    fidelityMode: run.fidelity_mode,
    reportLabel: report.report_label,
    reportHash: result.reportHash,
    quoteAsset: typeof quote === "string" && /^[A-Z0-9][A-Z0-9._-]{0,31}$/.test(quote) ? quote : null,
    totalReturn: metric(performance?.returns.total_return),
    netPnl: metric(performance?.returns.net_pnl),
    realizedNetPnl: report.metrics.realized_net_pnl ?? null,
    maxDrawdown: { value: maxDrawdown === null ? null : String(maxDrawdown),
      reason: maxDrawdown === null ? reportedDrawdown?.reason ?? "UNAVAILABLE" : null },
    tradeCount: report.metrics.trade_count ?? report.trades.length,
    winningTradeCount: report.metrics.winning_trade_count ?? null,
    winRate: report.metrics.win_rate ?? null,
    profitFactor: metric(performance?.trading.profit_factor),
    fees: metric(performance?.execution.fees),
    fillCount: report.metrics.fill_count ?? chart.fills.length,
    rejectedOrderCount: report.metrics.rejected_order_count ?? 0,
    ambiguityCount: report.metrics.ambiguity_count ?? 0,
    credibility: report.credibility?.level ?? null,
  };
}

function sectionRows(result: ChartStrategyResultBundle, section: ReportSection): readonly unknown[] {
  const { report, chart } = result;
  switch (section) {
    case "trades": return report.trades;
    case "fills": return report.fills;
    case "orders": return report.orders ?? [];
    case "rejectedOrders": return report.rejected_orders ?? [];
    // The equity the overview draws.
    case "equity": return report.performance?.equity_daily ?? chart.equity_curve;
  }
}

/**
 * The research page's result panel: the run summary in the snapshot, the result tabs, and bounded report
 * pages. Every command reads the shown result or calls the panel's own tab action; none runs, saves or
 * changes a strategy.
 */
export function hostStrategyResultCommands(runtime: HostStrategyResultRuntime): ControlCommandGroup {
  const shown = () => runtime.error === null ? runtime.result : null;
  return {
    id: `host-strategy-result:${runtime.scope}`,
    title: "Host strategy run result",
    context: () => ({ runId: runtime.result?.run.run_id ?? null, reportHash: runtime.result?.reportHash ?? null,
      runStatus: runtime.runStatus, stale: runtime.stale, failed: runtime.error !== null }),
    snapshot: () => {
      const result = shown();
      return { runStatus: runtime.runStatus, error: runtime.error, stale: runtime.stale, staleReasons: runtime.staleReasons,
        tab: result ? runtime.tab : null, tabs: result ? runtime.tabs : [], summary: result ? hostStrategyResultSummary(result) : null };
    },
    commands: [
      // Only the tabs the panel offers validate, so an absent details tab is refused before anything runs.
      command("tab", "Select a result tab the panel offers (overview, trades, details). Trades mounts host-trade-review; rediscover after selecting it.",
        object({ tab: choice(runtime.tabs) }), ({ tab }) => runtime.selectTab(tab), { available: () => shown() !== null }),
      command("report", "Read a bounded page of the shown run's report section; runId, stale and the report hash come with it.",
        object({ section: choice(REPORT_SECTIONS), offset: optional(number(0, 1e9, true)), limit: optional(number(1, 500, true)) }),
        ({ section, offset = 0, limit = 100 }) => {
          const result = shown();
          if (!result) throw new Error("RESULT_UNAVAILABLE");
          const rows = sectionRows(result, section);
          return { runId: result.run.run_id, stale: runtime.stale, reportHash: result.reportHash, total: rows.length, items: rows.slice(offset, offset + limit) };
        }, { readOnly: true, available: () => shown() !== null }),
    ],
  };
}
