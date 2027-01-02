import { useState } from "react";
import { ReadDecision } from "./ReadDecision.js";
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
  const [remember, setRemember] = useState(false);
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
        ...(request.mode === "live" && request.additionalModes ? { additionalModes: request.additionalModes } : {}),
        ...(remember && !approved && link.remembered === false ? { remember: true } : {}),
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
        <div><bdi>{request.field} · {request.unit}</bdi> · {request.additionalModes
            ? [t("workbench.live"), ...(request.additionalModes.includes("alert") ? [t("shell.alerts")] : []),
              ...(request.additionalModes.includes("history") ? [t("unified.history.title"), t("unified.history.strategy")] : [])].join(" + ")
            : t("unified.series.liveOnly")}</div>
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
          label={t(remember || (request.mode === "live" && request.additionalModes) ? "unified.consent.read" : request.mode === "live" ? "unified.service.consent" : "unified.method.consent")}
          onChange={e => setChecked(e.target.checked)} />}
        {link.remembered && <small>{t("unified.consent.remember")}</small>}
        {awaiting && owner === link.pluginId && link.remembered === false &&
          <ReadDecision remember={remember} setRemember={value => { setRemember(value); setChecked(false); }} disabled={busy} />}
        {(owner === link.pluginId || approved) && <div className="extension-history-action">
          <Button size="sm" disabled={busy || (awaiting && !checked)} onClick={() => void review()}>
            {t(approved ? "unified.service.revoke" : "unified.service.approve")}
          </Button>
        </div>}
        {error && <small role="alert">{error}</small>}
      </div>}
  </section>;
}

/** A single decision for the visible read scopes. Commands and subscriptions stay separate. */
export function ReadGroup({ links }: { links: (ServiceLink | Method)[] }) {
  const [approved, setApproved] = useState(false);
  const [remember, setRemember] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const locale = useLocale();
  if (links.length < 2) return null;
  const canRemember = links.every(link => link.remembered === false);
  return <details className="extension-history" data-read-group="">
    <summary>{t("unified.consent.group", { count: links.length })}</summary>
    <div className="extension-series">
      {links.map(({ provider, id, request: c }) => <div className="extension-ledger" key={id}>
        <strong>{c.title}</strong>
        <bdi>{c.provider}@{provider?.version} / {c.service} → {links[0]!.pluginId}/{id}</bdi>
        <bdi>{c.mode === "live" ? [c.field, c.unit, ...c.bindings.map(b => [b.exchange, b.marketType, b.symbol, b.asset].join("/"))].join(" · ")
          : [...c.inputs.map(f => f.id + "=" + f.choices.join("/")), ...c.outputs.map(f => f.id + " (" + f.unit + ")")].join(" · ")}</bdi>
        {provider && <Party party={provider} />}
      </div>)}
      {canRemember && <ReadDecision remember={remember} setRemember={value => { setRemember(value); setApproved(false); }} disabled={busy} />}
      <Checkbox checked={approved} disabled={busy} label={t("unified.consent.read")}
        onChange={event => setApproved(event.target.checked)} />
      <Button size="sm" disabled={busy || !approved} onClick={() => {
        setBusy(true);
        setError("");
        void unifiedManagementRequest("/extensions/service", {
          items: links.map(({ pluginId, id, reviewId }) => ({ pluginId, id, reviewId })),
          approved: true, remember: canRemember && remember,
        }).catch(reason => {
          setApproved(false);
          setError(extensionMessage(extensionError(reason), links[0]!.pluginId, locale));
        }).finally(() => setBusy(false));
      }}>{t("unified.service.approve")}</Button>
      {error && <small role="alert">{error}</small>}
    </div>
  </details>;
}
