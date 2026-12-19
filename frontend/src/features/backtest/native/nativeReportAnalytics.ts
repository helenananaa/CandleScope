import { strategyTradeFocus } from "../chart-tester/strategyTradeReview.js";
import type { NativeResult } from "./nativeBacktestApi.js";

export function reportNumber(value: unknown): number | null {
  if (value == null || value === "" || typeof value === "boolean") return null;
  const number = Number(value);
  return Number.isFinite(number) ? number : null;
}

export function reportTrade(row: Record<string, unknown>, orders: Record<string, unknown>[] = []) {
  const focus = strategyTradeFocus(row, "report");
  const profit = reportNumber(row.profit ?? row.net_pnl);
  // Match actual engine entry orders, never infer direction from an order ID
  // such as "L", price movement or profit sign. Ambiguity remains unavailable.
  const entries = orders.filter(order => row.id != null && order.id === row.id
    && reportNumber(order.time) === reportNumber(row.entryTime)
    && reportNumber(order.price) === reportNumber(row.entryPrice)
    && reportNumber(order.qty) === reportNumber(row.qty)
    && ["strategy.long", "strategy.short"].includes(String(order.direction)));
  const entry = entries.length === 1 ? entries[0] : undefined;
  const direction = String(row.direction ?? row.side ?? entry?.direction ?? "").toLowerCase();
  const side = ["long", "buy", "strategy.long"].includes(direction) ? "long"
    : ["short", "sell", "strategy.short"].includes(direction) ? "short" : null;
  const quantity = reportNumber(row.qty ?? row.quantity);
  const engineReturn = reportNumber(row.profit_percent ?? row.return_percent);
  const price = reportNumber(row.entryPrice);
  const notionalReturn = entry && profit != null && price != null && price > 0 && quantity != null && quantity !== 0
    ? profit / (price * Math.abs(quantity)) * 100 : null;
  return { focus, profit, side, quantity, derivedReturn: engineReturn == null && notionalReturn != null,
    duration: focus?.exitTimeMs != null ? focus.exitTimeMs - focus.entryTimeMs : null,
    returnPercent: engineReturn ?? notionalReturn };
}

export function reportAnalytics(result: NativeResult, external = false) {
  const equity = result.equity.filter(p => Number.isFinite(p.time) && Number.isFinite(p.value)).slice().sort((a, b) => a.time - b.time);
  const baseline = equity[0]?.value ?? null;
  let peak = baseline ?? 0;
  let maxDrawdown = 0;
  let maxDrawdownPercent = 0;
  const series = equity.map(point => {
    peak = Math.max(peak, point.value);
    const drawdown = peak - point.value;
    const drawdownPercent = peak > 0 ? drawdown / peak * 100 : null;
    maxDrawdown = Math.max(maxDrawdown, drawdown);
    maxDrawdownPercent = Math.max(maxDrawdownPercent, drawdownPercent ?? 0);
    return { ...point, returnPercent: baseline != null && baseline > 0 ? (point.value / baseline - 1) * 100 : null, drawdownPercent };
  });
  // Only the detailed trade table needs order matching for direction and return.
  let closedCount = 0, wins = 0, grossProfit = 0, grossLoss = 0, missingProfit = false;
  for (const row of external ? result.closed_trades ?? [] : result.trades) {
    if (strategyTradeFocus(row, "report")?.exitTimeMs == null) continue;
    closedCount++;
    const profit = reportNumber(row.profit ?? row.net_pnl);
    if (profit == null) missingProfit = true;
    else if (profit > 0) { wins++; grossProfit += profit; }
    else grossLoss -= profit;
  }
  const complete = closedCount > 0 && !missingProfit;
  const bars = result.bars.filter(bar => Number.isFinite(bar.time) && Number.isFinite(bar.close) && bar.time >= (equity[0]?.time ?? Infinity) && bar.time <= (equity.at(-1)?.time ?? -Infinity)).slice().sort((a, b) => a.time - b.time);
  const firstPrice = bars[0]?.close;
  const benchmark = firstPrice != null && firstPrice > 0 ? bars.map(bar => ({ time: bar.time, value: (bar.close / firstPrice - 1) * 100 })) : [];
  return { equity, series, baseline, benchmark, closedCount, wins,
    equityChange: equity.length >= 2 ? equity.at(-1)!.value - equity[0]!.value : null,
    maxDrawdown: equity.length >= 2 ? maxDrawdown : null,
    maxDrawdownPercent: equity.length >= 2 && baseline != null && baseline > 0 ? maxDrawdownPercent : null,
    netProfit: complete ? grossProfit - grossLoss : null,
    winRate: complete ? wins / closedCount * 100 : null,
    profitFactor: complete && grossLoss > 0 ? grossProfit / grossLoss : complete && grossProfit > 0 ? Infinity : null };
}

export function formatReportPercent(value: number | null, locale: string): string {
  if (value == null) return "—";
  if (value !== 0 && Math.abs(value) < 0.01) return `${value < 0 ? ">−" : "<"}${(0.01).toLocaleString(locale)}%`;
  return `${value.toLocaleString(locale, { maximumFractionDigits: 2 })}%`;
}
