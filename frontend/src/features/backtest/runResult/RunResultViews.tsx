/**
 * Result views shared by every run family (ADR-BACKTEST-015 §4, step P1c).
 *
 * They read only `candlescope.run-result/1`, so a host run, a native Pine run and a
 * CandleScope-matched Pine run show the same summary and the same trade list. The
 * markup and classes are the chart tester's, so the dock keeps one visual language.
 * Values are shown as the run reports them; nothing here recomputes money.
 */
import { t } from "../../../i18n/index.js";
import { ResultMetric } from "../chart-tester/ChartStrategyResultViews.js";
import { chartStrategyWinRate, formatChartStrategyNumber } from "../chart-tester/chartStrategyResultModel.js";
import { runResultWinRate } from "./runResultViewModel.js";
export { RunResultTradeList } from "./RunResultTradeList.js";
import type { RunResult } from "./runResult.js";

/** `pricePrecision` is the chart's price precision, when the run's bars are known. */
export function RunResultSummary({ result, locale, pricePrecision }: { result: RunResult; locale: string; pricePrecision?: number | undefined }) {
  const { summary, open_position: position } = result;
  const winRate = runResultWinRate(result);
  return (
    <div className="chart-strategy-result-metrics" data-testid="run-result-summary" data-authority={result.authority}>
      <ResultMetric label={t("chartTester.result.netPnl")} value={formatChartStrategyNumber(summary.net_profit ?? "—")}
        rawValue={summary.net_profit ?? "—"} signed />
      <ResultMetric label={t("report.equity")} value={formatChartStrategyNumber(summary.final_equity ?? "—")}
        rawValue={summary.final_equity ?? "—"}
        detail={t(result.authority === "SCRIPT" ? "native.equity" : "native.external.equity")} />
      <ResultMetric label={t("chartTester.result.trades")} value={String(summary.trade_count)}
        detail={t("chartTester.result.fills", { count: summary.fill_count })} />
      <ResultMetric label={t("chartTester.result.winRate")}
        value={winRate === null ? "—" : chartStrategyWinRate(winRate, locale)} rawValue={winRate === null ? "—" : String(winRate)} />
      {position && (
        <ResultMetric label={t("replay.shell.position")}
          value={`${t(position.side === "LONG" ? "report.long" : "report.short")} ${position.qty}`}
          rawValue={position.qty} detail={position.avg_price ? `@ ${formatChartStrategyNumber(position.avg_price, "price", pricePrecision)}` : ""}
          detailTitle={position.avg_price ? `@ ${position.avg_price}` : ""} />
      )}
    </div>
  );
}
