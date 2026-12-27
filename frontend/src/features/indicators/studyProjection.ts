import type {
  IndicatorBgColor,
  IndicatorDefinition,
  IndicatorFill,
  IndicatorLine,
  IndicatorMarker,
} from "./indicatorTypes.js";
import { colorKey, studyOptions, studyPalette, studySpec } from "./studyCatalog.js";
import { periodBucket } from "./studyMath.js";
import type { StudyBar } from "./studyCalculation.js";
import type { StudyResult } from "./studyWorker.js";

export function projectStudy(
  item: IndicatorDefinition,
  result: StudyResult | undefined,
  rows: readonly StudyBar[],
  zh: boolean,
) {
  const spec = studySpec(item)!;
  const palette = studyPalette(spec, item.params);
  const options = studyOptions(spec, item.params);
  const heatRegions = new Map<string, { time: number }[]>();
  const markers: IndicatorMarker[] = [],
    fills: IndicatorFill[] = [];
  const pane = spec.pane === "main" ? "main" : "separate";
  const lines: IndicatorLine[] = [];
  const label = zh ? spec.zh : spec.en;
  if (item.visible !== false && spec.display !== "overlay") {
    const resetAfter = (i: number) => {
      const row = rows[i],
        next = rows[i + 1];
      return !!(
        next &&
        row &&
        (spec.code === "PIVOTS" || spec.code === "VWAP") &&
        periodBucket(row.sourceTime ?? row.time, String(options.anchor)) !==
          periodBucket(next.sourceTime ?? next.time, String(options.anchor))
      );
    };
    spec.outputs.forEach((name, index) => {
      const values = result?.plots[index];
      const color = palette[index]!;
      // Daily anchors on daily charts and 5-minute observations on a
      // 1-minute axis may have no drawable pair of neighbouring values.
      const isolated =
        spec.display === "line" &&
        values?.some(Number.isFinite) &&
        !values.some((value, i) => Number.isFinite(value) && Number.isFinite(values[i + 1]) && !resetAfter(i));
      const dots = spec.display === "dots" || (spec.code === "SQUEEZE" && index === 1) || isolated;
      const histogram = !dots && (spec.display === "histogram" || spec.display === "heat");
      const data: IndicatorLine["data"] = [];
      let heat: string | undefined,
        settlement = -Infinity;
      if (values)
        for (let i = 0; i < values.length; i++) {
          const value = values[i]!;
          if (!rows[i]) continue;
          const time = rows[i]!.time;
          if (spec.display === "heat") {
            if (Number.isFinite(value)) {
              const tint = value < 0 ? palette[1]! : color;
              const intensity = Math.min(1, Math.abs(value) / Number(options.saturation));
              heat =
                tint +
                Math.round(intensity * 130)
                  .toString(16)
                  .padStart(2, "0");
              settlement = time;
              data.push({ time, value, color: tint });
            }
            // Keep the last known settlement as a background band, never
            // backfill into earlier candles or fabricate histogram values.
            if (heat && time - settlement < 8 * 3600) {
              const regions = heatRegions.get(heat) ?? [];
              regions.push({ time });
              heatRegions.set(heat, regions);
            }
            continue;
          }
          if (!Number.isFinite(value)) continue;
          // The chart library connects all finite points, even across
          // whitespace. Suppress the outgoing edge of a completed segment.
          const next = rows[i + 1];
          const stop = next && !dots && !histogram && (!Number.isFinite(values[i + 1]) || resetAfter(i));
          data.push(stop ? { time, value, color: "transparent" } : { time, value });
        }
      const title =
        spec.code === "MA_RIBBON"
          ? String(options.method) + "(" + String(options["length" + index]) + ")"
          : spec.code === "SUPERTREND"
            ? "ST " + (index === 0 ? "↑" : "↓")
            : spec.code === "DIVERGENCE"
              ? String(options.oscillator) + (index === 0 ? (zh ? " 底背离" : " Bull") : zh ? " 顶背离" : " Bear")
              : spec.outputs.length === 1 && options.period
                ? name + "(" + String(options.period) + ")"
                : name;
      lines.push({
        id: item.id + "." + index,
        outputName: name,
        localId: colorKey(index),
        name: title,
        title,
        latestValueMissing: spec.category !== "contract-data" && data.at(-1)?.time !== rows.at(-1)?.time,
        pane,
        overlay: pane === "main",
        type: histogram ? "histogram" : dots ? "dots" : "line",
        color,
        data,
        lineWidth: spec.code === "SUPERTREND" ? 3 : 2,
      });
      if (spec.code === "DIVERGENCE" || spec.code === "FRACTALS") {
        const up = spec.code === "DIVERGENCE" ? index === 0 : index === 1;
        markers.push({
          pane,
          indicatorId: item.id,
          id: item.id + "." + index,
          data: data.map((point) => ({
            time: point.time,
            shape: up ? "arrowUp" : "arrowDown",
            position: up ? "belowBar" : "aboveBar",
            color,
            text:
              spec.code === "DIVERGENCE"
                ? String(item.params?.oscillator ?? "RSI") +
                  (up ? (zh ? " 底背离" : " Bull") : zh ? " 顶背离" : " Bear")
                : "",
          })),
        });
      }
    });
    if (spec.code === "ICHIMOKU" && result?.plots[2] && result.plots[3]) {
      const other = result.plots[3];
      fills.push({
        indicatorId: item.id,
        pane,
        plot1_id: item.id + ".2",
        plot2_id: item.id + ".3",
        color: "#16a34a47",
        colorData: rows.map((row, i) => ({
          time: row.time,
          color: result.plots[2]![i]! >= other[i]! ? "#16a34a47" : "#dc262647",
        })),
      });
    }
  }
  const bgcolors: IndicatorBgColor[] = Array.from(heatRegions, ([color, regions]) => ({
    indicatorId: item.id,
    pane,
    color,
    regions,
  }));
  return { indicator: { ...item, name: label, lines, error: result?.error ?? null }, markers, fills, bgcolors };
}
