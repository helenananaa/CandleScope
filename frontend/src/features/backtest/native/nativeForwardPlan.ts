import type { StrategyExecutionOverrides } from "../../../shared/strategyRunSettings.js";
import { decimalText, percentToBps } from "../conditions/costUnits.js";
import type { NativeRun } from "./nativeBacktestApi.js";
import type { NativeHostSettings } from "./nativeExecutionSettings.js";
import { readSma, smaSource } from "./nativeQuickSettings.js";
import { reportInitialCapital } from "./nativeReportAnalytics.js";

/** Only the exact built-in template has a safe host-execution equivalent.
 * Check and run this copy, keeping the editable script and its report intact.
 * A supported native script cannot charge its own fees or slippage on the host. */
export function nativeForwardPlan(source: string, host: NativeHostSettings | null, run?: NativeRun | null) {
  const sma = readSma(source);
  const matchingReport = run?.execution_mode === "NATIVE" && run.config?.source === source ? run : null;
  const capital = host?.initial_balance ?? sma?.capital ?? (matchingReport && reportInitialCapital(matchingReport));
  const execution: StrategyExecutionOverrides = {
    initialBalance: capital == null ? "" : decimalText(capital),
    feeBps: host ? decimalText(host.taker_fee_bps) : percentToBps(sma?.fee ?? 0),
    slippageBps: decimalText(host?.slippage_bps ?? 0),
    // Pine sizes orders in the script. Its forward account uses 1x leverage.
    equityPercent: "10", leverage: "1",
  };
  return {
    source: sma?.fee ? smaSource({ ...sma, fee: 0 }) : source,
    execution,
  };
}
