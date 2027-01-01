import { useCallback, useLayoutEffect, useRef, useState, type UIEvent } from "react";
import { CHART_STRATEGY_TRADE_ROW_HEIGHT, TRADE_DETAIL_ROWS, tradeReviewWindow } from "./chartStrategyResultModel.js";

export function useTradeViewport(count: number, expanded = -1, headerHeight = 0) {
  const viewportRef = useRef<HTMLDivElement | null>(null);
  const [scrollTop, setScrollTop] = useState(0);
  const [viewportHeight, setViewportHeight] = useState(224);
  const available = viewportHeight - headerHeight;
  const detailRows = available < CHART_STRATEGY_TRADE_ROW_HEIGHT * (TRADE_DETAIL_ROWS + 1) ? 2 : TRADE_DETAIL_ROWS;

  // Opening a hidden tab or resizing the dock need not produce a scroll event.
  useLayoutEffect(() => {
    const viewport = viewportRef.current;
    if (!viewport) return;
    const measure = () => {
      if (!viewport.clientHeight) return;
      setViewportHeight(viewport.clientHeight);
      setScrollTop(viewport.scrollTop);
    };
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(viewport);
    return () => observer.disconnect();
  }, [count, expanded]);

  const revealTrade = useCallback((index: number) => {
    const viewport = viewportRef.current;
    if (!viewport) return;
    const top = (index + (expanded >= 0 && index > expanded ? detailRows : 0)) * CHART_STRATEGY_TRADE_ROW_HEIGHT;
    const height = viewport.clientHeight - headerHeight;
    const bottom = top + CHART_STRATEGY_TRADE_ROW_HEIGHT * (expanded === index ? 1 + detailRows : 1);
    if (top < viewport.scrollTop || bottom - top > height) viewport.scrollTop = top;
    else if (bottom > viewport.scrollTop + height) viewport.scrollTop = bottom - height;
    setScrollTop(viewport.scrollTop);
  }, [expanded, headerHeight, detailRows]);

  return {
    viewportRef,
    detailRows,
    revealTrade,
    onScroll: (event: UIEvent<HTMLDivElement>) => setScrollTop(event.currentTarget.scrollTop),
    window: tradeReviewWindow(count, scrollTop, available, expanded, detailRows),
  };
}
