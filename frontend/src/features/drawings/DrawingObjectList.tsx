import { useMemo, useRef, useState, useSyncExternalStore, type ReactNode } from "react";
import { createPortal } from "react-dom";
import { t } from "../../i18n/index.js";
import { useLocale } from "../../i18n/useLocale.js";
import { Button, IconButton } from "../../components/ui/index.js";
import { Icon } from "../../components/icons/Icon.js";
import type { DrawingEngineApi } from "./DrawingEngineHost.js";
import type { DrawingLayerId, DrawingObjectApi } from "./drawingObjectApi.js";
import type { DrawingDocument } from "./core/drawingDocument.js";
import DrawingLayerMenu, { type DrawingContextMenu } from "./DrawingLayerMenu.js";
import { useDrawingLayerOrder } from "./useDrawingLayerOrder.js";
import { drawingHistoryDirection } from "./drawingKeyboardOwnership.js";
import { savedDrawingFromEntity } from "./core/drawingCodec.js";
import { drawingName } from "./drawingObjectLabels.js";
import { formatDrawingPositionPrice } from "./drawingPositionPresentation.js";
import { drawingVisibleAtInterval } from "./drawingVisibility.js";
import { StyleIcon } from "./DrawingStyleInputs.js";
import { useDrawingSurfacePlacement } from "./useDrawingEditorLayout.js";

type ObjectFilter = "all" | "hidden" | "locked" | "otherIntervals";

function objectRows(document: DrawingDocument, interval: string, query: string, filter: ObjectFilter) {
  const words = query.trim().toLocaleLowerCase().split(/\s+/).filter(Boolean);
  const objects = [...document.zOrder].reverse().flatMap(id => {
    const entity = document.entities.get(id);
    const drawing = entity && savedDrawingFromEntity(entity);
    if (!drawing) return [];
    const typeName = drawing.type === "text"
      ? (drawing.priceLabel ? drawingName("price-label")
        : drawing.target ? drawingName("callout") : t("drawing.objects.text"))
      : drawingName(drawing.type === "shape" ? drawing.shapeType ?? "rectangle"
        : drawing.type === "path" ? (drawing.arrowEnd ? "path-arrow" : "path-line")
        : drawing.type === "line" ? (drawing.arrowEnd ? "line-arrow" : drawing.lineType ?? "line")
        : drawing.type === "axis-line" ? drawing.axisLineType ?? "horizontal-line"
        : drawing.type === "calculated" ? drawing.calcType : drawing.type);
    const name = drawing.type === "text"
      ? (drawing.priceLabel && drawing.dataPoint
        ? `${typeName} ${formatDrawingPositionPrice(drawing.dataPoint.price)}`
        : drawing.text || typeName)
      : typeName;
    const intervalHidden = !drawingVisibleAtInterval({ visibleIntervals: drawing.visibleIntervals ?? null }, interval);
    const searchable = `${typeName} ${name} ${id}`.toLocaleLowerCase();
    if (!words.every(word => searchable.includes(word))) return [];
    if (filter === "hidden" && !drawing.hidden) return [];
    if (filter === "locked" && !drawing.locked) return [];
    if (filter === "otherIntervals" && !intervalHidden) return [];
    return [{ id, drawing, name, intervalHidden }];
  });
  return new Map(objects.map(item => [item.id, item]));
}

function ChartLayer({ name, grip, dragging, start }: {
  name: string;
  grip?: ReactNode;
  dragging?: boolean;
  start?: React.PointerEventHandler<HTMLLIElement>;
}) {
  return <li className="drawing-chart-layer" data-chart-layer="" data-dragging={dragging || undefined}
    data-movable={!!start || undefined} onPointerDown={start}>
    <div className="drawing-object-row">
      {grip}
      <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" aria-hidden="true">
        <path d="M5 3v4m0 9v4m7-19v3m0 10v4m7-10v3m0 7v4" />
        <rect x="3" y="7" width="4" height="9" rx="1" />
        <rect x="10" y="4" width="4" height="10" rx="1" />
        <rect x="17" y="11" width="4" height="7" rx="1" />
      </svg>
      <strong title={name}>{name}</strong>
      <span>{t("drawing.layers.chart")}</span>
    </div>
  </li>;
}

function ObjectGroup({ api, label, chartName, interval, query, filter, close, readOnly, onEdit }: {
  readOnly: boolean; api: DrawingObjectApi; label: string; chartName: string;
  interval: string; query: string; filter: ObjectFilter; close(): void; onEdit(): void;
}) {
  const document = useSyncExternalStore(api.subscribeObjectDocument, api.getObjectDocument, api.getObjectDocument);
  const locale = useLocale();
  const [failed, setFailed] = useState(false);
  const [menu, setMenu] = useState<DrawingContextMenu | null>(null);
  const report = (failure: boolean) => {
    setFailed(failure);
    if (!failure) onEdit();
  };
  const run = (action: () => boolean) => { const ok = action(); report(!ok); return ok; };
  const filtering = !!query.trim() || filter !== "all";
  const objects = useMemo(() => {
    void locale;
    return objectRows(document, interval, query, filter);
  }, [document, interval, query, filter, locale]);
  const disabled = readOnly || filtering || !document.zOrder.length;
  const layers = useDrawingLayerOrder(document, api, disabled, report);
  const grip = (id: DrawingLayerId, name: string) => <IconButton size="sm" className="drawing-layer-grip"
    label={`${name} · ${t("drawing.layers.move")}`} disabled={disabled} icon={<Icon name="grip" size={16} />}
    onKeyDown={event => layers.moveByKey(event, id)}
    onPointerDown={event => { event.stopPropagation(); layers.start(event, id); }} />;
  return <section aria-label={label} className="drawing-object-group">
    <h4>{label}<span aria-live="polite">{filtering ? `${objects.size} / ${document.zOrder.length}` : document.zOrder.length}</span></h4>
    {filtering && !objects.size && <p className="drawing-control-caption">{t("drawing.objects.noMatches")}</p>}
    <ul>{layers.rows.map((id, index) => {
      if (id === null) return <ChartLayer key="chart" name={chartName} grip={grip(null, chartName)}
        dragging={layers.dragging === null} {...(disabled ? {} : { start: event => layers.start(event, null) })} />;
      const item = objects.get(id);
      if (!item) return null;
      const { drawing, name, intervalHidden } = item;
      return <li key={`drawing:${id}`} data-drawing-object={id} data-dragging={layers.dragging === id || undefined}
        onContextMenu={event => {
          if (readOnly) return;
          event.preventDefault();
          event.stopPropagation();
          const host = event.currentTarget.closest("dialog");
          if (host) setMenu({ id, document, host, x: event.clientX, y: event.clientY });
        }}>
        <div className="drawing-object-row">
          {grip(id, name)}
          <Button variant="ghost" className="drawing-object-select" disabled={readOnly || drawing.hidden || intervalHidden}
            onPointerDown={event => layers.start(event, id)}
            title={name} onClick={() => { if (run(() => api.selectObject(id))) close(); }}>
            <span className="drawing-object-swatch" style={{ backgroundColor: "color" in drawing ? drawing.color : undefined }} />
            <span><strong>{name}</strong><small>{id}{drawing.hidden ? ` · ${t("drawing.objects.hidden")}` : ""}</small></span>
          </Button>
          <IconButton size="sm" label={t("drawing.objects.front")} disabled={readOnly || index === 0} onClick={() => run(() => api.reorderObject(id, "front"))}
            icon={<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.6"><path d="M4 4h16M12 20V8m-5 5 5-5 5 5" /></svg>} />
          <IconButton size="sm" label={t("drawing.objects.back")} disabled={readOnly || index === layers.rows.length - 1} onClick={() => run(() => api.reorderObject(id, "back"))}
            icon={<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.6"><path d="M4 20h16M12 4v12m-5-5 5 5 5-5" /></svg>} />
          <IconButton size="sm" label={t(drawing.hidden ? "drawing.objects.show" : "drawing.objects.hide")} pressed={!!drawing.hidden}
            disabled={readOnly} onClick={() => run(() => api.updateObject(id, { hidden: !drawing.hidden }))}
            icon={<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.6"><path d="M2 12s4-7 10-7 10 7 10 7-4 7-10 7S2 12 2 12Z" /><circle cx="12" cy="12" r="3" />{drawing.hidden && <path d="m3 3 18 18" />}</svg>} />
          <IconButton size="sm" label={t(drawing.locked ? "drawing.editor.unlock" : "drawing.editor.lock")} pressed={!!drawing.locked}
            disabled={readOnly} onClick={() => run(() => api.updateObject(id, { locked: !drawing.locked }))} icon={<StyleIcon name={drawing.locked ? "lock" : "unlock"} />} />
          <IconButton size="sm" variant="danger" disabled={readOnly} label={t("format.delete")} onClick={() => run(() => api.deleteObject(id))} icon={<StyleIcon name="delete" />} />
        </div>
        {intervalHidden && <div className="drawing-object-interval"><span>{t("drawing.objects.otherIntervals")}</span>
          <Button variant="ghost" size="sm" disabled={readOnly} onClick={() => run(() => api.updateObject(id, { visibleIntervals: null }))}>{t("drawing.visibility.all")}</Button></div>}
      </li>;
    })}</ul>
    {menu && menu.document === document && !readOnly && <DrawingLayerMenu menu={menu}
      reorder={(...args) => run(() => api.reorderObject(...args))} onClose={() => setMenu(null)} />}
    {failed && <p role="alert" className="drawing-control-caption">{t("drawing.objects.failed")}</p>}
  </section>;
}

export default function DrawingObjectList({ apis, symbol, currentInterval, panes, onSelectPane, readOnly = false, host = null }: {
  symbol: string;
  host?: HTMLElement | null;
  readOnly?: boolean;
  apis: ReadonlyMap<string, DrawingEngineApi>; currentInterval: string;
  panes: readonly { id: string; label: string }[];
  onSelectPane(paneId: string): void;
}) {
  useLocale();
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState("");
  const [filter, setFilter] = useState<ObjectFilter>("all");
  const trigger = useRef<HTMLButtonElement>(null);
  const dialog = useRef<HTMLDialogElement>(null);
  const historyOwner = useRef<{ pane: string; scope: string } | null>(null);
  const placement = useDrawingSurfacePlacement(dialog, trigger, open);
  const sources = [{ id: "main", label: t("drawing.objects.main") }, ...panes];
  const close = () => { dialog.current?.close(); setOpen(false); setQuery(""); setFilter("all"); trigger.current?.focus(); };
  const content = <div className="drawing-object-list" data-placement={host ? "header" : "overlay"} onPointerDown={event => event.stopPropagation()}
    onMouseDown={event => event.stopPropagation()} onClick={event => event.stopPropagation()} onDoubleClick={event => event.stopPropagation()}
    onKeyDown={event => {
      event.stopPropagation();
      // The dialog and its trigger live outside the chart keyboard surface.
      // Only replay the pane edited here, never the last chart clicked behind it.
      const direction = drawingHistoryDirection(event);
      const owner = historyOwner.current;
      if (readOnly || !direction || !owner || dialog.current?.querySelector('[data-dragging], [role="menu"]')) return;
      const engine = apis.get(owner.pane);
      if (engine?.objects?.getObjectDocument().scopeKey === owner.scope && engine.control?.history(direction)) event.preventDefault();
    }} onWheel={event => event.stopPropagation()}>
    <IconButton className="drawing-object-trigger" ref={trigger} label={t("drawing.objects.title")}
      variant={host ? "ghost" : "secondary"} size={host ? "sm" : "md"} aria-haspopup="dialog" aria-expanded={open} onClick={() => setOpen(true)}
      icon={<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.6"><path d="m3 7 9-5 9 5-9 5-9-5Zm0 5 9 5 9-5M3 17l9 5 9-5" /></svg>} />
    {open && <dialog ref={dialog} className="drawing-properties-panel drawing-object-panel" style={placement}
      aria-label={t("drawing.objects.title")} onCancel={event => { event.preventDefault(); close(); }}>
      <header className="drawing-properties-header"><div><span className="drawing-control-caption">{t(readOnly || query || filter !== "all" ? "drawing.objects.hint" : "drawing.layers.move")}</span><h3>{t("drawing.objects.title")}</h3></div>
        <IconButton label={t("settings.close")} icon={<StyleIcon name="close" />} onClick={close} /></header>
      <div className="drawing-object-search">
        <input type="search" aria-label={t("drawing.objects.search")} placeholder={t("drawing.objects.search")}
          value={query} onChange={event => setQuery(event.target.value)} />
        {(query || filter !== "all") && <Button variant="ghost" onClick={() => { setQuery(""); setFilter("all"); }}>{t("drawing.objects.reset")}</Button>}
      </div>
      <div className="drawing-object-filters" role="group" aria-label={t("drawing.objects.filter")}>
        {(["all", "hidden", "locked", "otherIntervals"] as const).map(value => <Button key={value} size="sm" variant="ghost"
          aria-pressed={filter === value} onClick={() => setFilter(value)}>{t(`drawing.objects.${value}`)}</Button>)}
      </div>
      <div className="drawing-object-content">{sources.map(source => {
        const api = apis.get(source.id)?.objects;
        const chartName = source.id === "main" ? `${symbol} · ${currentInterval}` : source.label;
        if (!api) return <section key={source.id} className="drawing-object-group" aria-label={source.label}>
          <h4>{source.label}</h4><ul><ChartLayer name={chartName} /></ul>
        </section>;
        return <ObjectGroup key={`${source.id}:${api.getObjectDocument().scopeKey}`} readOnly={readOnly} api={api}
          label={source.label} chartName={chartName} interval={currentInterval} query={query} filter={filter}
          onEdit={() => { historyOwner.current = { pane: source.id, scope: api.getObjectDocument().scopeKey }; }}
          close={() => { onSelectPane(source.id); close(); }} />;
      })}</div>
      <footer className="drawing-properties-footer"><span className="drawing-control-caption">{t(readOnly ? "replay.kicker.reviewReadOnly" : "drawing.objects.undoHint")}</span></footer>
    </dialog>}
  </div>;
  return host ? createPortal(content, host) : content;
}
