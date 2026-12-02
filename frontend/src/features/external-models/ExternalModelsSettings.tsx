import { useCallback, useEffect, useId, useRef, useState } from "react";
import { InlineAlert } from "../../components/ui/Display.js";
import { Switch } from "../../components/ui/Field.js";
import { useBackendRestored } from "../../desktop/backendConnection.js";
import { t } from "../../i18n/index.js";
import { useLocale } from "../../i18n/useLocale.js";
import { applyExternalModels, externalModelsSession, getExternalModels, type ExternalModelsStatus } from "./externalModelsApi.js";

export interface ExternalModelsSectionProps {
  /** Null while the setting is loading, or could not be read. */
  status: ExternalModelsStatus | null;
  busy: boolean;
  failure: "load" | "save" | null;
  onChange(enabled: boolean): void;
}

function stateNote(status: ExternalModelsStatus) {
  if (status.environmentSet) {
    return <InlineAlert>{t(status.active ? "externalModels.environmentOn" : "externalModels.environmentOff",
      { variable: status.environmentVariable })}</InlineAlert>;
  }
  if (status.startupFailed && status.saved) return <InlineAlert tone="warning">{t("externalModels.startFailed")}</InlineAlert>;
  if (status.restartRequired) {
    return <InlineAlert tone="warning">{t(status.saved ? "externalModels.restartOn" : "externalModels.restartOff")}</InlineAlert>;
  }
  return status.active ? <div className="st-group-desc">{t("externalModels.on", { research: t("ux.research"), panel: t("research.external.title") })}</div> : null;
}

/** The switch, what it allows, and whether it applies now or after a restart. */
export function ExternalModelsSection({ status, busy, failure, onChange }: ExternalModelsSectionProps) {
  const titleId = useId();
  return <section className="st-group" aria-labelledby={titleId}>
    <div className="st-group-title" id={titleId}>{t("externalModels.title")}</div>
    <Switch
      checked={status !== null && (status.environmentSet ? status.active : status.saved)}
      disabled={busy || status === null || status.environmentSet}
      label={t("externalModels.allow")}
      description={t("externalModels.description")}
      onChange={onChange}
    />
    <div role="status">{status && stateNote(status)}</div>
    {failure && <InlineAlert tone="danger">{t(failure === "load" ? "externalModels.loadFailed" : "externalModels.saveFailed")}</InlineAlert>}
  </section>;
}

/** Settings → AI MCP → External model connections (desktop app only). */
export default function ExternalModelsSettings() {
  useLocale();
  const [status, setStatus] = useState<ExternalModelsStatus | null>(null);
  const [busy, setBusy] = useState(false);
  const [failure, setFailure] = useState<"load" | "save" | null>(null);
  const available = externalModelsSession() !== null;

  // Only the newest request may show its answer.
  const request = useRef(0);

  const load = useCallback(async () => {
    const own = ++request.current;
    try {
      const next = await getExternalModels();
      if (own === request.current) { setStatus(next); setFailure(null); }
    } catch {
      if (own === request.current) setFailure("load");
    }
  }, []);

  useEffect(() => {
    if (available) void load();
    return () => { request.current += 1; };
  }, [available, load]);
  // A local service that restarted by itself already follows the saved choice.
  useBackendRestored(() => { if (available) void load(); });

  async function change(enabled: boolean) {
    const own = ++request.current;
    setBusy(true);
    setFailure(null);
    const result = await applyExternalModels(enabled);
    setBusy(false);
    if (own !== request.current) return;
    if (result.status) setStatus(result.status);
    if (!result.saved) setFailure("save");
  }

  if (!available) return null;
  return <ExternalModelsSection status={status} busy={busy} failure={failure} onChange={(enabled) => { void change(enabled); }} />;
}
