import type { UnifiedManifest } from "../../../desktop/unified-entry-lifecycle.mjs";
import { t } from "../../i18n/index.js";
import { describePermission } from "./unifiedApproval.js";

export type LocalApproval = {
  publisherId: string;
  publisherKeyId: string;
  status: "active" | "revoked" | "expired" | "missing" | "unavailable" | "disabled";
  expiresAtMs: number;
};

export function enabled(desired: { enabled: boolean; localPublisher?: LocalApproval }) {
  return desired.enabled && (!desired.localPublisher || desired.localPublisher.status === "active");
}

export type LocalReview = {
  status: LocalApproval["status"] | "new";
  requiresFingerprint: boolean;
  previousKeyId: string | null;
  previousVersion: string | null;
  keyChanged: boolean;
  scopeChanged: boolean;
  previousManifest?: UnifiedManifest;
  rollback: boolean;
  periodDays: number;
  expiresAtMs: number | null;
  decision: string;
};

export function fingerprintReady(value: string): boolean {
  return /^hybrid1:[a-f0-9]{64}$/.test(value) && value.length === 72;
}

export function localProblem(message: string): string {
  switch (message) {
    case "PRACTICE_DISABLED": return t("unified.practice.disabled");
    case "RESTRICTED_NODE_UNAVAILABLE":
    case "RESTRICTED_NODE_NOT_QUALIFIED":
      return t("unified.scan.node", { runtime: "Node.js 24.22.3", platform: "Windows x64" });
    case "RESTRICTED_NODE_SCOPE": return t("unified.local.denied");
    case "LOCAL_FINGERPRINT_MISMATCH": return t("unified.local.mismatch");
    case "LOCAL_APPROVAL_EXPIRED": return t("common.state.expired");
    case "LOCAL_APPROVAL_REVOKED": return t("plugin.decision.revoked");
    case "LOCAL_APPROVAL_MISSING":
    case "LOCAL_APPROVAL_UNAVAILABLE": return t("unified.local.vault");
    case "LOCAL_APPROVAL_DISABLED":
    case "LOCAL_PREVIEW_DISABLED":
    case "LOCAL_DEPENDENCY_NOT_ALLOWED":
    case "LOCAL_APPROVAL_INVALID":
    case "LOCAL_OWNER_CONFLICT":
    case "LOCAL_PUBLISHER_RESERVED": return t("unified.local.denied");
    case "LOCAL_REVIEW_CHANGED":
    case "registry changed since review; refresh before retrying": return t("unified.local.stale");
    default: return message;
  }
}

function strings(raw: unknown): string {
  return Array.isArray(raw) && raw.every(value => typeof value === "string" || typeof value === "number")
    ? raw.join(", ") : "";
}

/** A short human-readable summary. Keep the exact scope below it for review. */
export function accessRows(manifest?: UnifiedManifest): Map<string, string> {
  const rows = new Map<string, string>();
  for (const permission of manifest?.permissions ?? []) {
    if (typeof permission === "string") {
      rows.set(permission, permission);
      continue;
    }
    const { id, scope } = permission;
    if (id === "indicator.input/1" && scope.data === "live-bars" && typeof scope.maxBars === "number") {
      rows.set(id, [strings(scope.fields), t("settings.cache.bars", { count: scope.maxBars })].join(" · "));
      continue;
    }
    if (id === "indicator.input/1" && scope.data === "live-close") {
      const windows = manifest?.contributions?.flatMap(item => {
        const input = item.configuration.input;
        return item.kind === "indicator/1" && !!input && typeof input === "object"
          && "window" in input && typeof input.window === "number" ? [input.window] : [];
      }) ?? [];
      if (windows.length) {
        rows.set(id, t("settings.cache.bars", { count: Math.max(...windows) }));
        continue;
      }
    }
    if (id === "network.wss/1" && strings(scope.domains) && typeof scope.maxConnections === "number") {
      rows.set(id, ["WSS", strings(scope.domains), strings(scope.ports), "× " + scope.maxConnections].join(" · "));
      continue;
    }
    if (id === "network.connect/1" && strings(scope.domains) && strings(scope.methods)) {
      rows.set(id, [strings(scope.methods), strings(scope.domains), strings(scope.ports)].filter(Boolean).join(" · "));
      continue;
    }
    if (id === "secrets.use/1" && Array.isArray(scope.credentials)) {
      const keys = scope.credentials.flatMap((value: unknown) => value && typeof value === "object"
        && "id" in value && typeof value.id === "string" && "domain" in value && typeof value.domain === "string"
        ? [value.id + " → " + value.domain] : []);
      if (keys.length === scope.credentials.length && keys.length) {
        rows.set(id, keys.join(", "));
        continue;
      }
    }
    rows.set(id, describePermission(permission, true));
  }
  return rows;
}
