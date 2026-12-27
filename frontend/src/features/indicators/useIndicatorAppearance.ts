import { useMemo, useState } from "react";
import { applyIndicatorAppearance, createIndicatorColorPreview } from "./indicatorAppearance.js";
import { pendingDisplayLines, type PendingIndicatorDisplay } from "./indicatorHydrationRuntime.js";
import type { IndicatorDefinition } from "./indicatorTypes.js";

/** The preview is local to this chart, outside the persisted configuration
 * and the effects that schedule calculations and realtime subscriptions. */
export function useIndicatorAppearance(
  indicators: IndicatorDefinition[],
  candleUpColor: string,
  candleDownColor: string,
  pending?: ReadonlyMap<string, PendingIndicatorDisplay>,
) {
  const [colorPreview] = useState(createIndicatorColorPreview);
  const displayIndicators = useMemo(() => indicators.map(indicator =>
    applyIndicatorAppearance(indicator, candleUpColor, candleDownColor)
  ), [indicators, candleUpColor, candleDownColor]);
  const paneIndicators = useMemo(() => pending?.size ? indicators.map((indicator, index) => {
    const lines = pendingDisplayLines(indicator, pending.get(indicator.id));
    return lines && lines !== indicator.lines
      ? applyIndicatorAppearance({ ...indicator, lines }, candleUpColor, candleDownColor)
      : displayIndicators[index]!;
  }) : displayIndicators, [indicators, displayIndicators, candleUpColor, candleDownColor, pending]);
  return { displayIndicators, paneIndicators, colorPreview, previewIndicatorColor: colorPreview.publish };
}
