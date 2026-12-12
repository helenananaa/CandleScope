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
  /** Why this build cannot activate the package; the review then offers no confirmation. */
  activationBlocked?: string;
}

/** A permission as the review lists it: its id and its whole scope. The scope
 * is plugin input of any JSON shape, and the approval digest tells 443 from
 * "443" or [443], so every field is shown as JSON. */
export function describePermission(permission: UnifiedPermission): string {
  if (typeof permission === "string") return permission;
  const scope = permission.scope;
  const detail = Object.keys(scope).sort().map((key) => `${key}: ${JSON.stringify(scope[key])}`).join("; ");
  return detail ? `${permission.id} · ${detail}` : permission.id;
}

/** The exact approval the store accepts for this review. */
export function approval(review: UnifiedReview): string {
  const approved = `${review.manifest.trust}:${review.packageSha256}`;
  return review.capabilities ? `${approved}:capabilities:${review.capabilities.sha256}` : approved;
}
