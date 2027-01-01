import { record } from "./extensionValidation.js";
import type { StudyBar } from "../indicators/studyCalculation.js";
import type { IndicatorValuePoint } from "../indicators/indicatorTypes.js";
import type { Observation } from "./extensionCatalog.js";

const operations = ["mean", "sum", "minimum", "maximum", "change", "deviation", "upperBand", "lowerBand"] as const;
export type WindowPlan = { version: 1; operation: typeof operations[number]; length: number };
export type CandleInput = { type: "candles"; field: "open" | "high" | "low" | "close" | "volume"; window: WindowPlan };

export function validWindow(plan: unknown): plan is WindowPlan {
  return record(plan) && Object.keys(plan).length === 3 && plan.version === 1 &&
    operations.some(op => op === plan.operation) && typeof plan.length === "number" &&
    Number.isInteger(plan.length) && plan.length > 0 && plan.length <= 256;
}

const numeric = (value: unknown): value is number => typeof value === "number" && Math.abs(value) <= Number.MAX_SAFE_INTEGER;

export function evaluateWindow(plan: WindowPlan, samples: readonly (number | null)[]): number | null {
  if (samples.length !== plan.length || !samples.every(numeric)) return null;
  const op = plan.operation;
  if (op === "minimum") return Math.min(...samples);
  if (op === "maximum") return Math.max(...samples);
  let sum = 0, correction = 0;
  for (const n of samples) {
    const next = sum + n;
    correction += Math.abs(sum) >= Math.abs(n) ? (sum - next) + n : (n - next) + sum;
    sum = next;
  }
  sum += correction;
  const mean = sum / samples.length;
  let value: number;
  if (op === "mean") value = mean;
  else if (op === "sum") value = sum;
  else if (op === "change") value = samples[samples.length - 1]! - samples[0]!;
  else {
    let variance = 0;
    for (const n of samples) {
      const delta = n - mean;
      variance += delta * delta;
    }
    const sigma = Math.sqrt(variance / samples.length);
    value = op === "deviation" ? sigma : mean + (op === "upperBand" ? 2 : -2) * sigma;
  }
  return numeric(value) ? value : null;
}

type Prefix = { times: number[]; samples: (number | null)[]; points: IndicatorValuePoint[] };

/** The cache contains only the currently visible prefix. Discard the suffix on rewind or correction. */
export function candleWindows() {
  const cache = new WeakMap<CandleInput, Prefix>();
  return (spec: CandleInput, rows: readonly StudyBar[], throughMs = Infinity) => {
    const previous = cache.get(spec);
    const samples: (number | null)[] = [], times: number[] = [];
    let first = 0;
    for (const row of rows) {
      if (row.time * 1000 > throughMs) break;
      const value = row.closed && !row.missingFields?.includes(spec.field) &&
        !row.missingFields?.includes("closed") && numeric(row[spec.field]) ? row[spec.field] : null;
      if (previous && first === times.length && previous.times[first] === row.time && previous.samples[first] === value)
        first++;
      times.push(row.time);
      samples.push(value);
    }
    const points = first && previous ? previous.points.filter(p => p.time <= times[first - 1]!) : [];
    for (let i = Math.max(first, spec.window.length - 1); i < samples.length; i++) {
      const value = evaluateWindow(spec.window, samples.slice(i + 1 - spec.window.length, i + 1));
      if (value !== null) points.push({ time: times[i]!, value });
    }
    cache.set(spec, { times, samples, points });
    return points;
  };
}

export function releasedWindow(plan: WindowPlan, field: string, observations: Observation[]) {
  const tail = new Map<number, Observation>();
  const changes: Observation[] = [];
  for (const row of observations) {
    const earlier = tail.get(row.eventTimeMs);
    if (earlier && earlier.revision >= row.revision) continue;
    tail.set(row.eventTimeMs, row);
    const times = [...tail.keys()].sort((a, b) => a - b);
    if (times.length > plan.length) {
      const oldest = times.shift()!;
      tail.delete(oldest);
      if (oldest === row.eventTimeMs) continue;
    }
    const latest = tail.get(times[times.length - 1]!)!;
    const value = evaluateWindow(plan, times.map(t => tail.get(t)!.values[field] ?? null));
    changes.push({ ...latest, availableAtMs: row.availableAtMs, values: { [field]: value } });
  }
  return changes;
}
