import { name, positive, record } from "./extensionValidation.js";

export const barFields = ["timeMs", "open", "high", "low", "close", "volume", "closed"] as const;
export type BarField = typeof barFields[number];
export type BarInput = { type: "bars"; window: number; fields: BarField[]; warmup: number | string };
export type InputRow = Partial<Record<BarField, number | boolean>>;
export type LayerSamples = Record<string, (number | null)[]>;
type Layer = { id: string; title: string; color: string };
export type Layers = {
  pane: "main" | "sub";
  plots?: (Layer & { plot: "line" | "histogram" | "dots"; field?: string })[];
  markers?: (Layer & { shape: "arrowUp" | "arrowDown" })[];
  fills?: (Layer & { from: string; to: string })[];
};

export function validBars(input: Record<string, unknown>, params: unknown): boolean {
  const fields = input.fields;
  if (!positive(input.window, 512) || !Array.isArray(fields) || !fields.length
    || JSON.stringify(fields) !== JSON.stringify(barFields.filter(k => fields.includes(k)))) return false;
  const window = Number(input.window);
  const warmup = input.warmup;
  if (typeof warmup === "string") return Array.isArray(params) && params.some(p => record(p) && p.key === warmup
    && typeof p.min === "number" && p.min >= 0 && typeof p.max === "number" && p.max < window);
  return warmup === 0 || positive(warmup, window - 1);
}

export function validLayers(raw: unknown, series: boolean, line: boolean): raw is Layers {
  if (!record(raw) || (raw.pane !== "main" && raw.pane !== "sub")
    || Object.keys(raw).some(k => !["pane", "plots", "fills", "markers"].includes(k))) return false;
  const ids = new Set(["value"]);
  const lines = new Set(line ? ["value"] : []);
  for (const [kind, limit] of [["plots", 5], ["markers", 2], ["fills", 3]] as const) {
    const group = raw[kind];
    if (group === undefined) continue;
    if (!Array.isArray(group) || !group.length || group.length > limit) return false;
    for (const row of group) {
      if (!record(row) || !name(row.id) || !/^[a-z][a-z0-9]{0,31}$/.test(row.id)
        || ids.has(row.id) || ["constructor", "prototype"].includes(row.id)
        || typeof row.title !== "string" || !row.title || [...row.title].length > 80
        || typeof row.color !== "string"
        || !(kind === "fills" ? /^#[a-f0-9]{8}$/i : /^#[a-f0-9]{6}$/i).test(row.color)) return false;
      ids.add(row.id);
      if (kind === "plots") {
        if (row.plot !== "line" && row.plot !== "histogram" && row.plot !== "dots") return false;
        if (series ? !name(row.field) : row.field !== undefined) return false;
        if (row.plot === "line") lines.add(row.id);
      } else if (kind === "markers") {
        if (series || raw.pane !== "main" || (row.shape !== "arrowUp" && row.shape !== "arrowDown")) return false;
      } else if (!name(row.from) || !name(row.to) || row.from === row.to || !lines.has(row.from) || !lines.has(row.to))
        return false;
    }
  }
  return true;
}

export function checkedOutputs(layers: Layers, raw: unknown, count: number, warmup: number): LayerSamples {
  const ids = ["value", ...[...layers.plots ?? [], ...layers.markers ?? []].map(p => p.id)];
  if (!record(raw) || Object.keys(raw).length !== ids.length || !ids.every(id => {
    const samples = raw[id];
    return Array.isArray(samples) && samples.length === count
      && samples.every((v, i) => v === null || (i >= warmup && Number.isFinite(v)));
  })) throw new Error("Invalid study output");
  return raw as LayerSamples;
}
