// Aligned vectors use NaN for unavailable observations. Missing values are
// never replaced by a zero price or a fabricated zero-volume candle.
export type Vector = Float64Array;
export const vector = (length: number, at: (i: number) => number) => {
  const out = new Float64Array(length);
  for (let i = 0; i < length; i++) out[i] = at(i);
  return out;
};
export const blank = (size: number) => new Float64Array(size).fill(NaN);
export const lag = (v: Vector, count: number) => vector(v.length, (i) => v[i - count] ?? NaN);

export function mean(v: Vector, n: number) {
  let sum = 0,
    count = 0;
  return vector(v.length, (i) => {
    if (Number.isFinite(v[i])) {
      sum += v[i]!;
      count++;
    }
    if (i >= n && Number.isFinite(v[i - n])) {
      sum -= v[i - n]!;
      count--;
    }
    return count === n ? sum / n : NaN;
  });
}
export function smooth(v: Vector, n: number, wilder = false) {
  const alpha = wilder ? 1 / n : 2 / (n + 1);
  let count = 0,
    state = 0;
  return vector(v.length, (i) => {
    const x = v[i]!;
    if (!Number.isFinite(x)) {
      count = state = 0;
      return NaN;
    }
    if (count < n) {
      state += x;
      if (++count < n) return NaN;
      return (state /= n);
    }
    return (state += alpha * (x - state));
  });
}
export function wma(v: Vector, n: number) {
  let sum = 0,
    weighted = 0,
    count = 0;
  return vector(v.length, (i) => {
    const x = v[i]!;
    if (!Number.isFinite(x)) {
      count = sum = weighted = 0;
      return NaN;
    }
    if (count === n) {
      weighted -= sum;
      sum -= v[i - n]!;
    } else count++;
    sum += x;
    weighted += x * count;
    return count === n ? weighted / ((n * (n + 1)) / 2) : NaN;
  });
}
// Monotone queue: linear work even on long history with large periods.
export function extreme(v: Vector, n: number, max: boolean) {
  const q = new Int32Array(v.length);
  let start = 0,
    end = 0,
    count = 0;
  return vector(v.length, (i) => {
    if (!Number.isFinite(v[i])) {
      start = end = count = 0;
      return NaN;
    }
    while (start < end && q[start]! <= i - n) start++;
    while (start < end && (max ? v[q[end - 1]!]! <= v[i]! : v[q[end - 1]!]! >= v[i]!)) end--;
    q[end++] = i;
    return ++count >= n ? v[q[start]!]! : NaN;
  });
}
export function deviation(v: Vector, avg: Vector, n: number, absolute = false, sample = false) {
  return vector(v.length, (i) => {
    if (!Number.isFinite(avg[i])) return NaN;
    let sum = 0;
    for (let j = i - n + 1; j <= i; j++) {
      const d = v[j]! - avg[i]!;
      sum += absolute ? Math.abs(d) : d * d;
    }
    return absolute ? sum / n : Math.sqrt(sum / (sample ? n - 1 : n));
  });
}
export function rsi(c: Vector, n: number) {
  const gain = smooth(
    vector(c.length, (i) => Math.max(0, c[i]! - c[i - 1]!)),
    n,
    true,
  );
  const loss = smooth(
    vector(c.length, (i) => Math.max(0, c[i - 1]! - c[i]!)),
    n,
    true,
  );
  return vector(c.length, (i) => (loss[i] === 0 ? 100 : 100 - 100 / (1 + gain[i]! / loss[i]!)));
}
export function macd(c: Vector) {
  const fast = smooth(c, 12),
    slow = smooth(c, 26);
  const dif = vector(c.length, (i) => fast[i]! - slow[i]!);
  const signal = smooth(dif, 9);
  return vector(c.length, (i) => 2 * (dif[i]! - signal[i]!));
}
export function periodBucket(timeSec: number, anchor: string) {
  const day = Math.floor(timeSec / 86400);
  if (anchor === "week") return Math.floor((day + 3) / 7);
  if (anchor !== "month") return day;
  const date = new Date(timeSec * 1000);
  return date.getUTCFullYear() * 12 + date.getUTCMonth();
}
export function bucketStart(timeSec: number, anchor: string) {
  const bucket = periodBucket(timeSec, anchor);
  if (anchor === "month") return Date.UTC(Math.floor(bucket / 12), bucket % 12, 1) / 1000;
  return (anchor === "week" ? bucket * 7 - 3 : bucket) * 86400;
}
export function regressionEnd(v: Vector, n: number) {
  const avg = mean(v, n),
    weighted = wma(v, n);
  return vector(v.length, (i) => 3 * weighted[i]! - 2 * avg[i]!);
}
