import { useEffect, useMemo, useRef, useState } from "react";
import { Icon } from "../../components/icons/Icon.js";
import { Button, Field, IconButton, Select } from "../../components/ui/index.js";
import { getNumberLocale, t } from "../../i18n/index.js";
import { useLocale } from "../../i18n/useLocale.js";
import { WorkspaceSurface } from "./WorkspaceSurface.js";
import { extensionError, extensionMessage, type Market } from "./extensionCatalog.js";
import { serviceStatus } from "./serviceLinks.js";
import type { Value, Widget, Workspace } from "./workspaceCatalog.js";
import { command, inputsFor, observe, workspaceLayout, type DataRow, type Layout } from "./workspaceState.js";

function Results({ widget, rows }: { widget: Widget; rows: DataRow[] }) {
  const locale = useLocale();
  const format = (value: Value | null | undefined) => typeof value === "number"
    ? value.toLocaleString(getNumberLocale(locale), { maximumSignificantDigits: 12 }) : String(value ?? "—");
  const columns = widget.columns.map(id => widget.link.request.outputs.find(c => c.id === id)!);
  if (!rows.length) return <small>{t("unified.series.empty")}</small>;
  if (widget.view === "table") return <div className="ext-method-table"><table>
    <thead><tr>{columns.map(c => <th scope="col" key={c.id}><bdi>{c.id}</bdi> · <bdi>{c.unit}</bdi></th>)}</tr></thead>
    <tbody>{rows.map((row, i) => <tr key={i}>{columns.map(c => <td key={c.id}><bdi>{format(row[c.id])}</bdi></td>)}</tr>)}</tbody>
  </table></div>;
  if (widget.view === "trend") {
    const column = columns[0]!;
    const samples = rows.map(row => row[column.id]);
    const values = samples.filter((v): v is number => typeof v === "number");
    if (!values.length) return <small>{t("unified.series.empty")}</small>;
    const min = Math.min(...values), max = Math.max(...values);
    const points = samples.flatMap((v, i) => {
      if (typeof v !== "number") return [];
      const x = 3 + (i * 250) / Math.max(samples.length - 1, 1);
      const y = max === min ? 24 : 44 - (v - min) * 40 / (max - min);
      const start = typeof samples[i - 1] !== "number";
      return [{ x, y, start, v }];
    });
    return <figure className="ext-method-trend">
      <svg viewBox="0 0 256 48" role="img" aria-label={widget.title + " · " + samples.map(format).join(", ")}>
        <path d={points.map(p => (p.start ? "M" : "L") + p.x + " " + p.y).join(" ")} fill="none"
          stroke="currentColor" strokeWidth="1.75" strokeLinejoin="round" />
        {points.map(p => <circle key={p.x} cx={p.x} cy={p.y} r="1.8" fill="currentColor">
          <title>{format(p.v)}</title></circle>)}
      </svg>
      <figcaption><small>{format(min)} – {format(max)}</small>
        <strong>{format(samples.at(-1))} <bdi>{column.unit}</bdi></strong></figcaption>
    </figure>;
  }
  return <div className="ext-method-metrics">{rows.flatMap((row, i) => columns.map(c =>
    <div key={i + ":" + c.id}><small><bdi>{c.id}</bdi></small>
      <strong><bdi>{format(row[c.id])}</bdi></strong>
      {c.type !== "text" && <small><bdi>{c.unit}</bdi></small>}
    </div>))}</div>;
}

type PanelProps = { view: Workspace; widget: Widget; inputs: Record<string, Value>; refresh(): void };

function Action({ view, widget, inputs, refresh }: PanelProps) {
  const [result, setResult] = useState<DataRow[] | "unknown" | "busy" | null>(null);
  const live = useRef<AbortController | null>(null);
  useEffect(() => () => live.current?.abort(), []);
  async function execute() {
    if (live.current) return;
    const ctrl = live.current = new AbortController();
    setResult("busy");
    try {
      const rows = await command(view, widget, inputs, ctrl.signal);
      if (!ctrl.signal.aborted) { setResult(rows); refresh(); }
    } catch {
      if (!ctrl.signal.aborted) setResult("unknown");
    } finally { live.current = null; }
  }
  return <>
    <Button size="sm" disabled={result === "busy"} data-workspace-command onClick={() => void execute()}>
      {t("plugin.host.runCommand")} · <bdi>{widget.title}</bdi>
    </Button>
    {result === "unknown" && <small role="alert">{t("unified.method.unknown")}</small>}
    {Array.isArray(result) && <Results rows={result} widget={widget} />}
  </>;
}

function Observation({ view, widget, inputs, revision }: PanelProps & { revision: number }) {
  const locale = useLocale();
  const streaming = widget.link.request.mode === "subscription";
  const [running, setRunning] = useState(!streaming);
  const [result, setResult] = useState<{ rows: DataRow[]; sequence: number } | string | null>(null);
  const bound = useRef({ view, widget, inputs });
  const [retry, setRetry] = useState(0);
  const version = streaming ? 0 : revision;
  useEffect(() => {
    if (!streaming || !running) return;
    const suspend = () => {
      if (document.hidden) { setRunning(false); setResult(null); }
    };
    document.addEventListener("visibilitychange", suspend);
    return () => document.removeEventListener("visibilitychange", suspend);
  }, [streaming, running]);
  useEffect(() => {
    if (!running) return;
    setResult(null);
    const snapshot = bound.current;
    return observe(snapshot.view, snapshot.widget, snapshot.inputs,
      (rows, sequence) => setResult({ rows, sequence }),
      error => { setResult(extensionError(error)); setRunning(false); });
  }, [running, retry, version]);
  return <>
    {streaming && <Button size="sm" data-workspace-stream aria-pressed={running}
      onClick={() => { setResult(null); setRunning(!running); }}>
      {t(running ? "unified.method.stop" : "unified.method.start")}
    </Button>}
    {typeof result === "string" && <p role="alert">
      {extensionMessage(result, widget.title, locale)}
      {!streaming && <Button size="sm" onClick={() => { setRunning(true); setRetry(n => n + 1); }}>
        {t("extensions.refresh")}</Button>}
    </p>}
    {running && !result && <small role="status">{t("indicator.loading")}</small>}
    {result && typeof result !== "string" && <div data-workspace-sequence={result.sequence}>
      <Results rows={result.rows} widget={widget} /></div>}
  </>;
}

export function MethodWorkspace({ view, scope, onMarket }: { view: Workspace; scope: string; onMarket?: ((market: Market) => void) | undefined }) {
  const store = useMemo(() => workspaceLayout(view, scope), [view, scope]);
  const [layout, setLayout] = useState(store.load);
  const [revision, setRevision] = useState(0);
  const latest = useRef(layout);
  const change = (next: Partial<Layout>) => {
    latest.current = store.save({ ...latest.current, ...next });
    setLayout(latest.current);
  };
  const refresh = () => setRevision(n => n + 1);
  function move(widgetId: string, by: number) {
    const order = [...latest.current.order];
    const index = order.indexOf(widgetId);
    if (index < 0 || index + by < 0 || index + by >= order.length) return;
    const [id] = order.splice(index, 1);
    if (id) order.splice(index + by, 0, id);
    change({ order });
  }
  function toggle(id: string) {
    const hidden = latest.current.hidden;
    change({ hidden: hidden.includes(id) ? hidden.filter(k => k !== id) : [...hidden, id] });
  }
  return <div className="ext-method-desk" data-method-workspace={view.id}>
    <div className="ext-method-filters">
      {view.controls.map(c => <Field key={c.id} label={c.title}>
        <Select value={c.choices.indexOf(layout.selections[c.id]!)} data-workspace-control={c.id} aria-label={c.title}
          onChange={event => change({ selections: { ...latest.current.selections,
            [c.id]: c.choices[Number(event.target.value)]! } })}>
          {c.choices.map((v, i) => <option key={i} value={i}>{String(v)}</option>)}
        </Select>
      </Field>)}
      <IconButton data-workspace-refresh="" label={t("extensions.refresh")} size="sm" icon={<Icon name="refresh" size={15} />} onClick={refresh} />
    </div>
    {layout.order.map((id, index) => {
      const widget = view.widgets.find(value => value.id === id)!;
      const link = widget.link;
      const folded = layout.hidden.includes(id);
      const inputs = inputsFor(widget, layout);
      // Any new authorization, instance or input creates a fresh view with no active stream.
      const binding = JSON.stringify([view.instanceId, link.reviewId, inputs]);
      return <section key={id} className="ext-method-widget" data-widget={id} aria-label={widget.title}>
        <header>
          <IconButton label={t(folded ? "pane.expand" : "rail.collapse") + " · " + widget.title}
            icon={<Icon name={folded ? "chevron-right" : "chevron-down"} size={14} />} size="sm"
            aria-expanded={!folded} data-workspace-fold onClick={() => toggle(id)} />
          <strong><bdi>{widget.title}</bdi></strong>
          <IconButton label={t("pane.moveUpAria", { title: widget.title })} size="sm" data-workspace-up
            disabled={index === 0} icon={<Icon name="chevron-up" size={14} />} onClick={() => move(id, -1)} />
          <IconButton label={t("pane.moveDownAria", { title: widget.title })} size="sm" disabled={index + 1 === layout.order.length}
            icon={<Icon name="chevron-down" size={14} />} onClick={() => move(id, 1)} />
        </header>
        {!folded && (!link.approved
          ? <p role="status">{t(link.reason && link.reason !== "SERVICE_UNAVAILABLE"
            ? "unified.method.incompatible" : serviceStatus(link))} · <bdi>{link.request.provider}</bdi></p>
          : widget.view === "surface" ? <WorkspaceSurface key={binding} {...{ view, widget, inputs, onMarket, revision }} />
          : widget.view === "button" ? <Action key={binding} {...{ view, widget, inputs, refresh }} />
          : <Observation key={binding} {...{ view, widget, inputs, refresh, revision }} />)}
      </section>;
    })}
  </div>;
}
