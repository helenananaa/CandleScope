import { ArchiveCleanup, ArchiveHistory } from "./ArchiveCleanup.js";
import { describeImpact, readImpact, type ChangeImpact } from "../plugins/changeImpact.js";
import { useEffect, useRef, useState, useSyncExternalStore } from "react";
import type { UnifiedIdentity, UnifiedManifest, UnifiedItem } from "../../../desktop/unified-entry-lifecycle.mjs";
import { approval, describeContribution, describePermission, type UnifiedReview } from "./unifiedApproval.js";
import { Badge, Button, Checkbox, Field, FileDrop, InlineAlert, Select } from "../../components/ui/index.js";
import { t } from "../../i18n/index.js";
import { useLocale } from "../../i18n/useLocale.js";
import { OpaquePluginFrame } from "../plugins/SandboxPluginFrame.js";
import { ExtensionPreview } from "../plugins/ExtensionPreview.js";
import { PracticeDesk } from "../plugins/PracticeDesk.js";
import type { PluginMarketplaceCatalog } from "../plugins/pluginPlatformTypes.js";
import { pluginManagementAvailable, stageUnifiedPackage, unifiedAssetBase, unifiedManagementRequest } from "../plugins/pluginPlatformApi.js";
import { getUnifiedState, subscribeUnified, refreshUnified, reportUnifiedView } from "./unifiedRuntime.js";
import { AccessSummary, PublisherReview, PublisherStatus } from "./LocalPublisher.js";
import { enabled, fingerprintReady, localProblem, type LocalApproval, type LocalReview } from "./localPublisherModel.js";
import { confirmAction } from "../../components/ui/overlay/overlayApi.js";

const PLUGIN_SIGNATURE_ALGORITHMS = "Ed25519 + ML-DSA-65";

interface Review extends UnifiedReview {
  manifest: UnifiedManifest;
  registryRevision: number;
  publisherVerified: boolean;
  publisherId?: string;
  publisherKeyId?: string;
  localReview?: LocalReview;
  impact?: ChangeImpact;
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

function needsSignature(message?: string) {
  return message?.startsWith("PLUGIN_SIGNATURE_");
}

function problem(message: string) {
  if (message.startsWith("PLUGIN_SIGNATURE_UPDATE_REQUIRED: publisher is not trusted")) {
    return t("unified.local.unapproved");
  }
  return needsSignature(message) ? t("unified.signatureHelp") : localProblem(message);
}

/** A reviewed value as people read it and, when that differs, every character
 * outside ASCII spelled out, so values that only look alike can be told apart. */
function ReviewedValue({ readable, exact }: { readable: string; exact: string }) {
  return <>
    <code className="extension-detail" dir="ltr">{readable}</code>
    {exact !== readable && <><br /><code className="extension-detail" dir="ltr">{exact}</code></>}
  </>;
}

const appearanceKinds = ["theme", "layout"] as const;
type AppearanceKind = typeof appearanceKinds[number];
interface LegacyExtension { id: string; name: string; version: string | null; digest: string; error: string | null; appearanceOnly: boolean }
interface Catalog {
  localPublisherPreview?: boolean;
  practicePreview?: boolean;
  revision: number; safeMode: boolean; errors: Record<string,string>; appearance?: Partial<Record<AppearanceKind, string | null>>;
  orphaned?: {pluginId:string;entryId:string;state:string}[];
  plugins: { id: string; manifest?: UnifiedManifest; error?: string; desired: {enabled:boolean;packageSha256:string;history:string[];development?:boolean;localPublisher?:LocalApproval;
    marketplace?: { marketplaceId: string; publisherId: string; publisherKeyId: string }};
    entries: {id:string;kind:string; observed:{state:string;identity:UnifiedIdentity;instanceId:string}[]}[] }[];
}

function SandboxView({ item }: {item: UnifiedItem}) {
  useEffect(() => () => reportUnifiedView(item, "ready"), [item]);
  return <OpaquePluginFrame title={item.manifest.name} src={`${unifiedAssetBase(item.assetBase)}${item.entry.path}`}
    onLoad={() => reportUnifiedView(item, "running")} />;
}

function marketplaceProblem(plugin: Catalog["plugins"][number], market?: PluginMarketplaceCatalog | null) {
  if (market && !market.enabled) return t("unified.market.stopped");
  const revoked = market?.plugins.some((row) => row.marketplaceId === plugin.desired.marketplace?.marketplaceId
    && row.pluginId === plugin.id && row.latest.artifact.sha256 === plugin.desired.packageSha256 && row.latest.revoked);
  return t(revoked ? "plugin.market.revoked" : "unified.market.blocked");
}

export default function UnifiedPluginManager({ onCountChange, query = "", filter = "all", showAppearance = false, installOnly = false, onPendingChange, onInstalled, onDiscover, marketplace }: {
  onCountChange?: (count: number) => void; query?: string; filter?: string; showAppearance?: boolean;
  installOnly?: boolean; onPendingChange?: (pending: boolean) => void; onInstalled?: () => void;
  onDiscover?: () => void;
  marketplace?: PluginMarketplaceCatalog | null;
}) {
  useLocale();
  const [catalog, setCatalog] = useState<Catalog | null>(null);
  const [legacy, setLegacy] = useState<LegacyExtension[]>([]);
  const [exercise, setExercise] = useState<string | null>(null);
  const [review, setReview] = useState<Review | null>(null);
  useEffect(() => {
    const release = review?.lease;
    return () => {
      if (release) void unifiedManagementRequest("/archives", { release }).catch(() => undefined);
    };
  }, [review?.lease]);
  const [accepted, setAccepted] = useState(false);
  const [fingerprint, setFingerprint] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [restart, setRestart] = useState(false);
  const feedback = useRef<HTMLDivElement>(null);
  useEffect(() => {
    // The confirmation button disappears after a failed trial. Return
    // keyboard focus to the explanation so Escape stays in the installer.
    if (installOnly && error && !busy && !review) feedback.current?.focus();
  }, [busy, error, installOnly, review]);
  const state = useSyncExternalStore(subscribeUnified, getUnifiedState, getUnifiedState);
  const available = pluginManagementAvailable();
  const desktop = typeof window === "undefined" ? undefined : window.candlescopeDesktop;
  const preview = !!(catalog?.localPublisherPreview || desktop?.publisherPreview);
  useEffect(() => { onCountChange?.(catalog?.plugins.length ?? 0); }, [catalog?.plugins.length, onCountChange]);
  useEffect(() => { onPendingChange?.(busy); }, [busy, onPendingChange]);
  useEffect(() => () => onPendingChange?.(false), [onPendingChange]);
  async function reload() { setCatalog(await unifiedManagementRequest("") as Catalog); }
  useEffect(() => {
    if (!available || installOnly) return;
    let mounted = true;
    const read = () => { void unifiedManagementRequest("").then((value) => { if (mounted) setCatalog(value as Catalog); })
      .catch((failure: unknown) => { if (mounted) setError(String(failure)); }); };
    read();
    const timer = window.setInterval(read, 5000);
    return () => { mounted = false; clearInterval(timer); };
  }, [available, installOnly]);
  useEffect(() => {
    if (!available || !showAppearance) return;
    let mounted = true;
    void unifiedManagementRequest("/legacy-extensions").then((value) => {
      if (mounted) setLegacy(value as LegacyExtension[]);
    }).catch((failure: unknown) => { if (mounted) setError(String(failure)); });
    return () => { mounted = false; };
  }, [available, showAppearance]);
  async function run(action: () => Promise<unknown>) {
    setBusy(true); setError(""); setRestart(false);
    try { await action(); await refreshUnified(); if (!installOnly) await reload(); }
    catch (failure) {
      setError(failure instanceof Error ? failure.message : String(failure));
      await refreshUnified().catch(() => undefined);
      if (!installOnly) await reload().catch(() => undefined);
    }
    finally { setBusy(false); }
  }
  async function remove(plugin: Catalog["plugins"][number], action: "disable" | "uninstall") {
    const message = describeImpact(readImpact(await unifiedManagementRequest("/impact", { id: plugin.id })));
    if (message && !await confirmAction({ title: plugin.id, message,
      confirmLabel: t(action === "disable" ? "extensions.disable" : "extensions.uninstall") })) return;
    await unifiedManagementRequest("/change", { action, id: plugin.id, revision: catalog!.revision });
  }
  async function openReview(digest: string) {
    setAccepted(false);
    setFingerprint("");
    setReview(null);
    setReview(await unifiedManagementRequest("/review", { digest }) as Review);
  }
  const pendingKey = review?.localReview?.requiresFingerprint && !fingerprintReady(fingerprint);
  const statuses: Record<string,string> = {
    running: t("extensions.status.running"), ready: t("plugin.available"), stopped: t("extensions.status.stopped"),
    "pending-start": t("extensions.status.pendingStart"), "pending-restart": t("unified.restart"), failed: t("extensions.status.failed"),
    "pending-stop": t("extensions.status.pendingStop"), unavailable: t("extensions.status.unavailable"),
  };
  const realmNames: Record<string,string> = { frontend: t("extensions.realm.frontend"), backend: t("extensions.realm.backend"), desktop: t("extensions.realm.desktop") };
  const visible = catalog?.plugins.filter((plugin) => {
    if (!`${plugin.manifest?.name ?? ""} ${plugin.id} ${plugin.manifest?.version ?? ""}`.toLocaleLowerCase().includes(query.trim().toLocaleLowerCase())) return false;
    if (filter === "disabled") return !enabled(plugin.desired);
    if (filter === "active") return enabled(plugin.desired);
    if (filter === "attention") return !!plugin.error || plugin.entries.some((entry) => entry.observed.some((value) => ["failed", "pending-stop", "pending-restart", "unavailable"].includes(value.state)));
    return true;
  }) ?? [];
  return <section className="extension-manager" aria-label={t("unified.title")} aria-busy={busy}>
    <header className="extension-manager-head"><h3>{t(installOnly ? "pc.install" : "unified.title")}</h3>
      {preview && <Badge>{t("unified.local.title")}</Badge>}
      {catalog?.practicePreview && !installOnly && <Button size="sm" disabled={busy}
        data-exercise-center onClick={() => setExercise("")}>{t("unified.practice.title")}</Button>}
      {!installOnly && <Button size="sm" disabled={!available || busy} onClick={() => void run(reload)}>{t("extensions.refresh")}</Button>}</header>
    {catalog?.practicePreview && exercise !== null && <PracticeDesk initial={exercise || undefined} onClose={() => setExercise(null)} />}
    {restart && <InlineAlert tone="warning">{t("unified.restart")}</InlineAlert>}
    {error && <div ref={feedback} tabIndex={-1}>
      <InlineAlert tone="danger" action={installOnly && !review && onInstalled
        ? <Button size="sm" disabled={busy} onClick={onInstalled}>{t("pc.installed")}</Button> : undefined}>
        {problem(error)}
      </InlineAlert>
    </div>}
    {Object.entries(catalog?.errors ?? {}).filter(([id, message]) =>
      !catalog?.plugins.some(plugin => plugin.id === id && plugin.error === message)
    ).map(([id, message]) => <InlineAlert key={id} tone="danger">{problem(message)}</InlineAlert>)}
    {state.restartRequired && <InlineAlert action={<Button size="sm" onClick={() => location.reload()}>{t("extensions.reload")}</Button>}>{t("unified.restart")}</InlineAlert>}
    {catalog?.safeMode && <InlineAlert>{t("extensions.safeMode")}</InlineAlert>}
    {!preview && available && desktop?.openPublisherPreview && !showAppearance && !catalog?.safeMode &&
      <div className="extension-isolated-entry">
        <span>{t("unified.entry.explain")}</span>
        <Button size="sm" data-open-publisher-preview disabled={busy} onClick={() => void run(async () => {
          if (await confirmAction({ title: t("unified.entry.open"), message: t("unified.entry.explain"),
            confirmLabel: t("unified.entry.open") })) {
            if (!(await desktop.openPublisherPreview?.())) throw new Error(t("unified.entry.failed"));
          }
        })}>{t("unified.entry.open")}</Button>
      </div>}
    {!!catalog?.orphaned?.length && <InlineAlert>{t("extensions.orphanRunning")}</InlineAlert>}
    <FileDrop compact label={t("pc.install")} accept=".cspkg" disabled={!available || busy}
      onFiles={([file]) => { if (file) void run(async () => { setAccepted(false); setFingerprint(""); setReview(null); setReview(await stageUnifiedPackage(file) as Review); }); }} />
    {available && !review && !showAppearance && <ArchiveCleanup disabled={busy} />}
    {showAppearance && catalog && <div className="extension-toolbar">
      {appearanceKinds.map((kind) => <Field label={t(`extensions.${kind}`)} key={kind}>
        <Select aria-label={t(`extensions.${kind}`)} value={catalog.appearance?.[kind] ?? ""} disabled={!available || busy}
          onChange={(event) => {
            const id = event.currentTarget.value || null;
            void run(() => unifiedManagementRequest("/change", {
              action: "select-appearance", kind, id, revision: catalog.revision,
            }));
          }}>
          <option value="">{t("extensions.appDefault")}</option>
          {catalog.plugins.filter((plugin) => plugin.desired.enabled && plugin.entries.some((entry) => entry.kind === "data" && entry.id === kind))
            .map((plugin) => <option key={plugin.id} value={plugin.id}>{plugin.manifest?.name ?? plugin.id}</option>)}
        </Select>
      </Field>)}
    </div>}
    {showAppearance && legacy.filter((item) => !catalog?.plugins.some((plugin) => plugin.id === item.id)).map((item) => <article className="extension-item" key={item.id}>
      <header><strong>{item.name} {item.version}</strong></header>
      {item.error && <InlineAlert tone="warning">{item.error}</InlineAlert>}
      <p>{t("unified.signatureHelp")}</p>
    </article>)}
    {review && <div className="extension-review">
      <strong><bdi>{review.manifest.name}</bdi> · {review.manifest.version}</strong>
      {describeImpact(review.impact) && <InlineAlert tone="warning">{describeImpact(review.impact)}</InlineAlert>}
      {review.localReview && <PublisherReview review={review.localReview} publisher={review.publisherId!}
        pluginId={review.manifest.id} version={review.manifest.version} fingerprint={fingerprint}
        disabled={busy || !!review.activationBlocked} onChange={value => { setFingerprint(value); setAccepted(false); }} />}
      <InlineAlert tone={review.manifest.trust === "full-trust" ? "warning" : "info"}>{review.manifest.trust === "full-trust" ? t("extensions.fullTrust") : t("unified.restricted")}</InlineAlert>
      {review.publisherVerified
        ? <p><Badge tone="success">{t("plugin.market.publisher", { state: t("plugin.market.verified") })}</Badge> {review.publisherId} · {PLUGIN_SIGNATURE_ALGORITHMS}</p>
        : review.development && <InlineAlert tone="warning">{t("unified.development")} · {t("extensions.localImport")}</InlineAlert>}
      {review.localReview && <AccessSummary manifest={review.manifest} previous={review.localReview.previousManifest} />}
      <details><summary>{t("plugin.techDetails")}</summary><code className="extension-detail">{review.packageSha256}</code>
        {review.publisherKeyId && <code className="extension-detail">{review.publisherKeyId}</code>}
        <ul>{review.manifest.entries.map((entry) => <li key={entry.id}>{entry.id} · {entry.kind}</li>)}</ul>
        {review.localReview && <CapabilityDetails review={review} />}
      </details>
      {!review.localReview && <CapabilityDetails review={review} />}
      {review.activationBlocked ? <InlineAlert tone="danger">{problem(review.activationBlocked)}</InlineAlert> : <>
        <Checkbox checked={accepted} disabled={busy || !!pendingKey} onChange={(event) => setAccepted(event.target.checked)} label={t("extensions.accept")} />
        <Button size="sm" variant="primary" disabled={!accepted || busy || !!pendingKey} onClick={() => void run(async () => {
          const result = await unifiedManagementRequest("/change", {
            ...(review.localReview ? { action: "approve-local", decision: review.localReview.decision,
              fingerprint: review.localReview.requiresFingerprint ? fingerprint : null } : { action: "activate" }),
            digest: review.packageSha256, revision: review.registryRevision, acknowledgement: approval(review) }) as {
              activation?: { status: string; error?: string };
            };
          const outcome = result.activation;
          if (outcome && ["failed", "restored"].includes(outcome.status)) {
            setReview(null); setAccepted(false);
            throw new Error([t(outcome.status === "restored" ? "plugin.notice.state.rollback" : "extensions.status.failed"),
              outcome.error && problem(outcome.error)].filter(Boolean).join(" · "));
          }
          if (outcome?.status === "pending-restart") {
            setReview(null); setAccepted(false);
            setRestart(true);
            return;
          }
          setFingerprint("");
          setReview(null); setAccepted(false);
          onInstalled?.();
        })}>{t("extensions.confirm")}</Button>
      </>}
      <Button size="sm" variant="ghost" disabled={busy} onClick={() => { setFingerprint(""); setReview(null); }}>{t("common.cancel")}</Button>
    </div>}
    {!!catalog?.plugins.length && !visible.length && <p role="status">{t("pc.noResults")}</p>}
    {visible.map((plugin) => <article className="extension-item" key={plugin.id} data-extension-id={plugin.id}>
      <header><strong>{plugin.manifest?.name ?? plugin.id} · {plugin.manifest?.version}</strong>
        {plugin.desired.marketplace && <Badge>{t("plugin.marketplace")} · {plugin.desired.marketplace.marketplaceId}</Badge>}
        {needsSignature(plugin.error)
          ? <Badge tone="warning">{t("unified.signatureUpdate")}</Badge>
          : plugin.desired.marketplace && plugin.error ? <Badge tone="warning">{t("pc.attention")}</Badge>
          : <Badge tone={enabled(plugin.desired) ? "success" : "neutral"}>{t(enabled(plugin.desired) ? "extensions.enabled" : "extensions.disabled")}</Badge>}
        {plugin.desired.development && <Badge tone="warning">{t("unified.development")}</Badge>}</header>
      {plugin.error && <InlineAlert tone="danger">{plugin.error === "signed marketplace release is unavailable or revoked"
        ? marketplaceProblem(plugin, marketplace) : problem(plugin.error)}</InlineAlert>}
      {plugin.desired.localPublisher && <PublisherStatus key={"publisher-" + catalog!.revision} approval={plugin.desired.localPublisher}
        busy={busy} revoke={() => void run(async () => {
          setReview(null); setAccepted(false); setFingerprint("");
          await unifiedManagementRequest("/change", { action: "revoke-local", id: plugin.id, revision: catalog!.revision });
        })} />}
      {/* Discovery owns the reviewable links, including a provider's right to revoke.
          Keeping another list of known contribution kinds here hides new services. */}
      {!catalog?.safeMode && enabled(plugin.desired) && !!plugin.manifest?.contributions?.length &&
        <ExtensionPreview pluginId={plugin.id} />}
      {catalog?.practicePreview && enabled(plugin.desired) && !plugin.error
        && plugin.manifest?.contributions?.some(item => item.kind === "practice-account/1")
        && <div className="extension-actions">
          <Button size="sm" disabled={busy} data-open-exercise={plugin.id} onClick={() => setExercise(plugin.id)}>
            {t("unified.practice.title")}
          </Button>
          <Badge>{t(plugin.manifest.contributions.some(i => i.kind === "practice-ticket/1")
            ? "trading.ticket.title" : "settings.workbench.readOnly")}</Badge>
        </div>}
      <dl className="extension-realms">{plugin.entries.map((entry) => <div key={entry.id}>
        <dt>{realmNames[entry.kind] ?? (entry.kind === "sandbox-view" ? t("plugin.host.sandboxOpaque") : t("plugin.runtime"))}</dt>
        <dd>{entry.observed.length ? entry.observed.map((item) => `${statuses[item.state] ?? item.state} · ${item.identity.version}`).join(" / ")
          : t(plugin.desired.enabled ? "extensions.status.pendingStart" : "extensions.status.stopped")}</dd>
      </div>)}</dl>
      <div className="extension-actions">
        {plugin.desired.marketplace && onDiscover &&
          <Button size="sm" disabled={busy} onClick={onDiscover}>{t("pc.discover")}</Button>}
        {(!plugin.desired.marketplace || enabled(plugin.desired)) &&
          <Button size="sm" disabled={busy || (!enabled(plugin.desired) && needsSignature(plugin.error))} onClick={() => void run(() => enabled(plugin.desired)
          ? remove(plugin, "disable")
          : openReview(plugin.desired.packageSha256))}>{t(enabled(plugin.desired) ? "extensions.disable" : "extensions.enable")}</Button>}
        <Button size="sm" disabled={busy} onClick={() => void run(() => remove(plugin, "uninstall"))}>{t("extensions.uninstall")}</Button>
      </div>
      {!plugin.desired.marketplace && plugin.desired.history.length > 0 &&
        <ArchiveHistory key={"history-" + catalog!.revision} id={plugin.id} revision={catalog!.revision}
          disabled={busy} review={digest => void run(() => openReview(digest))} />}
    </article>)}
    {!installOnly && state.views.map((item) => <SandboxView key={item.instanceId} item={item} />)}
  </section>;
}
