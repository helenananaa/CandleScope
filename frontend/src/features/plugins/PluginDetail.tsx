import { Button } from "../../components/ui/Button.js";
import { Tabs } from "../../components/ui/Choice.js";
import { tabId, tabPanelId } from "../../components/ui/helpers.js";
import { Badge, InlineAlert } from "../../components/ui/Display.js";
import { useId, useState } from "react";
import { t } from "../../i18n/index.js";
import { useLocale } from "../../i18n/useLocale.js";
import { pluginStatus } from "./pluginCenterModel.js";
import type { PluginCatalogPlugin, PluginManagementDetail } from "./pluginPlatformTypes.js";

/**
 * A Platform v2 installation. It no longer runs: the page says so, points to the
 * marketplace for an updated unified package and keeps the record's diagnostics.
 */
export default function PluginDetail({ selected, detail, loading, error, reload, onBack, onDiscover }: {
  selected: PluginCatalogPlugin; detail: PluginManagementDetail | null; loading: boolean; error: string | null;
  reload(): Promise<void>; onBack(): void; onDiscover(): void;
}) {
  useLocale();
  const [page, setPage] = useState("overview");
  const tabsId = useId();
  // The page shown below the tabs is their tab panel.
  const panel = { role: "tabpanel", id: tabPanelId(tabsId, page), "aria-labelledby": tabId(tabsId, page) } as const;
  const status = pluginStatus(selected);
  return <section className="pc-detail" aria-label={selected.name}>
    <Button variant="ghost" size="sm" className="pc-back" onClick={onBack}>{t("pc.back")}</Button>
    <header className="pc-detail-header">
      <div className="pc-monogram" aria-hidden="true">{selected.name.slice(0, 1).toUpperCase()}</div>
      <div><h3>{selected.name}</h3><p>{selected.publisher} · {selected.version}</p></div>
      <Badge tone={status === "active" ? "success" : status === "attention" ? "warning" : "neutral"}>{t(`pc.${status}`)}</Badge>
    </header>
    <InlineAlert action={<Button size="sm" onClick={onDiscover}>{t("pc.discover")}</Button>}>
      {t("unified.legacyUpgrade")}
    </InlineAlert>
    <Tabs id={tabsId} className="pc-detail-tabs" label={selected.name} value={page} onChange={setPage}
      tabs={(["overview", "diagnostics"] as const).map((key) => ({
        value: key,
        label: t(key === "diagnostics" ? "pc.diagnostics" : "pc.overview"),
      }))} />
    {loading && <p role="status">{t("plugin.loadingDetail")}</p>}
    {error && <InlineAlert tone="danger" action={<Button size="sm" onClick={() => void reload()}>{t("shell.retry")}</Button>}>{error}</InlineAlert>}
    {page === "overview" && <div className="pc-detail-body" {...panel}>
      <div className="pc-contributions">{selected.contributions.map((item) => <article key={item.id}><strong>{item.title}</strong><small>{item.kind}</small></article>)}</div>
    </div>}
    {page === "diagnostics" && <div className="pc-detail-body" {...panel}>
      <p>{selected.id} · {selected.trust?.mode ?? selected.trustLevel}</p>
      {detail && <>
        {detail.health.entrypoints.some((item) => item.runtimeSupply !== undefined) && <>
          <h4>{t("plugin.runtimeSupply")}</h4>
          {detail.health.entrypoints.filter((item) => item.runtimeSupply !== undefined).map((item) => {
            const supply = item.runtimeSupply!;
            return (
              <p key={item.entrypointId} data-runtime-supply={supply.source}>
                {item.entrypointId} · {supply.runtimeId} {supply.version} · {supply.source}
                · {supply.verificationStatus} · {supply.reproducible ? t("plugin.reproducible") : t("plugin.unreproducible")}
              </p>
            );
          })}
        </>}
        <h4>{t("plugin.health")}</h4>
        <p>{detail.health.available ? t("plugin.available") : t("plugin.unavailableReason", { reason: detail.health.unavailableReason ?? t("plugin.unknownReason") })}</p>
        <h4>{t("plugin.updateRollback")}</h4>
        <p>
          {t("plugin.updateSource")}
          {detail.update.latest ? t("plugin.verifiedAvailable", { version: detail.update.latest.version }) : ""}
          {detail.update.reason ? ` · ${detail.update.reason}` : ""}
        </p>
        {detail.update.candidate && <p>{t("plugin.candidate", { version: detail.update.candidate.version, phase: detail.update.candidate.phase })}</p>}
        <p>{detail.rollback.available
          ? t("plugin.rollbackAvailable", { target: detail.rollback.target?.version ?? detail.rollback.target?.state ?? t("plugin.previousActive") })
          : t("plugin.rollbackUnavailable", { reason: detail.rollback.reason ?? t("plugin.unavailable") })}</p>
        <h4>{t("plugin.dataRetention")}</h4>
        <p>{t("plugin.dataRetentionHint")}</p>
        <pre>{JSON.stringify(detail.dataRetention.storage, null, 2)}</pre>
      </>}
      <Button onClick={onDiscover}>{t("pc.discover")}</Button>
    </div>}
  </section>;
}
