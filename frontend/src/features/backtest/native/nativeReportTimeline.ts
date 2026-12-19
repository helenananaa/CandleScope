type Timed = { time: number };

// The report series and benchmark are already sorted by time.
function boundary(rows: readonly Timed[], time: number, inclusive: boolean) {
  let lo = 0, hi = rows.length;
  while (lo < hi) {
    const mid = Math.floor((lo + hi) / 2);
    const value = rows[mid]!.time;
    if (value < time || (inclusive && value === time)) lo = mid + 1;
    else hi = mid;
  }
  return lo;
}

export function atOrBefore<T extends Timed>(rows: readonly T[], time: number): T | undefined {
  return rows[boundary(rows, time, true) - 1];
}

export function nearestPoint(rows: readonly Timed[], time: number): number {
  const right = boundary(rows, time, false);
  if (!right || !Number.isFinite(time)) return 0;
  const earlier = rows[right - 1]!.time;
  if (right < rows.length && rows[right]!.time - time < time - earlier) return right;
  // Equal distances and duplicate timestamps keep the first point, as in a forward scan.
  return boundary(rows, earlier, false);
}

export function fillBarLookup<T extends Timed>(bars: readonly T[]) {
  const sorted = bars.every((bar, i) => Number.isFinite(bar.time) && (!i || bars[i - 1]!.time <= bar.time));
  if (sorted) return (time: number) => atOrBefore(bars, time);
  // An irregular import must preserve the original last-match-in-input-order rule.
  return (time: number) => {
    for (let i = bars.length - 1; i >= 0; i--) if (bars[i]!.time <= time) return bars[i];
    return undefined;
  };
}
