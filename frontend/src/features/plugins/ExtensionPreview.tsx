import { useEffect, useRef, useState } from "react";
import { Badge, Button, Field, Input, Select } from "../../components/ui/index.js";
import { unifiedManagementRequest } from "./pluginPlatformApi.js";
import { useLocale } from "../../i18n/useLocale.js";
import { getDateTimeLocale, getNumberLocale, t } from "../../i18n/index.js";
import { eventSources, type EventSource } from "./presentationCatalog.js";
import { ServiceReview } from "./ServiceReview.js";
import { extensionError, extensionMessage, fetchSeries, useExtensionCatalog,
  type SeriesEntry, type SeriesRead } from "./extensionCatalog.js";

function ArchiveReview({ source, time }: { source: SeriesEntry | EventSource; time(ms: number): string }) {
  const locale = useLocale();
  const [digest, setDigest] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const a = source.archive;
  if (!a) return null;
  const matches = digest.trim().toLowerCase() === a.sha256;
  return <details className="extension-history">
    <summary>{t("unified.history.title")} · {a.assets.map(entry => entry.asset).join(", ")}
      {a.approved && <Badge>{t("unified.history.ready")}</Badge>}</summary>
    <div className="extension-series">
      {a.assets.map(entry => <div key={entry.asset} className="extension-series extension-ledger">
        <strong>{entry.asset} · {entry.authority}</strong>
        <small>{time(entry.startMs)} – {time(entry.throughMs)}</small>
        <small>{t(entry.basis === "publication" ? "unified.history.publication" : "unified.history.observation")}
          {" · "}{t("unified.history.scope", { count: entry.count })}</small>
        <code className="extension-detail" dir="ltr">{entry.firstEvidence} … {entry.lastEvidence}</code>
      </div>)}
      {!a.approved && <Field label={t("unified.history.check")} hint={"SHA-256 · " + a.sha256.slice(0, 8) + "…" + a.sha256.slice(-8)}>
        <Input dir="ltr" value={digest} autoComplete="off" spellCheck={false} disabled={busy}
          onChange={event => setDigest(event.target.value)} />
      </Field>}
      <div className="extension-history-action">
        <Button size="sm" disabled={busy || (!a.approved && !matches)} onClick={() => {
          setBusy(true);
          setError("");
          void unifiedManagementRequest("/extensions/history", {
            pluginId: source.pluginId, id: source.id, instanceId: source.instanceId,
            sha256: a.approved ? a.sha256 : digest.trim().toLowerCase(), approved: !a.approved,
          }).then(() => setDigest(""), reason => {
            setError(extensionMessage(extensionError(reason), source.configuration.title, locale));
          }).finally(() => setBusy(false));
        }}>{t(a.approved ? "unified.history.revoke" : "unified.history.accept")}</Button>
      </div>
      {error && <small role="alert">{error}</small>}
    </div>
  </details>;
}

function SeriesPreview({ source }: { source: SeriesEntry }) {
  const locale = useLocale();
  const formatTime = (value: number) => new Date(value).toLocaleString(getDateTimeLocale(locale), {
    timeZone: "UTC", year: "numeric", month: "2-digit", day: "2-digit",
    hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23",
  }) + " UTC";
  const { title, fields, bindings, timing } = source.configuration;
  const [index, setIndex] = useState(0);
  const [result, setResult] = useState<SeriesRead | string | null>(null);
  const [busy, setBusy] = useState(false);
  const pending = useRef<AbortController | null>(null);
  useEffect(() => () => pending.current?.abort(), []);
  const latest = result && typeof result !== "string" ? result.observations.reduce<
    SeriesRead["observations"][number] | undefined
  >((last, row) => !last || row.eventTimeMs >= last.eventTimeMs ? row : last, undefined) : undefined;

  async function preview() {
    const binding = bindings[index];
    if (!binding) return;
    const { exchange, marketType, symbol } = binding;
    pending.current?.abort();
    const controller = new AbortController();
    pending.current = controller;
    setBusy(true);
    setResult(null);
    try {
      const data = await fetchSeries(source, { exchange, marketType, symbol }, controller.signal);
      if (!controller.signal.aborted) setResult(data);
    } catch (error) {
      if (!controller.signal.aborted) setResult(extensionError(error));
    } finally {
      if (!controller.signal.aborted) setBusy(false);
    }
  }

  return <div className="extension-series">
    <div className="extension-actions">
      <Field label={title}>
        <Select value={index} disabled={busy} aria-label={title} onChange={event => {
          setIndex(Number(event.target.value));
          setResult(null);
        }}>
          {bindings.map(({ exchange, marketType, symbol, asset }, i) =>
            <option key={i} value={i}>{exchange} · {marketType} · {symbol} → {asset}</option>)}
        </Select>
      </Field>
      <Button size="sm" disabled={busy} onClick={() => void preview()}>
        {t("unified.series.preview")}
      </Button>
    </div>
    {source.archive && <ArchiveReview source={source} time={formatTime} />}
    <div role="status" aria-busy={busy}>
      {busy && t("indicator.loading")}
      {typeof result === "string" && extensionMessage(result, title, locale)}
      {result && typeof result !== "string" && !latest && t("unified.series.empty")}
      {latest && <>
        <small>{formatTime(latest.eventTimeMs)}<br />{timing === "published"
          ? t("unified.series.published", { time: formatTime(latest.availableAtMs!) })
          : t("unified.series.periodEnd")}</small>
        <dl className="extension-realms">
          {fields.map(field => <div key={field.id}>
            <dt>{field.id}</dt>
            <dd>{latest.values[field.id]?.toLocaleString(getNumberLocale(locale), { maximumSignificantDigits: 15 }) ?? "—"} {field.unit}</dd>
          </div>)}
        </dl>
      </>}
    </div>
  </div>;
}

/** Discovery is read-only. Only an explicit preview spends vendor credits. */
export function ExtensionPreview({ pluginId }: { pluginId: string }) {
  const catalog = useExtensionCatalog(true);
  const entries = catalog.items.filter(item => item.pluginId === pluginId);
  const views = catalog.presentations.filter(item => item.pluginId === pluginId);
  const links = catalog.services.filter(link => link.pluginId === pluginId
    || (link.approved && link.provider?.pluginId === pluginId));
  if (!entries.length && !views.length && !links.length) return null;
  return <>
    {links.map(link => <ServiceReview key={link.reviewId} link={link} owner={pluginId} />)}
    <div className="extension-actions">{entries.map(item => item.kind === "indicator/1"
      ? <Badge key={item.id}>{item.configuration.title}</Badge> : null)}
      {views.map(item => <Badge key={item.viewKey}>{item.command}</Badge>)}
    </div>
    {eventSources(views).map(source => <ArchiveReview key={source.instanceId + ":" + source.id}
      source={source} time={ms => new Date(ms).toISOString().replace("T", " ").slice(0, 19) + " UTC"} />)}
    {entries.map(item => item.kind === "series-provider/1"
      ? <SeriesPreview key={item.instanceId + ":" + item.id + ":" + item.credentialRevision} source={item} />
      : null)}
  </>;
}
