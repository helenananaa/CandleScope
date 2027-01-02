import type { UnifiedManifest } from "../../../desktop/unified-entry-lifecycle.mjs";
import type { Capabilities } from "../plugins/publicProtocol.js";
import type { ChangeImpact } from "../plugins/changeImpact.js";
import { describeImpact } from "../plugins/changeImpact.js";
import { Badge, Checkbox, InlineAlert } from "../../components/ui/index.js";
import { t } from "../../i18n/index.js";
import { PackageRequirements } from "../plugins/PackageRequirements.js";
import { AccessSummary, PublisherReview } from "./LocalPublisher.js";
import { fingerprintReady, type LocalReview } from "./localPublisherModel.js";
import { describeContribution, describePermission, type UnifiedReview } from "./unifiedApproval.js";

const PLUGIN_SIGNATURE_ALGORITHMS = "Ed25519 + ML-DSA-65";

export interface Review extends UnifiedReview {
  manifest: UnifiedManifest;
  registryRevision: number;
  publisherVerified: boolean;
  publisherId?: string;
  publisherKeyId?: string;
  localReview?: LocalReview;
  impact?: ChangeImpact;
  compatibility?: { enabled: Capabilities; missing: Capabilities; unavailable: Capabilities };
  lease?: string;
  development?: boolean;
}

function CapabilityDetails({ review }: { review: Review }) {
  return <>
      {!!review.capabilities?.permissions.length && <div><strong>{t("unified.requests")}</strong>
        <ul>{review.capabilities.permissions.map((item) => <li key={typeof item === "string" ? item : item.id}>
          <ReviewedValue readable={describePermission(item)} exact={describePermission(item, true)} /></li>)}</ul></div>}
      {!!review.capabilities?.contributions.length && <div><strong>{t("unified.provides")}</strong>
        <ul>{review.capabilities.contributions.map((item) => <li key={item.id}>
          <ReviewedValue readable={describeContribution(item, review.manifest)}
            exact={describeContribution(item, review.manifest, true)} /></li>)}</ul></div>}
  </>;
}

/** A reviewed value as people read it and, when that differs, every character
 * outside ASCII spelled out, so values that only look alike can be told apart. */
function ReviewedValue({ readable, exact }: { readable: string; exact: string }) {
  return <>
    <code className="extension-detail" dir="ltr">{readable}</code>
    {exact !== readable && <><br /><code className="extension-detail" dir="ltr">{exact}</code></>}
  </>;
}

export function PackageConsent({ review, busy, fingerprint, accepted, setFingerprint, setAccepted, problem }: {
  review: Review; busy: boolean; fingerprint: string; accepted: boolean;
  setFingerprint(value: string): void; setAccepted(value: boolean): void; problem(value: string): string;
}) {
  const list = (items?: Capabilities) => Object.entries(items ?? {}).map(([id, v]) => id + "/" + v).join(", ");
  const required = list(review.compatibility?.missing);
  const optional = list(review.compatibility?.unavailable);
  const pendingKey = review.localReview?.requiresFingerprint && !fingerprintReady(fingerprint);
  return <>
      <strong><bdi>{review.manifest.name}</bdi> · {review.manifest.version}</strong>
      {optional && <InlineAlert tone="warning">{t("unified.api.optional")} · <bdi>{optional}</bdi></InlineAlert>}
      {describeImpact(review.impact) && <InlineAlert tone="warning">{describeImpact(review.impact)}</InlineAlert>}
      {review.localReview && <PublisherReview review={review.localReview} publisher={review.publisherId!}
        pluginId={review.manifest.id} version={review.manifest.version} fingerprint={fingerprint}
        disabled={busy || !!review.activationBlocked} onChange={value => { setFingerprint(value); setAccepted(false); }} />}
      <InlineAlert tone={review.manifest.trust === "full-trust" ? "warning" : "info"}>{review.manifest.trust === "full-trust" ? t("extensions.fullTrust") : t("unified.restricted")}</InlineAlert>
      {review.publisherVerified
        ? <p><Badge tone="success">{t("plugin.market.publisher", { state: t("plugin.market.verified") })}</Badge> {review.publisherId} · {PLUGIN_SIGNATURE_ALGORITHMS}</p>
        : review.development && <InlineAlert tone="warning">{t("unified.development")} · {t("extensions.localImport")}</InlineAlert>}
      <PackageRequirements {...review.manifest} />
      {review.localReview && <AccessSummary manifest={review.manifest} previous={review.localReview.previousManifest} />}
      <details><summary>{t("plugin.techDetails")}</summary><code className="extension-detail">{review.packageSha256}</code>
        {review.publisherKeyId && <code className="extension-detail">{review.publisherKeyId}</code>}
        <ul>{review.manifest.entries.map((entry) => <li key={entry.id}>{entry.id} · {entry.kind}</li>)}</ul>
        {review.localReview && <CapabilityDetails review={review} />}
      </details>
      {!review.localReview && <CapabilityDetails review={review} />}
      {review.activationBlocked ? <InlineAlert tone="danger">{required
        ? <>{t("unified.api.required")} · <bdi>{required}</bdi></> : problem(review.activationBlocked)}</InlineAlert> :
        <Checkbox checked={accepted} disabled={busy || !!pendingKey} onChange={(event) => setAccepted(event.target.checked)} label={t("extensions.accept")} />
      }
  </>;
}
