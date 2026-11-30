import { useId, useState } from "react";
import type { FormEvent } from "react";
import { Button } from "../../components/ui/Button.js";
import { Badge, Disclosure, InlineAlert } from "../../components/ui/Display.js";
import { Field, Input } from "../../components/ui/Field.js";
import { confirmAction } from "../../components/ui/overlay/overlayApi.js";
import { t } from "../../i18n/index.js";
import { getDateTimeLocale, getNumberLocale } from "../../i18n/formatting.js";
import {
  DataSourceApiError,
  maskedKey,
  removeDataSourceKey,
  saveDataSourceKey,
  type KeyChange,
  type PluginDataSourceField,
  type PluginDataSourceStatus,
} from "./dataSourcesApi.js";
import { dataSourceErrorKey, validPluginKeyInput } from "./dataSourceErrors.js";
import { useSavedKeyChange } from "./useSavedKeyChange.js";

function errorCode(error: unknown): string {
  return error instanceof DataSourceApiError ? error.code : "DATA_SOURCES_UNAVAILABLE";
}

function time(ms: number | null): string {
  return typeof ms === "number" ? new Date(ms).toLocaleString(getDateTimeLocale()) : "";
}

function number(value: number): string {
  return value.toLocaleString(getNumberLocale());
}

function stateBadge(source: PluginDataSourceStatus, vaultAvailable: boolean) {
  if (!source.registered) return <Badge tone="warning">{t("dataSources.plugins.inactive")}</Badge>;
  const declared = source.fields.filter((field) => field.declared);
  if (declared.some((field) => field.savedError)) {
    // Saving again needs the password store; without it, only say the key can't be read.
    return <Badge tone="warning">{t(vaultAvailable ? "dataSources.state.unreadable" : "dataSources.state.cantRead")}</Badge>;
  }
  if (declared.every((field) => field.active === "saved")) return <Badge tone="success">{t("dataSources.state.saved")}</Badge>;
  return <Badge>{t("dataSources.plugins.keyNeeded")}</Badge>;
}

interface KeyProps {
  source: PluginDataSourceStatus;
  field: PluginDataSourceField;
  vaultAvailable: boolean;
  mutate: KeyChange;
}

/** One key: saved or not, and save / replace / remove. Plugin keys cannot be tested from here yet. */
function PluginKeyField({ source, field, vaultAvailable, mutate }: KeyProps) {
  const [draft, setDraft] = useState("");
  const [busy, setBusy] = useState<"save" | "remove" | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<"saved" | "removed" | null>(null);
  const draftState = useSavedKeyChange(field.saved, field.savedAtMs, setError, setDraft);
  const label = field.label ?? field.id;
  // Keys the plugin no longer uses, or whose plugin is gone, can only be removed.
  const editable = vaultAvailable && source.registered && field.declared;

  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const value = draft.trim();
    draftState.submitted();
    setNotice(null);
    if (!validPluginKeyInput(value)) { setError("CREDENTIAL_VALUE_INVALID"); return; }
    setBusy("save"); setError(null);
    try {
      await mutate(() => saveDataSourceKey(source.id, field.id, value));
      setDraft("");
      setNotice("saved");
    } catch (failure) { setError(errorCode(failure)); }
    finally { setBusy(null); }
  }

  async function remove() {
    const confirmed = await confirmAction({
      title: t("dataSources.plugins.removeTitle", { field: label, source: source.name }),
      message: t(source.registered && field.declared ? "dataSources.plugins.removeMessage" : "dataSources.plugins.removeMessageUnused",
        { source: source.name }),
      confirmLabel: t("dataSources.removeConfirm"),
      tone: "danger",
    });
    if (!confirmed) return;
    setBusy("remove"); setError(null); setNotice(null);
    try {
      await mutate(() => removeDataSourceKey(source.id, field.id));
      setNotice("removed");
    } catch (failure) { setError(errorCode(failure)); }
    finally { setBusy(null); }
  }

  const errorText = error === "CREDENTIAL_VALUE_INVALID"
    ? t("dataSources.error.pluginValueInvalid")
    : error && t(dataSourceErrorKey(error), { source: source.name });
  return <div className="st-source-key">
    <dl className="st-kv">
      <dt>{label}</dt>
      <dd>{field.saved
        ? t("dataSources.savedKeyValue", { masked: maskedKey(field.savedHint), time: time(field.savedAtMs) })
        : t("dataSources.notSaved")}</dd>
    </dl>
    {source.registered && !field.declared && <div className="st-group-desc">{t("dataSources.plugins.undeclared")}</div>}
    {field.savedError && <InlineAlert tone="warning">
      {t(editable ? "dataSources.savedUnreadable" : "dataSources.plugins.unreadableUnused")}
      <Disclosure summary={t("plugin.techDetails")}><code>{field.savedError}</code></Disclosure>
    </InlineAlert>}
    {editable && <form onSubmit={(event) => { void save(event); }} autoComplete="off">
      <Field label={label}>
        <Input size="sm" type="password" autoComplete="off" spellCheck={false}
          value={draft} disabled={busy !== null}
          placeholder={t(field.saved ? "dataSources.keyPlaceholderReplace" : "dataSources.plugins.placeholder")}
          onChange={(event) => { setDraft(event.target.value); draftState.typed(); if (error === "CREDENTIAL_VALUE_INVALID") setError(null); }} />
      </Field>
      <div className="st-form-actions">
        <Button type="submit" variant="primary" disabled={busy !== null || !draft.trim()}>
          {t(busy === "save" ? "dataSources.saving" : field.saved ? "dataSources.replace" : "dataSources.save")}
        </Button>
        {field.saved && <Button variant="ghost" disabled={busy !== null} onClick={() => { void remove(); }}>
          {t(busy === "remove" ? "dataSources.removing" : "dataSources.remove")}
        </Button>}
      </div>
    </form>}
    {!editable && field.saved && <div className="st-form-actions">
      <Button variant="ghost" disabled={busy !== null} onClick={() => { void remove(); }}>
        {t(busy === "remove" ? "dataSources.removing" : "dataSources.remove")}
      </Button>
    </div>}
    {notice && <div className="st-group-desc" role="status">
      {t(notice === "saved" ? "dataSources.saved" : "dataSources.removed")}
      {source.registered && field.declared ? ` ${t("dataSources.reopenCharts", { source: source.name })}` : ""}
    </div>}
    {errorText && <InlineAlert tone="danger">
      {errorText}
      <Disclosure summary={t("plugin.techDetails")}><code>{error}</code></Disclosure>
    </InlineAlert>}
  </div>;
}

export interface PluginSourceProps {
  source: PluginDataSourceStatus;
  vaultAvailable: boolean;
  mutate: KeyChange;
}

/** A data source plugin's keys (ADR-DATA-002 D6b): the plugin never sees them. */
export function PluginDataSourceSection({ source, vaultAvailable, mutate }: PluginSourceProps) {
  const titleId = useId();
  const { quotas } = source;
  return <section className="st-group" aria-labelledby={titleId}>
    <div className="st-source-head">
      <div className="st-group-title" id={titleId}>{source.name}</div>
      <span role="status">{stateBadge(source, vaultAvailable)}</span>
    </div>
    <div className="st-group-desc">{t("dataSources.plugins.fromPlugin", { plugin: source.pluginId })}</div>
    {quotas && <dl className="st-kv">
      {quotas.ratePerMinute !== undefined && <>
        <dt>{t("dataSources.plugins.rateLimit")}</dt>
        <dd>{t("dataSources.plugins.ratePerMinute", { count: number(quotas.ratePerMinute) })}</dd>
      </>}
      {quotas.realtimeSymbols !== undefined && <>
        <dt>{t("dataSources.plugins.liveSymbols")}</dt>
        <dd>{t("dataSources.plugins.liveSymbolsValue", { count: number(quotas.realtimeSymbols) })}</dd>
      </>}
    </dl>}
    {!source.registered && <InlineAlert tone="warning">{t("dataSources.plugins.inactiveHint")}</InlineAlert>}
    {source.fields.map((field) => <PluginKeyField key={field.id} source={source} field={field}
      vaultAvailable={vaultAvailable} mutate={mutate} />)}
  </section>;
}
