import { API_BASE } from "../../services/apiConfig.js";
import { sharedControlRead, invalidateSharedControlRead } from "../../services/sharedControlRead.js";
import {
  parsePluginCatalog,
  parsePluginManagementDetail,
  parsePluginMarketplaceCatalog,
  parsePluginMarketplaceStatus,
} from "./pluginPlatformParsers.js";
import type {
  JsonValue,
  PluginCatalog,
  PluginCommandContribution,
  PluginManagementDetail,
  PluginMarketplaceApproval,
  PluginMarketplaceRollbackReview,
  PluginMarketplaceCatalog,
  PluginMarketplaceStatus,
  UnifiedCommandTarget,
} from "./pluginPlatformTypes.js";

interface PluginManagementBootstrapV1 {
  apiBase: string;
  sessionToken: string;
  csrfToken: string;
}

interface PluginManagementSession extends PluginManagementBootstrapV1 {
  apiBase: string;
}

declare global {
  interface Window {
    __CANDLESCOPE_PLUGIN_MANAGEMENT_V1__?: PluginManagementBootstrapV1;
  }
}

let managementSession: PluginManagementSession | null | undefined;

function publicPluginBase(): string {
  if (API_BASE.endsWith("/api/v1")) return `${API_BASE.slice(0, -"/api/v1".length)}/api/v2/plugins`;
  return `${API_BASE}/../v2/plugins`;
}

function loopback(hostname: string): boolean {
  return hostname === "localhost"
    || hostname === "::1"
    || /^127(?:\.[0-9]{1,3}){3}$/.test(hostname);
}

function consumeManagementSession(): PluginManagementSession | null {
  if (managementSession !== undefined) return managementSession;
  if (typeof window === "undefined") {
    managementSession = null;
    return managementSession;
  }
  const bootstrap = window.candlescopeDesktop?.getPluginManagementSession?.()
    ?? window.__CANDLESCOPE_PLUGIN_MANAGEMENT_V1__;
  delete window.__CANDLESCOPE_PLUGIN_MANAGEMENT_V1__;
  managementSession = null;
  if (!bootstrap || typeof bootstrap !== "object") return managementSession;
  const { apiBase, sessionToken, csrfToken } = bootstrap;
  if (
    typeof apiBase !== "string"
    || typeof sessionToken !== "string"
    || typeof csrfToken !== "string"
    || sessionToken === csrfToken
    || sessionToken.length < 32
    || sessionToken.length > 256
    || csrfToken.length < 32
    || csrfToken.length > 256
    || !/^https?:\/\//.test(apiBase)
  ) return managementSession;
  let url: URL;
  try {
    url = new URL(apiBase);
  } catch {
    return managementSession;
  }
  if (
    !["http:", "https:"].includes(url.protocol)
    || !loopback(url.hostname)
    || url.username
    || url.password
    || url.search
    || url.hash
    || !url.pathname.replace(/\/$/, "").endsWith("/api/v2/plugins")
  ) return managementSession;
  managementSession = {
    apiBase: url.toString().replace(/\/$/, ""),
    sessionToken,
    csrfToken,
  };
  return managementSession;
}

export function pluginManagementAvailable(): boolean {
  return consumeManagementSession() !== null;
}

export class PluginPlatformApiError extends Error {
  constructor(
    message: string,
    readonly status: number,
    readonly code: string | null = null,
  ) {
    super(message);
    this.name = "PluginPlatformApiError";
  }
}

async function responseJson(response: Response): Promise<unknown> {
  const payload: unknown = await response.json().catch(() => null);
  if (!response.ok) {
    const detail = payload && typeof payload === "object" && "detail" in payload
      ? (payload as { detail?: unknown }).detail
      : null;
    const message = typeof detail === "string"
      ? detail
      : detail && typeof detail === "object" && "message" in detail && typeof (detail as { message?: unknown }).message === "string"
        ? String((detail as { message: string }).message)
        : `Plugin Platform request failed (${response.status})`;
    const code = detail && typeof detail === "object" && "code" in detail
      && typeof (detail as { code?: unknown }).code === "string"
      ? String((detail as { code: string }).code)
      : null;
    throw new PluginPlatformApiError(message, response.status, code);
  }
  return payload;
}

const PLUGIN_CATALOG_READ_KEY = "control:plugin-catalog";
const UNIFIED_COMMANDS_READ_KEY = "control:unified-commands";

export function invalidatePluginControlReads(): void {
  invalidateSharedControlRead(PLUGIN_CATALOG_READ_KEY);
  invalidateSharedControlRead(UNIFIED_COMMANDS_READ_KEY);
}

export async function fetchPluginCatalog(signal?: AbortSignal): Promise<PluginCatalog> {
  const url = `${publicPluginBase()}/catalog`;
  return sharedControlRead(PLUGIN_CATALOG_READ_KEY, 5_000, async () => {
    const response = await fetch(url);
    return parsePluginCatalog(await responseJson(response));
  }, signal);
}

export async function fetchPluginMarketplaceCatalog(
  signal?: AbortSignal,
): Promise<PluginMarketplaceCatalog> {
  const response = await fetch(
    `${publicPluginBase()}/marketplace/catalog`,
    { ...(signal ? { signal } : {}) },
  );
  return parsePluginMarketplaceCatalog(await responseJson(response));
}

let actionSequence = 0;

function actionId(prefix: string): string {
  actionSequence = actionSequence >= Number.MAX_SAFE_INTEGER ? 1 : actionSequence + 1;
  return `${prefix}-${Date.now().toString(36)}-${actionSequence.toString(36)}-${Math.random().toString(36).slice(2, 8)}`.slice(0, 96);
}

async function managementRequest(
  path: string,
  options: { method?: "GET" | "POST" | "PUT"; body?: unknown; action?: string; signal?: AbortSignal } = {},
): Promise<unknown> {
  const session = consumeManagementSession();
  if (!session) throw new PluginPlatformApiError("Plugin management requires a trusted desktop session", 403);
  const method = options.method ?? "GET";
  const headers: Record<string, string> = {
    "X-CandleScope-Plugin-Session": session.sessionToken,
  };
  if (method !== "GET") {
    headers["X-CandleScope-CSRF"] = session.csrfToken;
    headers["X-CandleScope-User-Action"] = actionId(options.action ?? "plugin-ui");
  }
  if (options.body !== undefined) headers["Content-Type"] = "application/json";
  const response = await fetch(`${session.apiBase}${path}`, {
    method,
    headers,
    credentials: "omit",
    ...(options.signal ? { signal: options.signal } : {}),
    ...(options.body === undefined ? {} : { body: JSON.stringify(options.body) }),
  });
  const payload = await responseJson(response);
  if (method !== "GET") invalidatePluginControlReads();
  if (method !== "GET" && path.startsWith("/manage/marketplace/"))
    globalThis.dispatchEvent?.(new Event("candlescope:extensions-changed"));
  return payload;
}

/** The separate full-trust package contract reuses the authenticated management session. */
export async function unifiedManagementRequest(path: string, body?: unknown, signal?: AbortSignal): Promise<unknown> {
  const result = await managementRequest(`/manage/unified${path}`, body === undefined ? {} : {
    method: "POST", body, action: "unified-plugin-ui", ...(signal ? { signal } : {}),
  });
  if (path === "/change" || (path === "/sets" && (body as {action?: string})?.action === "apply")
    || path === "/extensions/history" || path === "/extensions/service") {
    globalThis.dispatchEvent?.(new Event("candlescope:extensions-changed"));
  }
  return result;
}

export async function unifiedBackgroundRequest(path: string, body: unknown, signal?: AbortSignal): Promise<unknown> {
  const timeout = AbortSignal.timeout(10000);
  return backgroundManagementRequest(`/manage/unified${path}`, body, "POST", signal ? AbortSignal.any([signal, timeout]) : timeout);
}

export async function stageUnifiedPackage(file: Blob): Promise<unknown> {
  const session = consumeManagementSession();
  if (!session) throw new PluginPlatformApiError("A trusted desktop session is required", 403);
  const response = await fetch(`${session.apiBase}/manage/unified/stage`, {
    method: "POST", credentials: "omit", body: file,
    headers: { "Content-Type": "application/octet-stream", "X-CandleScope-Plugin-Session": session.sessionToken,
      "X-CandleScope-CSRF": session.csrfToken, "X-CandleScope-User-Action": actionId("unified-stage") },
  });
  return responseJson(response);
}

export function unifiedAssetBase(path: string): string {
  const session = consumeManagementSession();
  if (!session || !/^\/api\/v2\/plugins\/unified-assets\/[A-Za-z0-9_-]{40,64}\/$/.test(path)) throw new Error("Invalid plugin asset identity");
  return new URL(path, session.apiBase).href;
}

async function backgroundManagementRequest(
  path: string,
  body: unknown,
  method = "PUT",
  signal?: AbortSignal,
): Promise<unknown> {
  const session = consumeManagementSession();
  if (!session) {
    throw new PluginPlatformApiError(
      "Plugin management requires a trusted desktop session",
      403,
    );
  }
  const response = await fetch(`${session.apiBase}${path}`, {
    method,
    ...(signal ? { signal } : {}),
    ...(path.endsWith("/end-session") ? { keepalive: true } : {}),
    headers: {
      "Content-Type": "application/json",
      "X-CandleScope-Plugin-Session": session.sessionToken,
      "X-CandleScope-CSRF": session.csrfToken,
    },
    credentials: "omit",
    body: JSON.stringify(body),
  });
  return responseJson(response);
}

function object(value: unknown, path: string): Record<string, unknown> {
  if (value == null || typeof value !== "object" || Array.isArray(value)) {
    throw new Error(`Plugin Platform response is invalid at ${path}`);
  }
  return value as Record<string, unknown>;
}

const LEGACY_JSON_LIMITS = { depth: 8, arrayItems: 256, objectItems: 64 };
const COMMAND_EXAMPLE_LIMITS = { depth: 8, arrayItems: 256, objectItems: 256 };
const COMMAND_JSON_LIMITS = { depth: 32, arrayItems: 10_000, objectItems: 10_000 };

function safeJson(value: unknown, path: string, depth = 0, limits = LEGACY_JSON_LIMITS): JsonValue {
  if (depth > limits.depth) throw new Error(`Plugin Platform response is invalid at ${path}`);
  if (value === null || typeof value === "string" || typeof value === "boolean") return value;
  if (typeof value === "number" && Number.isFinite(value)) return value;
  if (Array.isArray(value) && value.length <= limits.arrayItems) return value.map((item, index) => safeJson(item, `${path}[${index}]`, depth + 1, limits));
  const data = object(value, path);
  if (Object.keys(data).length > limits.objectItems) throw new Error(`Plugin Platform response is invalid at ${path}`);
  return Object.fromEntries(Object.entries(data).map(([key, item]) => [key, safeJson(item, `${path}.${key}`, depth + 1, limits)]));
}

function parseUnifiedCommand(value: unknown): PluginCommandContribution {
  const command = object(value, "unified command");
  const identity = object(command.identity, "unified command identity");
  const { id, title, entryId, pluginId, instanceId } = command;
  const { version, generation, packageSha256 } = identity;
  if (typeof id !== "string" || typeof title !== "string" || typeof entryId !== "string"
    || typeof pluginId !== "string" || typeof instanceId !== "string" || identity.pluginId !== pluginId
    || typeof version !== "string" || typeof packageSha256 !== "string" || !/^sha256:[a-f0-9]{64}$/.test(packageSha256)
    || !/^[a-f0-9]{32}$/.test(instanceId)
    || typeof generation !== "number" || !Number.isSafeInteger(generation) || generation < 1) {
    throw new Error("Invalid unified command");
  }
  const exampleInput = command.exampleInput === undefined
    ? undefined : safeJson(command.exampleInput, "unified command example", 0, COMMAND_EXAMPLE_LIMITS);
  if (exampleInput !== undefined && (exampleInput === null || typeof exampleInput !== "object" || Array.isArray(exampleInput))) {
    throw new Error("Invalid unified command example");
  }
  return {
    id: `${pluginId}/${id}`, localId: id, title, entrypointId: entryId, pluginId, available: true, kind: "command/1",
    configuration: { placements: ["commandPalette"], requiresUserAction: true },
    unifiedTarget: { pluginId, commandId: id, identity: { pluginId, version, generation, packageSha256 }, instanceId },
    ...(exampleInput === undefined ? {} : { exampleInput }),
  };
}

export async function fetchUnifiedCommands(signal?: AbortSignal): Promise<PluginCommandContribution[]> {
  if (!pluginManagementAvailable()) return [];
  return sharedControlRead(UNIFIED_COMMANDS_READ_KEY, 1_000, async () => {
    const value = await managementRequest("/manage/unified/commands", { signal: AbortSignal.timeout(10_000) });
    const payload = object(value, "unified command catalog");
    if (!Array.isArray(payload.commands)) throw new Error("Invalid unified command catalog");
    return payload.commands.map(parseUnifiedCommand);
  }, signal);
}

export async function invokeUnifiedCommand(target: UnifiedCommandTarget, input: Record<string, JsonValue>): Promise<JsonValue> {
  const reply = object(await unifiedManagementRequest("/commands/invoke", { ...target, input }), "unified command result");
  const identity = object(reply.identity, "unified command result identity");
  if (reply.instanceId !== target.instanceId || Object.keys(target.identity).length !== Object.keys(identity).length
    || Object.entries(target.identity).some(([key, value]) => identity[key] !== value)) {
    throw new Error("Unified command result identity changed");
  }
  return safeJson(reply.result, "unified command result", 0, COMMAND_JSON_LIMITS);
}

export async function fetchPluginManagementDetail(pluginId: string): Promise<PluginManagementDetail> {
  return parsePluginManagementDetail(await managementRequest(`/manage/${encodeURIComponent(pluginId)}/detail`));
}

export async function fetchPluginMarketplaceStatus(): Promise<PluginMarketplaceStatus> {
  return parsePluginMarketplaceStatus(await managementRequest("/manage/marketplace/status"));
}

export async function setMarketplaceSession(accessId: string, enabled: boolean) {
  await managementRequest("/manage/marketplace/session", {
    method: "POST", action: "marketplace-session", body: { accessId, enabled },
  });
}

export async function setMarketplaceUpdates(pluginId: string, reviewId: string, enabled: boolean) {
  await managementRequest(`/manage/marketplace/${encodeURIComponent(pluginId)}/updates`, {
    method: "POST", action: "marketplace-updates", body: { enabled, reviewId },
  });
}

export async function checkMarketplaceUpdates() {
  await managementRequest("/manage/marketplace/updates/check", {
    method: "POST", action: "marketplace-check", body: {},
  });
  globalThis.dispatchEvent?.(new Event("candlescope:extensions-changed"));
}

type OfflineImport = { marketplaceId: string } | { pluginId: string; version: string; sha256: string };

/** Preserve canonical index bytes. The reviewed signed artifact digest must
 * match both the upload and the current host-side release before staging. */
export async function importMarketplaceFile(target: OfflineImport, file: Blob) {
  const session = consumeManagementSession();
  if (!session) throw new PluginPlatformApiError("A trusted desktop session is required", 403);
  const index = "marketplaceId" in target;
  const id = index ? target.marketplaceId : target.pluginId;
  if (!/^[a-z][a-z0-9]*(?:[._-][a-z0-9]+)*$/.test(id) || (!index
    && (!/^sha256:[0-9a-f]{64}$/.test(target.sha256) || !/^\d+\.\d+\.\d+(?:[-+][a-zA-Z0-9.+-]+)?$/.test(target.version))))
    throw new PluginPlatformApiError("Invalid marketplace target", 400);
  const path = index ? id + "/index" : id + "/" + encodeURIComponent(target.version) + "/artifact";
  const response = await fetch(session.apiBase + "/manage/marketplace/" + path, {
    method: "POST", credentials: "omit", body: file,
    headers: { "X-CandleScope-Plugin-Session": session.sessionToken, "X-CandleScope-CSRF": session.csrfToken,
      "X-CandleScope-User-Action": actionId("marketplace-import"),
      ...(index ? { "Content-Type": "application/json" }
        : { "Content-Type": "application/octet-stream", "X-CandleScope-Bundle-SHA256": target.sha256 }) },
  });
  await responseJson(response);
  invalidatePluginControlReads();
  globalThis.dispatchEvent?.(new Event("candlescope:extensions-changed"));
}

export async function refreshPluginMarketplace(marketplaceId: string): Promise<boolean> {
  if (!/^[a-z][a-z0-9]*(?:[._-][a-z0-9]+)*$/.test(marketplaceId)) {
    throw new PluginPlatformApiError("Marketplace identity is invalid", 400);
  }
  const result = await managementRequest(`/manage/marketplace/${encodeURIComponent(marketplaceId)}/refresh`, {
    method: "POST",
    action: "marketplace-refresh",
  });
  const refresh = (result as { refresh?: { historyRemaining?: number } } | null)?.refresh;
  return refresh?.historyRemaining !== undefined && Number.isSafeInteger(refresh.historyRemaining)
    && refresh.historyRemaining > 0;
}

export async function preparePluginMarketplaceRelease(
  pluginId: string,
  version: string,
): Promise<void> {
  await managementRequest(`/manage/marketplace/${encodeURIComponent(pluginId)}/prepare`, {
    method: "POST",
    body: { version },
    action: "marketplace-prepare",
  });
}

export async function applyPluginMarketplaceRelease(pluginId: string): Promise<void> {
  await managementRequest(`/manage/marketplace/${encodeURIComponent(pluginId)}/apply`, {
    method: "POST",
    action: "marketplace-apply",
  });
}

export async function activatePluginMarketplaceRelease(
  pluginId: string,
  approval?: PluginMarketplaceApproval,
): Promise<void> {
  await managementRequest(`/manage/marketplace/${encodeURIComponent(pluginId)}/activate`, {
    method: "POST",
    ...(approval ? { body: approval } : {}),
    action: "marketplace-activate",
  });
}

export async function rollbackPluginMarketplaceMigration(
  pluginId: string,
  { migrationGeneration, registryRevision }: PluginMarketplaceRollbackReview,
): Promise<void> {
  await managementRequest(`/manage/marketplace/${encodeURIComponent(pluginId)}/rollback-migration`, {
    method: "POST",
    body: { migrationGeneration, registryRevision },
    action: "marketplace-rollback",
  });
}
