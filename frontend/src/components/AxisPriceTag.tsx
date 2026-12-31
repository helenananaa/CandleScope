import { useLayoutEffect, useRef, type MouseEvent, type RefObject } from "react";
import type { MainSeriesHandle } from "../chart-adapter/chartAdapterTypes.js";
import type { createLightweightChartAdapter } from "../chart-adapter/chartInstanceBridge.js";
import { legibleOn } from "../chart-adapter/legibleColor.js";
import { t, type LocaleId } from "../i18n/index.js";
import { Button } from "./ui/Button.js";
import { Icon } from "./icons/Icon.js";

export interface AxisQuote {
  close: number | undefined;
  open: number | undefined;
  status: string;
}

interface AxisPriceTagProps {
  adapter: Pick<ReturnType<typeof createLightweightChartAdapter>, "getMainPanePlotRect" | "priceToCoordinate">;
  seriesRef: RefObject<MainSeriesHandle | null>;
  generation: number;
  quote: AxisQuote | null;
  latestLoaded: boolean;
  upColor: string;
  downColor: string;
  locale: LocaleId;
  onReturn: (() => void) | null;
  pending: boolean;
  disabled: boolean;
  onContextMenu: (event: MouseEvent<HTMLDivElement>, price: number | null) => void;
}

const HEIGHT = 20;

// Screen coordinates already account for inverted and logarithmic scales.
// Clamp only the tag. Its line must never move to an artificial price.
function axisPricePlacement(y: number | null, top: number, height: number) {
  const bottom = top + height;
  const edge = y === null ? "unknown" : y < top ? "above" : y >= bottom ? "below" : "inside";
  const centre = Math.max(top + HEIGHT / 2, Math.min(bottom - HEIGHT / 2, y ?? bottom));
  return { edge, tagTop: Math.round(centre - HEIGHT / 2), lineY: edge === "inside" && y !== null ? Math.round(y) : null };
}

export function AxisPriceTag({
  adapter, seriesRef, generation, quote, latestLoaded, upColor, downColor,
  locale, onReturn, disabled, pending, onContextMenu,
}: AxisPriceTagProps) {
  const layerRef = useRef<HTMLDivElement>(null);
  const valueRef = useRef<HTMLSpanElement>(null);
  const displayedPrice = useRef<number | null>(null);
  const refresh = useRef<() => void>(() => {});
  const stale = quote && quote.status !== "live" && quote.status !== "fallback";
  const status = stale ? t(quote.status === "offline" ? "status.ws.offline"
    : quote.status === "reconnecting" ? "status.ws.reconnecting"
    : quote.status === "disconnected" ? "status.ws.disconnected" : "status.ws.loading", {}, locale) : "";
  const action = onReturn ? t(pending ? "status.returningRealtime" : "status.returnToRealtime", {}, locale) : "";
  const title = [status, action].filter(Boolean).join(" · ");

  useLayoutEffect(() => {
    // The chart can invalidate views multiple times for a single scroll.
    // Always check the current price and geometry, but write only changed CSS.
    let previousLeft: number | undefined, previousTop: number | undefined;
    let previousWidth: number | undefined, previousOffset: number | undefined;
    refresh.current = () => {
      const layer = layerRef.current;
      const value = valueRef.current;
      const series = seriesRef.current;
      const plot = adapter.getMainPanePlotRect();
      if (!layer || !value) return;
      if (!series || !plot || plot.height < HEIGHT) {
        layer.hidden = true;
        return;
      }
      // Non-live charts (including replay) only know their own revealed tail.
      // Never use a truncated window's last candle as a quote.
      const tail = !quote && latestLoaded ? series.lastValueData(true) : null;
      const close = quote ? quote.close : tail && !tail.noData ? tail.price : undefined;
      const price = typeof close === "number" && Number.isFinite(close) ? close : null;
      const y = price === null ? null : adapter.priceToCoordinate(price);
      const { edge, tagTop, lineY } = axisPricePlacement(y, plot.y, plot.height);
      const text = price === null ? "—" : series.priceFormatter().format(price);
      const color = stale || price === null ? "var(--text-secondary)"
        : tail && !tail.noData ? tail.color : price < (quote?.open ?? price) ? downColor : upColor;
      displayedPrice.current = price;
      if (value.textContent !== text) {
        value.textContent = text;
        layer.style.setProperty("--axis-price-chars", String(text.length));
      }
      if (layer.dataset.edge !== edge) layer.dataset.edge = edge;
      const left = plot.x + plot.width;
      const offset = (lineY ?? tagTop) - tagTop;
      if (previousLeft !== left) layer.style.left = `${left}px`;
      // The label and dotted line move together. Changing top here would
      // require layout again when the next linked chart reads its bounds.
      if (previousTop !== tagTop) layer.style.transform = `translateY(${tagTop}px)`;
      if (previousWidth !== plot.width) layer.style.setProperty("--axis-plot-width", `${plot.width}px`);
      if (previousOffset !== offset) layer.style.setProperty("--axis-line-offset", `${offset}px`);
      previousLeft = left;
      previousTop = tagTop;
      previousWidth = plot.width;
      previousOffset = offset;
      if (layer.style.getPropertyValue("--axis-price-color") !== color) {
        layer.style.setProperty("--axis-price-color", color);
        layer.style.color = stale || price === null ? "var(--surface-0)" : legibleOn("#ffffff", color);
      }
      layer.hidden = !onReturn && price === null;
    };
    refresh.current();
  }, [adapter, downColor, generation, latestLoaded, onReturn, quote, seriesRef, stale, upColor]);

  useLayoutEffect(() => {
    const series = seriesRef.current;
    const ownsSeries = () => seriesRef.current === series;
    if (!series) return;
    // The chart invalidates series views even for vertical scale drags, which
    // do not publish a time range change. Read once after each layout pass.
    let attached = true;
    let queued = false;
    const observer = {
      updateAllViews() {
        if (queued) return;
        queued = true;
        queueMicrotask(() => {
          queued = false;
          if (attached && ownsSeries()) refresh.current();
        });
      },
    };
    series.attachPrimitive(observer);
    observer.updateAllViews();
    return () => {
      attached = false;
      if (ownsSeries()) series.detachPrimitive(observer);
    };
  }, [generation, seriesRef]);

  return (
    <div ref={layerRef} className="chart-axis-price" data-stale={stale || undefined}
      title={title || undefined} onContextMenu={event => onContextMenu(event, displayedPrice.current)} dir="ltr">
      <Button size="sm" className={onReturn ? "chart-return-to-realtime" : undefined}
        aria-label={action || undefined} aria-busy={pending || undefined}
        disabled={!onReturn || disabled} onPointerDown={event => event.stopPropagation()}
        onClick={event => { event.stopPropagation(); onReturn?.(); }}>
        <span ref={valueRef} className="chart-axis-price-value" />
        {onReturn && (pending ? <span aria-hidden="true">…</span> : <Icon name="chevron-right" size={14} />)}
      </Button>
    </div>
  );
}
