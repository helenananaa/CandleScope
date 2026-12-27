import { useLayoutEffect, useRef, useState, type KeyboardEvent, type PointerEvent as ReactPointerEvent } from "react";
import type { DrawingDocument } from "./core/drawingDocument.js";
import { drawingLayerOrder, drawingLayerRows, type DrawingLayerId, type DrawingObjectApi } from "./drawingObjectApi.js";

interface Preview {
  id: DrawingLayerId;
  rows: DrawingLayerId[];
}

/** The panel previews a permutation locally. A drop is one history entry, even across many rows. */
export function useDrawingLayerOrder(
  document: DrawingDocument,
  api: DrawingObjectApi,
  disabled: boolean,
  reportFailure: (failed: boolean) => void,
) {
  const [preview, setPreview] = useState<Preview | null>(null);
  const cancelRef = useRef<(() => void) | null>(null);
  const original = drawingLayerRows(document.zOrder, document.chartIndex);
  useLayoutEffect(() => () => cancelRef.current?.(), [document, disabled]);

  function start(event: ReactPointerEvent<HTMLElement>, id: DrawingLayerId) {
    if (disabled || !event.isPrimary || event.button !== 0 || cancelRef.current) return;
    const list = event.currentTarget.closest("ul");
    const viewport = list?.closest<HTMLElement>(".drawing-object-content");
    if (!list || !viewport) return;
    const { pointerId, clientY } = event;
    const from = original.indexOf(id);
    const top = list.getBoundingClientRect().top;
    // Keep the original slot geometry, so moving a taller row past a short
    // one cannot cause a feedback loop under a stationary pointer.
    const centers = Array.from(list.children, item => {
      const rect = item.getBoundingClientRect();
      return rect.top - top + rect.height / 2;
    });
    if (from < 0 || centers.length !== original.length) return;
    let to = from;
    let y = clientY;
    let active = false;
    let frame = 0;
    const listeners = new AbortController();

    function previewAtPointer() {
      if (!list || !viewport || !active) return;
      const bounds = viewport.getBoundingClientRect();
      const delta = y < bounds.top + 22 ? -7 : y > bounds.bottom - 22 ? 7 : 0;
      if (delta && !frame) {
        const before = viewport.scrollTop;
        viewport.scrollTop += delta;
        if (before !== viewport.scrollTop) frame = requestAnimationFrame(() => {
          frame = 0;
          previewAtPointer();
        });
      }
      const offset = y - list.getBoundingClientRect().top;
      const slot = centers.findIndex((center, i) => offset < (center + (centers[i + 1] ?? Infinity)) / 2);
      if (slot === to || slot < 0) return;
      const order = drawingLayerOrder(document, id, slot);
      if (!order) return;
      to = slot;
      setPreview({ id, rows: drawingLayerRows(order.order, order.chartIndex!) });
      api.previewLayerOrder(to === from ? null : order, document);
    }

    function finish(commit: boolean) {
      if (listeners.signal.aborted) return;
      listeners.abort();
      cancelRef.current = null;
      cancelAnimationFrame(frame);
      if (list?.hasPointerCapture(pointerId)) list.releasePointerCapture(pointerId);
      if (!active) return;
      active = false;
      setPreview(null);
      api.previewLayerOrder(null, document);
      if (commit && to !== from) reportFailure(!api.reorderObject(id, to, document));
    }

    const cancel = () => finish(false);
    const options = { capture: true, signal: listeners.signal };
    cancelRef.current = cancel;
    window.addEventListener("pointermove", e => {
      if (e.pointerId !== pointerId) return;
      if (!active) {
        if (Math.abs(e.clientY - clientY) < 4) return;
        active = true;
        // Capture on the stationary list, not a row that React may move.
        list.setPointerCapture(pointerId);
        setPreview({ id, rows: original });
      }
      e.preventDefault();
      y = e.clientY;
      previewAtPointer();
    }, options);
    window.addEventListener("pointerup", e => {
      if (e.pointerId !== pointerId) return;
      const rect = list.getBoundingClientRect();
      finish(e.clientX >= rect.left && e.clientX <= rect.right
        && e.clientY >= rect.top - 16 && e.clientY <= rect.bottom + 16);
    }, options);
    window.addEventListener("pointercancel", e => { if (e.pointerId === pointerId) cancel(); }, options);
    list.addEventListener("lostpointercapture", e => {
      if (e.target === list && e.pointerId === pointerId) cancel();
    }, options);
    // Only a window deactivation cancels. Capturing blur here would also
    // cancel the first drag when the dialog's search field loses focus.
    window.addEventListener("blur", cancel, { signal: listeners.signal });
    window.addEventListener("keydown", e => {
      if (e.key !== "Escape") return;
      e.preventDefault();
      e.stopPropagation();
      cancel();
    }, options);
  }

  function moveByKey(event: KeyboardEvent<HTMLButtonElement>, id: DrawingLayerId) {
    if (disabled || cancelRef.current || (event.key !== "ArrowUp" && event.key !== "ArrowDown")) return;
    event.preventDefault();
    const next = original.indexOf(id) + (event.key === "ArrowUp" ? -1 : 1);
    if (next < 0 || next >= original.length) return;
    const handle = event.currentTarget;
    reportFailure(!api.reorderObject(id, next, document));
    requestAnimationFrame(() => {
      if (!handle.isConnected) return;
      handle.focus({ preventScroll: true });
      handle.scrollIntoView({ block: "nearest" });
    });
  }

  return { rows: preview?.rows ?? original, dragging: preview?.id, start, moveByKey };
}
