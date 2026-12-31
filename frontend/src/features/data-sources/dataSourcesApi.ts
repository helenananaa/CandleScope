import { managementSession } from "../../desktop/managementSession.js";

/** Where the key a source uses now comes from. */
export type CredentialOrigin = "saved" | "environment";

export interface DataSourceField {
  id: string;
  saved: boolean;
  /** At most the last four characters of the saved key. */
  savedHint: string | null;
  savedAtMs: number | null;
  savedError: string | null;
  environmentVariable: string;
  environmentSet: boolean;
  active: CredentialOrigin | null;
  activeHint: string | null;
}

export interface DataSourceStatus {
  id: string;
  name: string;
  signupUrl: string;
  fields: DataSourceField[];
}

/** One key a data source plugin declared (ADR-DATA-002 D6b); plugin keys have no environment variable. */
export interface PluginDataSourceField {
  id: string;
  /** The plugin's name for the key; null once the plugin no longer declares it. */
  label: string | null;
  /** False for a key the plugin no longer declares (removed by an update, or the plugin is gone): remove only. */
  declared: boolean;
  saved: boolean;
  savedHint: string | null;
  savedAtMs: number | null;
  savedError: string | null;
  active: "saved" | null;
  activeHint: string | null;
}

export interface PluginDataSourceStatus {
  /** `<plugin id>:<exchange>` */
  id: string;
  pluginId: string;
  exchange: string;
  name: string;
  /** False for keys kept after their plugin was turned off or uninstalled: they can only be removed. */
  registered: boolean;
  quotas: { ratePerMinute?: number; realtimeSymbols?: number } | null;
  fields: PluginDataSourceField[];
}

export interface DataSourcesStatus {
  schemaVersion: 1;
  vaultAvailable: boolean;
  error: string | null;
  loaded: boolean;
  /** A save or removal is still running on the service (its request may have timed out). */
  changing: boolean;
  deletionPending: boolean;
  sources: DataSourceStatus[];
  pluginSources: PluginDataSourceStatus[];
}

/** Whether every key of a built-in source is in use, saved or from the environment. */
export function everyKeyInUse(status: DataSourcesStatus, sourceId: string): boolean {
  const source = status.sources.find((item) => item.id === sourceId);
  return Boolean(source && source.fields.length > 0 && source.fields.every((field) => field.active));
}

/** The keys a built-in source uses now, as one value that changes whenever one of them does. */
export function keysInUse(source: DataSourceStatus): string {
  return source.fields.map((field) => [
    field.id, field.active ?? "", field.activeHint ?? "", field.active === "saved" ? field.savedAtMs ?? "" : "",
  ].join(":")).join("|");
}

/** Runs one key change after the ones before it and shows the status it returns. */
export type KeyChange = (change: () => Promise<DataSourcesStatus>) => Promise<DataSourcesStatus>;

/** Runs work one piece at a time, in the order it was handed over; a failure does not stop the rest. */
export function serialQueue(): <T>(work: () => Promise<T>) => Promise<T> {
  let tail: Promise<unknown> = Promise.resolve();
  return (work) => {
    const run = tail.then(work);
    tail = run.catch(() => undefined);
    return run;
  };
}

export interface CreditUsage { used: number | null; limit: number }

export interface DataSourceCheck {
  ok: true;
  source: CredentialOrigin | "mixed";
  checkedAtMs: number;
  usage: {
    plan: string | null;
    minuteCredits: CreditUsage;
    dailyCredits: CreditUsage | null;
    websocketSymbols: number;
  };
}

export class DataSourceApiError extends Error {
  constructor(readonly code: string, readonly retryAfterSeconds: number | null = null) {
    super(code);
    this.name = "DataSourceApiError";
  }
}

const HINT_MAX = 4;
const CODE = /^[A-Z][A-Z0-9_]{1,79}$/;

function record(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}
function nullableString(value: unknown): value is string | null { return value === null || typeof value === "string"; }
function count(value: unknown): value is number { return typeof value === "number" && Number.isSafeInteger(value) && value >= 0; }
function nullableCount(value: unknown): value is number | null { return value === null || count(value); }
/** A hint is never more than a few characters: a longer value would be a key. */
function hint(value: unknown): value is string | null {
  return value === null || (typeof value === "string" && value.length >= 1 && value.length <= HINT_MAX);
}
function nullableCode(value: unknown): value is string | null {
  return value === null || (typeof value === "string" && CODE.test(value));
}

/** "••••WXYZ" for a hint, "••••" without one. */
export function maskedKey(value: string | null): string {
  return `••••${value ?? ""}`;
}

export function dataSourceSession() {
  return managementSession("/api/v1/data-sources");
}

async function request(path: string, method: "GET" | "POST", userAction?: string, payload?: unknown): Promise<unknown> {
  const session = dataSourceSession();
  if (!session) throw new DataSourceApiError("DESKTOP_SESSION_REQUIRED");
  const headers: Record<string, string> = { "X-CandleScope-Plugin-Session": session.sessionToken };
  if (method === "POST") {
    headers["Content-Type"] = "application/json";
    headers["X-CandleScope-CSRF"] = session.csrfToken;
    headers["X-CandleScope-User-Action"] = `data-sources.${userAction ?? "change"}`;
  }
  let response: Response;
  try {
    response = await fetch(`${session.base}${path}`, {
      method, headers, credentials: "omit", cache: "no-store", redirect: "error",
      ...(method === "POST" ? { body: JSON.stringify(payload ?? {}) } : {}),
      signal: AbortSignal.timeout(30_000),
    });
  } catch {
    throw new DataSourceApiError("DATA_SOURCES_NETWORK_UNAVAILABLE");
  }
  const value: unknown = await response.json().catch(() => null);
  if (!response.ok) {
    const error = record(value) && record(value.error) ? value.error : null;
    const code = error && typeof error.code === "string" && CODE.test(error.code) ? error.code : "DATA_SOURCES_UNAVAILABLE";
    const retry = error && count(error.retryAfterSeconds) ? error.retryAfterSeconds : null;
    throw new DataSourceApiError(code, retry);
  }
  if (userAction === "save" || userAction === "remove") {
    globalThis.dispatchEvent?.(new Event("candlescope:extensions-changed"));
  }
  return value;
}

function validField(value: unknown): value is DataSourceField {
  return record(value) && typeof value.id === "string" && typeof value.saved === "boolean"
    && hint(value.savedHint) && nullableCount(value.savedAtMs) && nullableCode(value.savedError)
    && typeof value.environmentVariable === "string" && /^[A-Z][A-Z0-9_]{1,127}$/.test(value.environmentVariable)
    && typeof value.environmentSet === "boolean"
    && (value.active === null || value.active === "saved" || value.active === "environment")
    && hint(value.activeHint);
}

function validPluginField(value: unknown): value is PluginDataSourceField {
  return record(value) && typeof value.id === "string" && nullableString(value.label)
    && typeof value.declared === "boolean" && typeof value.saved === "boolean" && hint(value.savedHint) && nullableCount(value.savedAtMs)
    && nullableCode(value.savedError) && (value.active === null || value.active === "saved") && hint(value.activeHint);
}

function validQuotas(value: unknown): boolean {
  if (value === null) return true;
  if (!record(value)) return false;
  const keys = Object.keys(value);
  return keys.length > 0 && keys.every((key) => (key === "ratePerMinute" || key === "realtimeSymbols") && count(value[key]));
}

function validPluginSource(value: unknown): value is PluginDataSourceStatus {
  return record(value) && typeof value.id === "string" && typeof value.pluginId === "string"
    && typeof value.exchange === "string" && typeof value.name === "string" && typeof value.registered === "boolean"
    && validQuotas(value.quotas) && Array.isArray(value.fields) && value.fields.every(validPluginField);
}

export function validateDataSourcesStatus(value: unknown): DataSourcesStatus {
  if (!record(value) || value.schemaVersion !== 1 || typeof value.vaultAvailable !== "boolean"
    || !nullableCode(value.error) || typeof value.loaded !== "boolean" || typeof value.deletionPending !== "boolean"
    || (value.changing !== undefined && typeof value.changing !== "boolean")
    || !Array.isArray(value.sources)
    || !value.sources.every((source: unknown) => record(source) && typeof source.id === "string"
      && typeof source.name === "string" && typeof source.signupUrl === "string"
      && Array.isArray(source.fields) && source.fields.every(validField))
    || (value.pluginSources !== undefined
      && !(Array.isArray(value.pluginSources) && value.pluginSources.every(validPluginSource)))) {
    throw new DataSourceApiError("DATA_SOURCES_RESPONSE_INVALID");
  }
  return { ...value, changing: value.changing ?? false, pluginSources: value.pluginSources ?? [] } as unknown as DataSourcesStatus;
}

/**
 * Reads the status again, once a second, while saved keys are still loading or
 * a key change is still running (a failed read counts as not settled), and
 * stops once settled, when started again or stopped, or once `budgetMs` has
 * passed: no read starts after that (each read is itself bounded by the
 * request timeout).
 */
export function statusFollower(
  read: () => Promise<DataSourcesStatus | null>,
  wait: (ms: number) => Promise<void> = (ms) => new Promise((resolve) => { setTimeout(resolve, ms); }),
  budgetMs = 120_000,
  now: () => number = Date.now,
) {
  let run = 0;
  return {
    async start(): Promise<void> {
      const mine = ++run;
      const deadline = now() + budgetMs;
      while (mine === run && now() < deadline) {
        const next = await read();
        if (mine !== run || (next && next.loaded && !next.changing)) return;
        await wait(1000);
      }
    },
    stop(): void { run += 1; },
  };
}

function credits(value: unknown): value is CreditUsage {
  return record(value) && nullableCount(value.used) && count(value.limit);
}

export function validateDataSourceCheck(value: unknown): DataSourceCheck {
  if (!record(value) || value.ok !== true || !["saved", "environment", "mixed"].includes(String(value.source))
    || !count(value.checkedAtMs) || !record(value.usage) || !nullableString(value.usage.plan)
    || !credits(value.usage.minuteCredits) || (value.usage.dailyCredits !== null && !credits(value.usage.dailyCredits))
    || !count(value.usage.websocketSymbols)) {
    throw new DataSourceApiError("DATA_SOURCES_RESPONSE_INVALID");
  }
  return value as unknown as DataSourceCheck;
}

const segment = (value: string) => encodeURIComponent(value);

export async function getDataSources(): Promise<DataSourcesStatus> {
  return validateDataSourcesStatus(await request("", "GET"));
}

export async function saveDataSourceKey(source: string, field: string, value: string): Promise<DataSourcesStatus> {
  return validateDataSourcesStatus(await request(`/${segment(source)}/credentials/${segment(field)}`, "POST", "save", { value }));
}

export async function removeDataSourceKey(source: string, field: string): Promise<DataSourcesStatus> {
  return validateDataSourcesStatus(await request(`/${segment(source)}/credentials/${segment(field)}/remove`, "POST", "remove"));
}

export async function checkDataSource(source: string): Promise<DataSourceCheck> {
  return validateDataSourceCheck(await request(`/${segment(source)}/check`, "POST", "check"));
}
