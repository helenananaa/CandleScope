import { t } from "../../i18n/index.js";
import type { BacktestReport } from "./backtestTypes.js";

// Off the board's lots or minimum, or sized below one lot.
const LOT_REASONS: ReadonlySet<string> = new Set(["QTY_STEP_MISMATCH", "MIN_QTY", "SIZING_BELOW_QUANTITY_STEP"]);

export default function BacktestRejections({ report, wholeLots = false }: {
  report: BacktestReport;
  /** The run used A-share market rules, so quantity refusals are orders off the board's lots or minimum. */
  wholeLots?: boolean;
}) {
  const count = report.metrics.rejected_order_count;
  if (!count) return null;
  const reasons = report.rejected_orders ?? [];
  const cash = reasons.filter((row) => row.reason === "SPOT_INSUFFICIENT_CASH").length;
  const base = reasons.filter((row) => row.reason === "SPOT_INSUFFICIENT_BASE").length;
  // Orders off the board's lots or minimum (A-share runs, ADR-DATA-002 D2h).
  const lots = wholeLots
    ? reasons.filter((row) => LOT_REASONS.has(String(row.reason)) || LOT_REASONS.has(String(row.reason_code))).length
    : 0;
  return <p className="chart-strategy-rejections" role="status" data-testid="chart-strategy-rejections">{t("chartTester.result.rejections", {
    count, cash, base, other: Math.max(0, count - cash - base),
  })}{lots > 0 && ` ${t("chartTester.result.lotRejections", { lots })}`}</p>;
}
