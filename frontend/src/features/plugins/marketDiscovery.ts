import type { PluginMarketplaceCandidate, PluginMarketplaceCatalog } from "./pluginPlatformTypes.js";

export type MarketEntry = PluginMarketplaceCatalog["plugins"][number];
export const marketFilters = {
  all: "interval.tab.all",
  available: "unified.discover.available",
  updates: "settings.updates.title",
  installed: "pc.installed",
  attention: "pc.attention",
} as const;
export type MarketFilter = keyof typeof marketFilters;

export const reasonKeys = {
  current: "unified.discover.current", owner: "unified.discover.owner", migration: "unified.discover.migration",
  host: "unified.api.required", platform: "plugin.market.sandboxUnavailable", isolation: "plugin.market.sandboxUnavailable",
  size: "unified.discover.size", blocked: "unified.market.blocked", revoked: "plugin.market.revoked",
} as const;

export function hostArtifact(entry: MarketEntry) {
  return entry.latest.artifacts?.find(a => a.artifactId === entry.assurances?.platform.artifactId)
    ?? entry.latest.artifact;
}

/** Match the exact artifact. A revoked release can only disclose its quarantine state. */
export function currentCandidate(entry: MarketEntry, candidate?: PluginMarketplaceCandidate) {
  if (!candidate || candidate.pluginId !== entry.pluginId || candidate.version !== entry.latest.version ||
      candidate.publisherId !== entry.publisher.publisherId ||
      (entry.latest.revoked && candidate.phase !== "quarantined") ||
      (entry.marketplaceId && candidate.marketplaceId !== entry.marketplaceId) ||
      (entry.assurances && !entry.assurances.platform.available) ||
      candidate.bundleSha256 !== hostArtifact(entry).sha256) return null;
  return candidate;
}

export function discovery(plugins: MarketEntry[], candidates: PluginMarketplaceCandidate[], query: string) {
  const byId = new Map(candidates.map(c => [c.pluginId, c]));
  const words = query.trim().toLocaleLowerCase().split(/\s+/);
  const counts = { all: 0, available: 0, updates: 0, installed: 0, attention: 0 };
  const rows = [];
  for (const entry of plugins) {
    const selectedArtifact = hostArtifact(entry);
    const unifiedRelease = selectedArtifact.packageFormat === "candlescope.unified-bundle/2";
    const staged = byId.get(entry.pluginId);
    const candidate = currentCandidate(entry, staged);
    const info = candidate?.compatibility.overview;
    const text = [entry.pluginId, entry.publisher.displayName, entry.publisher.publisherId, entry.marketplaceId,
      entry.latest.licenseExpression, entry.latest.version, ...(entry.latest.runtimeKinds ?? []),
      ...(entry.latest.dependencies ?? []).map(d => d.name), info?.name, ...Object.keys(info?.requires ?? {}),
      ...Object.keys(info?.dependencies ?? {}), ...Object.keys(info?.optional ?? {}),
      ...info?.services.map(s => s.provider) ?? [], ...info?.features.flatMap(f => [f.kind, f.id, f.title]) ?? [],
      ...candidate?.unifiedApproval?.contributions?.flatMap(f => [f.id, f.kind]) ?? [],
      ...candidate?.compatibility.runtimeKinds ?? [], ...candidate?.unifiedApproval?.permissions ?? [],
    ].join(" ").toLocaleLowerCase();
    if (!words.every(k => text.includes(k))) continue;
    const available = unifiedRelease && entry.installable && !entry.latest.revoked;
    const installed = entry.installedVersion !== null;
    const stale = !!staged && !candidate && ["verified-staged", "activation-staged"].includes(staged.phase);
    const action = stale || (candidate && ["quarantined", "failed", "rolled-back"].includes(candidate.phase))
      || (!available && entry.blockedBy !== "current");
    const filters = { all: true, available, installed, updates: available && installed
      && entry.installedVersion !== entry.latest.version, attention: Boolean(action) };
    for (const key of Object.keys(counts) as MarketFilter[]) if (filters[key]) counts[key]++;
    rows.push({ entry, candidate, selectedArtifact, unifiedRelease, filters, stale });
  }
  return { counts, rows };
}
