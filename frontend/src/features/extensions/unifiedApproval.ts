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

/** Characters this review spells out as \u{...}: default-ignorable code points
 * (format characters, variation selectors, fillers), non-ASCII spaces, and
 * right-to-left letters and digits. The browser reorders right-to-left text even
 * inside an isolate, so "\u05D0\u05D1-USD" and "USD-\u05D0\u05D1", or "\u05D01" and "1\u05D0", would look the
 * same; spelled out, every two values the approval digest tells apart look
 * different. Ordinary combining marks stay, so Thai or Hindi remain readable. */
const SPELLED_OUT = /[\p{Default_Ignorable_Code_Point}\p{Cf}\p{Zl}\p{Zp}\u00A0\u1680\u2000-\u200A\u202F\u205F\u3000\u0590-\u08FF\uFB1D-\uFDFF\uFE70-\uFEFF\u{10800}-\u{10FFF}\u{1E800}-\u{1EFFF}]/gu;

/** Every character outside printable ASCII, for the exact view: look-alike
 * letters and differently composed accents ("Caf\u00E9" and "Cafe\u0301") differ
 * there as they do in the approval digest. */
const NOT_ASCII = /[^\x20-\x7E]/gu;

function visibleJson(value: unknown, exact = false): string {
  return JSON.stringify(value).replace(exact ? NOT_ASCII : SPELLED_OUT,
    (character) => `\\u{${character.codePointAt(0)!.toString(16).toUpperCase()}}`);
}

/** A permission as the review lists it: its id and its whole scope as JSON.
 * The scope is plugin input of any shape, and the approval digest tells every
 * two scopes apart, so the review must too: `exact` spells out every character
 * outside ASCII, for the line shown under a readable one that differs. */
export function describePermission(permission: UnifiedPermission, exact = false): string {
  return typeof permission === "string" ? permission : `${permission.id} · ${visibleJson(permission.scope, exact)}`;
}

/** A contribution as the review lists it: what it adds, the entry that runs
 * it and its whole configuration, as the reviewed manifest declares them. */
export function describeContribution(
  contribution: { id: string; kind: string; entryId: string },
  manifest: { contributions?: { id: string; configuration: Record<string, unknown> }[] },
  exact = false,
): string {
  const configuration = manifest.contributions?.find((item) => item.id === contribution.id)?.configuration;
  return `${contribution.kind} · ${contribution.id} → ${contribution.entryId} · ${visibleJson(configuration ?? {}, exact)}`;
}

/** The exact approval the store accepts for this review. */
export function approval(review: UnifiedReview): string {
  const approved = `${review.manifest.trust}:${review.packageSha256}`;
  return review.capabilities ? `${approved}:capabilities:${review.capabilities.sha256}` : approved;
}
