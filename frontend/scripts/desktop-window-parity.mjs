/** Chart half of backend/scripts/qualify_extension_windows.py. Read one synthetic case file. */
import { readFileSync } from "node:fs";
import { alignObservations } from "../src/features/indicators/extensionIndicators.ts";
import { candleWindows } from "../src/features/plugins/windowIndicator.ts";

const { values, specs, observations, times } = JSON.parse(readFileSync(0, "utf8"));
const decisions = times.map(time => ({ time }));
const outputs = specs.map(spec => {
  const run = candleWindows();
  function project(rows, cutoff = rows.length) {
    const result = Array(cutoff).fill(null);
    for (const point of run(spec, rows, cutoff * 1000)) result[point.time - 1] = point.value;
    return result;
  }
  // A synthetic fallback price must never replace an absent field or an open candle.
  const bars = values.map((value, i) => ({
    time: i + 1, closed: i !== 429, [spec.field]: value ?? 777,
    ...(i === 265 ? { missingFields: [spec.field] } : {}),
  }));
  const prefix = project(bars, 263);
  const all = project(bars);
  const rewound = project(bars, 147);
  const after = project(bars.map((bar, i) => i === 131 ? { ...bar, [spec.field]: 0.6084 } : bar));
  if (spec.window.anchorMs !== undefined) return { prefix, all, rewound, after };
  const points = alignObservations(decisions, observations, {
    type: "series", source: "index", field: "value", maxAgeMs: 300000, window: spec.window,
  });
  const byTime = new Map(points.map(point => [point.time, point.value]));
  return { prefix, all, rewound, after, timeline: times.map(time => byTime.get(time) ?? null) };
});
process.stdout.write(JSON.stringify(outputs));
