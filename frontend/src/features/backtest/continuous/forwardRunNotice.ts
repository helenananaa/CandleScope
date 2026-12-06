import { t } from "../../../i18n/index.js";

/**
 * Why a forward run of an external model waits, or why it ended with its connection, in the
 * user's language; null for every other run. The codes are the backend's (`continuous_waits.py`).
 */
export function forwardRunNotice(run: { phase?: unknown; error?: unknown } | null | undefined): string | null {
  const error = run?.error !== null && typeof run?.error === "object" ? run.error as Record<string, unknown> : {};
  if (run?.phase === "CANCELLED") return error.code === "EXTERNAL_CONNECTION_REVOKED" ? t("continuous.connectionRevoked") : null;
  if (run?.phase !== "PAUSED") return null;
  switch (error.code) {
    // The chart's own Settings may have no AI MCP page, so the path starts at the market page.
    case "EXTERNAL_PROVIDER_DISABLED": return t("continuous.waitingOff", {
      reason: t("research.external.disabled", {
        market: t("ux.market"), settings: t("settings.title"), page: t("settings.category.ai"),
      }),
    });
    case "EXTERNAL_CONNECTION": return t("continuous.waitingModel");
    case "CONTINUOUS_CAPACITY": return t("continuous.waitingSlot");
    default: return null;
  }
}
