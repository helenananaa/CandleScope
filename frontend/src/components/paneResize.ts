import { readPaneHeights, restoreAutoSizeSizing, setPaneHeights } from "../chart-adapter/paneManager.js";
import { constrainReadablePaneHeights } from "./paneReadableHeight.js";
import { resolvePaneHeightLayout } from "./singleChartPaneLayout.js";

export function manualPaneMinimum(id: string) {
  return id === "main" ? 120 : 50;
}

export interface PaneDragStart {
  heights: number[];
  index: number;
  scrollTop: number;
  overflow: number;
  height: number;
  // With other panes collapsed, keep the temporary layout's fixed budget.
  temporaryMinimums?: readonly number[];
}

// Keep the separator under the pointer. On a downward drag we can reveal
// content above it by decreasing scrollTop. On an upward drag we can discard
// overflow below it. Transfer only the remaining distance to the growing pane.
export function resizePanePair(start: PaneDragStart, ids: readonly string[], delta: number) {
  const { index, overflow, scrollTop } = start;
  const heights = [...start.heights];
  const shrinking = delta > 0 ? index + 1 : index;
  const growing = delta > 0 ? index : index + 1;
  const minimum = start.temporaryMinimums?.[shrinking] ?? manualPaneMinimum(ids[shrinking]!);
  const available = Math.max(0, heights[shrinking]! - minimum);
  const room = start.temporaryMinimums ? 0 : Math.max(0, delta > 0 ? scrollTop : overflow - scrollTop);
  // Change the container in two-pixel steps (the library's size granularity).
  // Once the viewport fits, a final odd pixel can remove the scrollbar.
  const requested = Math.min(Math.abs(delta), available);
  const distance = requested < room && requested < available ? 2 * Math.floor(requested / 2) : requested;
  let absorbed = 2 * Math.floor(Math.min(room, distance) / 2);
  if (room === overflow && distance >= room && (start.height % 2 || distance >= room + 1)) {
    absorbed = room;
  }
  heights[shrinking] = heights[shrinking]! - distance;
  // Lightweight Charts rounds the chart (but not each pane) down to even
  // CSS pixels. Keep that rounding in the pair, away from unrelated panes.
  const height = start.height - absorbed;
  const released = 2 * (Math.floor(start.height / 2) - Math.floor(height / 2));
  heights[growing] = heights[growing]! + distance - released;
  return {
    heights,
    height,
    scrollTop: scrollTop - (delta > 0 ? absorbed : 0),
  };
}

interface ResizeOptions {
  wrapper: HTMLElement;
  chart: NonNullable<Parameters<typeof readPaneHeights>[0]>;
  ids: readonly string[];
  defaultMinimums: number[];
  defaultHeight: number;
  controlled: boolean;
  commit: (heights: number[], minHeight: number | null) => void;
}

export function installPaneResize({ wrapper, chart, ids, defaultMinimums, defaultHeight, controlled, commit }: ResizeOptions) {
  const viewport = wrapper.parentElement!;
  let drag: (PaneDragStart & {
    handle: HTMLElement;
    pointerId: number;
    startY: number;
    minHeight: string;
    delta: number;
    fixedSize: boolean;
    current: ReturnType<typeof resizePanePair>;
  }) | null = null;

  const handleFor = (event: Event) => event.target instanceof HTMLElement
    && event.target.matches(".chart-pane-separator") ? event.target : null;

  const begin = (event: PointerEvent) => {
    const handle = handleFor(event);
    if (!handle || drag || event.button !== 0) return;
    const heights = readPaneHeights(chart);
    const index = Number(handle.dataset.index);
    if (heights.length !== ids.length || !Number.isInteger(index) || index < 0 || index + 1 >= ids.length) return;
    event.preventDefault();
    // Synthetic events in the browser integration suite have no active pointer.
    if (event.isTrusted) handle.setPointerCapture(event.pointerId);
    const height = wrapper.clientHeight;
    const scrollTop = viewport.scrollTop;
    drag = {
      handle, pointerId: event.pointerId, startY: event.clientY, delta: 0, heights, index,
      minHeight: wrapper.style.minHeight, height, scrollTop,
      fixedSize: false, current: { heights, height, scrollTop },
      overflow: Math.max(0, height - viewport.clientHeight),
      ...(controlled ? { temporaryMinimums: defaultMinimums } : {}),
    };
  };
  const move = (event: PointerEvent) => {
    if (!drag || drag.pointerId !== event.pointerId) return;
    const delta = Math.round(event.clientY - drag.startY);
    if (delta === drag.delta) return;
    drag.delta = delta;
    const next = resizePanePair(drag, ids, delta);
    const previous = drag.current;
    if (next.height === previous.height && next.heights.every((h, i) => h === previous.heights[i])) return;
    if (next.height !== previous.height) {
      // Don't let the chart paint the new weights at the old size while
      // waiting for its ResizeObserver. Return ownership on every exit.
      if (!drag.fixedSize) {
        chart.applyOptions({ autoSize: false });
        drag.fixedSize = true;
      }
      wrapper.style.minHeight = Math.min(parseFloat(drag.minHeight), next.height) + "px";
      viewport.scrollTop = next.scrollTop;
      chart.resize(wrapper.clientWidth, next.height);
    }
    setPaneHeights(chart, next.heights);
    drag.current = next;
  };
  const cancel = (event?: PointerEvent) => {
    if (!drag || (event && event.pointerId !== drag.pointerId)) return;
    const start = drag;
    drag = null;
    wrapper.style.minHeight = start.minHeight;
    viewport.scrollTop = start.scrollTop;
    if (start.fixedSize) {
      try { chart.resize(wrapper.clientWidth, start.height); }
      finally { restoreAutoSizeSizing(chart); }
    }
    if (start.delta !== 0) setPaneHeights(chart, start.heights);
    if (start.handle.hasPointerCapture(start.pointerId)) start.handle.releasePointerCapture(start.pointerId);
  };
  const finish = (event: PointerEvent) => {
    if (!drag || event.pointerId !== drag.pointerId) return;
    move(event);
    const start = drag;
    const next = start.current;
    if (next.heights.every((h, i) => h === start.heights[i])) {
      cancel();
      return;
    }
    drag = null;
    // The chart library applies stretch factors on its next paint. Persist
    // the requested geometry, never the previous frame read on pointerup.
    if (start.fixedSize) restoreAutoSizeSizing(chart);
    commit(next.heights, Math.min(parseFloat(start.minHeight), next.height));
  };
  const reset = (event: MouseEvent) => {
    if (!handleFor(event) || drag || controlled) return;
    const heights = readPaneHeights(chart);
    if (heights.length !== ids.length) return;
    const height = Math.max(defaultHeight, viewport.clientHeight);
    const weights = resolvePaneHeightLayout(null, ids.length - 1, height, ids.indexOf("main"));
    if (!weights) return;
    const budget = heights.reduce((a, b) => a + b, 0)
      + 2 * (Math.floor(height / 2) - Math.floor(wrapper.clientHeight / 2));
    const total = weights.reduce((a, b) => a + b, 0);
    const scaled = weights.map(weight => weight * budget / total);
    const next = constrainReadablePaneHeights(scaled, defaultMinimums) ?? scaled;
    wrapper.style.minHeight = defaultHeight + "px";
    setPaneHeights(chart, next);
    commit(next, null);
  };

  wrapper.addEventListener("pointerdown", begin);
  wrapper.addEventListener("pointermove", move);
  wrapper.addEventListener("pointerup", finish);
  wrapper.addEventListener("pointercancel", cancel);
  wrapper.addEventListener("lostpointercapture", cancel);
  wrapper.addEventListener("dblclick", reset);
  window.addEventListener("blur", cancelOnBlur);
  function cancelOnBlur() { cancel(); }
  return {
    active: () => drag !== null,
    dispose() {
      wrapper.removeEventListener("pointerdown", begin);
      wrapper.removeEventListener("pointermove", move);
      wrapper.removeEventListener("pointerup", finish);
      wrapper.removeEventListener("pointercancel", cancel);
      wrapper.removeEventListener("lostpointercapture", cancel);
      wrapper.removeEventListener("dblclick", reset);
      window.removeEventListener("blur", cancelOnBlur);
      cancel();
    },
  };
}
