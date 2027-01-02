import { isSurface, type Surface } from "./publicProtocol.js";
import { name, positive, record } from "./extensionValidation.js";
import { acceptsVersion, label, party, type ServiceLink } from "./serviceLinks.js";

export type Value = number | string | boolean;
type Input = { id: string; type: "text" | "integer" | "boolean"; choices: Value[] };
type Column = { id: string; type: Input["type"] | "number"; unit: string };
export type Method = Omit<ServiceLink, "request"> & {
  protocol: number | null;
  request: {
    title: string; provider: string; version: string; beforeVersion?: string; service: string;
    mode: "query" | "subscription" | "command"; intervalMs?: number;
    inputs: Input[]; outputs: Column[]; maxRows: number; protocol: { min: number; max: number };
  };
};
type Control = Input & { title: string; default: Value };
export type Widget = {
  id: string; title: string; method: string; view: "metrics" | "table" | "button" | "trend" | "surface";
  columns: string[]; link: Method; surface?: Surface;
};
export type Workspace = {
  view: "workspace"; pluginId: string; id: string; instanceId: string; viewKey: string;
  title: string; command: string; controls: Control[]; widgets: Widget[];
  packageIdentity?: { generation: number; packageSha256: string };
};

const key = (x: unknown): x is string =>
  name(x) && /^[a-z][a-z0-9]{0,31}$/.test(x) && x !== "constructor" && x !== "prototype";
const unique = (ids: string[]) => ids.length === new Set(ids).size;
export function scalar(x: unknown, type: unknown) {
  if (type === "text") return label(x);
  if (type === "integer") return Number.isSafeInteger(x);
  if (type === "number") return typeof x === "number" && Math.abs(x) <= Number.MAX_SAFE_INTEGER;
  return type === "boolean" && typeof x === "boolean";
}
function input(x: unknown): x is Input {
  return record(x) && key(x.id) && x.type !== "number" && Array.isArray(x.choices) && x.choices.length > 0
    && x.choices.length <= 32 && new Set(x.choices).size === x.choices.length && x.choices.every(v => scalar(v, x.type));
}

function valid(value: unknown): value is Method {
  if (!record(value) || !name(value.pluginId) || !name(value.id) || typeof value.approved !== "boolean"
    || (value.remembered !== undefined && (typeof value.remembered !== "boolean" || (value.remembered && !value.approved)))
    || typeof value.reviewId !== "string" || !/^[0-9a-f]{32}$/.test(value.reviewId)
    || !party(value.consumer) || value.consumer.pluginId !== value.pluginId
    || !(value.provider === null || party(value.provider))
    || !(value.reason === null || value.reason === "SERVICE_VERSION" || value.reason === "SERVICE_SCOPE"
      || value.reason === "SERVICE_UNAVAILABLE") || (value.approved && value.reason !== null)) return false;
  const c = value.request;
  return record(c) && label(c.title) && name(c.service) && name(c.provider) && c.provider !== value.pluginId
    && acceptsVersion(c) && (value.provider === null || value.provider.pluginId === c.provider)
    && (c.mode === "query" || c.mode === "command" || (c.mode === "subscription"
      && positive(c.intervalMs, 60000) && Number(c.intervalMs) >= 1000))
    && record(c.protocol) && positive(c.protocol.max, 65535) && positive(c.protocol.min, Number(c.protocol.max))
    && (value.reason !== null || (!!value.provider && acceptsVersion(c, value.provider.version) && positive(value.protocol, Number(c.protocol.max))
      && Number(value.protocol) >= Number(c.protocol.min)))
    && Array.isArray(c.inputs) && c.inputs.length <= 4 && c.inputs.every(input) && unique(c.inputs.map(v => v.id))
    && positive(c.maxRows, 64) && Array.isArray(c.outputs) && c.outputs.length > 0 && c.outputs.length <= 8
    && c.outputs.every((col: unknown): col is Column => record(col) && key(col.id) && label(col.unit)
      && (col.type === "boolean" || col.type === "text" || col.type === "integer" || col.type === "number"))
    && unique(c.outputs.map(v => v.id));
}

export function methodLinks(raw: unknown): Method[] {
  if (!Array.isArray(raw) || raw.length > 4096) return [];
  const links = (raw as unknown[]).filter(valid);
  const ids = new Map<string, number>();
  for (const m of links) {
    const id = m.pluginId + ":" + m.id;
    ids.set(id, (ids.get(id) ?? 0) + 1);
  }
  return links.filter(m => ids.get(m.pluginId + ":" + m.id) === 1);
}

function resolve(raw: unknown, links: Method[]): Workspace | null {
  if (!record(raw) || !name(raw.pluginId) || !name(raw.id) || !name(raw.instanceId)
    || raw.kind !== "workspace/1" || typeof raw.viewKey !== "string" || !/^sha256:[a-f0-9]{64}$/.test(raw.viewKey)) return null;
  const c = raw.configuration;
  if (!record(c) || !label(c.title) || !Array.isArray(c.controls) || c.controls.length > 4
    || !c.controls.every((p: unknown): p is Control => input(p) && "title" in p && label(p.title)
      && "default" in p && p.choices.some(v => v === p.default))
    || !unique(c.controls.map(k => k.id)) || !Array.isArray(c.widgets) || !positive(c.widgets.length, 8)) return null;
  const controls = c.controls;
  const widgets: Widget[] = [];
  let packageIdentity: Workspace["packageIdentity"];
  const surfaces = new Set<string>();
  for (const w of c.widgets as unknown[]) {
    if (!record(w) || !key(w.id) || !label(w.title) || !name(w.method) || !Array.isArray(w.columns)
        || !positive(w.columns.length, 8) || !w.columns.every(key) || !unique(w.columns)
        || (w.view !== "metrics" && w.view !== "trend" && w.view !== "button" && w.view !== "table" && w.view !== "surface")) return null;
    const link = links.find(m => m.pluginId === raw.pluginId && m.id === w.method);
    if (!link || (w.view === "button") !== (link.request.mode === "command")
      || !w.columns.every(id => link.request.outputs.some(field => field.id === id))
      || (w.view === "trend" && (w.columns.length !== 1 || !link.request.outputs.some(f =>
        f.id === (w.columns as string[])[0] && (f.type === "number" || f.type === "integer"))))
      || !link.request.inputs.every(f => controls.some(k => f.id === k.id && f.type === k.type
        && JSON.stringify(f.choices) === JSON.stringify(k.choices)))) return null;
    let surface: Surface | undefined;
    if (w.view === "surface") {
      const owner = raw.identity;
      if (!isSurface(w.surface) || !record(owner) || owner.pluginId !== raw.pluginId
          || !Number.isSafeInteger(owner.generation) || Number(owner.generation) < 1
          || typeof owner.packageSha256 !== "string" || !/^sha256:[a-f0-9]{64}$/.test(owner.packageSha256)
          || surfaces.has(w.surface.entryId)) return null;
      surface = w.surface;
      const { focusColumn, markets } = surface;
      if (focusColumn !== undefined || markets !== undefined) {
        if (!focusColumn || !markets || !w.columns.includes(focusColumn)
            || !link.request.outputs.some(f => f.id === focusColumn && f.type === "text")
            || !unique(markets.map(m => m.key))
            || !markets.every(m => label(m.key) && [m.symbol, m.marketType, m.exchange]
              .every(v => /^[a-zA-Z0-9][a-zA-Z0-9._:-]{0,63}$/.test(v)))) return null;
      }
      surfaces.add(surface.entryId);
      packageIdentity = { packageSha256: owner.packageSha256, generation: Number(owner.generation) };
    } else if (w.surface !== undefined) return null;
    widgets.push({ id: w.id, title: w.title, view: w.view, columns: w.columns, method: w.method, link,
      ...(surface ? { surface } : {}) });
  }
  if (!unique(widgets.map(w => w.method)) || !unique(widgets.map(w => w.id))) return null;
  return { view: "workspace", pluginId: raw.pluginId, id: raw.id, instanceId: raw.instanceId,
    viewKey: raw.viewKey, command: c.title, title: c.title, widgets, controls, ...(packageIdentity ? { packageIdentity } : {}) };
}

export function workspacesFor(raw: unknown, methods: Method[]): Workspace[] {
  if (!Array.isArray(raw) || raw.length > 4096) return [];
  const workspaces = (raw as unknown[]).flatMap(r => resolve(r, methods) ?? []);
  return unique(workspaces.map(w => w.viewKey)) ? workspaces : [];
}
