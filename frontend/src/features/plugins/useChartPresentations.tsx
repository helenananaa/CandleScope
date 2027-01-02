import { useLayoutEffect, useMemo, useRef, useState } from "react";
import { Button } from "../../components/ui/index.js";
import { t } from "../../i18n/index.js";
import { useLocale } from "../../i18n/useLocale.js";
import { normalizeMainChartType } from "../../shared/mainChartTypes.js";
import { getChartTypeDescriptor } from "../chart-representation/index.js";
import type { SeriesWindowView } from "../market-data/window/seriesWindowView.js";
import { extensionMessage, useExtensionCatalog, type Market } from "./extensionCatalog.js";
import { eventAsset, sourceKey, useCalendarPages, type CalendarClock } from "./calendarEvents.js";
import { calendarMarkers, type DrawingSet } from "./calendarMarkers.js";
import { eventSources, type EventLayer, type EventSource, type Presentation } from "./presentationCatalog.js";
import { heatKey, MAX_OPEN, usePresentationPreferences } from "./presentationPreferences.js";
import { CalendarList, Heatmap, PresentationPanel, ViewMenu } from "./PresentationPanels.js";
import { MethodWorkspace } from "./MethodWorkspace.js";

type Context = {
  scope: string; enabled: boolean; series: SeriesWindowView | null; market: Market; interval: string; chartType: unknown;
  unmapped?: boolean; onMarket?: (market: Market) => void;
} & ({ mode: "live" | "reference" } | { mode: "replay"; clock: CalendarClock | "hidden" | null });

function block(source: EventSource, context: Context) {
  if (context.mode === "replay" && context.clock === "hidden") return "CLOCK_HIDDEN";
  if (!source.approvalId) return "EVIDENCE_REQUIRED";
  if (context.unmapped || !eventAsset(source, context.market)) return "NO_COVERAGE";
  if (context.mode === "replay" && !context.clock) return "PENDING";
  return null;
}

/** One trusted host projection per chart, independent of trusted shell replacement slots. */
export function useChartPresentations(context: Context) {
  const locale = useLocale();
  const { scope, enabled, market: { exchange, marketType, symbol }, interval, series, mode } = context;
  const { presentations } = useExtensionCatalog(enabled);
  const views = useMemo(() => presentations.filter(v =>
    (v.view !== "heatmap" && v.view !== "workspace") || mode === "live"), [presentations, mode]);
  const preferences = usePresentationPreferences(scope, views);
  const active = views.filter(v => preferences.keys.has(v.viewKey)).slice(0, MAX_OPEN);
  const [focus, setFocus] = useState<{ source: string; eventId: string } | null>(null);
  const selectionKey = (source: EventSource) =>
    JSON.stringify([scope, exchange, marketType, symbol, source.instanceId, source.id, source.approvalId]);
  const select = useRef<(layer: EventLayer, eventId: string) => void>(() => undefined);
  useLayoutEffect(() => {
    select.current = (layer, eventId) => {
      const panel = views.find(v => v.view === "events" && sourceKey(v.source) === sourceKey(layer.source));
      if (panel) {
        preferences.set(panel, true, views);
        setFocus({ source: selectionKey(layer.source), eventId });
      }
    };
  });
  const allowedAxis = getChartTypeDescriptor(normalizeMainChartType(context.chartType)).axisMode !== "derived-ordinal";
  const requests = eventSources(active.filter(v => v.view !== "markers" || allowedAxis))
    .filter(source => !block(source, context))
    .map(source => ({ source, market: { exchange, marketType, symbol },
      clock: context.mode === "replay" && context.clock !== "hidden" ? context.clock : null }));
  const { pages, retry } = useCalendarPages(scope + "/" + mode, requests);
  const drawings: DrawingSet[] = [];
  const panels = active.map(view => {
    const close = () => preferences.set(view, false, views);
    if (view.view === "workspace")
      return <PresentationPanel key={scope + ":" + view.viewKey + ":" + view.instanceId} view={view} close={close}>
        <MethodWorkspace scope={scope} view={view} onMarket={context.onMarket} />
      </PresentationPanel>;
    if (view.view === "heatmap") return <PresentationPanel key={scope + ":" + heatKey(view)} view={view} close={close}>
      <Heatmap view={view} start={preferences.armed.has(heatKey(view))} />
    </PresentationPanel>;
    const source = view.source;
    const result = pages.get(sourceKey(source));
    const error = block(source, context) ?? (view.view === "markers" && !allowedAxis ? "MODE_UNSUPPORTED" : result?.error);
    const page = !error ? result?.page : undefined;
    if (page && view.view === "markers") {
      drawings.push({ layer: view, events: page.events });
      return null;
    }
    if (view.view === "markers" && error !== "MODE_UNSUPPORTED"
      && active.some(v => v.view === "events" && sourceKey(v.source) === sourceKey(source))) return null;
    const selected = focus?.source === selectionKey(source) ? focus : null;
    return <PresentationPanel key={scope + ":" + view.viewKey + ":" + source.instanceId} view={view} close={close}
      focus={selected}>
      {page ? <CalendarList page={page} focus={selected} />
        : <p className="ext-view-note" role="status">{!error || error === "PENDING" ? t("indicator.loading")
          : error === "MODE_UNSUPPORTED" ? t("indicator.unsupported")
          : extensionMessage(error, source.configuration.title, locale)}</p>}
      {result?.error && error === result.error && <Button size="sm" onClick={() => retry(sourceKey(source))}>
        {t("extensions.refresh")}
      </Button>}
    </PresentationPanel>;
  });
  const drawingEnabled = !!drawings.length;
  const markerSource = useMemo(() => series && drawingEnabled
    ? calendarMarkers(series, interval, (layer, id) => select.current(layer, id)) : null,
  [series, interval, drawingEnabled]);
  useLayoutEffect(() => () => markerSource?.update([]), [markerSource]);
  useLayoutEffect(() => { markerSource?.update(drawings); });
  return {
    markerSource,
    control: views.length ? <ViewMenu key={scope} views={views} active={new Set(active.map(v => v.viewKey))}
      toggle={v => preferences.set(v, !preferences.keys.has(v.viewKey), views)} /> : null,
    panels: panels.some(Boolean) ? <div className="ext-panel-dock" role="group" aria-label={t("unified.views.menu")}
      onPointerDown={e => e.stopPropagation()} onWheel={e => e.stopPropagation()}>{panels}</div> : null,
  };
}
