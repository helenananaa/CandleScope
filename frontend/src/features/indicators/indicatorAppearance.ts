import { getBuiltinIndicatorName } from "./indicatorPayloadRuntime.js";
import { colorKey, colorSlots, studySpec } from "./studyCatalog.js";
import type { IndicatorDefinition, IndicatorLine, IndicatorParams } from "./indicatorTypes.js";

// Only the known builtin output contracts are safe to restyle locally. A
// script can use a color input in a calculation, conditional plot or alert.
const colorsByEngine: Record<string, readonly string[]> = {
  MA: ["color"], EMA: ["color"], RSI: ["color"], ATR: ["color"],
  BOLL: ["color_middle", "color_upper", "color_lower"],
  MACD: ["hist_up_color", "hist_down_color"],
  VOL: ["up_color", "down_color"],
};

function colorKeys(indicator: IndicatorDefinition): readonly string[] | undefined {
  if (indicator.kind === "script" || indicator.is_builtin === false) return undefined;
  const study=studySpec(indicator);
  return study ? colorSlots(study).map((_,i)=>colorKey(i)) : colorsByEngine[getBuiltinIndicatorName(indicator).toUpperCase()];
}

export function isIndicatorAppearanceParam(indicator: IndicatorDefinition, key: string): boolean {
  return colorKeys(indicator)?.includes(key) ?? false;
}

export function indicatorCalculationParams(indicator: IndicatorDefinition): IndicatorParams {
  const params = indicator.params ?? {};
  const keys = colorKeys(indicator);
  if (!keys?.some(key => key in params)) return params;
  const result = { ...params };
  for (const key of keys) delete result[key];
  return result;
}

export interface IndicatorColorPreview {
  id: string;
  key: string;
  color: string;
}

type PreviewListener = (target: IndicatorColorPreview, restore: boolean) => void;
export type PublishIndicatorColor = (next: IndicatorColorPreview | null, committed?: boolean) => void;

/** One preview per chart. Reapply it when a realtime update refreshes the
 * underlying series, and always restore from the most recent committed data. */
export function createIndicatorColorPreview() {
  const listeners = new Set<PreviewListener>();
  let current: IndicatorColorPreview | null = null;
  return {
    publish(next: IndicatorColorPreview | null, committed = false) {
      // A committed edit is about to replace the series options. Restoring
      // during that hand-off flashes the old color for a frame.
      if (current && !committed && (next?.id !== current.id || next.key !== current.key)) {
        for (const listener of listeners) listener(current, true);
      }
      current = next;
      if (next) for (const listener of listeners) listener(next, false);
    },
    subscribe(listener: PreviewListener) {
      listeners.add(listener);
      if (current) listener(current, false);
      return () => { listeners.delete(listener); };
    },
  };
}

export type IndicatorColorPreviewSource = Pick<ReturnType<typeof createIndicatorColorPreview>, "subscribe">;

function styledLine(
  line: IndicatorLine,
  engine: string,
  params: IndicatorParams,
  candleUpColor: string,
  candleDownColor: string,
): IndicatorLine {
  const color = (key: string, fallback?: string) => {
    const value = params[key];
    return typeof value === "string" && value ? value : fallback;
  };
  if (engine === "MACD" || engine === "VOL") {
    if (line.type !== "histogram") return line;
    const volume = engine === "VOL";
    const up = volume ? color("up_color") : color("hist_up_color", "#22c55e");
    const down = volume ? color("down_color") : color("hist_down_color", "#ef4444");
    // A stock VOL preset follows the chart's candle palette.
    const positive = volume && (!up || up === "#22c55e") ? candleUpColor : up ?? "#22c55e";
    const negative = volume && (!down || down === "#ef4444") ? candleDownColor : down ?? "#ef4444";
    if (volume && positive === candleUpColor && negative === candleDownColor) return line;
    if (!volume && positive === "#22c55e" && negative === "#ef4444") return line;
    // Historical volume bars carry a parallel color array. Realtime bars
    // carry a color on the point itself. Keep both representations in sync.
    const remap = (value: string) => value === candleDownColor ? negative : positive;
    const data = line.data.map(point => {
      if (volume) return point.color ? { ...point, color: remap(point.color) } : point;
      const next = point.value >= 0 ? positive : negative;
      return point.color === next ? point : { ...point, color: next };
    });
    return {
      ...line, color: positive, data, histogramPalette: positive + "|" + negative,
      colorData: volume && line.colorData
        ? line.colorData.map(point => ({ ...point, color: remap(point.color) }))
        : null,
    };
  }
  const output = (line.outputName || line.localId || line.id || "").toLowerCase();
  const next = color(engine === "BOLL" ? "color_" + output : "color");
  return next && next !== line.color ? { ...line, color: next } : line;
}

/** Render with this cell's colors without mutating cache-owned points. */
export function applyIndicatorAppearance(
  indicator: IndicatorDefinition,
  candleUpColor: string,
  candleDownColor: string,
): IndicatorDefinition {
  if (!indicator.lines?.length || !colorKeys(indicator)) return indicator;
  const engine = getBuiltinIndicatorName(indicator).toUpperCase();
  const params = indicator.params ?? {};
  const lines = indicator.lines.map(line => styledLine(line, engine, params, candleUpColor, candleDownColor));
  return lines.every((line, i) => line === indicator.lines?.[i]) ? indicator : { ...indicator, lines };
}
