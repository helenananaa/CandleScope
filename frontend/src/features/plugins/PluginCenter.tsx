import { Button, OptionButton } from "../../components/ui/Button.js";
import { InlineAlert } from "../../components/ui/Display.js";
import { Input, Select } from "../../components/ui/Field.js";
import { TabPanel, Tabs } from "../../components/ui/Choice.js";
import { describeError } from "../../i18n/serverErrors.js";
import { useEffect, useId, useMemo, useRef, useState, type ReactNode } from "react";
import { t } from "../../i18n/index.js";
import { useLocale } from "../../i18n/useLocale.js";
import PluginAdvanced from "./PluginAdvanced.js";
import ExtensionManager from "../extensions/ExtensionManager.js";
import UnifiedPluginManager from "../extensions/UnifiedPluginManager.js";
import PluginDetail from "./PluginDetail.js";
import { MarketplacePanel } from "./PluginManagementSections.js";
import { filterPlugins, pluginStatus, type PluginFilter } from "./pluginCenterModel.js";
import { localizePluginContribution } from "./pluginLocalization.js";
import { usePluginDetail } from "./usePluginDetail.js";
import type { PluginMarketplaceStatus, PluginPlatformRuntime } from "./pluginPlatformTypes.js";

export type PluginCenterSection = "installed" | "discover" | "advanced" | "install" | "extensions";

const TABS = ["installed", "discover", "advanced", "extensions"] as const;

/**
 * The plugin center, shown in Settings → 插件与扩展. While a plugin installs, `onBusyChange`
 * tells Settings to stay open.
 */
export function PluginSettingsPanel({ runtime, initialSection = "installed", onBusyChange }: {
  runtime: PluginPlatformRuntime; initialSection?: PluginCenterSection; onBusyChange?: (busy: boolean) => void;
}) {
  const locale = useLocale();
  const [section, setSection] = useState<PluginCenterSection>(initialSection);
  const [installBusy, setInstallBusy] = useState(false);
  const [unifiedCount, setUnifiedCount] = useState(0);
  const [query, setQuery] = useState("");
  const [filter, setFilter] = useState<PluginFilter>("all");
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [mobileDetail, setMobileDetail] = useState(false);
  const [marketplaceStatus, setMarketplaceStatus] = useState<PluginMarketplaceStatus | null>(null);
  const [marketplaceBusy, setMarketplaceBusy] = useState<string | null>(null);
  const [marketplaceError, setMarketplaceError] = useState<string | null>(null);
  const tabsId = useId();
  const marketRequest = useRef(0);
  const { openManager, closeManager } = runtime.actions;
  useEffect(() => { openManager(); return closeManager; }, [openManager, closeManager]);
  useEffect(() => {
    onBusyChange?.(installBusy);
    return () => onBusyChange?.(false);
  }, [installBusy, onBusyChange]);
  const plugins = useMemo(() => (runtime.view.catalog?.plugins ?? []).map((plugin) => ({
    ...plugin, contributions: plugin.contributions.map((item) => localizePluginContribution(item, locale)),
  })), [runtime.view.catalog?.plugins, locale]);
  const visible = filterPlugins(plugins, query, filter);
  const selected = visible.find((item) => item.id === selectedId) ?? visible[0] ?? null;
  const detailState = usePluginDetail(runtime, selected?.id ?? null);
  const platformEnabled = runtime.view.catalog?.platform.enabled === true;
  const cause = runtime.view.catalog?.platform.startupIssue;
  const loadMarket = runtime.actions.loadMarketplaceStatus;
  const management = runtime.view.managementAvailable;
  useEffect(() => {
    const request = ++marketRequest.current;
    if (section !== "discover" || !platformEnabled || !management) return;
    setMarketplaceError(null);
    void loadMarket().then((status) => {
      if (marketRequest.current === request) setMarketplaceStatus(status);
    }).catch((error: unknown) => {
      if (marketRequest.current === request) setMarketplaceError(error instanceof Error ? describeError(error, error.message) : String(error));
    });
    return () => { marketRequest.current += 1; };
  }, [section, platformEnabled, management, loadMarket]);
  useEffect(() => {
    if (!management || section !== "discover" || marketplaceBusy || !marketplaceStatus?.enabled
      || !marketplaceStatus.automaticUpdates) return;
    let disposed = false;
    let timer: ReturnType<typeof setTimeout>;
    const poll = async () => {
      try {
        if (document.hidden) return;
        const current = await loadMarket();
        if (!disposed && JSON.stringify(current) !== JSON.stringify(marketplaceStatus)) {
          setMarketplaceStatus(current);
          await runtime.actions.refresh();
        }
      } catch (error) {
        if (!disposed) setMarketplaceError(error instanceof Error ? describeError(error, error.message) : String(error));
      } finally {
        if (!disposed) timer = setTimeout(() => void poll(), 15000);
      }
    };
    timer = setTimeout(() => void poll(), 2000);
    return () => { disposed = true; clearTimeout(timer); };
  }, [management, section, marketplaceBusy, marketplaceStatus, loadMarket, runtime.actions]);
  const navigate = (next: PluginCenterSection) => { if (installBusy) return; setSection(next); setQuery(""); };
  const runMarketplace = async (key: string, operation: () => Promise<void>) => {
    if (marketplaceBusy) return;
    setMarketplaceBusy(key);
    setMarketplaceError(null);
    try { await operation(); setMarketplaceStatus(await loadMarket()); await detailState.reload(); }
    catch (error) {
      setMarketplaceError(error instanceof Error ? describeError(error, error.message) : String(error));
      // The server can roll back an activation and return an error for the candidate.
      await loadMarket().then(setMarketplaceStatus).catch(() => undefined);
    }
    finally { setMarketplaceBusy(null); }
  };
  const refreshAll = () => void runtime.actions.refresh().then(() => detailState.reload()).catch(() => undefined);
  const sectionBody = (children: ReactNode) => section === "install"
    ? <div className="pc-content">{children}</div>
    : <TabPanel tabsId={tabsId} value={section} className="pc-content">{children}</TabPanel>;
  return <div className="plugin-center" data-testid="plugin-manager" aria-label={t("plugin.title")}
    onKeyDown={(event) => {
      // Escape steps back from the install page before it closes Settings.
      if (event.key !== "Escape" || section !== "install" || installBusy) return;
      event.preventDefault();
      event.stopPropagation();
      navigate("installed");
    }}>
    <div className="pc-toolbar">
      <Tabs id={tabsId} label={t("plugin.title")} value={section} onChange={navigate}
        tabs={TABS.map((item) => ({
          value: item,
          disabled: installBusy,
          label: item === "extensions" ? t("extensions.title") : t(`pc.${item}`),
          ...(item === "installed" ? { badge: plugins.length + unifiedCount } : {}),
        }))} />
      <div className="pc-toolbar-actions">
        <Button size="sm" disabled={runtime.view.loading || installBusy} onClick={refreshAll}>{t("alert.refresh")}</Button>
        {management && <Button size="sm" variant="primary" disabled={installBusy} onClick={() => navigate("install")}>{t("pc.install")}</Button>}
      </div>
    </div>
    {!management && <InlineAlert>{t("pc.readonly")}</InlineAlert>}
    {!platformEnabled && runtime.view.catalog && (cause
      ? <InlineAlert tone="warning"><span data-market-startup={cause}>{t(cause === "marketplace-source"
        ? "unified.discover.invalidSource" : "unified.discover.failed")}</span></InlineAlert>
      : <InlineAlert>{t("plugin.marketplace")} · {t("common.off")}</InlineAlert>)}
    {runtime.view.error && <InlineAlert tone="danger">{runtime.view.error}</InlineAlert>}
    {runtime.view.notice && <InlineAlert action={<Button size="sm" variant="ghost" onClick={runtime.actions.clearNotice}>{t("export.closeBtn")}</Button>}>{runtime.view.notice}</InlineAlert>}
    {(section === "installed" || section === "discover") && <div className="pc-tools">
      <Input type="search" aria-label={t("pc.search")} placeholder={t("pc.search")} value={query} onChange={(event) => { setQuery(event.target.value); setMobileDetail(false); }} />
      {section === "installed" && <Select aria-label={t("pc.filter")} value={filter} onChange={(event) => { setFilter(event.target.value as PluginFilter); setMobileDetail(false); }}>{(["all", "active", "disabled", "attention"] as const).map((value) => <option key={value} value={value}>{t(value === "all" ? "trade.all" : `pc.${value}`)}</option>)}</Select>}
    </div>}
    {sectionBody(<>
      {section === "installed" && <UnifiedPluginManager onCountChange={setUnifiedCount} query={query} filter={filter}
        marketplace={runtime.view.marketplaceCatalog} onDiscover={() => navigate("discover")} />}
      {runtime.view.loading && !runtime.view.catalog && <p role="status">{t("plugin.loadingDetail")}</p>}
      {section === "installed" && runtime.view.catalog && <>
        <div className={`pc-library ${mobileDetail ? "pc-show-detail" : ""} ${visible.length ? "" : "pc-library-empty"}`}>
          {visible.length > 0 ? <>
            <nav className="pc-list" aria-label={t("pc.installed")}>{visible.map((plugin) => <OptionButton variant="row" key={plugin.id} aria-current={selected?.id === plugin.id ? "true" : undefined} onClick={() => { setSelectedId(plugin.id); setMobileDetail(true); }}>
              <span className="pc-list-title">{plugin.name}</span><span>{plugin.publisher} · {plugin.version}</span><small>{t(`pc.${pluginStatus(plugin)}`)}</small>
            </OptionButton>)}</nav>
            {selected && <PluginDetail key={selected.id} selected={selected} {...detailState} onBack={() => setMobileDetail(false)} onDiscover={() => navigate("discover")} />}
          </> : unifiedCount ? null : <div className="pc-empty"><h3>{query || filter !== "all" ? t("pc.noResults") : t("plugin.empty")}</h3>
            <p>{query || filter !== "all" ? t("pc.search") : t("pc.emptyHint")}</p>
            {query || filter !== "all" ? <Button onClick={() => { setQuery(""); setFilter("all"); }}>{t("interval.clear")}</Button> : management && <Button variant="primary" onClick={() => navigate("install")}>{t("pc.install")}</Button>}
          </div>}
        </div>
      </>}
      {section === "discover" && <>
        {marketplaceError && <InlineAlert tone="danger" action={<Button size="sm" onClick={() => void runMarketplace("refresh-status", () => runtime.actions.refresh())}>{t("shell.retry")}</Button>}>{marketplaceError}</InlineAlert>}
        {platformEnabled && <MarketplacePanel runtime={runtime} status={management ? marketplaceStatus : null} busy={marketplaceBusy} run={runMarketplace} query={query} />}
      </>}
      {section === "extensions" && <ExtensionManager />}
      {section === "advanced" && <PluginAdvanced runtime={runtime} />}
      {section === "install" && <UnifiedPluginManager installOnly onPendingChange={setInstallBusy}
        onInstalled={() => { setSection("installed"); setQuery(""); setFilter("all"); }} />}
    </>)}
  </div>;
}
