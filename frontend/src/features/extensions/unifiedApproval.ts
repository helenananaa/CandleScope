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

/** JSON with every invisible format character and non-ASCII space escaped,
 * so two values that differ only by one still look different. */
function visibleJson(value: unknown): string {
  return JSON.stringify(value).replace(/[\p{Cf}\p{Zl}\p{Zp}\p{Mn}\u00A0\u1680\u2000-\u200A\u202F\u205F\u3000]/gu,
    (character) => `\\u{${character.codePointAt(0)!.toString(16).toUpperCase()}}`);
}

/** A permission as the review lists it: its id and its whole scope as JSON.
 * The scope is plugin input of any shape, and the approval digest tells every
 * two scopes apart, so the review must too. */
export function describePermission(permission: UnifiedPermission): string {
  return typeof permission === "string" ? permission : `${permission.id} · ${visibleJson(permission.scope)}`;
}

/** A contribution as the review lists it: what it adds, the entry that runs
 * it and its whole configuration, as the reviewed manifest declares them. */
export function describeContribution(
  contribution: { id: string; kind: string; entryId: string },
  manifest: { contributions?: { id: string; configuration: Record<string, unknown> }[] },
): string {
  const configuration = manifest.contributions?.find((item) => item.id === contribution.id)?.configuration;
  return `${contribution.kind} · ${contribution.id} → ${contribution.entryId} · ${visibleJson(configuration ?? {})}`;
}

/** The exact approval the store accepts for this review. */
export function approval(review: UnifiedReview): string {
  const approved = `${review.manifest.trust}:${review.packageSha256}`;
  return review.capabilities ? `${approved}:capabilities:${review.capabilities.sha256}` : approved;
}
