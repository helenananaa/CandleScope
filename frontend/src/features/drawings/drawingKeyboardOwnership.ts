// Panes share one chart container, and each window has its own keyboard owner.
const lastPressedChart = new WeakMap<Document, HTMLElement>();

export function trackDrawingKeyboardPress(container: HTMLElement, surface: HTMLElement): () => void {
  const document = container.ownerDocument;
  const claim = (event: PointerEvent) => {
    if (event.button === 0) lastPressedChart.set(document, container);
  };
  surface.addEventListener("pointerdown", claim, true);
  return () => {
    surface.removeEventListener("pointerdown", claim, true);
    if (lastPressedChart.get(document) === container) lastPressedChart.delete(document);
  };
}

export function ownsDrawingKeyboard(container: HTMLElement): boolean {
  const owner = lastPressedChart.get(container.ownerDocument);
  return owner === undefined || owner === container;
}
