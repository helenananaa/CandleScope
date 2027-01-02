import { validWindow, type WindowPlan, type CandleInput } from "./windowIndicator.js";
import { useSyncExternalStore } from "react";
import { checkedOutputs, validBars, validLayers, type BarInput, type InputRow, type Layers } from "./indicatorLayers.js";
import { name, positive, record, validArchive, type ReleaseArchive } from "./extensionValidation.js";
import { presentationsFor, type Presentation } from "./presentationCatalog.js";
import { serviceLinks, type ServiceLink } from "./serviceLinks.js";
import { methodLinks, workspacesFor, type Method } from "./workspaceCatalog.js";
import { resolveScanners, type Screen } from "./scanModel.js";
import { t, type LocaleId } from "../../i18n/index.js";
import { PluginPlatformApiError, pluginManagementAvailable, unifiedBackgroundRequest } from "./pluginPlatformApi.js";

export function extensionError(error: unknown): string {
  if (error instanceof PluginPlatformApiError) {
    if (error.code) return error.code;
    if (error.status === 401 || error.status === 403) return "AUTH_REFUSED";
    if (error.status === 429) return "RATE_LIMITED";
    if (error.status === 408 || error.status === 504) return "TIMEOUT";
    if (error.status >= 400 && error.status < 500) return "INVALID_DATA";
  }
  if (error instanceof Error && error.name === "TimeoutError") return "TIMEOUT";
  return "SERVICE_UNAVAILABLE";
}

export function extensionMessage(code: string, source: string, locale: LocaleId): string {
  switch (code) {
    case "NO_COVERAGE": return t("indicator.unsupported", {}, locale);
    case "CREDENTIAL_MISSING": return [
      t("settings.title", {}, locale), t("settings.category.dataSources", {}, locale),
      t("dataSources.plugins.keyNeeded", {}, locale),
    ].join(" → ");
    case "AUTH_REFUSED": return t("unified.series.auth", {}, locale);
    case "RATE_LIMITED": return t("dataSources.error.rateLimited", { source }, locale);
    case "PAGE_LIMIT": case "INVALID_RANGE": return t("unified.page.limit", {}, locale);
    case "INVALID_PARAMETERS": return t("unified.series.invalidParams", {}, locale);
    case "INVALID_DATA": return t("unified.series.invalidData", {}, locale);
    case "ACTIVATION_CHANGED": return t("unified.series.changed", {}, locale);
    case "APPROVAL_STORAGE": return t("unified.update.vault", {}, locale);
    case "EVIDENCE_REQUIRED": return t("unified.history.required", {}, locale);
    case "CLOCK_HIDDEN": return t("unified.history.hidden", {}, locale);
    case "REPLAY_CHANGED": return t("unified.series.changed", {}, locale);
    case "SERVICE_SCOPE": return t("unified.service.scope", {}, locale);
    case "SERVICE_VERSION": return t("unified.service.version", {}, locale);
    case "SERVICE_APPROVAL": return t("unified.service.required", {}, locale);
    case "TIMEOUT": return t("serverError.timeout", {}, locale);
    case "BUSY": return t("unified.series.busy", {}, locale);
    default: return t("plugin.unavailable", {}, locale);
  }
}

export type Market = { exchange: string; marketType: string; symbol: string };
type Entry = {
  pluginId: string;
  id: string;
  instanceId: string;
  credentialRevision: string;
  modes: ["live"] | ["live", "alert"] | ["live", "replay", "backtest"] | ["live", "alert", "replay", "backtest"];
};
export type { ReleaseArchive } from "./extensionValidation.js";
export type ReleasePin = { snapshotId: string; approvalId: string };
export type SeriesEntry = Entry & {
  kind: "series-provider/1";
  archive?: ReleaseArchive;
  configuration: {
    title: string;
    bindings: (Market & { asset: string })[];
    fields: { id: string; unit: string }[];
    timing: "period-end" | "published";
    cacheTtlSeconds: number;
    paging?: { pageSize: number; maxPages: number; lookbackMs: number; incremental: boolean };
  };
};
export type FieldInput = { type: "series"; source: string; field: string; maxAgeMs: number; window?: WindowPlan };
export type CloseInput = { type: "close"; window: number };
export type IndicatorEntry = Entry & {
  kind: "indicator/1";
  signalId?: string;
  candleSnapshot?: string;
  history?: (ReleasePin & { asset: string })[];
  configuration: {
    title: string;
    plot: "line" | "histogram";
    color: string;
    input: FieldInput | CloseInput | BarInput | CandleInput;
    layers?: Layers;
    numericOutputs?: Record<string, string>;
    parameters?: { key: string; label: string; min: number; max: number; default: number }[];
  };
};
export type Extension = SeriesEntry | IndicatorEntry;
export type Observation = {
  eventTimeMs: number;
  availableAtMs: number | null;
  revision: number;
  values: Record<string, number | null>;
};
export type ReadRange = { startMs: number; endMs: number };
export type SeriesRead = { observations: Observation[]; observedAtMs: number; asset: string;
  paging?: { pages: number; incremental: boolean; endMs: number } };

function supportsMarket(source: SeriesEntry, market: Market): boolean {
  return source.configuration.bindings.some(b =>
    b.exchange === market.exchange && b.marketType === market.marketType && b.symbol === market.symbol);
}

export function releaseForMarket(indicator: IndicatorEntry, source: SeriesEntry, market: Market) {
  const asset = source.configuration.bindings.find(b =>
    b.exchange === market.exchange && b.marketType === market.marketType && b.symbol === market.symbol)?.asset;
  const ledger = source.archive?.assets.find(a => a.asset === asset);
  const found = indicator.history?.find(p => p.asset === asset);
  if (!source.archive?.approved || !found || !ledger || indicator.instanceId !== source.instanceId
      || indicator.pluginId !== source.pluginId || indicator.configuration.input.type !== "series"
      || indicator.configuration.input.source !== source.id) return null;
  const { snapshotId, approvalId } = found;
  return { ledger, pin: { snapshotId, approvalId } };
}

/** Replay a group from exactly the independently approved numeric projections. */
export function releaseOutputs(indicator: IndicatorEntry, source: SeriesEntry, market: Market, items: Extension[]) {
  const result: [string, ReleasePin][] = [];
  const outputs = indicator.configuration.numericOutputs ?? { value: indicator.id };
  for (const [key, id] of Object.entries(outputs)) {
    const item = items.find((v): v is IndicatorEntry =>
      v.kind === "indicator/1" && v.pluginId === indicator.pluginId && v.id === id);
    const pin = item && releaseForMarket(item, source, market)?.pin;
    if (!pin) return [];
    result.push([key, pin]);
  }
  return result;
}

/** Resolve generated fields within a package. The parent plot and each
 * individual output have different IDs even when their titles match. */
export function numericProjections(items: Extension[]) {
  return new Set(items.flatMap(item => item.kind === "indicator/1"
    ? Object.values(item.configuration.numericOutputs ?? {}).map(id => item.pluginId + ":" + id) : []));
}

export function marketSignals(items: Extension[], market: Market, mode: "alert" | "backtest" = "alert"): IndicatorEntry[] {
  return items.filter((entry): entry is IndicatorEntry => {
    if (entry.kind !== "indicator/1" || !entry.signalId || !entry.modes.some(m => m === mode)) return false;
    const input = entry.configuration.input;
    if (input.type === "candles") return !!entry.candleSnapshot;
    return input.type === "series" && items.some(s => s.kind === "series-provider/1"
      && s.pluginId === entry.pluginId && s.id === input.source && s.instanceId === entry.instanceId
      && s.configuration.timing === "published" && supportsMarket(s, market));
  });
}

function validEntry(item: unknown): item is Extension {
  if (!record(item) || !name(item.pluginId) || !name(item.id) || !name(item.instanceId)
    || typeof item.credentialRevision !== "string" || !Array.isArray(item.modes)
    || item.modes[0] !== "live") return false;
  const { history, signalId } = item;
  if (history !== undefined && (!signalId || !Array.isArray(history) || !history.length || history.length > 128
    || !history.every((p: unknown) => record(p) && typeof p.asset === "string" && typeof p.snapshotId === "string"
      && /^sha256:[0-9a-f]{64}$/.test(p.snapshotId) && typeof p.approvalId === "string"
      && /^[0-9a-f]{32}$/.test(p.approvalId)))) return false;
  if (signalId !== undefined && (typeof signalId !== "string" || !/^[a-f0-9]{64}$/.test(signalId))) return false;
  const modes = ["live", ...(signalId && item.modes.includes("alert") ? ["alert"] : []),
    ...(history || item.candleSnapshot ? ["replay", "backtest"] : [])];
  if (JSON.stringify(item.modes) !== JSON.stringify(modes)) return false;
  const c = item.configuration;
  // Match the SDK's code-point bound even when a title contains astral characters.
  if (!record(c) || typeof c.title !== "string" || !c.title || [...c.title].length > 80) return false;
  if (item.kind === "series-provider/1") {
    if (item.candleSnapshot !== undefined || signalId || (item.archive !== undefined && (!validArchive(item.archive) || c.timing !== "published"))) return false;
    if (c.paging !== undefined && (c.timing !== "published" || !record(c.paging)
        || !positive(c.paging.pageSize, 1024) || !positive(c.paging.maxPages, 16)
        || !positive(c.paging.lookbackMs, 366 * 86400000) || typeof c.paging.incremental !== "boolean")) return false;
    return positive(c.cacheTtlSeconds, 86400) && (c.timing === "published" || c.timing === "period-end")
      && Array.isArray(c.bindings) && c.bindings.length > 0 && c.bindings.length <= 128 && c.bindings.every((b: unknown) =>
        record(b) && [b.exchange, b.marketType, b.symbol, b.asset].every(v => typeof v === "string"))
      && Array.isArray(c.fields) && c.fields.length > 0 && c.fields.length <= 16 && c.fields.every((f: unknown) =>
        record(f) && name(f.id) && typeof f.unit === "string");
  }
  if (item.kind !== "indicator/1" || item.archive !== undefined || (c.plot !== "line" && c.plot !== "histogram")
    || typeof c.color !== "string" || !/^#[0-9a-f]{6}$/i.test(c.color) || !record(c.input)) return false;
  if (c.input.type === "candles" || item.candleSnapshot !== undefined) {
    return c.input.type === "candles" && typeof item.candleSnapshot === "string"
      && /^sha256:[a-f0-9]{64}$/.test(item.candleSnapshot) && !!signalId && item.modes.includes("alert")
      && !history && c.layers === undefined && c.parameters === undefined && c.numericOutputs === undefined
      && Object.keys(c.input).length === 3 && validWindow(c.input.window, true)
      && typeof c.input.field === "string" && ["open", "high", "low", "close", "volume"].includes(c.input.field);
  }
  if (c.layers !== undefined && (signalId || c.input.type === "close"
    || !validLayers(c.layers, c.input.type === "series", c.plot === "line"))) return false;
  if (c.input.type === "series") return c.parameters === undefined
    && (c.input.window === undefined || (!!signalId && validWindow(c.input.window) && !c.layers))
    && name(c.input.source) && name(c.input.field) && positive(c.input.maxAgeMs, 366 * 86400000);
  return !signalId && (c.input.type === "bars" ? !!c.layers && validBars(c.input, c.parameters)
    : c.input.type === "close" && positive(c.input.window, 2048))
    && (c.parameters === undefined || (Array.isArray(c.parameters) && c.parameters.length <= 8
      && c.parameters.every((p: unknown) => record(p) && name(p.key) && typeof p.label === "string"
        && [p.default, p.min, p.max].every(Number.isSafeInteger))));
}

export function parseExtensions(raw: unknown): Extension[] {
  if (!record(raw) || !Array.isArray(raw.contributions) || !raw.contributions.every(validEntry))
    throw new Error("Invalid extension catalog");
  const items = raw.contributions;
  if (new Set(items.map(item => item.pluginId + ":" + item.id)).size !== items.length)
    throw new Error("Duplicate extension identity");
  for (const item of items) {
    if (item.kind !== "indicator/1") continue;
    const { numericOutputs, input: spec, layers } = item.configuration;
    if (numericOutputs !== undefined) {
      if (!layers || spec.type !== "series" || !record(numericOutputs)) throw new Error("Invalid output map");
      const columns = [{ id: "value", field: spec.field }, ...layers.plots ?? []];
      if (Object.keys(numericOutputs).length !== columns.length ||
          new Set(Object.values(numericOutputs)).size !== columns.length) throw new Error("Invalid output count");
      for (const column of columns) {
        const output = items.find(v => v.pluginId === item.pluginId && v.id === numericOutputs[column.id]);
        if (output?.kind !== "indicator/1" || !output.signalId || output.instanceId !== item.instanceId || output.configuration.layers
            || output.configuration.input.type !== "series" || output.configuration.input.source !== spec.source
            || output.configuration.input.field !== column.field || output.configuration.input.maxAgeMs !== spec.maxAgeMs)
          throw new Error("Invalid output binding");
      }
    }
    if (!item.signalId || item.candleSnapshot) continue;
    const input = item.configuration.input;
    const source = items.find((entry): entry is SeriesEntry => entry.kind === "series-provider/1"
      && input.type === "series" && item.pluginId === entry.pluginId && entry.id === input.source
      && entry.instanceId === item.instanceId && entry.configuration.fields.some(f => f.id === input.field));
    if (source?.configuration.timing !== "published" || (!!item.history !== !!source.archive?.approved)
        || (!item.modes.some(m => m === "alert") && !source.archive?.sharedFrom))
      throw new Error("Invalid release source");
    if (item.history && (item.history.length !== source.archive?.assets.length
      || new Set(item.history.map(p => p.asset)).size !== item.history.length
      || new Set(item.history.map(p => p.snapshotId)).size !== item.history.length
      || item.history.some(p => !source.archive?.assets.some(a => a.asset === p.asset)
        || !source.configuration.bindings.some(b => b.asset === p.asset))))
      throw new Error("Invalid archive binding");
  }
  return items;
}

export async function readExtension(item: Extension, input: object, signal: AbortSignal) {
  const { pluginId, id, instanceId, credentialRevision } = item;
  const raw = await unifiedBackgroundRequest("/extensions/read", {
    pluginId, id, instanceId, credentialRevision, mode: "live", ...input,
  }, signal);
  if (!record(raw) || raw.instanceId !== instanceId || raw.id !== id || !record(raw.result))
    throw new PluginPlatformApiError("Invalid extension receipt", 422, "INVALID_DATA");
  return raw.result;
}

const numeric = (value: unknown): value is number | null => value === null || Number.isFinite(value);

export async function fetchSeries(item: SeriesEntry, market: Market, signal: AbortSignal, range?: ReadRange): Promise<SeriesRead> {
  if (!supportsMarket(item, market))
    throw new PluginPlatformApiError("Market is outside the declared series bindings", 409, "NO_COVERAGE");
  if (range && (!item.configuration.paging || !Number.isSafeInteger(range.startMs) || !Number.isSafeInteger(range.endMs)
    || range.startMs < 0 || range.startMs > range.endMs || range.endMs > Date.now()
    || range.endMs - range.startMs > item.configuration.paging.lookbackMs))
    throw new PluginPlatformApiError("Invalid series range", 400, "INVALID_RANGE");
  const result = await readExtension(item, { market, ...(range ? { range } : {}) }, signal);
  const data = parseSeries(item, market, result);
  if (range && (data.paging?.endMs !== range.endMs || data.paging.incremental
      || data.observations.some(r => r.eventTimeMs < range.startMs))) throw new PluginPlatformApiError("Invalid series window", 422, "INVALID_DATA");
  return data;
}

export function parseSeries(item: SeriesEntry, market: Market, result: Record<string, unknown>): SeriesRead {
  const { observations, asset, observedAtMs } = result;
  const binding = item.configuration.bindings.find(b =>
    b.exchange === market.exchange && b.marketType === market.marketType && b.symbol === market.symbol);
  const fields = item.configuration.fields;
  if (!binding || asset !== binding.asset || typeof observedAtMs !== "number" || !Number.isSafeInteger(observedAtMs)
    || observedAtMs < 0 || observedAtMs > 8_640_000_000_000_000
    || !Array.isArray(observations) || observations.length > 4096
    || !observations.every((row: unknown): row is Observation => {
      if (!record(row)) return false;
      const { values, eventTimeMs, availableAtMs, revision } = row;
      return typeof eventTimeMs === "number" && Number.isSafeInteger(eventTimeMs)
        && eventTimeMs >= 0 && eventTimeMs <= observedAtMs
        && typeof revision === "number" && Number.isSafeInteger(revision) && revision >= 0
        && record(values) && Object.keys(values).length === fields.length
        && fields.every(field => Object.hasOwn(values, field.id) && numeric(values[field.id]))
        && (item.configuration.timing === "published"
          ? typeof availableAtMs === "number" && Number.isSafeInteger(availableAtMs)
            && availableAtMs >= eventTimeMs && availableAtMs <= observedAtMs
          : availableAtMs === null);
    }))
    throw new PluginPlatformApiError("Invalid series result", 422, "INVALID_DATA");
  const policy = item.configuration.paging;
  if (!policy) return { observations, asset, observedAtMs };
  const p = result.paging;
  if (!record(p) || typeof p.pages !== "number" || !positive(p.pages, policy.maxPages)
    || typeof p.incremental !== "boolean" || (p.incremental && !policy.incremental)
    || typeof p.endMs !== "number" || !Number.isSafeInteger(p.endMs) || p.endMs < 0 || p.endMs > observedAtMs)
    throw new PluginPlatformApiError("Invalid series receipt", 422, "INVALID_DATA");
  const endMs = p.endMs;
  if (observations.some(row => row.eventTimeMs > endMs || row.eventTimeMs < endMs - policy.lookbackMs))
    throw new PluginPlatformApiError("Invalid series interval", 422, "INVALID_DATA");
  return { observations, asset, observedAtMs, paging: { pages: p.pages, incremental: p.incremental, endMs } };
}

export async function computeBars(
  item: IndicatorEntry, bars: InputRow[], params: Record<string, unknown>, signal: AbortSignal,
) {
  const { input, layers, parameters } = item.configuration;
  if (input.type !== "bars" || !layers) throw new PluginPlatformApiError("Invalid indicator", 422, "INVALID_DATA");
  const { outputs } = await readExtension(item, { bars, params }, signal);
  const warmup = typeof input.warmup === "number" ? input.warmup
    : Number(params[input.warmup] ?? parameters?.find(p => p.key === input.warmup)?.default);
  try {
    return checkedOutputs(layers, outputs, bars.length, warmup);
  } catch {
    throw new PluginPlatformApiError("Invalid study output", 422, "INVALID_DATA");
  }
}

export async function computeClose(
  item: IndicatorEntry, close: number[], params: Record<string, unknown>, signal: AbortSignal,
): Promise<(number | null)[]> {
  const { values } = await readExtension(item, { close, params }, signal);
  if (!Array.isArray(values) || values.length !== close.length || !values.every(numeric))
    throw new PluginPlatformApiError("Invalid calculation result", 422, "INVALID_DATA");
  return values;
}

// A single demand-driven catalog for open pickers, previews and active charts.
// No desktop credentials or stale activation ids are persisted in a workspace.
type Catalog = { items: Extension[]; presentations: Presentation[]; services: ServiceLink[]; methods: Method[]; scanners: Screen[];
  state: "loading" | "ready" | "unavailable" };
const unavailable: Catalog = { items: [], presentations: [], services: [], methods: [], scanners: [], state: "unavailable" };
const loading: Catalog = { ...unavailable, state: "loading" };
const listeners = new Set<() => void>();
let snapshot = loading;
let timer: ReturnType<typeof setTimeout> | undefined;
let pending: AbortController | undefined;

function refresh() {
  if (!listeners.size) return;
  clearTimeout(timer);
  pending?.abort();
  const controller = new AbortController();
  pending = controller;
  const publish = (next: Catalog) => {
    if (controller.signal.aborted) return;
    if (next.state !== snapshot.state || JSON.stringify(snapshot) !== JSON.stringify(next)) {
      snapshot = next;
      for (const notify of listeners) notify();
    }
    if (!controller.signal.aborted) timer = setTimeout(refresh, 5000);
  };
  void unifiedBackgroundRequest("/extensions", {}, controller.signal)
    .then(raw => {
      const items = parseExtensions(raw);
      const methods = methodLinks(record(raw) ? raw.services : null);
      publish({ state: "ready", items, methods, presentations: [
        ...presentationsFor(record(raw) ? raw.presentations : null, items),
        ...workspacesFor(record(raw) ? raw.workspaces : null, methods),
      ],
        scanners: resolveScanners(record(raw) ? raw.scanners : null, items),
        services: serviceLinks(record(raw) ? raw.services : null) });
    })
    .catch(() => publish(unavailable));
}

function subscribe(listener: () => void) {
  listeners.add(listener);
  if (listeners.size === 1) {
    window.addEventListener("focus", refresh);
    window.addEventListener("candlescope:extensions-changed", refresh);
    refresh();
  }
  return () => {
    listeners.delete(listener);
    if (!listeners.size) {
      window.removeEventListener("focus", refresh);
      window.removeEventListener("candlescope:extensions-changed", refresh);
      clearTimeout(timer);
      pending?.abort();
      snapshot = loading;
    }
  };
}

const noop = () => () => {};
// A replacement chart may render from the old snapshot before the previous
// document's last unsubscribe resets it. Never start work from that render.
export const currentCatalog = (value: Catalog) => value === snapshot && snapshot.state === "ready";
const readSnapshot = () => snapshot;
const disabled = () => unavailable;
export function useExtensionCatalog(enabled: boolean): Catalog {
  const active = enabled && pluginManagementAvailable();
  return useSyncExternalStore(active ? subscribe : noop, active ? readSnapshot : disabled, disabled);
}
