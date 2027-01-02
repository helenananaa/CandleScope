import { releasedWindow } from "../plugins/windowIndicator.js";
import type { Extension, FieldInput, IndicatorEntry, Observation, SeriesEntry } from "../plugins/extensionCatalog.js";
import type { IndicatorDefinition, IndicatorFill, IndicatorMarker, IndicatorPreset, IndicatorValuePoint } from "./indicatorTypes.js";
import type { StudyBar } from "./studyCalculation.js";

export function extensionPreset(item: IndicatorEntry): IndicatorPreset {
  const { title, parameters = [], layers, color } = item.configuration;
  const plots = layers?.plots ?? [];
  const styles = layers ? [{ id: "value", title, color }, ...plots, ...layers.markers ?? [], ...layers.fills ?? []] : [];
  const controls = styles.flatMap(p => [
    { key: "show_" + p.id, label: p.title, type: "bool", default: true },
    { key: "color_" + p.id, label: p.title, type: "color", default: p.color.slice(0, 7) },
  ]);
  const paramSchema = [...parameters.map(p => ({ ...p, type: "int", step: 1 })), ...controls];
  return {
    id: "plugin:" + item.pluginId + ":" + item.id, kind: "plugin",
    extension: { contract: "indicator/1", pluginId: item.pluginId, id: item.id },
    name: title, category: "plugins", description: item.pluginId,
    engineName: "", script: "", is_builtin: false, isPreset: true, defaultEnabled: false,
    params: Object.fromEntries(paramSchema.map(p => [p.key, p.default])), paramSchema,
    outputs: layers ? ["value", ...plots.map(p => p.id), ...(layers.markers ?? []).map(p => p.id)] : [item.id],
    paneTarget: layers?.pane ?? "sub",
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
  if (input.type !== "series") return { indicator, input, source: null };
  const source = catalog.find((entry): entry is SeriesEntry =>
    entry.kind === "series-provider/1" && entry.pluginId === ref.pluginId && entry.id === input.source
    && entry.instanceId === indicator.instanceId && entry.configuration.fields.some(f => f.id === input.field)
    && (indicator.configuration.layers?.plots ?? []).every(p => entry.configuration.fields.some(f => f.id === p.field)));
  return source ? { indicator, input, source } : null;
}

/** Host delivers publication-ordered versions. Never overwrite a later period
 * with a correction to an earlier one, or carry a value through an explicit gap. */
export function alignObservations(
  rows: readonly Pick<StudyBar, "time">[], observations: Observation[], input: FieldInput,
): IndicatorValuePoint[] {
  const points: IndicatorValuePoint[] = [];
  if (input.window) observations = releasedWindow(input.window, input.field, observations);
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

export type LayerPoints = Record<string, IndicatorValuePoint[]>;

export function projectLayers(
  definition: IndicatorDefinition, indicator: IndicatorEntry, points: LayerPoints,
  error: string | null, rows: readonly Pick<StudyBar, "time">[],
) {
  const { layers, plot, title, color } = indicator.configuration;
  const markers: IndicatorMarker[] = [], fills: IndicatorFill[] = [];
  const preset = extensionPreset(indicator);
  const pane = layers?.pane === "main" ? "main" : "separate";
  const visible = (id: string) => definition.visible !== false && definition.params?.["show_" + id] !== false;
  const key = (id: string) => definition.id + ":" + id;
  const tint = (p: { id: string; color: string }) => {
    const chosen = definition.params?.["color_" + p.id];
    return typeof chosen === "string" && /^#[0-9a-f]{6}$/i.test(chosen)
      ? chosen + p.color.slice(7) : p.color;
  };
  const lines = [{ id: "value", title, plot, color }, ...layers?.plots ?? []].filter(p => visible(p.id)).map(p => {
    const data = points[p.id] ?? [];
    return { pane, overlay: pane === "main", id: key(p.id), localId: p.id, name: p.title, outputName: p.id,
      type: p.plot, color: tint(p), latestValueMissing: data.at(-1)?.time !== rows.at(-1)?.time,
      data: p.plot === "line" ? lineSegments(data, rows) : data };
  });
  for (const m of layers?.markers ?? []) {
    if (!visible(m.id)) continue;
    const data = (points[m.id] ?? []).map(({ time }) => ({ time, shape: m.shape, color: tint(m),
      position: m.shape === "arrowUp" ? "belowBar" : "aboveBar", text: m.title }));
    if (data.length) markers.push({ indicatorId: definition.id, id: key(m.id), pane, data });
  }
  for (const band of layers?.fills ?? []) {
    if (!visible(band.id) || !visible(band.from) || !visible(band.to)) continue;
    const first = new Set(points[band.from]?.map(p => p.time));
    const second = new Set(points[band.to]?.map(p => p.time));
    // The chart adapter uses the right endpoint's color for each fill segment.
    const shade = tint(band);
    let continuous = false;
    const colorData = rows.flatMap(({ time }) => {
      const adjacent = continuous;
      continuous = first.has(time) && second.has(time);
      return continuous ? [{ time, color: adjacent ? shade : "transparent" }] : [];
    });
    if (colorData.length) fills.push({ indicatorId: definition.id, pane, id: key(band.id),
      plot1_id: key(band.from), plot2_id: key(band.to), color: shade, colorData });
  }
  const projected: IndicatorDefinition = { ...definition, name: title, lines, error,
    paneTarget: preset.paneTarget, paramSchema: preset.paramSchema };
  return { projected, markers, fills };
}
