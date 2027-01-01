/** Resolve only references in one accepted package. No payload is a UI callback. */
import type { Extension, Market, SeriesEntry } from "./extensionCatalog.js";
import type { Workspace } from "./workspaceCatalog.js";
import { name, positive, record, validArchive, type ReleaseArchive } from "./extensionValidation.js";

export type EventSource = {
  pluginId: string;
  id: string;
  instanceId: string;
  approvalId?: string;
  archive: ReleaseArchive;
  configuration: { title: string; bindings: (Market & { asset: string })[] };
};
type Control = {
  pluginId: string; id: string; viewKey: string; title: string; command: string;
};
export type EventLayer = Control & {
  view: "markers"; source: EventSource;
  shape: "circle" | "square" | "arrowUp" | "arrowDown";
  position: "aboveBar" | "belowBar"; text: "title" | "value"; color: string;
};
export type EventPanel = Control & { view: "events"; source: EventSource };
export type HeatPanel = Control & {
  view: "heatmap"; source: SeriesEntry; assets: string[]; field: string; unit: string; scale: number; maxAgeMs: number;
};
export type Presentation = EventLayer | EventPanel | HeatPanel | Workspace;

type Wire = {
  pluginId: string; id: string; kind: string; entryId: string; instanceId: string;
  viewKey: string; configuration: Record<string, unknown> & { title: string };
  archive?: unknown; approvalId?: unknown;
};

const label = (v: unknown): v is string =>
  typeof v === "string" && !!v.trim() && [...v].length <= 80 && !/[\p{Cc}\p{Cf}]/u.test(v);

function valid(value: unknown): value is Wire {
  return record(value) && name(value.pluginId) && name(value.id) && name(value.entryId) && name(value.instanceId)
    && typeof value.viewKey === "string" && /^sha256:[a-f0-9]{64}$/.test(value.viewKey)
    && record(value.configuration) && label(value.configuration.title)
    && ["event-source/1", "chart-layer/1", "panel/1", "menu-item/1"].includes(String(value.kind));
}

function calendar(item: Wire): EventSource | null {
  const { id, instanceId, pluginId, archive, approvalId, configuration: { title, bindings } } = item;
  if (!validArchive(archive) || archive.assets.reduce((n, a) => n + a.count, 0) > 256
      || (archive.approved ? typeof approvalId !== "string" || !/^[a-f0-9]{32}$/.test(approvalId) : approvalId !== undefined)
      || !Array.isArray(bindings) || !bindings.length || bindings.length > 128
      || !bindings.every((b: unknown): b is Market & { asset: string } =>
        record(b) && [b.symbol, b.marketType, b.exchange, b.asset].every(label)
        && archive.assets.some(a => a.asset === b.asset))
      || new Set(bindings.map(b => JSON.stringify([b.exchange, b.marketType, b.symbol]))).size !== bindings.length)
    return null;
  return { id, instanceId, pluginId, archive, configuration: { title, bindings },
    ...(typeof approvalId === "string" ? { approvalId } : {}) };
}

function resolve(bundle: Wire[], services: Extension[]): Presentation[] {
  if (bundle.length > 16 || new Set(bundle.map(v => v.id)).size !== bundle.length
    || bundle.some(item => services.some(s => s.pluginId === item.pluginId && s.id === item.id))) return [];
  const result: Presentation[] = [];
  const targets = new Set<string>();
  for (const menu of bundle) {
    if (menu.kind !== "menu-item/1" || menu.configuration.slot !== "chart.extensions") continue;
    const target = bundle.find(t => t.id === menu.configuration.target && t.entryId === menu.entryId
      && t.instanceId === menu.instanceId && (t.kind === "panel/1" || t.kind === "chart-layer/1"));
    if (!target || targets.has(target.id)) return [];
    targets.add(target.id);
    const { pluginId, id, viewKey, configuration: c } = target;
    const control = { pluginId, id, viewKey, title: c.title, command: menu.configuration.title };
    if (target.kind === "panel/1" && c.view === "heatmap") {
      const source = services.find((s): s is SeriesEntry => s.kind === "series-provider/1" && s.pluginId === pluginId
        && s.instanceId === target.instanceId && s.id === c.source && s.configuration.timing === "published");
      const field = source?.configuration.fields.find(f => f.id === c.field);
      if (!source || !field || !Array.isArray(c.assets) || !c.assets.length || c.assets.length > 24
        || new Set(c.assets).size !== c.assets.length
        || !c.assets.every((v: unknown): v is string => label(v) && source.configuration.bindings.some(b => b.asset === v))
        || typeof c.scale !== "number" || !(c.scale > 0 && c.scale <= Number.MAX_SAFE_INTEGER)
        || !positive(c.maxAgeMs, 366 * 86400000)) return [];
      result.push({ ...control, view: "heatmap", source, assets: c.assets, scale: c.scale, field: field.id,
        unit: field.unit, maxAgeMs: Number(c.maxAgeMs) });
      continue;
    }
    const entry = bundle.find(t => t.kind === "event-source/1" && t.id === c.source
      && t.entryId === target.entryId && t.instanceId === target.instanceId);
    const source = entry && calendar(entry);
    if (!source) return [];
    if (target.kind === "panel/1" && c.view === "events") {
      result.push({ ...control, view: "events", source });
    } else if (target.kind === "chart-layer/1" && (c.position === "aboveBar" || c.position === "belowBar")
      && (c.text === "title" || c.text === "value") && typeof c.color === "string" && /^#[a-f0-9]{6}$/i.test(c.color)
      && (c.shape === "circle" || c.shape === "square" || c.shape === "arrowUp" || c.shape === "arrowDown")) {
      result.push({ ...control, view: "markers", source, shape: c.shape, position: c.position,
        text: c.text, color: c.color });
    } else return [];
  }
  return result;
}

/** A malformed presentation cannot take down another publisher or the indicator picker. */
export function presentationsFor(raw: unknown, services: Extension[]): Presentation[] {
  if (!Array.isArray(raw)) return [];
  const bundles = new Map<string, Wire[]>();
  const invalid = new Set<string>();
  for (const item of raw) {
    if (!valid(item)) {
      if (record(item) && name(item.pluginId)) invalid.add(item.pluginId);
      continue;
    }
    const bundle = bundles.get(item.pluginId) ?? [];
    if (bundle.length < 16) bundle.push(item);
    else invalid.add(item.pluginId);
    bundles.set(item.pluginId, bundle);
  }
  const controls = [...bundles].flatMap(([owner, bundle]) => invalid.has(owner) ? [] : resolve(bundle, services));
  const keys = new Set<string>();
  return controls.filter(c => {
    if (keys.has(c.viewKey)) return false;
    keys.add(c.viewKey);
    return true;
  });
}

export function eventSources(views: Presentation[]): EventSource[] {
  const unique = new Map<string, EventSource>();
  for (const view of views) {
    if (view.view === "events" || view.view === "markers") unique.set(view.pluginId + ":" + view.source.id, view.source);
  }
  return [...unique.values()];
}
