// Panes share one chart container, and each window has its own keyboard owner.
const lastUsedChart = new WeakMap<Document, HTMLElement>();

export function drawingHistoryDirection(
  event: Pick<KeyboardEvent, "defaultPrevented" | "ctrlKey" | "metaKey" | "altKey" | "shiftKey" | "key" | "target">,
): "undo" | "redo" | null {
  if (event.defaultPrevented || event.altKey || !(event.ctrlKey || event.metaKey)) return null;
  if (event.target instanceof HTMLElement && event.target.closest('input, textarea, select, [contenteditable="true"]')) return null;
  const key = event.key.toLowerCase();
  return key === "z" ? (event.shiftKey ? "redo" : "undo") : key === "y" ? "redo" : null;
}

export function trackDrawingKeyboardOwner(container: HTMLElement, surface: HTMLElement): () => void {
  const document = container.ownerDocument;
  const claim = () => { lastUsedChart.set(document, container); };
  const press = (event: PointerEvent) => { if (event.button === 0) claim(); };
  surface.addEventListener("pointerdown", press, true);
  // Arrow keys move the focus between charts.
  surface.addEventListener("focusin", claim);
  return () => {
    surface.removeEventListener("pointerdown", press, true);
    surface.removeEventListener("focusin", claim);
    if (lastUsedChart.get(document) === container) lastUsedChart.delete(document);
  };
}

export function ownsDrawingKeyboard(container: HTMLElement): boolean {
  const owner = lastUsedChart.get(container.ownerDocument);
  return owner === undefined || owner === container;
}
