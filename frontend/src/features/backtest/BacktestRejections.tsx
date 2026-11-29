import { t } from "../../i18n/index.js";
import type { BacktestReport } from "./backtestTypes.js";

export default function BacktestRejections({ report, wholeLots = false }: {
  report: BacktestReport;
  /** The run used A-share market rules, so quantity-step refusals are orders that were not whole lots. */
  wholeLots?: boolean;
}) {
  const count = report.metrics.rejected_order_count;
  if (!count) return null;
  const reasons = report.rejected_orders ?? [];
  const cash = reasons.filter((row) => row.reason === "SPOT_INSUFFICIENT_CASH").length;
  const base = reasons.filter((row) => row.reason === "SPOT_INSUFFICIENT_BASE").length;
  // Orders that are not whole lots (A-share runs, ADR-DATA-002 D2h).
  const lots = wholeLots
    ? reasons.filter((row) => row.reason === "QTY_STEP_MISMATCH" || row.reason_code === "QTY_STEP_MISMATCH").length
    : 0;
  return <p role="status" data-testid="chart-strategy-rejections">{t("chartTester.result.rejections", {
    count, cash, base, other: Math.max(0, count - cash - base),
  })}{lots > 0 && ` ${t("chartTester.result.lotRejections", { lots })}`}</p>;
}
