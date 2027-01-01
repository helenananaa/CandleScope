import type { RunResult, RunResultTrade } from "./runResult.js";
import { tradeRow, type TradeRow } from "./tradeReviewModel.js";

export const performanceSides = ["all", "LONG", "SHORT"] as const;
export type PerformanceSide = typeof performanceSides[number];

// Add the engine's canonical decimal strings before converting a display total.
// In particular, a flat sequence (0.1 + 0.2 - 0.3) must not create a new peak.
class DecimalTotal {
  private units = 0n;
  private scale = 0;
  add(value: string) {
    const [whole, fraction = ""] = value.split(".");
    if (fraction.length > this.scale) {
      this.units *= 10n ** BigInt(fraction.length - this.scale);
      this.scale = fraction.length;
    }
    this.units += BigInt(whole + fraction.padEnd(this.scale, "0"));
  }
  value() {
    const value = Number(this.units.toString() + "e-" + this.scale);
    return Number.isFinite(value) ? value : null;
  }
}

export function tradeStats(rows: readonly TradeRow[]) {
  const net = new DecimalTotal(), positive = new DecimalTotal(), negative = new DecimalTotal(), fees = new DecimalTotal();
  let complete = rows.length > 0, hasFees = complete, held: number | null = 0;
  let wins = 0, losses = 0, streak = 0, longest = 0;
  let best: TradeRow | null = null, worst: TradeRow | null = null;
  for (const row of rows) {
    const { trade, duration } = row;
    if (trade.fees == null) hasFees = false;
    else fees.add(trade.fees);
    held = duration == null || held == null ? null : held + duration;
    if (trade.net_pnl == null || row.net == null) { complete = false; continue; }
    net.add(trade.net_pnl);
    if (row.net > 0) {
      wins++;
      positive.add(trade.net_pnl);
      if (row.net > (best?.net ?? 0)) best = row;
    } else if (row.net < 0) {
      losses++;
      negative.add(trade.net_pnl);
      if (row.net < (worst?.net ?? 0)) worst = row;
    }
    streak = row.net < 0 ? streak + 1 : 0;
    longest = Math.max(longest, streak);
  }
  const count = rows.length, total = complete ? net.value() : null;
  const gain = complete ? positive.value() : null, loss = complete ? negative.value() : null;
  return { rows, count, total, gain, loss, fees: hasFees ? fees.value() : null,
    best: complete ? best : null, worst: complete ? worst : null,
    winRate: complete ? wins / count * 100 : null,
    factor: gain == null || loss == null ? null : loss < 0 ? gain / -loss : gain > 0 ? Infinity : null,
    average: total == null ? null : total / count,
    avgWin: gain != null && wins ? gain / wins : null, avgLoss: loss != null && losses ? loss / losses : null,
    longest: complete ? longest : null, duration: count && held != null ? Math.round(held / count) : null };
}

export type TradeStats = ReturnType<typeof tradeStats>;

export function compareSides(trades: readonly RunResultTrade[]) {
  // Numbering belongs to the report, streaks to the exit chronology.
  const rows = trades.map(tradeRow).sort((a, b) => a.trade.exit_time_ms - b.trade.exit_time_ms || a.number - b.number);
  return { all: tradeStats(rows), LONG: tradeStats(rows.filter(r => r.trade.side === "LONG")),
    SHORT: tradeStats(rows.filter(r => r.trade.side === "SHORT")) };
}

export interface EquitySample { time: number; value: number } // UTC milliseconds

export function accountSamples(result: Pick<RunResult, "equity">) {
  const samples: EquitySample[] = [];
  for (const p of result.equity) {
    if (p.equity != null && Number.isFinite(Number(p.equity))) samples.push({ time: p.time_ms, value: Number(p.equity) });
  }
  return samples.sort((a, b) => a.time - b.time);
}

export function monthKey(ms: number) {
  const date = new Date(ms);
  return date.getUTCFullYear() * 12 + date.getUTCMonth();
}

// Long/short breakdowns are realized-only. Do not attribute an open position's
// mark-to-market changes or its fees to a collection of already closed trades.
export function realizedSamples(account: readonly EquitySample[], stats: TradeStats, base: number | null) {
  if (stats.total == null || base == null) return [];
  const points: EquitySample[] = [];
  let start = account[0]?.time ?? Infinity;
  for (const row of stats.rows) start = Math.min(start, row.trade.entry_time_ms);
  const changes = new DecimalTotal();
  points.push({ time: start, value: base });
  for (const row of stats.rows) {
    changes.add(row.trade.net_pnl!);
    const change = changes.value();
    if (change == null) return [];
    points.push({ time: row.trade.exit_time_ms, value: base + change });
  }
  const end = account.at(-1)?.time;
  if (end != null && end > points.at(-1)!.time) points.push({ time: end, value: base + stats.total });
  return points;
}

export interface PerformanceMonth {
  key: number;
  start: number | null;
  end: number | null;
  samples: EquitySample[];
  trades: TradeRow[];
}

export function monthlyPerformance(samples: readonly EquitySample[], rows: readonly TradeRow[], initial: number | null, realized: boolean) {
  const months = new Map<number, PerformanceMonth>();
  let current: PerformanceMonth | undefined;
  for (const sample of samples) {
    const key = monthKey(sample.time);
    if (current?.key !== key) {
      const start: number | null = !current ? initial ?? sample.value
        : realized || key === current.key + 1 ? current.end : null;
      if (current && realized) {
        // A realized balance stays unchanged between exits. Account samples,
        // by contrast, cannot tell us the return for a missing month.
        for (let k = current.key + 1; k < key; k++) {
          months.set(k, { key: k, start, end: start, trades: [], samples: [] });
        }
      }
      current = { key, start, end: start, samples: [], trades: [] };
      months.set(key, current);
    }
    current.end = sample.value;
    current.samples.push(sample);
  }
  // A sampled account can have trades but no equity point in a given
  // month. Retain the drill-through without inventing that month's return.
  for (const row of rows) {
    const key = monthKey(row.trade.exit_time_ms);
    let month = months.get(key);
    if (!month) {
      month = { key, start: null, end: null, samples: [], trades: [] };
      months.set(key, month);
    }
    month.trades.push(row);
  }
  return new Map([...months].sort(([a], [b]) => a - b));
}

export function drawdownAnalysis(samples: readonly EquitySample[], rows: readonly TradeRow[], initial: number | null) {
  const series: { time: number; value: number | null }[] = [];
  let peak = initial ?? samples[0]?.value ?? 0, peakTime = samples[0]?.time ?? 0;
  let deepest: { peakTime: number; peak: number; trough: number; percent: number; recovery: number | null } | null = null;
  for (const sample of samples) {
    if (deepest && deepest.recovery == null && sample.value >= deepest.peak) deepest.recovery = sample.time;
    if (sample.value >= peak) { peak = sample.value; peakTime = sample.time; }
    const percent = peak > 0 ? (sample.value - peak) / peak * 100 : null;
    if (percent != null && percent < (deepest?.percent ?? 0)) {
      deepest = { peakTime, peak, trough: sample.time, percent, recovery: null };
    }
    series.push({ time: sample.time, value: percent });
  }
  const span = deepest;
  const end = span?.recovery ?? samples.at(-1)?.time ?? 0;
  const trades = !span ? [] : rows.filter(({ trade }) => trade.exit_time_ms >= span.peakTime && trade.exit_time_ms <= end);
  return { series, deepest, end, trades };
}

export interface ProfitBin { from: number; to: number; rows: TradeRow[] }

export function profitDistribution(stats: TradeStats) {
  if (stats.total == null) return [];
  const extent = Math.max(stats.best?.net ?? 0, -(stats.worst?.net ?? 0));
  // Zero is a separate, neutral bin. Bounds are inclusive away from zero,
  // e.g. [-2,-1), [-1,0), {0}, (0,1], (1,2].
  const step = extent ? 10 ** Math.floor(Math.log10(extent / 7)) : 1;
  const width = extent ? Math.ceil(extent / 7 / step) * step : 1;
  const edge = (n: number) => Number((width * n).toPrecision(14));
  const bins: ProfitBin[] = Array.from({ length: 15 }, (_, i) => ({
    from: edge(i < 8 ? i - 7 : i - 8), to: edge(i > 6 ? i - 7 : i - 6), rows: [],
  }));
  for (const row of stats.rows) {
    const pnl = row.net!;
    let index = 7;
    while (index < 14 && pnl > bins[index]!.to) index++;
    while (index > 0 && pnl < bins[index]!.from) index--;
    bins[index]!.rows.push(row);
  }
  return bins;
}
