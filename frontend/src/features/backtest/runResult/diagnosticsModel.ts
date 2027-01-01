import type { ChartStrategyResultBundle } from "../chart-tester/chartStrategyResultCache.js";
import type { NativeCommission, NativeRun } from "../native/nativeBacktestApi.js";
import { readSma } from "../native/nativeQuickSettings.js";
import { hasUnchargedLimits, reportInitialCapital } from "../native/nativeReportAnalytics.js";
import type { RunResult } from "./runResult.js";

export type Rejection = {
  time: number | null;
  anchor: number | null;
  side: string;
  reason: string;
  quantity: string;
  count: number;
};

export type DiagnosticCase = {
  name: string;
  status: string;
  executed?: boolean;
  metrics?: Record<string, unknown>;
};

function record(raw: unknown): Record<string, unknown> {
  return raw && typeof raw === "object" ? raw as Record<string, unknown> : {};
}

function value(raw: unknown): number | null {
  if (typeof raw !== "number" && (typeof raw !== "string" || !raw.trim())) return null;
  return Number.isFinite(Number(raw)) ? Number(raw) : null;
}
function millis(raw: unknown) {
  const n = value(raw);
  return n != null && Number.isSafeInteger(n) && Math.abs(n) <= 8640000000000000 ? n : null;
}

export function refusalKind(reason: string) {
  if (["SPOT_INSUFFICIENT_CASH", "E_STRATEGY_MARGIN", "INSUFFICIENT_MARGIN"].includes(reason)) return "cash";
  if (reason === "SPOT_INSUFFICIENT_BASE") return "balance";
  if (["QTY_STEP_MISMATCH", "MIN_QTY", "SIZING_BELOW_QUANTITY_STEP"].includes(reason)) return "lot";
  return "other";
}

// A rejection sequence is an event reference, never a chart bar index.
// Prefer a directly recorded timestamp. For sampled reports use the canonical
// rejection only if it belongs to the same fixed run and the row still matches.
function rejectionRows(raw: readonly unknown[], samples: unknown, shared?: RunResult) {
  const times = new Map<number, number>();
  if (raw.length && Array.isArray(samples)) {
    for (const point of samples) {
      const p = record(point), sequence = value(p.sequence), time = millis(p.event_time_ms);
      if (sequence != null && time != null) times.set(sequence, time);
    }
  }
  const projected = shared?.clock_policy === "FIXED" && shared.rejections?.length === raw.length ? shared.rejections : null;
  const grouped = new Map<string, Rejection>();
  const rows: Rejection[] = [];
  for (const [index, rawRow] of raw.entries()) {
    const item = record(rawRow), intent = record(item.intent);
    const reason = String(item.reason_code || item.reason || item.code || "");
    const match = projected?.[index];
    const eventTime = millis(item.event_time_ms);
    const aligned = match && match.reason === item.reason && (eventTime == null || match.time_ms === eventTime) ? match : null;
    const sequence = value(item.sequence);
    const time = eventTime ?? millis(aligned?.time_ms) ?? (sequence == null ? null : times.get(sequence) ?? null);
    const side = String(item.side ?? intent.side ?? aligned?.side ?? "").toUpperCase();
    const quantity = String(item.qty ?? intent.qty ?? "");
    const row = { time, anchor: millis(aligned?.bar_time_ms) ?? time, reason, side, quantity, count: 1 };
    if (time == null && row.anchor == null) {
      const key = JSON.stringify([side, quantity, reason]);
      const existing = grouped.get(key);
      if (existing) { existing.count++; continue; }
      grouped.set(key, row);
    }
    rows.push(row);
  }
  return rows.sort((a, b) => (b.time ?? -Infinity) - (a.time ?? -Infinity));
}

export interface DiagnosticReport {
  id: string;
  symbol: string;
  interval: string;
  start: number | null;
  end: number | null;
  bars: number;
  truncated?: boolean;
  initial: number | null;
  feeBps: number | null;
  makerBps: number | null;
  unchargedLimits?: boolean;
  slippage: number | null;
  fees: number | string | null;
  commission?: Pick<NativeCommission, "basis" | "rate" | "closed_total">;
  fills: number;
  closed: number;
  rejected: number;
  refusals: Rejection[];
  messages: number;
  cases: readonly DiagnosticCase[];
  engine: "native" | "external" | "host";
  fillModel: string;
  suspended: number;
}

export function nativeDiagnostics(run: NativeRun): DiagnosticReport | null {
  const result = run.result;
  if (!result) return null;
  const external = run.execution_mode === "CANDLESCOPE";
  const host = run.config?.host_settings;
  const sma = !external && readSma(run.config?.source ?? "");
  const fees = run.commission;
  const percent = fees?.basis === "strategy.commission.percent" || fees?.basis === "pine-zero" ? value(fees.rate) : null;
  const diagnostics = result.diagnostics ?? [];
  const orders = external ? diagnostics : diagnostics.filter(item => record(item).code === "E_STRATEGY_MARGIN");
  const kernel = record(result.raw_output?.kernel), matrix = result.cost_sensitivity;
  return {
    id: run.run_id, symbol: run.config?.context?.symbol ?? "—", interval: run.config?.interval ?? "",
    start: run.config?.start_time_ms ?? (result.bars.length ? result.bars[0]!.time * 1000 : null),
    end: run.config?.end_time_ms ?? (result.bars.length ? result.bars.at(-1)!.time * 1000 : null),
    bars: result.bars.length, initial: reportInitialCapital(run),
    feeBps: external ? value(host?.taker_fee_bps) : percent != null ? percent * 100 : sma ? sma.fee * 100 : null,
    makerBps: external ? value(record(host).maker_fee_bps) : null,
    ...(hasUnchargedLimits(run) && { unchargedLimits: true }),
    slippage: external ? value(host?.slippage_bps) : null,
    fees: fees?.total ?? (external ? value(record(kernel.ledger).fee_total) : null),
    ...(fees && { commission: { basis: fees.basis, rate: fees.rate, closed_total: fees.closed_total } }),
    fills: external ? result.trades.length : result.orders.length + (fees?.additional_fills?.length ?? 0),
    closed: external ? result.closed_trades?.length ?? 0 : result.trades.length,
    rejected: orders.length, refusals: rejectionRows(orders,
      (result.fidelity ?? run.config?.execution_fidelity) === "BAR_APPROX" ? kernel.equity_curve : undefined),
    messages: diagnostics.length - orders.length,
    cases: matrix?.status === "COMPLETED" && matrix.baseline_reexecution_verified && Array.isArray(matrix.scenarios)
      ? matrix.scenarios.filter(s => s.executed) : [],
    engine: external ? "external" : "native", fillModel: result.fill_model, suspended: run.suspensions?.length ?? 0,
  };
}

export function hostDiagnostics({ run, report, chart, config }: ChartStrategyResultBundle, shared?: RunResult): DiagnosticReport {
  const raw = report.rejected_orders ?? [];
  return { id: run.run_id, symbol: chart.symbol, interval: chart.interval, start: config.start_time_ms, end: config.end_time_ms,
    bars: chart.bars.length, truncated: !!chart.truncated, initial: value(report.account?.initial_balance), feeBps: value(config.taker_fee_bps),
    makerBps: value(config.maker_fee_bps), slippage: value(config.slippage_bps),
    fees: value(report.ledger?.fee_total), fills: report.metrics.fill_count, closed: report.metrics.trade_count,
    rejected: Math.max(report.metrics.rejected_order_count ?? 0, raw.length),
    refusals: rejectionRows(raw, run.fidelity_mode === "BAR_APPROX" ? report.equity_curve : undefined, shared), messages: 0,
    cases: report.cost_sensitivity?.scenarios ?? [], engine: "host", fillModel: run.fidelity_mode,
    suspended: Array.isArray(report.data_quality?.suspensions) ? report.data_quality.suspensions.length : 0 };
}

export function diagnosticFlags(report: DiagnosticReport) {
  return {
    bars: !report.bars || report.suspended > 0,
    execution: report.messages > 0,
    orders: report.rejected > 0 || (!report.fills && !report.closed),
    fees: !!report.unchargedLimits || (report.feeBps === 0 && !report.makerBps && !value(report.fees)
      && (report.engine !== "host" || report.makerBps === 0)),
    slippage: report.slippage === 0,
  };
}
