import { useState } from "react";
import { Badge, Button, Checkbox } from "../../components/ui/index.js";
import { t } from "../../i18n/index.js";
import { useLocale } from "../../i18n/useLocale.js";
import { extensionError, extensionMessage } from "./extensionCatalog.js";
import { unifiedManagementRequest } from "./pluginPlatformApi.js";
import type { ServiceLink } from "./serviceLinks.js";

function Party({ party }: { party: ServiceLink["consumer"] }) {
  return <div className="extension-ledger">
    <bdi>{party.pluginId} · {party.version}</bdi>
    {party.publisherId && <small dir="ltr">{party.publisherId} · {party.publisherKeyId}</small>}
    <small dir="ltr">{party.packageSha256}</small>
  </div>;
}

export function ServiceReview({ link, owner }: { link: ServiceLink; owner: string }) {
  const locale = useLocale();
  const [busy, setBusy] = useState(false);
  const [checked, setChecked] = useState(false);
  const [error, setError] = useState("");
  const { request, approved, reason } = link;
  const awaiting = !approved && !reason;
  async function review() {
    setBusy(true);
    setError("");
    try {
      await unifiedManagementRequest("/extensions/service", {
        pluginId: link.pluginId, id: link.id, reviewId: link.reviewId, approved: !approved,
      });
    } catch (cause) {
      setChecked(false);
      setError(extensionMessage(extensionError(cause), request.title, locale));
    } finally { setBusy(false); }
  }
  return <section className="extension-service" data-series-link={link.pluginId + ":" + link.id}
    data-service-state={reason ?? (approved ? "approved" : "pending")}>
    <div className="extension-actions">
      <strong>{t("unified.service.title")}</strong>
      <bdi>{request.title}</bdi>
      {approved && <Badge>{t("unified.service.active")}</Badge>}
    </div>
    <div dir="ltr" className="extension-service-path">
      <bdi>{request.provider}@{request.version} / {request.service}</bdi> → <bdi>{link.pluginId} / {link.id}</bdi>
    </div>
    {reason ? <p role="status">{t(reason === "SERVICE_UNAVAILABLE" ? "unified.service.unavailable"
      : reason === "SERVICE_VERSION" ? "unified.service.version" : "unified.service.scope")}</p>
      : <div className="extension-series">
        <div><bdi>{request.field} · {request.unit}</bdi> · {t("unified.series.liveOnly")}</div>
        <div className="extension-service-bindings">{request.bindings.map(binding =>
          <bdi key={JSON.stringify(binding)}>{binding.exchange} / {binding.marketType} / {binding.symbol} → {binding.asset}</bdi>)}</div>
        <details className="extension-history">
          <summary>{t("unified.service.parties")}</summary>
          {link.provider && <Party party={link.provider} />}
          <Party party={link.consumer} />
        </details>
        {awaiting && owner === link.pluginId && <Checkbox checked={checked} disabled={busy}
          label={t("unified.service.consent")} onChange={e => setChecked(e.target.checked)} />}
        {(owner === link.pluginId || approved) && <div className="extension-history-action">
          <Button size="sm" disabled={busy || (awaiting && !checked)} onClick={() => void review()}>
            {t(approved ? "unified.service.revoke" : "unified.service.approve")}
          </Button>
        </div>}
        {error && <small role="alert">{error}</small>}
      </div>}
  </section>;
}
