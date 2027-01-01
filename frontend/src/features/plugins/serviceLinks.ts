import type { Market } from "./extensionCatalog.js";
import { name, positive, record } from "./extensionValidation.js";

export type Party = {
  pluginId: string; version: string; packageSha256: string; generation: number;
  publisherId: string | null; publisherKeyId: string | null;
};
export type ServiceLink = {
  pluginId: string; id: string; reviewId: string; approved: boolean;
  indicators: string[];
  reason: null | "SERVICE_UNAVAILABLE" | "SERVICE_VERSION" | "SERVICE_SCOPE";
  consumer: Party; provider: Party | null;
  request: {
    title: string; mode: "live"; provider: string; version: string; service: string;
    field: string; unit: string; bindings: (Market & { asset: string })[];
  };
};

export function label(value: unknown): value is string {
  return typeof value === "string" && !!value.trim() && [...value].length <= 80 && !/[\p{Cc}\p{Cf}]/u.test(value);
}
export function version(value: unknown): value is string {
  return typeof value === "string" && value.length <= 128 && /^\d+\.\d+\.\d+(?:[-+][a-zA-Z0-9.+-]+)?$/.test(value);
}
export function party(x: unknown): x is Party {
  return record(x) && name(x.pluginId) && version(x.version) && positive(x.generation, Number.MAX_SAFE_INTEGER)
    && typeof x.packageSha256 === "string" && /^sha256:[0-9a-f]{64}$/.test(x.packageSha256)
    && ((x.publisherId === null && x.publisherKeyId === null) || (name(x.publisherId)
      && typeof x.publisherKeyId === "string" && /^hybrid1:[0-9a-f]{64}$/.test(x.publisherKeyId)));
}

function valid(value: unknown): value is ServiceLink {
  if (!record(value) || !name(value.pluginId) || !name(value.id) || typeof value.approved !== "boolean"
    || !Array.isArray(value.indicators) || value.indicators.length > 16 || !value.indicators.every(name)
    || new Set(value.indicators).size !== value.indicators.length
    || typeof value.reviewId !== "string" || !/^[0-9a-f]{32}$/.test(value.reviewId)
    || !party(value.consumer) || value.consumer.pluginId !== value.pluginId
    || !(value.provider === null || party(value.provider))
    || !(value.reason === null || value.reason === "SERVICE_VERSION" || value.reason === "SERVICE_SCOPE"
      || value.reason === "SERVICE_UNAVAILABLE") || (value.approved && value.reason !== null)) return false;
  const c = value.request;
  return record(c) && label(c.title) && c.mode === "live" && name(c.service) && name(c.provider)
    && c.provider !== value.pluginId && version(c.version) && name(c.field) && label(c.unit)
    && (value.provider === null || value.provider.pluginId === c.provider)
    && (value.reason !== null || value.provider?.version === c.version)
    && Array.isArray(c.bindings) && c.bindings.length > 0 && c.bindings.length <= 128
    && c.bindings.every((b: unknown) => record(b) && [b.exchange, b.marketType, b.symbol, b.asset].every(label));
}

/** Independently validate review metadata. No unchecked object becomes a grant. */
export function serviceLinks(raw: unknown): ServiceLink[] {
  if (!Array.isArray(raw) || raw.length > 4096) return [];
  const checked = (raw as unknown[]).filter(valid);
  const ids = checked.map(link => link.pluginId + ":" + link.id);
  const seen = new Set<string>();
  const duplicate = new Set<string>();
  for (const id of ids) {
    if (seen.has(id)) duplicate.add(id);
    seen.add(id);
  }
  return checked.filter(link => !duplicate.has(link.pluginId + ":" + link.id));
}

export function serviceStatus(link: Pick<ServiceLink, "approved" | "reason">) {
  if (link.reason === "SERVICE_UNAVAILABLE") return "unified.service.unavailable";
  if (link.reason === "SERVICE_VERSION") return "unified.service.version";
  if (link.reason === "SERVICE_SCOPE") return "unified.service.scope";
  return link.approved ? "unified.service.active" : "unified.service.required";
}
