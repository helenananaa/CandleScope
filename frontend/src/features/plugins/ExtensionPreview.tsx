import { useEffect, useRef, useState } from "react";
import { Badge, Button, Checkbox, Field, Input, Select } from "../../components/ui/index.js";
import { ArchiveReview } from "./ArchiveReview.js";
import { ScanDialog } from "./ScanDialog.js";
import { parseUtc, screenKey, utcInput } from "./scanModel.js";
import { useLocale } from "../../i18n/useLocale.js";
import { getDateTimeLocale, getNumberLocale, t } from "../../i18n/index.js";
import { eventSources } from "./presentationCatalog.js";
import { ReadGroup, ServiceReview } from "./ServiceReview.js";
import { extensionError, extensionMessage, fetchSeries, numericProjections, useExtensionCatalog,
  type SeriesEntry, type SeriesRead } from "./extensionCatalog.js";

function SeriesPreview({ source }: { source: SeriesEntry }) {
  const locale = useLocale();
  const formatTime = (value: number) => new Date(value).toLocaleString(getDateTimeLocale(locale), {
    timeZone: "UTC", year: "numeric", month: "2-digit", day: "2-digit",
    hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23",
  }) + " UTC";
  const { title, fields, bindings, timing } = source.configuration;
  const [index, setIndex] = useState(0);
  const [custom, setCustom] = useState(false);
  const [end, setEnd] = useState(() => utcInput(Date.now()));
  const [start, setStart] = useState(() => utcInput(parseUtc(end) - Math.min(source.configuration.paging?.lookbackMs ?? 0, 7 * 86400000)));
  const range = custom ? { startMs: parseUtc(start), endMs: parseUtc(end) } : undefined;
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
      const data = await fetchSeries(source, { exchange, marketType, symbol }, controller.signal, range);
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
      {source.configuration.paging && <Checkbox checked={custom} label={t("workspace.dateRange")} disabled={busy}
        data-series-range onChange={event => { setCustom(event.target.checked); setResult(null); }} />}
      {custom && <>
        <Field label={t("replay.hub.start") + " · UTC"}>
          <Input type="datetime-local" data-series-from step="0.001" dir="ltr" value={start} disabled={busy}
            onChange={e => { setStart(e.target.value); setResult(null); }} />
        </Field>
        <Field label={t("replay.control.end") + " · UTC"}>
          <Input type="datetime-local" data-series-until step="0.001" dir="ltr" value={end} disabled={busy}
            onChange={e => { setEnd(e.target.value); setResult(null); }} />
        </Field>
      </>}
      <Button size="sm" data-series-load disabled={busy} onClick={() => void preview()}>
        {t("unified.series.preview")}
      </Button>
    </div>
    {source.archive && <ArchiveReview source={source} time={formatTime} />}
    <div role="status" aria-busy={busy}>
      {busy && t("indicator.loading")}
      {typeof result === "string" && extensionMessage(result, title, locale)}
      {result && typeof result !== "string" && result.paging && <div data-series-pages={result.paging.pages}>
        <Badge>{t(result.paging.incremental ? "unified.page.delta" : "unified.page.full")}</Badge>
        {" · "}{t("unified.page.pages")} {result.paging.pages} · {t("unified.scan.value")} × {result.observations.length}
      </div>}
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
  const [scanner, setScanner] = useState("");
  const entries = catalog.items.filter(item => item.pluginId === pluginId);
  const projections = numericProjections(entries);
  const locale = useLocale();
  const views = catalog.presentations.filter(item => item.pluginId === pluginId);
  const links = [...catalog.services, ...catalog.methods].filter(link => link.pluginId === pluginId
    || (link.approved && link.provider?.pluginId === pluginId));
  if (!entries.length && !views.length && !links.length) return null;
  const pending = links.filter(l => l.pluginId === pluginId && !l.approved && !l.reason
    && ((l.request.mode === "live" && !l.request.additionalModes) || l.request.mode === "query"));
  return <>
    <ReadGroup key={JSON.stringify(pending.map(l => l.reviewId))} links={pending} />
    {links.map(link => <ServiceReview key={link.reviewId} link={link} owner={pluginId} />)}
    <div className="extension-actions">{entries.map(item => item.kind === "indicator/1"
      && !projections.has(pluginId + ":" + item.id)
      ? <Badge key={item.id}>{item.configuration.title}</Badge> : null)}
      {views.map(item => <Badge key={item.viewKey}>{item.command}</Badge>)}
      {catalog.scanners.filter(s => s.pluginId === pluginId).map(s =>
        <Button key={s.id} size="sm" data-open-scanner={screenKey(s)} aria-haspopup="dialog"
          onClick={() => setScanner(screenKey(s))}>{t("unified.scan.title")} · <bdi>{s.configuration.title}</bdi></Button>)}
    </div>
    {projections.size > 0 && <dl className="extension-realms">
      {entries.map(item => {
        if (item.kind !== "indicator/1" || !projections.has(pluginId + ":" + item.id)) return null;
        const input = item.configuration.input;
        if (input.type !== "series") return null;
        const source = entries.find((c): c is SeriesEntry => c.kind === "series-provider/1" && c.id === input.source);
        const field = source?.configuration.fields.find(f => f.id === input.field);
        const days = input.maxAgeMs % 86400000 === 0;
        const age = new Intl.NumberFormat(getNumberLocale(locale), {
          style: "unit", unit: days ? "day" : "second", unitDisplay: "long", maximumFractionDigits: 3,
        }).format(input.maxAgeMs / (days ? 86400000 : 1000));
        return <div key={item.id} data-numeric-output={item.id} data-history-approved={!!item.history}>
          <dt><bdi>{item.configuration.title} · {item.id} · {field?.unit}</bdi></dt>
          <dd>{t("workbench.live")} · {t("shell.alerts")} · {item.history
            ? [t("shell.replay"), t("unified.history.strategy")].join(" · ") : t("unified.history.required")}
            <br />{t("unified.outputExpiry", { age })}</dd>
        </div>;
      })}
    </dl>}
    {scanner && <ScanDialog initial={scanner} onClose={() => setScanner("")} />}
    {eventSources(views).map(source => <ArchiveReview key={source.instanceId + ":" + source.id}
      source={source} time={ms => new Date(ms).toISOString().replace("T", " ").slice(0, 19) + " UTC"} />)}
    {entries.map(item => item.kind === "series-provider/1"
      ? <SeriesPreview key={item.instanceId + ":" + item.id + ":" + item.credentialRevision} source={item} />
      : null)}
  </>;
}
