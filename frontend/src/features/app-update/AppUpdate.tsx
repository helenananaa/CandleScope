import { useSyncExternalStore } from "react";
import { createPortal } from "react-dom";
import BrandMark from "../../components/brand/BrandMark.js";
import { Icon } from "../../components/icons/Icon.js";
import { Button, IconButton } from "../../components/ui/Button.js";
import { Switch } from "../../components/ui/Field.js";
import { overlayHost, overlayStack } from "../../components/ui/overlay/overlayRuntime.js";
import { t } from "../../i18n/index.js";
import { useLocale } from "../../i18n/useLocale.js";
import { RELEASE_REPOSITORY } from "./releaseModel.js";
import { updateCheckPreferences } from "./updateCheckPreferences.js";
import { isBusy, type UpdateState } from "./updateCenter.js";
import { updates, updateVersion, useUpdateSnapshot } from "./useAppUpdateCheck.js";

function message({ phase, kind }: UpdateState) {
  switch (phase) {
    case "checking": return t("settings.support.checking");
    case "confirming": case "verifying": return t("appUpdate.verify");
    case "downloading": return t(kind === "delta" ? "appUpdate.delta" : "appUpdate.downloading");
    case "ready": return t("appUpdate.ready");
    case "restarting": return t("appUpdate.restart");
    case "scheduled": return t("appUpdate.scheduled");
    case "manual": return t("appUpdate.current", { version: updateVersion });
    case "checkFailed": return t("appUpdate.checkFailed");
    case "current": return t("appUpdate.latest");
    case "failed": return t("appUpdate.failed");
    case "unverified": return t("appUpdate.unverified");
    default: return "";
  }
}

function size(bytes: number) {
  return (bytes / 1048576).toFixed(1) + " MB";
}

export function UpdateCard({ state, floating = false }: { state: UpdateState; floating?: boolean }) {
  const { phase, version, total, received } = state;
  if (!version) return null;
  const manual = phase === "manual" || phase === "unverified";
  const working = phase === "downloading" || phase === "verifying";
  const percent = total && received !== undefined ? Math.floor(received * 100 / total) : null;
  const status = message(state);
  const view = () => window.open(`https://github.com/${RELEASE_REPOSITORY}/releases/tag/v${version}`, "_blank", "noopener,noreferrer");
  return (
    <section className={floating ? "app-update app-update-floating" : "app-update"} data-phase={phase}
      aria-label={t("settings.updates.title")}>
      <div className="app-update-heading">
        <BrandMark size={30} />
        <div>
          <strong>{t("appUpdate.available", { version })}</strong>
          <div className="app-update-version" dir="ltr">
            {updateVersion} <span>→</span> {version}
            {state.size && !manual && !working ? " · " + size(state.size) : ""}
          </div>
        </div>
        {floating && <IconButton label={t("common.close")} size="sm" icon={<Icon name="close" size={15} />}
          onClick={() => updates.dismiss()} />}
      </div>
      {state.notes && state.notes.length > 0 && <ul>
        {state.notes.map((line, i) => <li key={i} dir="auto">{line}</li>)}
      </ul>}
      {state.instructions && <p className="app-update-instructions" dir="auto">{state.instructions}</p>}
      {status && <div className="app-update-status">
        <span role="status">{status}</span>
        {working && percent !== null && <span dir="ltr">{size(received ?? 0)} / {size(total ?? 0)} · {percent}%</span>}
      </div>}
      {working && <progress max={100} value={percent ?? undefined} aria-label={status} />}
      <div className="app-update-actions">
        {manual && <Button size="sm" variant="primary" onClick={view}>{t("appUpdate.view")}</Button>}
        {(phase === "available" || phase === "failed") &&
          <Button size="sm" variant="primary" onClick={() => void updates.action("download")}>
            {phase === "failed" ? t("shell.retry") : t("appUpdate.download")}
          </Button>}
        {phase === "ready" && <>
          <Button size="sm" variant="primary" onClick={() => void updates.action("restart")}>{t("appUpdate.restart")}</Button>
          <Button size="sm" onClick={() => void updates.action("exit")}>{t("appUpdate.exit")}</Button>
        </>}
        {phase === "scheduled" && <Button size="sm" onClick={() => void updates.action("unschedule")}>{t("common.cancel")}</Button>}
        {working && <Button size="sm" onClick={() => void updates.cancel()}>{t("common.cancel")}</Button>}
        {floating && phase !== "scheduled" && phase !== "confirming" && phase !== "restarting" &&
          <Button size="sm" variant="ghost" onClick={() => updates.dismiss(true)}>{t("appUpdate.later")}</Button>}
      </div>
      {!isBusy(phase) && phase !== "scheduled" && <div className="app-update-meta">
        {!manual && <Button size="sm" variant="ghost" onClick={view}>{t("appUpdate.view")}</Button>}
        <Button size="sm" variant="ghost" onClick={() => void updates.cancel(true)}>{t("appUpdate.skip")}</Button>
      </div>}
    </section>
  );
}

export function UpdateNotification() {
  useLocale();
  const { visible, state } = useUpdateSnapshot();
  const modal = useSyncExternalStore(overlayStack.subscribe, overlayStack.hasModal, () => false);
  if (!visible || modal || !state.version || typeof document === "undefined") return null;
  return createPortal(<UpdateCard floating state={state} />, overlayHost());
}

export function UpdateSettings() {
  const { state } = useUpdateSnapshot();
  const prefs = useSyncExternalStore(updateCheckPreferences.subscribe, updateCheckPreferences.get, updateCheckPreferences.get);
  return <section className="st-group st-updates" aria-labelledby="support-updates">
    <div className="st-update-title">
      <h3 id="support-updates" className="st-group-title">{t("settings.updates.title")}</h3>
      <Button size="sm" icon={<Icon name="refresh" size={14} />} onClick={() => void updates.check()}
        disabled={isBusy(state.phase) || state.phase === "scheduled"}>
        {t(state.phase === "checking" ? "settings.support.checking" : "appUpdate.checkNow")}
      </Button>
    </div>
    <Switch checked={prefs.enabled} onChange={value => updates.setEnabled(value)}
      label={t("settings.updates.check")} description={t("settings.updates.checkHint")} />
    {globalThis.window?.candlescopeDesktop?.updateCommand &&
      <Switch checked={prefs.enabled && prefs.autoDownload} disabled={!prefs.enabled} onChange={value => updates.setAutoDownload(value)}
        label={t("appUpdate.auto")} description={t("appUpdate.autoHint")} />}
    {state.version ? <UpdateCard state={state} /> : state.phase !== "idle" &&
      <p className="st-support-hint" role="status">{message(state)}</p>}
  </section>;
}
