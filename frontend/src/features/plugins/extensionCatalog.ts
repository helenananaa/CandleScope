import { useSyncExternalStore } from "react";
import { t, type LocaleId } from "../../i18n/index.js";
import { PluginPlatformApiError, pluginManagementAvailable, unifiedBackgroundRequest } from "./pluginPlatformApi.js";

export function extensionError(error: unknown): string {
  return error instanceof PluginPlatformApiError && error.code ? error.code : "SERVICE_UNAVAILABLE";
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
    case "INVALID_PARAMETERS": return t("unified.series.invalidParams", {}, locale);
    case "INVALID_DATA": return t("unified.series.invalidData", {}, locale);
    case "ACTIVATION_CHANGED": return t("unified.series.changed", {}, locale);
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
  modes: ["live"];
};
export type SeriesEntry = Entry & {
  kind: "series-provider/1";
  configuration: {
    title: string;
    bindings: (Market & { asset: string })[];
    fields: { id: string; unit: string }[];
    timing: "period-end" | "published";
    cacheTtlSeconds: number;
  };
};
export type FieldInput = { type: "series"; source: string; field: string; maxAgeMs: number };
export type CloseInput = { type: "close"; window: number };
export type IndicatorEntry = Entry & {
  kind: "indicator/1";
  configuration: {
    title: string;
    plot: "line" | "histogram";
    color: string;
    input: FieldInput | CloseInput;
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
export type SeriesRead = { observations: Observation[]; observedAtMs: number; asset: string };

const record = (value: unknown): value is Record<string, unknown> =>
  !!value && typeof value === "object" && !Array.isArray(value);
const name = (value: unknown): value is string =>
  typeof value === "string" && /^[a-z0-9][a-z0-9._-]{0,127}$/.test(value);
const positive = (value: unknown, limit: number) =>
  typeof value === "number" && Number.isSafeInteger(value) && value > 0 && value <= limit;

function validEntry(item: unknown): item is Extension {
  if (!record(item) || !name(item.pluginId) || !name(item.id) || !name(item.instanceId)
    || typeof item.credentialRevision !== "string" || !Array.isArray(item.modes)
    || item.modes.length !== 1 || item.modes[0] !== "live") return false;
  const c = item.configuration;
  // Match the SDK's code-point bound even when a title contains astral characters.
  if (!record(c) || typeof c.title !== "string" || !c.title || [...c.title].length > 80) return false;
  if (item.kind === "series-provider/1") {
    return positive(c.cacheTtlSeconds, 86400) && (c.timing === "published" || c.timing === "period-end")
      && Array.isArray(c.bindings) && c.bindings.length > 0 && c.bindings.length <= 128 && c.bindings.every((b: unknown) =>
        record(b) && [b.exchange, b.marketType, b.symbol, b.asset].every(v => typeof v === "string"))
      && Array.isArray(c.fields) && c.fields.length > 0 && c.fields.length <= 16 && c.fields.every((f: unknown) =>
        record(f) && name(f.id) && typeof f.unit === "string");
  }
  if (item.kind !== "indicator/1" || (c.plot !== "line" && c.plot !== "histogram")
    || typeof c.color !== "string" || !/^#[0-9a-f]{6}$/i.test(c.color) || !record(c.input)) return false;
  if (c.input.type === "series") return c.parameters === undefined
    && name(c.input.source) && name(c.input.field) && positive(c.input.maxAgeMs, 366 * 86400000);
  return c.input.type === "close" && positive(c.input.window, 2048)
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
  return items;
}

async function read(item: Extension, input: object, signal: AbortSignal) {
  const { pluginId, id, instanceId, credentialRevision } = item;
  const raw = await unifiedBackgroundRequest("/extensions/read", {
    pluginId, id, instanceId, credentialRevision, mode: "live", ...input,
  }, signal);
  if (!record(raw) || raw.instanceId !== instanceId || raw.id !== id || !record(raw.result))
    throw new Error("Invalid extension receipt");
  return raw.result;
}

const numeric = (value: unknown): value is number | null => value === null || Number.isFinite(value);

export async function fetchSeries(item: SeriesEntry, market: Market, signal: AbortSignal): Promise<SeriesRead> {
  const result = await read(item, { market }, signal);
  return parseSeries(item, market, result);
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
    throw new Error("Invalid series result");
  return { observations, asset, observedAtMs };
}

export async function computeClose(
  item: IndicatorEntry, close: number[], params: Record<string, unknown>, signal: AbortSignal,
): Promise<(number | null)[]> {
  const { values } = await read(item, { close, params }, signal);
  if (!Array.isArray(values) || values.length !== close.length || !values.every(numeric))
    throw new Error("Invalid calculation result");
  return values;
}

// A single demand-driven catalog for open pickers, previews and active charts.
// No desktop credentials or stale activation ids are persisted in a workspace.
type Catalog = { items: Extension[]; state: "loading" | "ready" | "unavailable" };
const unavailable: Catalog = { items: [], state: "unavailable" };
const loading: Catalog = { items: [], state: "loading" };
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
    if (next.state !== snapshot.state || JSON.stringify(snapshot.items) !== JSON.stringify(next.items)) {
      snapshot = next;
      for (const notify of listeners) notify();
    }
    if (!controller.signal.aborted) timer = setTimeout(refresh, 5000);
  };
  void unifiedBackgroundRequest("/extensions", {}, controller.signal)
    .then(raw => publish({ state: "ready", items: parseExtensions(raw) }))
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
const readSnapshot = () => snapshot;
const disabled = () => unavailable;
export function useExtensionCatalog(enabled: boolean): Catalog {
  const active = enabled && pluginManagementAvailable();
  return useSyncExternalStore(active ? subscribe : noop, active ? readSnapshot : disabled, disabled);
}
