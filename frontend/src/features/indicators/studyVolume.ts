import type { DisplayRow } from "../chart-representation/chartRepresentationTypes.js";
import { periodBucket } from "./studyMath.js";

export interface FootprintTrade {
  price: number;
  quantity: number;
  tradeTimeMs: number;
  aggressorSide: "buy" | "sell";
}
export interface FootprintFeed {
  read(): readonly FootprintTrade[];
  subscribe?(listener: () => void): () => void;
}
export function clock(row: DisplayRow) {
  return typeof row.time === "number" ? row.time : row.time.sourceTime;
}
/** Time coordinates are monotone in display order, including ordinal charts. */
export function visibleVolumeRows(
  rows: readonly DisplayRow[],
  x: (row: DisplayRow) => number | null,
  width: number,
  spacing: number,
) {
  const bound = (limit: number) => {
    let left = 0,
      right = rows.length;
    while (left < right) {
      const mid = (left + right) >>> 1;
      const px = x(rows[mid]!);
      if (px === null) return null;
      if (px < limit) left = mid + 1;
      else right = mid;
    }
    return left;
  };
  const start = bound(-spacing / 2),
    end = bound(width + spacing / 2);
  if (start === null || end === null)
    return rows.filter((row) => {
      const px = x(row);
      return px !== null && px >= -spacing / 2 && px < width + spacing / 2;
    });
  return rows.slice(start, end);
}
export function visibleSessionGroups(rows: readonly DisplayRow[], visible: readonly DisplayRow[], anchor: string) {
  if (!visible.length) return [];
  const first = periodBucket(clock(visible[0]!), anchor),
    last = periodBucket(clock(visible.at(-1)!), anchor);
  const bound = (bucket: number) => {
    let left = 0,
      right = rows.length;
    while (left < right) {
      const mid = (left + right) >>> 1;
      if (periodBucket(clock(rows[mid]!), anchor) < bucket) left = mid + 1;
      else right = mid;
    }
    return left;
  };
  return sessionGroups(rows.slice(bound(first), bound(last + 1)), anchor);
}
export function sessionGroups(rows: readonly DisplayRow[], anchor: string) {
  const groups: DisplayRow[][] = [];
  let last = NaN;
  for (const row of rows) {
    const bucket = periodBucket(clock(row), anchor);
    if (bucket !== last) {
      last = bucket;
      groups.push([]);
    }
    groups.at(-1)!.push(row);
  }
  return groups;
}

/** Bar volume is distributed by overlap with each price bin. It cannot
 * reconstruct a trade tape, and is never used by the footprint renderer. */
export function volumeProfile(rows: readonly DisplayRow[], count: number) {
  let low = Infinity,
    high = -Infinity;
  for (const r of rows) {
    if (!Number.isFinite(r.low) || !Number.isFinite(r.high) || !(Number(r.volume) > 0)) continue;
    high = Math.max(high, r.high!);
    low = Math.min(low, r.low!);
  }
  if (!Number.isFinite(low) || high < low) return null;
  const step = (high - low) / count || Math.max(1e-9, Math.abs(low) * 0.0001);
  const levels = new Float64Array(count);
  const bin = (p: number) => Math.min(count - 1, Math.max(0, Math.floor((p - low) / step)));
  for (const r of rows) {
    const qty = Number(r.volume),
      lo = r.low,
      hi = r.high;
    if (
      lo == null ||
      hi == null ||
      !Number.isFinite(lo) ||
      !Number.isFinite(hi) ||
      !Number.isFinite(qty) ||
      qty <= 0 ||
      lo > hi
    )
      continue;
    if (lo === hi) {
      levels[bin(lo)] = levels[bin(lo)]! + qty;
      continue;
    }
    for (let j = bin(lo); j <= bin(hi); j++) {
      const from = low + j * step;
      const overlap = Math.max(0, Math.min(hi, from + step) - Math.max(lo, from));
      levels[j] = levels[j]! + (qty * overlap) / (hi - lo);
    }
  }
  const max = Math.max(...levels);
  return { low, step, levels, max, poc: levels.indexOf(max) };
}

export function footprintBuckets(
  rows: readonly DisplayRow[],
  trades: readonly FootprintTrade[],
  intervalSec: number,
  bins: number,
) {
  const buckets = new Map<number, { low: number; step: number; buy: Float64Array; sell: Float64Array }>();
  for (const trade of trades) {
    if (
      !Number.isFinite(trade.price) ||
      !Number.isFinite(trade.quantity) ||
      trade.quantity <= 0 ||
      !Number.isFinite(trade.tradeTimeMs)
    )
      continue;
    const sec = trade.tradeTimeMs / 1000;
    let left = 0,
      right = rows.length;
    while (left < right) {
      const mid = (left + right) >>> 1;
      if (clock(rows[mid]!) <= sec) left = mid + 1;
      else right = mid;
    }
    const i = left - 1,
      row = rows[i];
    if (!row || sec >= clock(row) + intervalSec || row.low == null || row.high == null) continue;
    if (trade.price < row.low || trade.price > row.high) continue;
    let bucket = buckets.get(i);
    if (!bucket) {
      bucket = {
        low: row.low,
        step: (row.high - row.low) / bins || Math.max(1e-9, Math.abs(row.low) * 0.0001),
        buy: new Float64Array(bins),
        sell: new Float64Array(bins),
      };
      buckets.set(i, bucket);
    }
    const bin = Math.min(bins - 1, Math.max(0, Math.floor((trade.price - bucket.low) / bucket.step)));
    const column = trade.aggressorSide === "buy" ? bucket.buy : bucket.sell;
    column[bin] = column[bin]! + trade.quantity;
  }
  return buckets;
}
