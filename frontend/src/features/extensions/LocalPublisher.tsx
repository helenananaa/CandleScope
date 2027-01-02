import { useState } from "react";
import type { UnifiedManifest } from "../../../desktop/unified-entry-lifecycle.mjs";
import { Badge, Button, Field, InlineAlert, Input } from "../../components/ui/index.js";
import { getDateTimeLocale, t } from "../../i18n/index.js";
import { useLocale } from "../../i18n/useLocale.js";
import { describeContribution, describePermission } from "./unifiedApproval.js";
import { accessRows, type LocalApproval, type LocalReview } from "./localPublisherModel.js";

function Expiry({ when }: { when: number }) {
  const locale = useLocale();
  const time = new Date(when).toLocaleString(getDateTimeLocale(locale), {
    dateStyle: "medium", timeStyle: "short",
  });
  return <time dateTime={new Date(when).toISOString()}>{t("unified.local.until", { time })}</time>;
}

export function AccessSummary({ manifest, previous }: { manifest: UnifiedManifest; previous?: UnifiedManifest | undefined }) {
  const before = accessRows(previous);
  const after = accessRows(manifest);
  const keys = Array.from(new Set([...after.keys(), ...before.keys()]));
  const names: Record<string, string> = {
    "indicator.input/1": [manifest, previous].some(m => m?.permissions?.some(p =>
      typeof p !== "string" && p.id === "indicator.input/1" && p.scope.data === "live-bars"))
      ? t("settings.diag.chartBars") : t("unified.local.close"),
    "network.connect/1": t("unified.local.network"),
    "secrets.use/1": t("unified.local.credentials"),
  };
  const none = t("extensions.none");
  return <dl className="extension-realms extension-access">
    {manifest.contributions?.some(c => c.kind === "practice-account/1") &&
      <div><dt>{t("unified.practice.title")}</dt><dd>
        {manifest.contributions.some(c => c.kind === "practice-ticket/1")
          ? t("unified.practice.notice") : t("unified.practice.scope")}
      </dd></div>}
    {keys.map(key => <div key={key}><dt>{Object.hasOwn(names, key) ? names[key] : key}</dt>
      <dd dir="ltr">
        {previous && before.get(key) !== after.get(key)
          && <><span>{before.get(key) ?? none}</span> → </>}
        <strong>{after.get(key) ?? none}</strong>
      </dd>
    </div>)}
    {!keys.length && <div><dt>{t("unified.requests")}</dt><dd>{none}</dd></div>}
    {!!manifest.contributions?.length && <div><dt>{t("unified.provides")}</dt>
      <dd>{manifest.contributions.map(item => <Badge key={item.id}>
        <bdi>{typeof item.configuration.title === "string" ? item.configuration.title : item.id}</bdi>
      </Badge>)}</dd></div>}
  </dl>;
}

function PreviousScope({ manifest }: { manifest: UnifiedManifest }) {
  return <details>
    <summary>{t("plugin.host.permissionDiff")} · {manifest.version}</summary>
    {manifest.entries.map(entry => <code key={entry.id} className="extension-detail" dir="ltr">
      {entry.id} · {entry.kind} · {entry.runtime} · {entry.path}
    </code>)}
    {manifest.permissions?.map(p => <code key={typeof p === "string" ? p : p.id}
      className="extension-detail" dir="ltr">{describePermission(p, true)}</code>)}
    {manifest.contributions?.map(item => <code key={item.id} className="extension-detail" dir="ltr">
      {describeContribution(item, manifest, true)}
    </code>)}
  </details>;
}

export function PublisherReview({ review, publisher, pluginId, version, fingerprint, onChange, disabled }: {
  review: LocalReview; publisher: string; pluginId: string; version: string; fingerprint: string;
  onChange: (value: string) => void; disabled: boolean;
}) {
  return <div className="extension-publisher" data-local-review={review.status}>
    <div className="extension-actions">
      <Badge>{t("unified.local.title")}</Badge>
      <bdi>{t("plugin.market.publisher", { state: publisher })}</bdi>
      <code dir="ltr" className="extension-detail">{pluginId}</code>
      {review.rollback && <Badge tone="warning">{t("plugin.rollback")}</Badge>}
    </div>
    {review.previousVersion && <code dir="ltr" className="extension-detail">{review.previousVersion} → {version}</code>}
    {review.keyChanged && <InlineAlert tone="warning">
      {t("unified.local.rotate")} <code dir="ltr" className="extension-detail">{review.previousKeyId}</code>
    </InlineAlert>}
    {review.scopeChanged && <InlineAlert tone="warning">{t("unified.local.changed")}</InlineAlert>}
    {review.previousManifest && <PreviousScope manifest={review.previousManifest} />}
    {review.requiresFingerprint
      ? <Field label={t("unified.local.check")} hint={<><code dir="ltr">{"hybrid1:…"}</code>
          {t("unified.local.days", { days: review.periodDays })}</>} required>
          <Input autoComplete="off" autoCapitalize="off" spellCheck={false} dir="ltr"
            disabled={disabled} value={fingerprint}
            onChange={event => onChange(event.currentTarget.value.trim())} />
        </Field>
      : review.expiresAtMs !== null && <Expiry when={review.expiresAtMs} />}
  </div>;
}

export function PublisherStatus({ approval, busy, revoke }: {
  approval: LocalApproval; busy: boolean; revoke: () => void;
}) {
  const [confirming, setConfirming] = useState(false);
  return <div className="extension-publisher" data-local-approval={approval.status}>
    <div className="extension-actions">
      <Badge>{t("unified.local.title")}</Badge>
      <bdi dir="ltr">{approval.publisherId}</bdi>
      {approval.status !== "revoked" && <Expiry when={approval.expiresAtMs} />}
    </div>
    {approval.status === "active" && <code className="extension-detail" dir="ltr">{approval.publisherKeyId}</code>}
    {approval.status !== "revoked" && approval.status !== "disabled" && (confirming
      ? <InlineAlert tone="warning" action={<div className="extension-actions">
          <Button size="sm" variant="ghost" disabled={busy} onClick={() => setConfirming(false)}>{t("common.cancel")}</Button>
          <Button size="sm" variant="danger" disabled={busy} onClick={() => { setConfirming(false); revoke(); }}>
            {t("unified.local.revoke")}
          </Button>
        </div>}>{t("unified.local.stop")}</InlineAlert>
      : <div className="extension-actions"><Button size="sm" disabled={busy} onClick={() => setConfirming(true)}>
          {t("unified.local.revoke")}
        </Button></div>)}
  </div>;
}
