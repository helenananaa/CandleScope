import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { FormEvent } from "react";
import { Icon } from "../../components/icons/Icon.js";
import { Button } from "../../components/ui/Button.js";
import { Badge, Disclosure, InlineAlert } from "../../components/ui/Display.js";
import { EmptyState } from "../../components/ui/EmptyState.js";
import { Field, Input } from "../../components/ui/Field.js";
import { confirmAction } from "../../components/ui/overlay/overlayApi.js";
import { t, type MessageKey } from "../../i18n/index.js";
import { getDateTimeLocale, getNumberLocale } from "../../i18n/formatting.js";
import { useLocale } from "../../i18n/useLocale.js";
import {
  DataSourceApiError,
  checkDataSource,
  dataSourceSession,
  everyKeyInUse,
  getDataSources,
  keysInUse,
  maskedKey,
  removeDataSourceKey,
  saveDataSourceKey,
  type CreditUsage,
  type DataSourceCheck,
  type DataSourceField,
  type DataSourceStatus,
  type DataSourcesStatus,
  type KeyChange,
  serialQueue,
  statusFollower,
} from "./dataSourcesApi.js";
import { dataSourceErrorKey, validKeyInput } from "./dataSourceErrors.js";
import { PluginDataSourceSection } from "./PluginDataSourceSection.js";
import { useSavedKeyChange } from "./useSavedKeyChange.js";

const DESCRIPTIONS: Record<string, MessageKey> = {
  twelvedata: "dataSources.twelvedata.description",
  alpaca: "dataSources.alpaca.description",
};
const SIGNUP_SITES: Record<string, string> = {
  twelvedata: "twelvedata.com",
  alpaca: "alpaca.markets",
};
// Sources with more than one key name each one; a single key is the "API key".
const FIELD_LABELS: Record<string, MessageKey> = {
  "alpaca:keyId": "dataSources.alpaca.keyId",
  "alpaca:secretKey": "dataSources.alpaca.secretKey",
};
const FIELD_PLACEHOLDERS: Record<string, MessageKey> = {
  "alpaca:keyId": "dataSources.alpaca.keyIdPlaceholder",
  "alpaca:secretKey": "dataSources.alpaca.secretKeyPlaceholder",
};

function errorCode(error: unknown): string {
  return error instanceof DataSourceApiError ? error.code : "DATA_SOURCES_UNAVAILABLE";
}

function time(ms: number | null): string {
  return typeof ms === "number" ? new Date(ms).toLocaleString(getDateTimeLocale()) : "";
}

function number(value: number): string {
  return value.toLocaleString(getNumberLocale());
}

function ErrorAlert({ code, source }: { code: string; source: string }) {
  return <InlineAlert tone="danger">
    {t(dataSourceErrorKey(code), { source })}
    <Disclosure summary={t("plugin.techDetails")}><code>{code}</code></Disclosure>
  </InlineAlert>;
}

function credits(value: CreditUsage): string {
  return value.used === null
    ? t("dataSources.creditsLimit", { limit: number(value.limit) })
    : t("dataSources.creditsUsed", { used: number(value.used), limit: number(value.limit) });
}

function CheckResult({ result }: { result: DataSourceCheck }) {
  const { usage } = result;
  return <InlineAlert tone="success" title={t("dataSources.checkOk")}>
    <dl className="st-kv">
      {usage.plan && <><dt>{t("dataSources.plan")}</dt><dd>{usage.plan}</dd></>}
      <dt>{t("dataSources.minuteCredits")}</dt><dd>{credits(usage.minuteCredits)}</dd>
      {usage.dailyCredits && <><dt>{t("dataSources.dailyCredits")}</dt><dd>{credits(usage.dailyCredits)}</dd></>}
      <dt>{t("dataSources.websocketSymbols")}</dt><dd>{number(usage.websocketSymbols)}</dd>
      <dt>{t("dataSources.checkedAt")}</dt><dd>{time(result.checkedAtMs)}</dd>
    </dl>
  </InlineAlert>;
}

function stateBadge(fields: DataSourceField[], vaultAvailable: boolean) {
  if (fields.every((field) => field.active === "saved")) return <Badge tone="success">{t("dataSources.state.saved")}</Badge>;
  // Saving again needs the password store; without it, only say the key can't be read.
  if (fields.some((field) => field.savedError)) {
    return <Badge tone="warning">{t(vaultAvailable ? "dataSources.state.unreadable" : "dataSources.state.cantRead")}</Badge>;
  }
  if (fields.every((field) => field.active === "environment")) {
    return <Badge tone="accent">{t("dataSources.state.environment")}</Badge>;
  }
  if (fields.every((field) => field.active)) return <Badge tone="accent">{t("dataSources.state.mixed")}</Badge>;
  if (fields.some((field) => field.active)) return <Badge>{t("dataSources.plugins.keyNeeded")}</Badge>;
  return <Badge>{t("dataSources.state.none")}</Badge>;
}

/** What a source is doing: one change or test at a time, so a test result describes the keys in use. */
type SourceBusy = { kind: "save" | "remove"; field: string } | { kind: "check" };

interface KeyFieldProps {
  source: DataSourceStatus;
  field: DataSourceField;
  /** Named when the source has more than one key. */
  label: string | null;
  vaultAvailable: boolean;
  busy: SourceBusy | null;
  setBusy: (value: SourceBusy | null) => void;
  mutate: KeyChange;
  /** Called after a save with the status it returned. */
  onSaved: (next: DataSourcesStatus) => Promise<void>;
  onChange: () => void;
}

/** One key of a built-in source: what is in use, and save / replace / remove. */
function DataSourceKeyField({ source, field, label, vaultAvailable, busy: sourceBusy, setBusy, mutate, onSaved, onChange }: KeyFieldProps) {
  const [draft, setDraft] = useState("");
  const busy = sourceBusy && sourceBusy.kind !== "check" && sourceBusy.field === field.id ? sourceBusy.kind : null;
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<"saved" | "removed" | null>(null);
  const draftState = useSavedKeyChange(field.saved, field.savedAtMs, setError, setDraft);
  const name = source.name;
  const disabled = sourceBusy !== null;
  const placeholder = FIELD_PLACEHOLDERS[`${source.id}:${field.id}`];

  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const value = draft.trim();
    draftState.submitted();
    setNotice(null); onChange();
    if (!validKeyInput(value)) { setError("CREDENTIAL_VALUE_INVALID"); return; }
    setBusy({ kind: "save", field: field.id }); setError(null);
    let next: DataSourcesStatus;
    try {
      next = await mutate(() => saveDataSourceKey(source.id, field.id, value));
      setDraft("");
      setNotice("saved");
    } catch (failure) {
      setError(errorCode(failure));
      setBusy(null);
      return;
    }
    setBusy(null);
    await onSaved(next);
  }

  async function remove() {
    const confirmed = await confirmAction({
      title: label === null
        ? t("dataSources.removeTitle", { source: name })
        : t("dataSources.plugins.removeTitle", { field: label, source: name }),
      message: t(field.environmentSet ? "dataSources.removeMessageEnvironment" : "dataSources.removeMessage", { source: name }),
      confirmLabel: t("dataSources.removeConfirm"),
      tone: "danger",
    });
    if (!confirmed) return;
    setBusy({ kind: "remove", field: field.id }); setError(null); setNotice(null); onChange();
    try {
      await mutate(() => removeDataSourceKey(source.id, field.id));
      setNotice("removed");
    } catch (failure) { setError(errorCode(failure)); }
    finally { setBusy(null); }
  }

  return <div className="st-source-key">
    <dl className="st-kv">
      <dt>{label ?? t("dataSources.savedKey")}</dt>
      <dd>{field.saved
        ? t("dataSources.savedKeyValue", { masked: maskedKey(field.savedHint), time: time(field.savedAtMs) })
        : t("dataSources.notSaved")}</dd>
      <dt>{t("dataSources.environmentVariable")}</dt>
      <dd><code>{field.environmentVariable}</code> · {field.environmentSet
        ? t("dataSources.environmentSet", { masked: maskedKey(field.active === "environment" ? field.activeHint : null) })
        : t("dataSources.environmentNotSet")}</dd>
    </dl>
    {field.active === "environment" && <div className="st-group-desc">{t("dataSources.environmentActive")}</div>}
    {field.active === "saved" && field.environmentSet && <div className="st-group-desc">{t("dataSources.environmentShadowed")}</div>}
    {field.savedError && <InlineAlert tone="warning">
      {t(vaultAvailable ? "dataSources.savedUnreadable" : "dataSources.plugins.unreadableUnused")}
      <Disclosure summary={t("plugin.techDetails")}><code>{field.savedError}</code></Disclosure>
    </InlineAlert>}
    {vaultAvailable && <form onSubmit={(event) => { void save(event); }} autoComplete="off">
      <Field label={label ?? t("dataSources.keyLabel")}>
        <Input size="sm" type="password" autoComplete="off" spellCheck={false}
          value={draft} disabled={disabled}
          placeholder={field.saved
            ? t("dataSources.keyPlaceholderReplace")
            : t(placeholder ?? "dataSources.keyPlaceholder", { source: name })}
          onChange={(event) => { setDraft(event.target.value); draftState.typed(); if (error === "CREDENTIAL_VALUE_INVALID") setError(null); }} />
      </Field>
      <div className="st-form-actions">
        <Button type="submit" variant="primary" disabled={disabled || !draft.trim()}>
          {t(busy === "save" ? "dataSources.saving" : field.saved ? "dataSources.replace" : "dataSources.save")}
        </Button>
        {field.saved && <Button variant="ghost" disabled={disabled} onClick={() => { void remove(); }}>
          {t(busy === "remove" ? "dataSources.removing" : "dataSources.remove")}
        </Button>}
      </div>
    </form>}
    {notice && <div className="st-group-desc" role="status">
      {t(notice === "saved" ? "dataSources.saved" : "dataSources.removed")} {t("dataSources.reopenCharts", { source: name })}
    </div>}
    {error && <ErrorAlert code={error} source={name} />}
  </div>;
}

export interface SourceProps {
  source: DataSourceStatus;
  vaultAvailable: boolean;
  mutate: KeyChange;
}

/** One built-in source: each of its keys, and a test of the keys in use. */
export function DataSourceSection({ source, vaultAvailable, mutate }: SourceProps) {
  const [busy, setBusy] = useState<SourceBusy | null>(null);
  // A test describes the keys in use when it started: its outcome shows only
  // while they still are (a change that outlasted its request can finish
  // later, and another window can make one).
  const [outcome, setOutcome] = useState<{ keys: string; result?: DataSourceCheck; error?: string } | null>(null);
  const inUse = keysInUse(source);
  const result = outcome?.keys === inUse ? outcome.result ?? null : null;
  const error = outcome?.keys === inUse ? outcome.error ?? null : null;
  const { fields } = source;
  if (fields.length === 0) return null;
  const name = source.name;
  const site = SIGNUP_SITES[source.id];
  const description = DESCRIPTIONS[source.id];
  const ready = fields.every((field) => field.active);
  const titleId = `data-source-${source.id}-title`;

  async function check(keys: string) {
    setBusy({ kind: "check" }); setOutcome(null);
    try { setOutcome({ keys, result: await checkDataSource(source.id) }); }
    catch (failure) { setOutcome({ keys, error: errorCode(failure) }); }
    finally { setBusy(null); }
  }

  // A source is tested as soon as every key it needs is in use, so a wrong key
  // shows up here and not on a chart.
  async function saved(next: DataSourcesStatus) {
    const after = next.sources.find((item) => item.id === source.id);
    if (after && everyKeyInUse(next, source.id)) await check(keysInUse(after));
  }

  function cleared() { setOutcome(null); }

  return <section className="st-group" aria-labelledby={titleId}>
    <div className="st-source-head">
      <div className="st-group-title" id={titleId}>{name}</div>
      <span role="status">{stateBadge(fields, vaultAvailable)}</span>
    </div>
    {description && <div className="st-group-desc">{t(description, { site: site ?? "" })}</div>}
    {fields.map((field) => {
      const label = fields.length > 1 ? FIELD_LABELS[`${source.id}:${field.id}`] : undefined;
      return <DataSourceKeyField key={field.id} source={source} field={field}
        label={fields.length > 1 ? (label ? t(label) : field.id) : null}
        vaultAvailable={vaultAvailable} busy={busy} setBusy={setBusy} mutate={mutate} onSaved={saved} onChange={cleared} />;
    })}
    {(vaultAvailable || ready) && <div className="st-form-actions">
      <Button disabled={busy !== null || !ready} onClick={() => { void check(inUse); }}>
        {t(busy?.kind === "check" ? "dataSources.checking" : "dataSources.check")}
      </Button>
    </div>}
    {error && <ErrorAlert code={error} source={name} />}
    {result && <CheckResult result={result} />}
  </section>;
}

// Status reads and key changes in this window run one at a time, even across
// closing and reopening the panel, so a slower, older request can never land
// after a newer one or replace a newer status.
const keyQueue = serialQueue();

/** Settings → Data sources: the user's own keys for built-in sources and data source plugins (desktop app only). */
export default function DataSourcesSettingsPanel() {
  useLocale();
  const [status, setStatus] = useState<DataSourcesStatus | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const alive = useRef(true);
  const available = dataSourceSession() !== null;

  const load = useCallback(async () => {
    try {
      // A read whose panel has closed by its turn is skipped, not sent.
      const next = await keyQueue(async () => (alive.current ? getDataSources() : null));
      if (next && alive.current) { setStatus(next); setLoadError(null); }
      return next;
    } catch (failure) {
      if (alive.current) setLoadError(errorCode(failure));
      return null;
    }
  }, []);

  // Saved keys may still be loading just after startup, and a key change may
  // still be running (a Keychain prompt can hold either): read until settled.
  const follower = useMemo(() => statusFollower(load), [load]);

  const mutate = useCallback<KeyChange>(async (change) => {
    try {
      const next = await keyQueue(change);
      if (alive.current) {
        setStatus(next);
        if (next.changing) void follower.start();
      }
      return next;
    } catch (failure) {
      // The request may have timed out while the service still makes the change.
      if (alive.current && errorCode(failure) === "DATA_SOURCES_NETWORK_UNAVAILABLE") void follower.start();
      throw failure;
    }
  }, [follower]);

  useEffect(() => {
    alive.current = true;
    if (!available) return () => { alive.current = false; };
    void follower.start();
    return () => { alive.current = false; follower.stop(); };
  }, [available, follower]);

  if (!available) {
    return <EmptyState icon={<Icon name="lock" size={22} />} title={t("dataSources.desktopOnly")} description={t("dataSources.intro")} />;
  }
  return <div className="st-sources">
    <div className="st-group-desc">{t("dataSources.intro")}</div>
    {loadError && <ErrorAlert code={loadError} source="" />}
    {!status && !loadError && <div className="st-group-desc" role="status">{t("dataSources.loading")}</div>}
    {status && !status.vaultAvailable && <InlineAlert tone="warning">{t("dataSources.vaultUnavailable")}</InlineAlert>}
    {status?.error && status.vaultAvailable && <InlineAlert tone="warning">
      {t(dataSourceErrorKey(status.error))}
      <Disclosure summary={t("plugin.techDetails")}><code>{status.error}</code></Disclosure>
    </InlineAlert>}
    {status?.changing && <div className="st-group-desc" role="status">{t("dataSources.changing")}</div>}
    {status?.deletionPending && <div className="st-group-desc">{t("dataSources.deletionPending")}</div>}
    {status?.sources.map((source) => <DataSourceSection key={source.id} source={source}
      vaultAvailable={status.vaultAvailable} mutate={mutate} />)}
    {status && status.pluginSources.length > 0 && <>
      <h3 className="st-sources-title">{t("dataSources.plugins.title")}</h3>
      <div className="st-group-desc">{t("dataSources.plugins.intro")}</div>
      {status.pluginSources.map((source) => <PluginDataSourceSection key={source.id} source={source}
        vaultAvailable={status.vaultAvailable} mutate={mutate} />)}
    </>}
  </div>;
}
