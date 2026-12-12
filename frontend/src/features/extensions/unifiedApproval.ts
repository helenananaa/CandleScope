import type { UnifiedPermission } from "../../../desktop/unified-entry-lifecycle.mjs";

/** What a version 2 package asks for and offers (ADR-PLUGIN-001 P3). Its digest
 * is part of the approval, so a client that never showed them cannot grant them. */
export interface UnifiedReviewCapabilities {
  sha256: string;
  permissions: UnifiedPermission[];
  contributions: { id: string; kind: string; entryId: string }[];
}

export interface UnifiedReview {
  packageSha256: string;
  manifest: { trust: "restricted" | "full-trust" };
  capabilities?: UnifiedReviewCapabilities;
}

/** A permission as the review lists it: its id and where it reaches. */
export function describePermission(permission: UnifiedPermission): string {
  if (typeof permission === "string") return permission;
  const { domains, credentials } = permission.scope as { domains?: unknown; credentials?: unknown };
  const detail = Array.isArray(credentials)
    ? credentials.map((item) => `${String((item as { id?: unknown }).id)} → ${String((item as { domain?: unknown }).domain)}`).join(", ")
    : Array.isArray(domains) ? domains.map(String).join(", ") : JSON.stringify(permission.scope);
  return `${permission.id} · ${detail}`;
}

/** The exact approval the store accepts for this review. */
export function approval(review: UnifiedReview): string {
  const approved = `${review.manifest.trust}:${review.packageSha256}`;
  return review.capabilities ? `${approved}:capabilities:${review.capabilities.sha256}` : approved;
}
