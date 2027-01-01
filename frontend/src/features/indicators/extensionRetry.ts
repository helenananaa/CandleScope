import type { IndicatorDefinition } from "./indicatorTypes.js";

// A retry belongs to this projection, not a persisted indicator or a different chart.
export const retryActions = new WeakMap<IndicatorDefinition, () => void>();
