import { useState } from "react";
import { Badge, Button, Checkbox } from "../../components/ui/index.js";
import { t } from "../../i18n/index.js";
import { useLocale } from "../../i18n/useLocale.js";
import { extensionError, extensionMessage } from "./extensionCatalog.js";
import { unifiedManagementRequest } from "./pluginPlatformApi.js";
import { serviceStatus, type ServiceLink } from "./serviceLinks.js";
import type { Method } from "./workspaceCatalog.js";

function methodTitle(mode: Method["request"]["mode"]) {
  return t(mode === "query" ? "unified.method.query"
    : mode === "subscription" ? "unified.method.subscription" : "unified.method.button");
}

function Party({ party }: { party: ServiceLink["consumer"] }) {
  return <div className="extension-ledger">
    <bdi>{party.pluginId} · {party.version}</bdi>
    {party.publisherId && <small dir="ltr">{party.publisherId} · {party.publisherKeyId}</small>}
    <small dir="ltr">{party.packageSha256}</small>
  </div>;
}

export function ServiceReview({ link, owner }: { link: ServiceLink | Method; owner: string }) {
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
      <strong>{request.mode === "live" ? t("unified.service.title") : methodTitle(request.mode)}</strong>
      <bdi>{request.title}</bdi>
      {approved && <Badge>{t("unified.service.active")}</Badge>}
    </div>
    <div dir="ltr" className="extension-service-path">
      <bdi>{request.provider}@{request.beforeVersion
        ? "[" + request.version + ", " + request.beforeVersion + ")" : request.version} / {request.service}</bdi> → <bdi>{link.pluginId} / {link.id}</bdi>
    </div>
    {reason ? <p role="status">{t((request.mode !== "live" || request.beforeVersion) && reason !== "SERVICE_UNAVAILABLE"
      ? "unified.method.incompatible" : serviceStatus(link))}</p>
      : <div className="extension-series">
        {request.mode === "live" ? <>
        <div><bdi>{request.field} · {request.unit}</bdi> · {t("unified.series.liveOnly")}</div>
        <div className="extension-service-bindings">{request.bindings.map(binding =>
          <bdi key={JSON.stringify(binding)}>{binding.exchange} / {binding.marketType} / {binding.symbol} → {binding.asset}</bdi>)}</div>
        </> : <div className="extension-method-schema" dir="ltr">
          <bdi>{request.service} · {"protocol" in link && "v" + String(link.protocol)}
            {request.intervalMs && " · " + request.intervalMs + " ms"}</bdi>
          {request.inputs.map(field => <bdi key={field.id}>{field.id} ({field.type}) = {field.choices.join(" / ")}</bdi>)}
          <bdi>→ {request.outputs.map(f => f.id + " (" + f.type + ", " + f.unit + ")").join(" · ")} × {request.maxRows}</bdi>
        </div>}
        <details className="extension-history">
          <summary>{t("unified.service.parties")}</summary>
          {link.provider && <Party party={link.provider} />}
          <Party party={link.consumer} />
        </details>
        {awaiting && owner === link.pluginId && <Checkbox checked={checked} disabled={busy}
          label={t(request.mode === "live" ? "unified.service.consent" : "unified.method.consent")}
          onChange={e => setChecked(e.target.checked)} />}
        {(owner === link.pluginId || approved) && <div className="extension-history-action">
          <Button size="sm" disabled={busy || (awaiting && !checked)} onClick={() => void review()}>
            {t(approved ? "unified.service.revoke" : "unified.service.approve")}
          </Button>
        </div>}
        {error && <small role="alert">{error}</small>}
      </div>}
  </section>;
}
