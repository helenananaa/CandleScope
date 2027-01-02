import {
  blank,
  bucketStart,
  deviation,
  extreme,
  lag,
  macd,
  mean,
  periodBucket,
  regressionEnd,
  rsi,
  smooth,
  vector,
  wma,
  type Vector,
} from "./studyMath.js";
import { studyOptions, type StudySpec } from "./studyCatalog.js";

export interface StudyBar {
  time: number;
  /** Built-in studies may synthesize a price from close. Never export that as a measured price. */
  missingFields?: readonly string[];
  sourceTime?: number;
  open: number;
  high: number;
  low: number;
  close: number;
  volume: number;
  delta?: number;
  closed: boolean;
}
export function studyInputs(rows: readonly StudyBar[]) {
  const c = Float64Array.from(rows, (r) => r.close),
    h = Float64Array.from(rows, (r) => r.high);
  const l = Float64Array.from(rows, (r) => r.low),
    vol = Float64Array.from(rows, (r) => r.volume);
  const typical = vector(c.length, (i) => (h[i]! + l[i]! + c[i]!) / 3);
  const tr = vector(c.length, (i) => Math.max(h[i]!, c[i - 1] ?? h[i]!) - Math.min(l[i]!, c[i - 1] ?? l[i]!));
  return { rows, c, h, l, vol, typical, tr };
}
type Inputs = ReturnType<typeof studyInputs>;

function trend({ c, h, l, tr }: Inputs, n: number, mult: number) {
  const atr = smooth(tr, n, true),
    up = blank(c.length),
    down = blank(c.length);
  let ceiling = NaN,
    floor = NaN,
    bull = false;
  for (let i = n - 1; i < c.length; i++) {
    const mid = (h[i]! + l[i]!) / 2,
      distance = atr[i]! * mult;
    const top = mid + distance,
      bottom = mid - distance;
    ceiling = top < ceiling || !Number.isFinite(ceiling) || c[i - 1]! > ceiling ? top : ceiling;
    floor = bottom > floor || !Number.isFinite(floor) || c[i - 1]! < floor ? bottom : floor;
    bull = bull ? c[i]! >= floor : c[i]! > ceiling;
    if (bull) up[i] = floor;
    else down[i] = ceiling;
  }
  return [up, down];
}

function sar({ c, h, l }: Inputs, start: number, increment: number, maximum: number) {
  const out = blank(c.length);
  if (c.length < 2) return out;
  let bull = c[1]! >= c[0]!,
    factor = Math.min(start, maximum);
  let value = bull ? l[0]! : h[0]!,
    best = bull ? h[0]! : l[0]!;
  for (let i = 1; i < c.length; i++) {
    value += factor * (best - value);
    if (bull) value = Math.min(value, l[i - 1]!, l[i - 2] ?? Infinity);
    else value = Math.max(value, h[i - 1]!, h[i - 2] ?? -Infinity);
    if (bull ? l[i]! < value : h[i]! > value) {
      value = bull ? Math.max(best, h[i]!) : Math.min(best, l[i]!);
      bull = !bull;
      best = bull ? h[i]! : l[i]!;
      factor = Math.min(start, maximum);
    } else if (bull ? h[i]! > best : l[i]! < best) {
      best = bull ? h[i]! : l[i]!;
      factor = Math.min(factor + increment, maximum);
    }
    out[i] = value;
  }
  return out;
}

function swings(input: Inputs, left: number, right: number, oscillator?: Vector) {
  const { h, l, rows } = input;
  const first = blank(rows.length),
    second = blank(rows.length);
  // Mark the confirmation candle. Never put a signal on an earlier candle
  // whose right-hand neighbours had not yet been observed.
  for (const high of [true, false]) {
    const v = high ? h : l;
    let previous = -1;
    for (let i = left; i + right < rows.length; i++) {
      if (oscillator && !Number.isFinite(oscillator[i])) {
        previous = -1;
        continue;
      }
      const confirmed = i + right;
      if (!rows[confirmed]!.closed) continue;
      let pivot = true;
      for (let j = i - left; j <= confirmed; j++) {
        if (j !== i && (high ? v[j]! >= v[i]! : v[j]! <= v[i]!)) {
          pivot = false;
          break;
        }
      }
      if (!pivot) continue;
      if (!oscillator) (high ? first : second)[confirmed] = v[i]!;
      else if (previous >= 0) {
        if (high && v[i]! > v[previous]! && oscillator[i]! < oscillator[previous]!)
          second[confirmed] = h[confirmed]!;
        if (!high && v[i]! < v[previous]! && oscillator[i]! > oscillator[previous]!)
          first[confirmed] = l[confirmed]!;
      }
      previous = i;
    }
  }
  return [first, second];
}

function zigzag({ rows, c }: Inputs, threshold: number) {
  const out = blank(rows.length);
  let direction = 0,
    peak = 0,
    trough = 0,
    prior = -1;
  function confirm(index: number) {
    if (prior >= 0)
      for (let j = prior + 1; j < index; j++)
        out[j] = c[prior]! + ((c[index]! - c[prior]!) * (j - prior)) / (index - prior);
    out[index] = c[index]!;
    prior = index;
  }
  for (let i = 1; i < c.length; i++) {
    if (!rows[i]!.closed) continue;
    if (c[i]! > c[peak]!) peak = i;
    if (c[i]! < c[trough]!) trough = i;
    if (direction >= 0 && c[i]! <= c[peak]! * (1 - threshold)) {
      confirm(peak);
      direction = -1;
      trough = i;
    } else if (direction <= 0 && c[i]! >= c[trough]! * (1 + threshold)) {
      confirm(trough);
      direction = 1;
      peak = i;
    }
  }
  return out;
}

function cumulative(v: Vector) {
  let sum = 0;
  return vector(v.length, (i) => {
    if (!Number.isFinite(v[i])) {
      sum = 0;
      return NaN;
    }
    return (sum += v[i]!);
  });
}

export function calculateStudy(
  spec: StudySpec,
  params: Record<string, unknown>,
  input: Inputs,
  intervalSec: number,
): Vector[] {
  const settings = studyOptions(spec, params);
  const num = (key: string) => Number(settings[key]);
  const { rows, c, h, l, vol, typical, tr } = input;
  const n = num("period"),
    count = c.length;
  const make = (at: (i: number) => number) => vector(count, at);
  const a = num("mult");
  const midrange = (length: number) => {
    const high = extreme(h, length, true),
      low = extreme(l, length, false);
    return make((i) => (high[i]! + low[i]!) / 2);
  };
  const bucket = (i: number) => periodBucket(rows[i]!.sourceTime ?? rows[i]!.time, String(settings.anchor));
  switch (spec.code) {
    case "SUPERTREND":
      return trend(input, n, a);
    case "VWAP": {
      const avg = blank(count),
        upper = blank(count),
        lower = blank(count);
      let sum = 0,
        center = 0,
        m2 = 0;
      for (let i = 0; i < count; i++) {
        if (!i || bucket(i) !== bucket(i - 1)) {
          sum = center = m2 = 0;
        }
        const w = vol[i]!,
          x = typical[i]!;
        if (!Number.isFinite(w) || w < 0) {
          sum = NaN;
          continue;
        }
        if (w > 0) {
          sum += w;
          const d = x - center;
          center += (d * w) / sum;
          m2 += d * (x - center) * w;
        }
        if (!sum) continue;
        avg[i] = center;
        if (settings.bands) {
          const width = Math.sqrt(Math.max(0, m2 / sum)) * a;
          upper[i] = center + width;
          lower[i] = center - width;
        }
      }
      return [avg, upper, lower];
    }
    case "STOCH":
    case "STOCHRSI":
    case "KDJ":
    case "WILLR": {
      const relative = spec.code === "STOCHRSI",
        value = relative ? rsi(c, num("rsiPeriod")) : c;
      const upper = extreme(relative ? value : h, n, true),
        lower = extreme(relative ? value : l, n, false);
      const raw = make((i) =>
        upper[i] === lower[i] ? 50 : (100 * (value[i]! - lower[i]!)) / (upper[i]! - lower[i]!),
      );
      if (spec.code === "WILLR") return [make((i) => raw[i]! - 100)];
      if (spec.code === "KDJ") {
        let k = 50,
          d = 50;
        const K = make((i) => (Number.isFinite(raw[i]) ? (k += (raw[i]! - k) / num("smoothK")) : NaN));
        const D = make((i) => (Number.isFinite(K[i]) ? (d += (K[i]! - d) / num("smoothD")) : NaN));
        return [K, D, make((i) => 3 * K[i]! - 2 * D[i]!)];
      }
      const k = mean(raw, num("smoothK"));
      return [k, mean(k, num("smoothD"))];
    }
    case "DMI": {
      const atr = smooth(
        make((i) => (i ? tr[i]! : NaN)),
        n,
        true,
      );
      const di = (pos: boolean) => {
        const moves = smooth(
          make((i) => {
            if (!i) return NaN;
            const up = h[i]! - h[i - 1]!,
              down = l[i - 1]! - l[i]!;
            return pos ? (up > down && up > 0 ? up : 0) : down > up && down > 0 ? down : 0;
          }),
          n,
          true,
        );
        return make((i) => (atr[i] === 0 ? 0 : (100 * moves[i]!) / atr[i]!));
      };
      const plus = di(true),
        minus = di(false);
      const dx = make((i) =>
        plus[i]! + minus[i]! === 0 ? 0 : (100 * Math.abs(plus[i]! - minus[i]!)) / (plus[i]! + minus[i]!),
      );
      return [plus, minus, smooth(dx, num("adxPeriod"), true)];
    }
    case "OBV":
      return [cumulative(make((i) => (i ? Math.sign(c[i]! - c[i - 1]!) * vol[i]! : 0)))];
    case "DONCHIAN":
      return [extreme(h, n, true), midrange(n), extreme(l, n, false)];
    case "CCI": {
      const avg = mean(typical, n),
        dev = deviation(typical, avg, n, true);
      return [make((i) => (dev[i] === 0 ? 0 : (typical[i]! - avg[i]!) / (0.015 * dev[i]!)))];
    }
    case "SAR":
      return [sar(input, num("start"), num("increment"), num("maximum"))];
    case "MA_RIBBON":
      return spec.outputs.map((_, j) => {
        const length = num("length" + j);
        return settings.method === "EMA"
          ? smooth(c, length)
          : settings.method === "WMA"
            ? wma(c, length)
            : mean(c, length);
      });
    case "WMA":
      return [wma(c, n)];
    case "HMA": {
      const half = wma(c, Math.floor(n / 2)),
        all = wma(c, n);
      return [
        wma(
          make((i) => 2 * half[i]! - all[i]!),
          Math.round(Math.sqrt(n)),
        ),
      ];
    }
    case "VWMA": {
      const pv = mean(
          make((i) => vol[i]! * c[i]!),
          n,
        ),
        v = mean(vol, n);
      return [make((i) => (v[i]! > 0 ? pv[i]! / v[i]! : NaN))];
    }
    case "ICHIMOKU": {
      const tenkan = midrange(num("conversion")),
        base = midrange(num("basePeriod")),
        shift = num("displacement");
      return [
        tenkan,
        base,
        lag(
          make((i) => (tenkan[i]! + base[i]!) / 2),
          shift,
        ),
        lag(midrange(num("span")), shift),
        lag(c, -shift),
      ];
    }
    case "ROC":
      return [make((i) => (c[i - n] !== 0 ? (c[i]! / c[i - n]! - 1) * 100 : NaN))];
    case "MOM":
      return [make((i) => c[i]! - c[i - n]!)];
    case "KC": {
      const center = smooth(c, n),
        atr = smooth(tr, num("atrPeriod"), true);
      return [center, make((i) => center[i]! + a * atr[i]!), make((i) => center[i]! - a * atr[i]!)];
    }
    case "BBW":
    case "BBP": {
      const avg = mean(c, n),
        dev = deviation(c, avg, n);
      return [
        spec.code === "BBW"
          ? make((i) => (avg[i] === 0 ? NaN : (200 * a * dev[i]!) / avg[i]!))
          : make((i) => (dev[i] === 0 ? 0.5 : 0.5 + (c[i]! - avg[i]!) / (2 * a * dev[i]!))),
      ];
    }
    case "HV": {
      const returns = make((i) => (c[i]! > 0 && c[i - 1]! > 0 ? Math.log(c[i]! / c[i - 1]!) : NaN));
      const dev = deviation(returns, mean(returns, n), n, false, true);
      return [make((i) => 100 * dev[i]! * Math.sqrt((num("days") * 86400) / intervalSec))];
    }
    case "MFI": {
      const flow = make((i) => (i ? Math.sign(typical[i]! - typical[i - 1]!) * typical[i]! * vol[i]! : NaN));
      const pos = mean(
          make((i) => Math.max(flow[i]!, 0)),
          n,
        ),
        neg = mean(
          make((i) => Math.max(-flow[i]!, 0)),
          n,
        );
      return [make((i) => (pos[i]! + neg[i]! === 0 ? 50 : (100 * pos[i]!) / (pos[i]! + neg[i]!)))];
    }
    case "ADL":
    case "CMF": {
      const flow = make((i) => (h[i] === l[i] ? 0 : (vol[i]! * (2 * c[i]! - h[i]! - l[i]!)) / (h[i]! - l[i]!)));
      if (spec.code === "ADL") return [cumulative(flow)];
      const mf = mean(flow, n),
        v = mean(vol, n);
      return [make((i) => (v[i]! > 0 ? mf[i]! / v[i]! : NaN))];
    }
    case "RVOL": {
      const avg = mean(vol, n);
      return [make((i) => (avg[i - 1]! > 0 ? vol[i]! / avg[i - 1]! : NaN))];
    }
    case "PIVOTS": {
      const levels = spec.outputs.map(() => blank(count));
      let high = -Infinity,
        low = Infinity,
        values: number[] = [];
      let periodStart = 0;
      const time = (i: number) => rows[i]!.sourceTime ?? rows[i]!.time;
      for (let i = 0; i < count; i++) {
        if (i && bucket(i) !== bucket(i - 1)) {
          const p = (high + low + c[i - 1]!) / 3;
          const start = bucketStart(time(i - 1), String(settings.anchor));
          const end = bucketStart(time(i), String(settings.anchor));
          const complete =
            time(periodStart) === start &&
            time(i - 1) + intervalSec === end &&
            end - start === (i - periodStart) * intervalSec &&
            bucket(i) === bucket(i - 1) + 1 &&
            rows[i - 1]!.closed;
          values = complete
            ? [
                p,
                2 * p - low,
                2 * p - high,
                p + high - low,
                p - high + low,
                high + 2 * (p - low),
                low - 2 * (high - p),
              ]
            : [];
          periodStart = i;
          high = -Infinity;
          low = Infinity;
        }
        high = Math.max(high, h[i]!);
        low = Math.min(low, l[i]!);
        values.forEach((value, j) => {
          levels[j]![i] = value;
        });
      }
      return levels;
    }
    case "FRACTALS":
      return swings(input, num("left"), num("right"));
    case "ZIGZAG":
      return [zigzag(input, num("deviation") / 100)];
    case "DIVERGENCE": {
      const oscillator =
        settings.oscillator === "MACD"
          ? macd(c)
          : settings.oscillator === "CVD"
            ? cumulative(make((i) => rows[i]!.delta ?? NaN))
            : rsi(c, n);
      return swings(input, num("left"), num("right"), oscillator);
    }
    case "SQUEEZE": {
      const avg = mean(c, n),
        dev = deviation(c, avg, n),
        range = mean(tr, n),
        center = midrange(n);
      const momentum = regressionEnd(
        make((i) => c[i]! - (center[i]! + avg[i]!) / 2),
        n,
      );
      const flag = make((i) => (Number.isFinite(dev[i]) && dev[i]! * a < range[i]! * num("kcMult") ? 0 : NaN));
      return [momentum, flag];
    }
    default:
      throw new Error("Separate market data or a chart overlay is required");
  }
}
