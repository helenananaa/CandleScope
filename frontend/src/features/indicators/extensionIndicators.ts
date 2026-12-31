import type { Extension, FieldInput, IndicatorEntry, Observation, SeriesEntry } from "../plugins/extensionCatalog.js";
import type { IndicatorDefinition, IndicatorPreset, IndicatorValuePoint } from "./indicatorTypes.js";
import type { StudyBar } from "./studyCalculation.js";

export function extensionPreset(item: IndicatorEntry): IndicatorPreset {
  const { title, parameters = [] } = item.configuration;
  return {
    id: "plugin:" + item.pluginId + ":" + item.id, kind: "plugin",
    extension: { contract: "indicator/1", pluginId: item.pluginId, id: item.id },
    name: title, category: "plugins", description: item.pluginId,
    engineName: "", script: "", is_builtin: false, isPreset: true, defaultEnabled: false,
    params: Object.fromEntries(parameters.map(p => [p.key, p.default])),
    paramSchema: parameters.map(p => ({ ...p, type: "int", step: 1 })),
    outputs: [item.id], paneTarget: "sub",
  };
}

export function resolveExtension(item: IndicatorDefinition, catalog: Extension[]) {
  const ref = item.extension;
  if (item.kind !== "plugin" || item.script || item.language || item.engineName || ref?.contract !== "indicator/1")
    return null;
  const indicator = catalog.find((entry): entry is IndicatorEntry =>
    entry.kind === ref.contract && entry.pluginId === ref.pluginId && entry.id === ref.id);
  if (!indicator) return null;
  const input = indicator.configuration.input;
  if (input.type === "close") return { indicator, input, source: null };
  const source = catalog.find((entry): entry is SeriesEntry =>
    entry.kind === "series-provider/1" && entry.pluginId === ref.pluginId && entry.id === input.source
    && entry.instanceId === indicator.instanceId && entry.configuration.fields.some(f => f.id === input.field));
  return source ? { indicator, input, source } : null;
}

/** Host delivers publication-ordered versions. Never overwrite a later period
 * with a correction to an earlier one, or carry a value through an explicit gap. */
export function alignObservations(
  rows: readonly Pick<StudyBar, "time">[], observations: Observation[], input: FieldInput,
): IndicatorValuePoint[] {
  const points: IndicatorValuePoint[] = [];
  let cursor = 0;
  let latest: Observation | undefined;
  for (const bar of rows) {
    const at = bar.time * 1000;
    while (cursor < observations.length) {
      const next = observations[cursor]!;
      if ((next.availableAtMs ?? next.eventTimeMs) > at) break;
      if (!latest || next.eventTimeMs >= latest.eventTimeMs) latest = next;
      cursor++;
    }
    if (!latest || at - latest.eventTimeMs >= input.maxAgeMs) continue;
    const value = latest.values[input.field];
    if (value != null) points.push({ time: bar.time, value });
  }
  return points;
}

// The chart draws a segment between consecutive finite values even if
// whitespace was inserted. Hide just the outgoing edge before each gap.
function lineSegments(data: IndicatorValuePoint[], rows: readonly Pick<StudyBar, "time">[]) {
  let result: IndicatorValuePoint[] | undefined;
  let bar = 0;
  for (let i = 0; i + 1 < data.length; i++) {
    const point = data[i]!;
    while (bar < rows.length && rows[bar]!.time < point.time) bar++;
    if (rows[bar + 1]?.time !== data[i + 1]!.time) {
      result ??= data.slice();
      result[i] = { ...point, color: "transparent" };
    }
  }
  return result ?? data;
}

export function projectExtension(
  definition: IndicatorDefinition, indicator: IndicatorEntry | undefined,
  data: IndicatorValuePoint[], error: string | null, rows: readonly Pick<StudyBar, "time">[],
): IndicatorDefinition {
  if (!indicator) return { ...definition, lines: [], dormantReason: error ?? "", error: null };
  const { title, plot, color } = indicator.configuration;
  return {
    ...definition, name: title, paramSchema: extensionPreset(indicator).paramSchema,
    error, lines: [{
      pane: "separate", id: definition.id + ":value", name: title, type: plot, color,
      data: plot === "line" ? lineSegments(data, rows) : data,
      latestValueMissing: data.at(-1)?.time !== rows.at(-1)?.time,
    }],
  };
}
