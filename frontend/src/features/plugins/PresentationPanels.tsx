import { memo, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { Icon } from "../../components/icons/Icon.js";
import { Button, Checkbox, ControlButton, IconButton, Menu } from "../../components/ui/index.js";
import { getNumberLocale, t } from "../../i18n/index.js";
import { useLocale } from "../../i18n/useLocale.js";
import type { CalendarPage, ReleaseEvent } from "./calendarEvents.js";
import { extensionMessage } from "./extensionCatalog.js";
import { watchHeatmap, type HeatSnapshot } from "./heatmapData.js";
import type { HeatPanel, Presentation } from "./presentationCatalog.js";
import { panelNumber } from "./presentationNumbers.js";
import { MAX_OPEN } from "./presentationPreferences.js";

export function ViewMenu({ views, active, toggle }: {
  views: Presentation[]; active: Set<string>; toggle(view: Presentation): void;
}) {
  useLocale();
  const ref = useRef<HTMLButtonElement>(null);
  const [open, setOpen] = useState(false);
  const label = t("unified.views.menu");
  return <>
    <ControlButton size="sm" className="ext-view-menu" ref={ref} onClick={() => setOpen(v => !v)}
      title={label} aria-label={label} aria-haspopup="menu" aria-expanded={open} active={open || !!active.size}
      icon={<Icon name="puzzle" size={15} />}>
      <span>{label}</span>{!!active.size && <b>{active.size}</b>}
    </ControlButton>
    <Menu open={open} label={label} anchorRef={ref} placement="bottom-end" onClose={() => setOpen(false)}
      items={views.map((view, i) => {
        const checked = active.has(view.viewKey);
        const limit = !checked && active.size >= MAX_OPEN;
        const kind = t(view.view === "workspace" ? "workspace.title" : view.view === "heatmap" ? "unified.views.heatmap"
          : view.view === "markers" ? "unified.views.markers" : "unified.views.events");
        return { id: view.viewKey, checked, disabled: limit,
          separatorBefore: i > 0 && views[i - 1]?.pluginId !== view.pluginId,
          label: <span className="ext-view-choice">
            <bdi>{view.command}</bdi>
            <small><bdi>{view.pluginId}</bdi> · {kind}</small>
            {view.view === "heatmap" && !checked && <small>{t("unified.views.quota")}</small>}
            {limit && <small>{MAX_OPEN} / {MAX_OPEN}</small>}
          </span>,
          onSelect: () => toggle(view) };
      })} />
  </>;
}

const stamp = (ms: number, seconds = false) =>
  new Date(ms).toISOString().replace("T", " ").slice(0, seconds ? 19 : 16) + " UTC";

type EventFocus = { eventId: string } | null;

export function PresentationPanel({ view, close, children, focus = null }: {
  view: Presentation; close(): void; children: ReactNode; focus?: EventFocus;
}) {
  // An explicit click on a marker also expands a folded calendar, even
  // when the user is returning to the same event after scrolling away.
  const [fold, setFold] = useState<{ focus: EventFocus } | null>(null);
  const folded = fold?.focus === focus;
  const [wide, setWide] = useState(false);
  const expanded = !folded && wide && view.view === "workspace";
  const panel = useRef<HTMLElement>(null);
  useEffect(() => {
    if (expanded) panel.current?.scrollIntoView({ block: "nearest", inline: "nearest" });
  }, [expanded]);
  return <section className="ext-panel" aria-label={view.title} data-ext-panel={view.pluginId + ":" + view.id}
    ref={panel} data-workspace-wide={expanded || undefined}
    onKeyDown={e => {
      if (expanded && e.key === "Escape" && !e.defaultPrevented) {
        e.stopPropagation();
        setWide(false);
      }
    }}>
    <header>
      <IconButton label={t(folded ? "pane.expand" : "rail.collapse") + " · " + view.title} size="sm"
        icon={<Icon name={folded ? "chevron-right" : "chevron-down"} size={15} />}
        aria-expanded={!folded} onClick={() => setFold(folded ? null : { focus })} />
      <div><strong><bdi>{view.title}</bdi></strong><small dir="ltr">{view.pluginId}</small></div>
      {view.view === "workspace" && !folded &&
        <IconButton size="sm" label={t(expanded ? "pane.exitFullscreenAria" : "pane.fullscreenAria", { title: view.title })}
          data-workspace-expand="" aria-pressed={expanded} onClick={() => setWide(!wide)}
          icon={<Icon name={expanded ? "minimize" : "maximize"} size={15} />} />}
      <IconButton size="sm" label={t("common.close") + " · " + view.title}
        icon={<Icon name="close" size={15} />} onClick={close} />
    </header>
    <div hidden={folded}>{folded && view.view === "workspace" ? null : children}</div>
  </section>;
}

function EventRow({ event, focus, format }: { event: ReleaseEvent; focus: EventFocus; format(value: number): string }) {
  const row = useRef<HTMLLIElement>(null);
  useEffect(() => { if (focus) row.current?.scrollIntoView({ block: "nearest" }); }, [focus]);
  const withdrawn = event.status === "withdrawn";
  const actual = event.value === null ? "—" : format(event.value) + " " + event.unit;
  const anchor = stamp(event.eventTimeMs);
  return <li ref={row} data-ext-event={event.eventId} data-revision={event.revision} data-selected={!!focus}
    aria-current={focus ? "true" : undefined}>
    <div className="ext-event-title">
      <span title={event.evidenceId}><bdi>{event.title}</bdi></span>
      <strong data-withdrawn={withdrawn}>{withdrawn ? t("unified.views.withdrawn") : <bdi>{actual}</bdi>}</strong>
    </div>
    <div className="ext-event-meta">
      <time dateTime={new Date(event.eventTimeMs).toISOString()} dir="ltr" title={stamp(event.eventTimeMs, true)}>{anchor}</time>
      {event.expected !== null && <span>{t("unified.views.expected")} <bdi>{format(event.expected)}</bdi></span>}
    </div>
    <div className="ext-event-release">
      <span>{t("local.revisions")} {event.revision}</span>
      {t("unified.series.published", { time: stamp(event.availableAtMs) })}
    </div>
  </li>;
}

export function CalendarList({ page, focus }: { page: CalendarPage; focus: EventFocus }) {
  const locale = useLocale();
  const rows = useMemo(() => {
    const format = panelNumber(getNumberLocale(locale), "events");
    return page.events.map(event => <EventRow key={event.eventId} event={event} format={format}
      focus={event.eventId === focus?.eventId ? focus : null} />);
  }, [locale, page.events, focus]);
  return <>
    <p className="ext-view-note">{t("unified.views.asOf", { time: stamp(page.asOfMs, true) })}</p>
    {rows.length ? <ol className="ext-event-list">{rows}</ol>
      : <p className="ext-view-note">{t("unified.series.empty")}</p>}
  </>;
}

const empty: HeatSnapshot = { cells: new Map(), busy: false, following: false };

export const Heatmap = memo(function Heatmap({ view, start }: { view: HeatPanel; start: boolean }) {
  const locale = useLocale();
  // The owner keys this component by the exact immutable view, instance and
  // credential revision. Unrelated catalog updates must not restart a batch.
  const [panel] = useState(view);
  const watcher = useRef<ReturnType<typeof watchHeatmap> | null>(null);
  const [snapshot, setSnapshot] = useState(empty);
  useEffect(() => {
    const owner = watcher.current = watchHeatmap(panel, setSnapshot);
    if (start) void owner.refresh();
    return () => { watcher.current = null; owner.dispose(); };
  }, [panel, start]);
  const format = useMemo(() => panelNumber(getNumberLocale(locale), "heatmap"), [locale]);
  const { cells, following, busy } = snapshot;
  const times = [...cells.values()].flatMap(c => "observedAtMs" in c ? [c.observedAtMs] : []);
  const errors = new Set([...cells.values()].flatMap(c => "error" in c ? [c.error] : []));
  const describe = (code: string) => extensionMessage(code, view.title, locale);
  return <div className="ext-heat">
    <div className="ext-heat-actions">
      <span role="status">{times.length ? t("unified.views.asOf", { time: stamp(Math.min(...times), true) })
        : busy ? t("indicator.status.loading") : t("unified.views.heatmap")}</span>
      <IconButton size="sm" label={t("extensions.refresh")} disabled={busy} icon={<Icon name="refresh" size={14} />}
        onClick={() => void watcher.current?.refresh()} />
    </div>
    {!busy && !cells.size ? <Button size="sm" onClick={() => void watcher.current?.refresh()}>{t("extensions.refresh")}</Button>
      : <ul className="ext-heat-grid" aria-busy={busy}>
        {view.assets.map(asset => {
          const cell = cells.get(asset);
          const n = cell && "value" in cell ? cell.value : null;
          const tone = n === null ? "empty" : n === 0 ? "flat" : n > 0 ? "up" : "down";
          const intensity = n === null ? 0 : Math.round(Math.min(1, Math.abs(n) / view.scale) * 42 + 10);
          const detail = !cell ? t("indicator.status.loading") : "error" in cell ? describe(cell.error)
            : cell.state === "value" && cell.eventTimeMs !== null ? stamp(cell.eventTimeMs, true)
            : cell.state === "expired" ? t("common.state.expired") : t("unified.series.empty");
          const failed = cell && "error" in cell;
          const unit = view.unit === "%" ? "%" : " " + view.unit;
          const title = asset + " · " + (n === null ? "" : String(n) + unit + " · ") + detail;
          return <li key={asset} title={title} data-ext-asset={asset} data-tone={failed ? "error" : tone}
            style={{ backgroundColor: tone === "up" || tone === "down"
              ? "color-mix(in srgb, var(--ext-tile) " + intensity + "%, var(--surface-1))" : undefined }}>
            <bdi>{asset}</bdi>
            <strong dir="ltr">{!cell ? "…" : failed ? "!" : n === null ? "—" : format(n) + unit}</strong>
            {n === null && <span className="ext-visually-hidden">{detail}</span>}
          </li>;
        })}
      </ul>}
    {[...errors].map(code => <p role="alert" key={code} className="ext-view-note">{describe(code)}</p>)}
    <Checkbox checked={following} label={t("unified.views.auto", { seconds: view.source.configuration.cacheTtlSeconds })}
      onChange={event => watcher.current?.follow(event.target.checked)} />
    <small>{t("unified.views.quota")}</small>
  </div>;
});
