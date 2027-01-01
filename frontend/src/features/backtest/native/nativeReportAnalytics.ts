import { strategyTradeFocus } from "../chart-tester/strategyTradeReview.js";
import type { NativeResult, NativeRun } from "./nativeBacktestApi.js";
import { readSma } from "./nativeQuickSettings.js";

export function reportNumber(value: unknown): number | null {
  if (typeof value !== "number" && (typeof value !== "string" || !value.trim())) return null;
  const number = Number(value);
  return Number.isFinite(number) ? number : null;
}

/** Older matched runs applied the chart's single rate only to taker fills.
 * Warn from the recorded fills, never retrofit charges into a frozen report. */
export function hasUnchargedLimits(run: NativeRun): boolean {
  const host = run.config?.host_settings;
  if (run.execution_mode !== "CANDLESCOPE" || !host || (host.maker_fee_bps ?? host.taker_fee_bps ?? 0) <= 0) return false;
  return !!run.result?.trades.some(fill => fill.reason === "LIMIT_TOUCH" && reportNumber(fill.fee) === 0
    && (reportNumber(fill.price) ?? 0) > 0 && (reportNumber(fill.qty) ?? 0) > 0);
}

// Native Pine records equity and cumulative netProfit relative to the engine's
// initial capital. Check both ends of that ledger before using the difference.
// A chart's first equity point alone can already include open P&L or fees.
export function reportInitialCapital(run: NativeRun): number | null {
  if (run.execution_mode === "CANDLESCOPE") return reportNumber(run.config?.host_settings?.initial_balance);
  const strategy = run.result?.raw_output?.strategy;
  if (strategy && typeof strategy === "object" && "equity" in strategy && Array.isArray(strategy.equity)) {
    const capital = (row: unknown) => {
      if (!row || typeof row !== "object" || !("equity" in row) || !("netProfit" in row)) return null;
      const value = reportNumber(row.equity), profit = reportNumber(row.netProfit);
      return value == null || profit == null ? null : value - profit;
    };
    const first = capital(strategy.equity[0]), last = capital(strategy.equity.at(-1));
    if (first != null && last != null && first > 0 && Number.isFinite(first)
        && Math.abs(first - last) <= first * 1e-10) return first;
  }
  return readSma(run.config?.source ?? "")?.capital ?? null;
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

type PerformanceInput = Pick<NativeResult, "equity" | "bars" | "trades" | "closed_trades"> & Partial<Pick<NativeResult, "raw_output">>;

// Native equity uses the bar open as its label. Host equity is sampled at the
// close or on individual prints. Attach each completed close to its last
// observation, without pulling prices from outside the replay window.
function reportCloses(bars: PerformanceInput["bars"], equity: PerformanceInput["equity"], external: boolean) {
  if (!equity.length) return [];
  const end = equity.at(-1)!.time;
  const ordered = bars.filter(bar => Number.isFinite(bar.time) && Number.isFinite(bar.close) && bar.time <= end)
    .sort((a, b) => a.time - b.time);
  if (!external) return ordered.filter(bar => bar.time >= equity[0]!.time);
  const closes: PerformanceInput["bars"] = [];
  let cursor = 0;
  for (const [index, bar] of ordered.entries()) {
    const next = ordered[index + 1]?.time ?? Infinity;
    while (cursor < equity.length && equity[cursor]!.time < next) cursor++;
    const point = equity[cursor - 1];
    if (point && point.time >= bar.time) closes.push({ ...bar, time: point.time });
  }
  return closes;
}

export function reportAnalytics(result: PerformanceInput, external = false, initialPeak?: number) {
  const equity = result.equity.filter(p => Number.isFinite(p.time) && Number.isFinite(p.value)).slice().sort((a, b) => a.time - b.time);
  const baseline = equity[0]?.value ?? null;
  let peak = initialPeak ?? baseline ?? 0;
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
  let closedCount = 0, wins = 0, grossProfit = 0, grossLoss = 0, missingProfit = false, holdingMs = 0;
  for (const row of external ? result.closed_trades ?? [] : result.trades) {
    const trade = strategyTradeFocus(row, "report");
    if (trade?.exitTimeMs == null) continue;
    holdingMs += trade.exitTimeMs - trade.entryTimeMs;
    closedCount++;
    const profit = reportNumber(row.profit ?? row.net_pnl);
    if (profit == null) missingProfit = true;
    else if (profit > 0) { wins++; grossProfit += profit; }
    else grossLoss -= profit;
  }
  const complete = closedCount > 0 && !missingProfit;
  const bars = reportCloses(result.bars, equity, external);
  const firstPrice = bars[0]?.close;
  const benchmark = firstPrice != null && firstPrice > 0 ? bars.map(bar => ({ time: bar.time, value: (bar.close / firstPrice - 1) * 100 })) : [];
  // Read aggregate fees only from a ledger that actually supplies them.
  const kernel = external ? result.raw_output?.kernel : null;
  const ledger = kernel && typeof kernel === "object" && "ledger" in kernel ? kernel.ledger : null;
  const fees = ledger && typeof ledger === "object" && "fee_total" in ledger ? reportNumber(ledger.fee_total) : null;
  return { equity, series, baseline, benchmark, closes: bars, closedCount, wins, fees,
    grossProfit: complete ? grossProfit : null, grossLoss: complete ? grossLoss : null,
    averageDuration: closedCount ? Math.round(holdingMs / closedCount) : null,
    equityChange: equity.length >= 2 ? equity.at(-1)!.value - equity[0]!.value : null,
    maxDrawdown: equity.length >= 2 ? maxDrawdown : null,
    maxDrawdownPercent: equity.length >= 2 && baseline != null && baseline > 0 ? maxDrawdownPercent : null,
    netProfit: complete ? grossProfit - grossLoss : null,
    winRate: complete ? wins / closedCount * 100 : null,
    profitFactor: complete && grossLoss > 0 ? grossProfit / grossLoss : complete && grossProfit > 0 ? Infinity : null };
}

// A finished report can be opened in both the dock and its history row.
// They share a single projection until the immutable result is released.
const reports = new WeakMap<NativeResult, { external: boolean; data: ReturnType<typeof reportAnalytics> }>();
export function finishedAnalytics(result: NativeResult, external: boolean) {
  const cached = reports.get(result);
  if (cached?.external === external) return cached.data;
  const data = reportAnalytics(result, external);
  reports.set(result, { external, data });
  return data;
}

export function formatReportPercent(value: number | null, locale: string): string {
  if (value == null) return "—";
  if (value !== 0 && Math.abs(value) < 0.01) return `${value < 0 ? ">−" : "<"}${(0.01).toLocaleString(locale)}%`;
  return `${value.toLocaleString(locale, { maximumFractionDigits: 2 })}%`;
}
