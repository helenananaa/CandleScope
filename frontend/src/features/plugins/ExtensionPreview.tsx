import { useEffect, useRef, useState } from "react";
import { Badge, Button, Field, Select } from "../../components/ui/index.js";
import { useLocale } from "../../i18n/useLocale.js";
import { getDateTimeLocale, getNumberLocale, t } from "../../i18n/index.js";
import { extensionError, extensionMessage, fetchSeries, useExtensionCatalog,
  type SeriesEntry, type SeriesRead } from "./extensionCatalog.js";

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
  if (!entries.length) return null;
  return <>
    <div className="extension-actions">{entries.map(item => item.kind === "indicator/1"
      ? <Badge key={item.id}>{item.configuration.title}</Badge> : null)}</div>
    {entries.map(item => item.kind === "series-provider/1"
      ? <SeriesPreview key={item.instanceId + ":" + item.id + ":" + item.credentialRevision} source={item} />
      : null)}
  </>;
}
