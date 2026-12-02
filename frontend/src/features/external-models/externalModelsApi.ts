import { managementSession } from "../../desktop/managementSession.js";

/** Settings → AI MCP → External model connections, as the local service reports it. */
export interface ExternalModelsStatus {
  schemaVersion: 1;
  /** On in the service that is running now. */
  active: boolean;
  /** The choice the next start uses, unless the environment variable is set. */
  saved: boolean;
  environmentVariable: string;
  /** The environment variable is set, so it decides and the saved choice is not used. */
  environmentSet: boolean;
  restartRequired: boolean;
  /** The saved choice was on, but this start couldn't open the saved connections. */
  startupFailed: boolean;
}

export class ExternalModelsApiError extends Error {
  constructor(readonly code: string) {
    super(code);
    this.name = "ExternalModelsApiError";
  }
}

// No reply arrived, or only a part of a successful one.
const LOST_REPLY = new Set(["EXTERNAL_MODELS_NETWORK_UNAVAILABLE", "EXTERNAL_MODELS_RESPONSE_INVALID"]);

const CODE = /^[A-Z][A-Z0-9_]{1,79}$/;

function record(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

export function externalModelsSession() {
  return managementSession("/api/v1/settings/external-models");
}

function validateStatus(value: unknown): ExternalModelsStatus {
  if (!record(value) || value.schemaVersion !== 1
    || ![value.active, value.saved, value.environmentSet, value.restartRequired, value.startupFailed].every((item) => typeof item === "boolean")
    || typeof value.environmentVariable !== "string" || !/^[A-Z][A-Z0-9_]{1,127}$/.test(value.environmentVariable)) {
    throw new ExternalModelsApiError("EXTERNAL_MODELS_RESPONSE_INVALID");
  }
  return value as unknown as ExternalModelsStatus;
}

async function request(payload?: { enabled: boolean }): Promise<ExternalModelsStatus> {
  const session = externalModelsSession();
  if (!session) throw new ExternalModelsApiError("DESKTOP_SESSION_REQUIRED");
  const headers: Record<string, string> = { "X-CandleScope-Plugin-Session": session.sessionToken };
  if (payload) {
    headers["Content-Type"] = "application/json";
    headers["X-CandleScope-CSRF"] = session.csrfToken;
    headers["X-CandleScope-User-Action"] = "external-models.save";
  }
  let response: Response;
  try {
    response = await fetch(session.base, {
      method: payload ? "POST" : "GET", headers, credentials: "omit", cache: "no-store", redirect: "error",
      ...(payload ? { body: JSON.stringify(payload) } : {}),
      signal: AbortSignal.timeout(15_000),
    });
  } catch {
    throw new ExternalModelsApiError("EXTERNAL_MODELS_NETWORK_UNAVAILABLE");
  }
  const value: unknown = await response.json().catch(() => null);
  if (!response.ok) {
    const error = record(value) && record(value.error) ? value.error : null;
    throw new ExternalModelsApiError(error && typeof error.code === "string" && CODE.test(error.code)
      ? error.code : "EXTERNAL_MODELS_UNAVAILABLE");
  }
  return validateStatus(value);
}

export function getExternalModels(): Promise<ExternalModelsStatus> {
  return request();
}

export function saveExternalModels(enabled: boolean): Promise<ExternalModelsStatus> {
  return request({ enabled });
}

/**
 * Saves the choice and tells what the service holds afterwards. A reply can get
 * lost after the choice was saved, so that asks again. A refused save is final.
 */
export async function applyExternalModels(enabled: boolean): Promise<{ status: ExternalModelsStatus | null; saved: boolean }> {
  try {
    return { status: await saveExternalModels(enabled), saved: true };
  } catch (error) {
    const lost = error instanceof ExternalModelsApiError && LOST_REPLY.has(error.code);
    const status = await getExternalModels().catch(() => null);
    return { status, saved: lost && status !== null && !status.environmentSet && status.saved === enabled };
  }
}
