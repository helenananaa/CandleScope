import { useState } from "react";
import { discovery, marketFilters, reasonKeys, type MarketFilter } from "./marketDiscovery.js";
import { PackageRequirements } from "./PackageRequirements.js";
import { describeImpact, readImpact } from "./changeImpact.js";
import { confirmAction } from "../../components/ui/overlay/overlayApi.js";
import { Button } from "../../components/ui/Button.js";
import { FileDrop } from "../../components/ui/Inputs.js";
import { Badge } from "../../components/ui/Display.js";
import { t } from "../../i18n/index.js";
import { useLocale } from "../../i18n/useLocale.js";
import type { PluginMarketplaceStatus, PluginPlatformRuntime, PluginRuntimeRegistryStatus } from "./pluginPlatformTypes.js";
import { releaseChannelLabel, releaseChannelOrder, runtimeVerificationLabel } from "./pluginLabels.js";
import { checkMarketplaceUpdates, importMarketplaceFile, setMarketplaceSession, setMarketplaceUpdates, unifiedManagementRequest } from "./pluginPlatformApi.js";

const outcomeKeys = {
  verifying: "unified.update.verifying",
  updated: "unified.update.done", current: "appUpdate.latest", pending: "unified.update.review",
  review: "unified.update.review", vault: "unified.update.vault", offline: "appUpdate.checkFailed",
  failed: "appUpdate.failed", "rolled-back": "plugin.notice.state.rollback",
} as const;
export function MarketplacePanel({
  runtime,
  status,
  busy,
  run,
  query = "",
}: {
  runtime: PluginPlatformRuntime;
  query?: string;
  status: PluginMarketplaceStatus | null;
  busy: string | null;
  run(key: string, operation: () => Promise<void>): Promise<void>;
}) {
  useLocale();
  const [filter, setFilter] = useState<MarketFilter>("all");
  const catalog = runtime.view.marketplaceCatalog;
  if (catalog === null) {
    return (
      <section className="plugin-marketplace-panel plugin-settings-card">
        <p>{t("plugin.market.loading")}</p>
      </section>
    );
  }
  const { rows, counts } = discovery(catalog.plugins, status?.candidates ?? [], query);
  const entries = rows.filter(row => row.filters[filter]);
  const accessId = status?.accessId;
  const change = (key: string, perform: () => Promise<void>) => run(key, async () => {
    await perform();
    await runtime.actions.refresh();
  });
  return (
    <section className="plugin-marketplace-panel plugin-settings-card" data-plugin-marketplace>
      <header className="plugin-settings-card-header">
        <div>
          <h3>{t("plugin.marketplace")}</h3>
          <p>{t("plugin.market.desc")}</p>
        </div>
        <span
          className={`plugin-state-pill ${catalog.enabled ? "is-ready" : "is-muted"}`}
          data-plugin-marketplace-state
        >
          {catalog.enabled ? t("plugin.on") : catalog.marketplaces.length ? t("unified.market.stopped") : t("plugin.unconfigured")}
        </span>
      </header>
      {accessId && runtime.view.managementAvailable && <div className="plugin-action-row">
        <Button size="sm" data-marketplace-access={catalog.enabled ? "pause" : "enable"}
          disabled={busy !== null || catalog.enabled !== status.enabled}
          onClick={() => void change("marketplace-session", () => setMarketplaceSession(accessId, !catalog.enabled))}>
          {t(catalog.enabled ? "unified.market.stop" : "unified.market.start")}
        </Button>
        {!catalog.enabled && <small>{t("unified.market.resume")}</small>}
      </div>}
      {!catalog.enabled && !catalog.marketplaces.length && (
        <div className="plugin-empty-state plugin-marketplace-empty">
          <strong>{t("plugin.market.missing")}</strong>
          <p>{t("plugin.market.missingHint")}</p>
        </div>
      )}
      <details className="plugin-technical-details">
        <summary>{t("plugin.market.policy")}</summary>
        <p>{t(catalog.marketplaces.some(m => !m.offlineOnly) ? "unified.update.notice" : "plugin.market.policyHint")}</p>
        {catalog.rollout && <p>{t("plugin.market.channel", { channel: releaseChannelLabel(catalog.rollout.channel), order: releaseChannelOrder() })}</p>}
        {status?.telemetry && (
          <p data-marketplace-telemetry={status.telemetry.enabled ? "enabled" : "disabled"}>
            {t("plugin.market.telemetry", {
              state: status.telemetry.enabled ? t("plugin.market.telemetryOn") : t("plugin.market.telemetryOff"),
            })}
          </p>
        )}
      </details>
      <div className="plugin-marketplace-roots">
        {catalog.marketplaces.map((marketplace) => (
          <article key={marketplace.marketplaceId} data-marketplace-source={marketplace.marketplaceId}>
            <div>
              <strong>{marketplace.marketplaceId}{marketplace.offlineOnly && " · " + t("status.ws.offline")}</strong>
              <small className="extension-detail" dir="ltr">{marketplace.indexUrl}</small>
              <small className="extension-detail" dir="ltr">{marketplace.keyId}</small>
              {catalog.enabled && <small>
                {marketplace.cache.status === "valid"
                  ? t("plugin.market.cacheVerified", { sequence: marketplace.cache.sequence, expires: marketplace.cache.expiresAt })
                  : t("plugin.market.cacheUnavailable", { reason: marketplace.cache.reason ?? t("plugin.market.noVerifiedIndex") })}
              </small>}
              {marketplace.historyRemaining !== undefined && <small role="status" data-market-history>
                {t("unified.update.verifying")} · {marketplace.historyRemaining}
              </small>}
            </div>
            {catalog.enabled && marketplace.enabled && runtime.view.managementAvailable &&
              <FileDrop compact label={t("unified.market.index")} accept=".json" disabled={busy !== null}
                onFiles={files => { const file = files[0]; if (file) void change("marketplace-index",
                  () => importMarketplaceFile({ marketplaceId: marketplace.marketplaceId }, file)); }} />}
            {!marketplace.offlineOnly && <Button size="sm"
              data-marketplace-refresh={marketplace.marketplaceId}
              disabled={!runtime.view.managementAvailable || !catalog.enabled || !marketplace.enabled || busy !== null}
              onClick={() => void run(
                `refresh:${marketplace.marketplaceId}`,
                () => runtime.actions.refreshMarketplace(marketplace.marketplaceId),
              )}
            >
              {busy === `refresh:${marketplace.marketplaceId}` ? t("plugin.market.verifying") : t("plugin.market.refreshIndex")}
            </Button>}
          </article>
        ))}
      </div>
      {runtime.view.managementAvailable && !!status?.updatePolicies?.length && (
        <section className="plugin-marketplace-list" aria-label={t("unified.update.title")} data-market-updates>
          <div className="plugin-marketplace-title">
            <strong>{t("unified.update.title")}</strong>
            <Button size="sm" data-market-check disabled={!!busy || !catalog.enabled || !status.automaticUpdates}
              onClick={() => void change("marketplace-check", checkMarketplaceUpdates)}>{t("appUpdate.checkNow")}</Button>
          </div>
          <small>{t("unified.update.notice")}</small>
          {status.updatePolicies.filter(row => row.pluginId.toLocaleLowerCase().includes(query.trim().toLocaleLowerCase()))
            .map(row => <article key={row.pluginId} data-market-auto={row.pluginId} data-update-state={row.outcome}>
              <div className="plugin-marketplace-title">
                <bdi>{row.pluginId} · {row.installedVersion}</bdi>
                <Button size="sm" aria-pressed={row.enabled} disabled={!!busy || (!row.enabled && (!catalog.enabled || !row.available))}
                  onClick={() => void (async () => {
                    if (!row.enabled && !(await confirmAction({
                      title: t("unified.update.title") + " · " + row.pluginId,
                      message: [t("unified.update.notice"), row.marketplaceId, row.publisherId,
                        row.publisherKeyId].join("\n"), confirmLabel: t("extensions.enable"),
                    }))) return;
                    await change("auto:" + row.pluginId, () => setMarketplaceUpdates(row.pluginId, row.reviewId, !row.enabled));
                  })()}>{t(row.enabled ? "extensions.disable" : "extensions.enable")}</Button>
              </div>
              <small dir="ltr">{row.marketplaceId} · {row.publisherId}</small>
              <div role="status">
                {row.enabled && <Badge>{t(catalog.enabled ? "plugin.on" : "unified.market.stopped")}</Badge>}
                {row.outcome !== "idle" && <span>{t(outcomeKeys[row.outcome])}</span>}
                {row.impact && <p role="alert">{describeImpact(row.impact)}</p>}
                {row.checkedAt && <time dir="ltr" dateTime={row.checkedAt}> · {row.checkedAt.slice(0, 19).replace("T", " ")} UTC</time>}
              </div>
            </article>)}
        </section>
      )}
      {catalog.plugins.length > 0 && <div className="plugin-action-row pc-market-filters" role="group" aria-label={t("pc.filter")}>
        {(Object.keys(marketFilters) as MarketFilter[]).map(key =>
          <Button key={key} size="sm" aria-pressed={filter === key} data-market-filter={key} onClick={() => setFilter(key)}>
            {t(marketFilters[key])} · {counts[key]}
          </Button>)}
      </div>}
      <div className="plugin-marketplace-list">
        {entries.map(({ entry, candidate, selectedArtifact, unifiedRelease, stale }) => {
          const source = catalog.marketplaces.find(m => m.marketplaceId === entry.marketplaceId);
          const approval = candidate?.unifiedApproval;
          const rollback = entry.legacyRollback;
          const info = candidate?.compatibility.overview;
          const mayProceed = runtime.view.managementAvailable && catalog.enabled && entry.installable && unifiedRelease
            && !entry.latest.revoked;
          return (
            <article key={entry.pluginId} data-marketplace-plugin={entry.pluginId}>
              <div className="plugin-marketplace-title">
                <div>
                  <strong><bdi>{info?.name ?? entry.pluginId}</bdi></strong>
                  {info && <small dir="ltr">{entry.pluginId}</small>}
                  <small>{t("plugin.market.publisherKey", { publisher: entry.publisher.displayName, key: entry.publisher.keyId.slice(0, 24), boundary: t("plugin.market.notCodeSafety") })}</small>
                </div>
                <span>
                  {entry.latest.version} · {entry.latest.licenseExpression}
                  {entry.latest.revoked ? t("plugin.market.revokedSuffix") : ""}
                </span>
              </div>
              {entry.blockedBy && unifiedRelease && <p data-market-blocked={entry.blockedBy} role="status">
                {t(reasonKeys[entry.blockedBy])}
                {entry.blockedBy === "host" && <bdi> · {entry.latest.minimumHostVersion}</bdi>}
                {entry.blockedBy === "platform" && entry.assurances && <bdi>
                  {" · "}{entry.assurances.platform.os} / {entry.assurances.platform.arch}</bdi>}
              </p>}
              {stale && <p role="alert" data-market-stale="">{t("unified.update.review")}</p>}
              {info && <section className="plugin-market-overview" data-market-overview="">
                <PackageRequirements {...info} />
                {info.features.some(f => f.title) && <div className="plugin-market-features">
                  {info.features.filter(f => f.title).map(f => <Badge key={f.id}><bdi>{f.title}</bdi></Badge>)}
                </div>}
              </section>}
              {entry.assurances && (
                <div className="plugin-marketplace-assurances" data-marketplace-assurances={entry.pluginId}>
                  <span data-marketplace-publisher-verified={entry.assurances.publisherVerified}>
                    {t("plugin.market.publisher", {
                      state: entry.assurances.publisherVerified ? t("plugin.market.verified") : t("plugin.market.unverified"),
                    })}
                  </span>
                  <span data-marketplace-official-maintained={entry.assurances.officialMaintained}>
                    {t("plugin.market.maintainer", {
                      who: entry.assurances.officialMaintained ? t("plugin.market.official") : t("plugin.market.community"),
                    })}
                  </span>
                  <span data-marketplace-sandbox-available={entry.assurances.sandbox.available}>
                    {t("plugin.market.sandbox", {
                      state: entry.assurances.sandbox.available ? t("plugin.market.sandboxLocal") : t("plugin.market.sandboxUnavailable"),
                    })}
                    {` · ${entry.assurances.sandbox.runtimeKinds.join(", ") || t("plugin.market.noRuntime")}`}
                  </span>
                  <span data-marketplace-rollout-stage={entry.assurances.rolloutStage}>
                    {t("plugin.market.stage", { stage: entry.assurances.rolloutStage })}
                  </span>
                  <details data-marketplace-permission-scope>
                    <summary>
                      {t("plugin.market.permScope", {
                        required: entry.assurances.permissions.required.length,
                        optional: entry.assurances.permissions.optional.length,
                      })}
                    </summary>
                    <pre>{JSON.stringify(entry.assurances.permissions, null, 2)}</pre>
                  </details>
                </div>
              )}
              <details className="plugin-technical-details"><summary>{t("plugin.techDetails")}</summary>
              <p dir="ltr">{source?.marketplaceId} · {entry.publisher.publisherId} · {entry.publisher.keyId}</p>
              <p>{t("plugin.market.artifact", {
                sha: selectedArtifact.sha256,
                size: selectedArtifact.size,
                index: entry.latest.transparency.logIndex,
              })}</p>
              <time dateTime={entry.latest.publishedAt} dir="ltr">{entry.latest.publishedAt}</time>
              {!!entry.latest.dependencies.length && <ul>{entry.latest.dependencies.map((dep, i) =>
                <li key={i} dir="ltr">{dep.name} · {dep.version} · {dep.licenseExpression}</li>)}</ul>}
              </details>
              <p>
                {t("plugin.market.installed", { version: entry.installedVersion ?? t("plugin.market.notInstalled") })}
                {candidate ? t("plugin.market.candidate", { version: candidate.version, phase: candidate.phase }) : ""}
              </p>
              {!unifiedRelease && <p>{t("unified.legacyUpgrade")}</p>}
              {candidate && (
                <div className="plugin-marketplace-candidate" data-marketplace-candidate-phase={candidate.phase}>
                  <p>
                    {t("plugin.market.compatibility", { host: candidate.compatibility.hostVersion, migration: candidate.migration.policy })}
                    {t("plugin.market.permissionConfirmation", { state: candidate.permissionDiff.requiresConfirmation ? t("plugin.market.required") : t("plugin.market.notRequired") })}
                    {candidate.compatibility.runtimeKinds ? ` · ${candidate.compatibility.runtimeKinds.join(", ")}` : ""}
                    {candidate.compatibility.cacheReuse === true ? t("plugin.market.offlineCache") : ""}
                  </p>
                  {candidate.permissionDiff.permissions.length > 0 && (
                    <ul>
                      {candidate.permissionDiff.permissions.map((permission) => (
                        <li key={permission.permissionId}>
                          {permission.permissionId} · {permission.change}
                          {permission.requiresConfirmation ? t("plugin.market.confirmationRequired") : ""}
                          {approval?.scopes && <div className="extension-detail" dir="ltr" data-market-scope={permission.permissionId}>
                            {permission.previousScope && permission.change !== "unchanged" &&
                              <><code>{JSON.stringify(permission.previousScope)}</code> → </>}
                            <code>{JSON.stringify(permission.requestedScope)}</code>
                          </div>}
                        </li>
                      ))}
                    </ul>
                  )}
                  {approval?.contributions && <div data-marketplace-contributions>
                    <strong>{t("unified.provides")}</strong>
                    <ul>{approval.contributions.map(c => <li key={c.id} dir="ltr">{c.id} · {c.kind} · {c.entryId}</li>)}</ul>
                  </div>}
                  {candidate.phase === "rolled-back" && candidate.fromVersion &&
                    entry.installedVersion === candidate.fromVersion && <p role="alert" data-market-restored="">
                      {t("unified.discover.restored", { version: entry.installedVersion })}
                    </p>}
                  {candidate.observation.status !== "not-started" && (
                    <p>{t("plugin.market.healthObservation", { status: candidate.observation.status, detail: candidate.observation.detail ? ` · ${candidate.observation.detail}` : "" })}</p>
                  )}
                  {candidate.phase === "quarantined" && (
                    <p role="alert">{t("plugin.market.revoked")}</p>
                  )}
                </div>
              )}
              <div className="plugin-action-row">
                {catalog.enabled && entry.installable && unifiedRelease && selectedArtifact.size <= 16 * 1024 * 1024
                  && runtime.view.managementAvailable &&
                  <FileDrop compact label={t("unified.market.artifact")} accept=".cspkg" disabled={busy !== null}
                    onFiles={files => { const file = files[0]; if (file) void change("marketplace-artifact",
                      () => importMarketplaceFile({ pluginId: entry.pluginId, version: entry.latest.version,
                        sha256: selectedArtifact.sha256 }, file)); }} />}
                {!source?.offlineOnly && <Button size="sm"
                  data-marketplace-prepare={entry.pluginId}
                  disabled={!runtime.view.managementAvailable || !catalog.enabled || !entry.installable || !unifiedRelease || busy !== null}
                  onClick={() => void run(
                    `prepare:${entry.pluginId}`,
                    () => runtime.actions.prepareMarketplaceRelease(entry.pluginId, entry.latest.version),
                  )}
                >
                  {busy === `prepare:${entry.pluginId}` ? t("plugin.market.downloading") : t("plugin.market.downloadStage")}
                </Button>}
                {approval && candidate?.phase === "verified-staged" && (
                  <Button size="sm"
                    data-marketplace-apply={entry.pluginId}
                    disabled={!mayProceed || busy !== null}
                    onClick={() => void run(
                      `apply:${entry.pluginId}`,
                      () => runtime.actions.applyMarketplaceRelease(entry.pluginId),
                    )}
                  >
                    {busy === `apply:${entry.pluginId}` ? t("plugin.market.probing") : t("plugin.market.applyStaged")}
                  </Button>
                )}
                {approval && candidate?.phase === "activation-staged" && (
                  <Button size="sm"
                    data-marketplace-activate={entry.pluginId}
                    disabled={!mayProceed || busy !== null}
                    onClick={() => void run(`activate:${entry.pluginId}`, async () => {
                      const impact = approval.previousGeneration == null ? undefined :
                        readImpact(await unifiedManagementRequest("/impact", { id: entry.pluginId }));
                      if (!(await confirmAction({
                        title: t("plugin.market.activateConfirm", { plugin: entry.pluginId, version: candidate.version }),
                        message: [
                          t("plugin.market.approveUnified", {
                            digest: approval.packageSha256,
                            permissions: approval.permissions.length
                              ? approval.scopes ? JSON.stringify(approval.scopes)
                                : `${t("plugin.market.chartScope")} (${approval.permissions.join(", ")})`
                              : t("format.none"),
                          }),
                          approval.contributions?.map(c => c.id + " · " + c.kind).join(", ") ?? "",
                          approval.legacy ? t("plugin.market.copyLegacyData") : "",
                          describeImpact(impact),
                        ].filter(Boolean).join("\n"),
                        confirmLabel: t("plugin.market.activateObserve"),
                      }))) return;
                      await runtime.actions.activateMarketplaceRelease(entry.pluginId, approval);
                    })}
                  >
                    {busy === `activate:${entry.pluginId}` ? t("plugin.market.activating") : t("plugin.market.activateObserve")}
                  </Button>
                )}
                {rollback && candidate?.phase !== "observing" && (
                  <Button size="sm"
                    data-marketplace-rollback={entry.pluginId}
                    disabled={!runtime.view.managementAvailable || busy !== null}
                    onClick={() => void (async () => {
                      if (!(await confirmAction({
                        title: t("plugin.rollbackAvailable", { target: `${entry.pluginId} ${rollback.version}` }),
                        message: [t("plugin.dataRetentionHint"), t("unified.legacyUpgrade")].join(" "),
                        confirmLabel: t("plugin.rollback"),
                      }))) return;
                      void run(`rollback:${entry.pluginId}`, () => runtime.actions.rollbackMarketplaceMigration(entry.pluginId, rollback));
                    })()}
                  >
                    {t("plugin.rollback")}
                  </Button>
                )}
              </div>
            </article>
          );
        })}
        {status?.quarantine && status.quarantine.length > 0 && (
          <details className="plugin-technical-details" data-marketplace-quarantine>
            <summary>{t("plugin.market.quarantine", { count: status.quarantine.length })}</summary>
            {status.quarantine.map((item) => (
              <p key={`${item.bundleSha256}:${item.quarantinedAt}`}>
                {item.pluginId} {item.version} · {item.reason} · {item.quarantinedAt}
              </p>
            ))}
          </details>
        )}
        {catalog.plugins.length > 0 && !entries.length && <p role="status">{t("pc.noResults")}</p>}
        {catalog.enabled && !catalog.plugins.length && <p>{t("plugin.market.emptyIndex")}</p>}
      </div>
    </section>
  );
}

export function RuntimeRegistryPanel({ status }: { status: PluginRuntimeRegistryStatus }) {
  useLocale();
  const size = (value: number) => `${(value / (1024 * 1024)).toFixed(1)} MiB`;
  return (
    <section className="plugin-settings-card plugin-runtime-registry-card" data-runtime-registry-revision={status.active.revision}>
      <header className="plugin-settings-card-header">
        <div>
          <h3>{t("plugin.runtime.hostManaged")}</h3>
          <p>
            {t("plugin.host.registryRevision", { id: status.active.registryId, revision: status.active.revision })} · {t("plugin.runtime.autoUpdateOff")}
          </p>
        </div>
        <Badge>{t("plugin.count", { count: status.runtimes.length })}</Badge>
      </header>
      {status.runtimes.map((item) => (
        <article key={`${item.runtimeId}:${item.kind}:${item.os}:${item.arch}`} className="plugin-runtime-registry-row">
          <strong>{item.runtimeId} · {item.version}</strong>
          <p>{item.kind} · {item.os}/{item.arch} · {size(item.size)} · {runtimeVerificationLabel(item.verificationStatus)}</p>
          <small>
            {t("plugin.host.runtimeFingerprint", {
              owner: t("plugin.host.hostManaged"),
              license: item.license,
              refs: t("plugin.runtime.refs", { count: item.referenceCount }),
              hash: `${item.sha256.slice(7, 19)}…`,
            })}
          </small>
        </article>
      ))}
      {status.systemRuntimes.map((item) => (
        <article key={`${item.runtimeId}:${item.kind}`} className="plugin-runtime-registry-row is-system">
          <strong>{item.runtimeId} · {item.version}</strong>
          <p>{t("plugin.host.systemRuntime", { kind: item.kind, size: size(item.artifactSize), state: t("plugin.runtime.probed") })}</p>
          <small>{t("plugin.runtime.devLocal", { path: item.executable })}</small>
        </article>
      ))}
    </section>
  );
}
