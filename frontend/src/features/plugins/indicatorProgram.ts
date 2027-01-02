import { formula, isProgram, type CandleField, type Program, type Opcode } from "./publicProtocol.js";
import type { StudyBar } from "../indicators/studyCalculation.js";
import type { IndicatorValuePoint } from "../indicators/indicatorTypes.js";

export function validProgram(plan: unknown, candles: boolean): plan is Program {
  if (!isProgram(plan) || plan.warmup > plan.length || (!candles && plan.anchorMs !== undefined)) return false;
  if (plan.anchorMs === undefined && plan.length * plan.steps.length >
    (candles ? formula.windowWork : formula.publishedWork)) return false;
  let delay = 0;
  for (const [i, step] of plan.steps.entries()) {
    const { op, args = [] } = step;
    const arity = formula.arity[op];
    if (args.length !== arity || (step.args !== undefined) !== !!arity ||
        (step.value !== undefined) !== (op === "constant") ||
        (step.field !== undefined) !== (op === "field") ||
        (step.period !== undefined) !== (op === "lag")) return false;
    if (op === "field" && !candles) return false;
    if (op === "lag" && (step.period! >= plan.length || (delay += step.period!) > formula.delaySlots)) return false;
    if (op === "prior" && (args[0]! >= plan.steps.length || plan.length < 2)) return false;
    if (args.slice(op === "prior" ? 1 : 0).some(k => k >= i)) return false;
  }
  const used = new Set([plan.steps.length - 1]);
  for (const i of used) for (const k of plan.steps[i]!.args ?? []) used.add(k);
  return used.size === plan.steps.length && plan.steps.some(s => s.op === "sample");
}

type Value = number | null;
type Sample = number[] | null;
const safe = (v: unknown): v is number => typeof v === "number" && Math.abs(v) <= Number.MAX_SAFE_INTEGER;

function binary(op: Opcode, a: number, b: number) {
  switch (op) {
    case "add": return a + b;
    case "subtract": return a - b;
    case "multiply": return a * b;
    case "divide": return b ? a / b : null;
    case "minimum": return Math.min(a, b);
    case "maximum": return Math.max(a, b);
    case "greater": return Number(a > b);
    case "less": return Number(a < b);
    case "equal": return Number(a === b);
    default: return null;
  }
}

export class Registers {
  readonly fields: CandleField[];
  readonly plan: Program;
  private readonly indexes: number[];
  private previous: Value[] = [];
  private count = 0;
  private readonly delays: Value[][];
  constructor(plan: Program, field: CandleField) {
    this.plan = plan;
    this.fields = [...new Set([field, ...plan.steps.flatMap(s => s.field ? [s.field] : [])])];
    this.indexes = plan.steps.map(s => this.fields.indexOf(s.field ?? field));
    this.delays = plan.steps.map(() => []);
  }
  reset() {
    this.count = 0;
    this.previous = [];
    for (const q of this.delays) q.length = 0;
  }
  push(input: Sample): Value {
    if (!input) {
      this.reset();
      return null;
    }
    const row: Value[] = [];
    for (const [i, step] of this.plan.steps.entries()) {
      const { op, args = [] } = step;
      const a = row[args[0]!] ?? null;
      const b = row[args[1]!] ?? null;
      let v: Value;
      if (op === "sample" || op === "field") v = input[this.indexes[i]!]!;
      else if (op === "constant") v = step.value!;
      else if (op === "prior") v = this.count ? this.previous[args[0]!]! : b;
      else if (op === "lag") {
        const q = this.delays[i]!;
        v = q.length === step.period ? q.shift()! : null;
        q.push(a);
      } else if (a === null) v = null;
      else if (op === "select") v = a ? b : row[args[2]!]!;
      else if (op === "abs") v = Math.abs(a);
      else if (op === "sqrt") v = Math.sqrt(a);
      else if (op === "negate") v = -a;
      else v = b === null ? null : binary(op, a, b);
      row.push(safe(v) ? v : null);
    }
    this.previous = row;
    this.count++;
    return this.count >= this.plan.warmup ? row.at(-1)! : null;
  }
}

export function scalarProgram(plan: Program, samples: readonly Value[]) {
  const state = new Registers(plan, "close");
  let result: Value = null;
  for (const v of samples.slice(-plan.length)) result = state.push(safe(v) ? [v] : null);
  return result;
}

type Cache = { times: number[]; samples: Sample[]; points: IndicatorValuePoint[]; state: Registers };
function same(a: Sample | undefined, b: Sample) {
  return a === b || (!!a && !!b && a.length === b.length && a.every((v, i) => b[i] === v));
}

/** Append without revisiting completed computations. Rewind or changed measurements discard stale state. */
export function programWindows() {
  const cache = new WeakMap<Program, Cache>();
  return (plan: Program, field: CandleField, rows: readonly StudyBar[], throughMs: number) => {
    const old = cache.get(plan);
    let state = old?.state.fields[0] === field ? old.state : new Registers(plan, field);
    let append = !!old && old.state === state;
    const times: number[] = [], samples: Sample[] = [];
    for (const bar of rows) {
      const at = bar.time * 1000;
      if (at > throughMs) break;
      if (plan.anchorMs !== undefined && at < plan.anchorMs) continue;
      if (!Number.isSafeInteger(at) || (times.length && times.at(-1)! >= bar.time)
          || (!times.length && plan.anchorMs !== undefined && at !== plan.anchorMs)) {
        cache.delete(plan);
        return [];
      }
      const input = bar.closed && !bar.missingFields?.includes("closed")
        && state.fields.every(k => !bar.missingFields?.includes(k) && safe(bar[k]))
        ? state.fields.map(k => bar[k]) : null;
      const i = times.length;
      if (old && i < old.times.length && (bar.time !== old.times[i] || !same(old.samples[i], input))) append = false;
      times.push(bar.time);
      samples.push(input);
    }
    if (!old || old.times.length > times.length) append = false;
    if (!append) state = new Registers(plan, field);
    const points = append ? old!.points.slice() : [];
    const moving = plan.anchorMs === undefined && (plan.steps.some(s => s.op === "prior")
      || plan.steps.reduce((sum, s) => sum + (s.period ?? 0), 0) >= plan.length);
    for (let i = append ? old!.times.length : 0; i < samples.length; i++) {
      if (moving && i >= plan.length) {
        state.reset();
        for (let j = i + 1 - plan.length; j < i; j++) state.push(samples[j]!);
      }
      const value = state.push(samples[i]!);
      if (value !== null) points.push({ time: times[i]!, value });
    }
    cache.set(plan, { points, samples, times, state });
    return points;
  };
}
