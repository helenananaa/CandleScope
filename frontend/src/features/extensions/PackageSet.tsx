import { useState } from "react";
import { exportOptions, importOptions, PROFILE } from "../plugins/portableViews.js";
import { Button, Checkbox, InlineAlert } from "../../components/ui/index.js";
import { t } from "../../i18n/index.js";
import { unifiedManagementRequest } from "../plugins/pluginPlatformApi.js";
import { approval } from "./unifiedApproval.js";
import { fingerprintReady } from "./localPublisherModel.js";
import type { PackagePlan, SetLock } from "./packageSetModel.js";
import { downloadJson } from "./downloadJson.js";
import { PackageConsent } from "./PackageConsent.js";

type Props = { busy: boolean; run: (action: () => Promise<unknown>) => Promise<void> };
type Choice = { fingerprint: string; accepted: boolean };
const blank = { fingerprint: "", accepted: false };

function download(lock: SetLock, options?: PackagePlan["options"]) {
  const data = options ? { schema: PROFILE, lock, options } : lock;
  downloadJson(options ? "candlescope-plugins.profile.json" : "candlescope-plugins.lock.json", data, !!options);
}

export function ExportSet({ busy, run }: Props) {
  const [views, setViews] = useState(false);
  const [excluded, setExcluded] = useState<string[]>([]);
  return <details className="extension-history" data-package-sets="">
    <summary>{t("unified.set.title")}</summary>
    <p>{t("unified.set.help")}</p>
    <Checkbox disabled={busy} checked={views} onChange={e => setViews(e.target.checked)} label={t("unified.set.views")} />
    <Button size="sm" disabled={busy} onClick={() => void run(async () => {
      const result = await unifiedManagementRequest("/sets", { action: "export" }) as { lock: SetLock; excluded: string[] };
      setExcluded(result.excluded);
      download(result.lock, views ? await exportOptions(result.lock) : undefined);
    })}>{t("unified.set.save")}</Button>
    {!!excluded.length && <p>{t("unified.set.excluded")} · <bdi>{excluded.join(", ")}</bdi></p>}
  </details>;
}

export function PackageSetReview({ plan, busy, run, problem, onClose, onInstalled }: Props & {
  plan: PackagePlan; problem: (message: string) => string; onClose: () => void; onInstalled: () => void;
}) {
  const [settled, setSettled] = useState(false);
  const [choices, setChoices] = useState<Record<string, Choice>>({});
  const ready = plan.reviews.every(row => {
    const c = choices[row.packageSha256];
    return !row.activationBlocked && c?.accepted && (!row.localReview?.requiresFingerprint || fingerprintReady(c.fingerprint));
  });
  async function apply() {
    const items = plan.reviews.map(row => ({
      digest: row.packageSha256, acknowledgement: approval(row), decision: row.localReview?.decision ?? null,
      fingerprint: row.localReview?.requiresFingerprint ? choices[row.packageSha256]!.fingerprint : null,
    }));
    const result = await unifiedManagementRequest("/sets", {
      action: "apply", revision: plan.revision, lock: plan.lock, items,
    }) as { status: string; errors: Record<string, string> };
    if (result.status !== "active") {
      onClose();
      throw Error([t("plugin.notice.state.rollback"), ...Object.entries(result.errors)
        .map(([id, error]) => id + " · " + problem(error))].join(" · "));
    }
    if (plan.options) setSettled(true);
    else onInstalled();
  }
  const active = settled || !plan.reviews.length;
  return <div className="extension-review" data-set-plan="">
    <strong>{t("unified.set.title")}</strong>
    <ol>{plan.lock.artifacts.map(row => <li key={row.pluginId}>
      {!settled && plan.reviews.some(r => r.packageSha256 === row.sha256) ?
        <Button size="sm" variant="ghost" data-set-target={row.pluginId} onClick={() => {
          const member = document.getElementById("set-" + row.sha256);
          member?.scrollIntoView({ block: "center" });
          member?.querySelector<HTMLInputElement>("input:enabled")?.focus({ preventScroll: true });
        }}><bdi>{row.pluginId} · {row.version}</bdi>
          {choices[row.sha256]?.accepted && <> ✓</>}
        </Button> : <bdi>{row.pluginId} · {row.version}</bdi>}
      {(settled || !plan.reviews.some(r => r.packageSha256 === row.sha256)) && <> · {t("unified.set.same")}</>}
    </li>)}</ol>
    {plan.links.map(link => <div key={link.consumer + ":" + link.id} dir="ltr">
      {link.provider} {link.version} → {link.consumer}/{link.id}
      {link.reason && <InlineAlert tone="warning">{link.reason} · {t(link.reason === "SERVICE_SCOPE"
        ? "unified.service.scope" : "unified.service.unavailable")}</InlineAlert>}
    </div>)}
    {!settled && plan.reviews.map(row => {
      const digest = row.packageSha256;
      const c = choices[digest] ?? blank;
      const change = (entry: Partial<Choice>) => setChoices(prev => ({
        ...prev, [digest]: { ...prev[digest] ?? blank, ...entry },
      }));
      return <article className="extension-item" key={digest} id={"set-" + digest} data-set-member={row.manifest.id}>
        <PackageConsent review={row} busy={busy} problem={problem} {...c}
          setFingerprint={fingerprint => change({ fingerprint, accepted: false })}
          setAccepted={accepted => change({ accepted })} />
      </article>;
    })}
    <div className="extension-actions extension-set-actions">
      {active && plan.options && <Button disabled={busy} data-restore-options="" size="sm" variant="primary"
        onClick={() => void run(async () => {
          await importOptions(plan.lock, plan.options!);
          onInstalled();
        })}>{t("unified.set.restoreViews")} ({plan.options.workspace.length + plan.options.scans.length})</Button>}
      {!active && <Button size="sm" variant="primary" data-set-apply="" disabled={busy || !ready}
        onClick={() => void run(apply)}>{t("extensions.confirm")} ({plan.reviews.filter(r => choices[r.packageSha256]?.accepted).length}/{plan.reviews.length})</Button>}
      <Button size="sm" disabled={busy} onClick={() => download(plan.lock)}>{t("unified.set.save")}</Button>
      <Button size="sm" variant="ghost" disabled={busy} onClick={settled ? onInstalled : onClose}>{t(settled ? "common.close" : "common.cancel")}</Button>
    </div>
  </div>;
}
