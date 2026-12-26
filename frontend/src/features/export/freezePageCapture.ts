import { t } from "../../i18n/index.js";

/** Copy the page synchronously, before live data can replace any source pixels. */
export function freezePageCapture(
  source: HTMLElement,
  include: (element: HTMLElement) => boolean,
  styles: "inline" | "stylesheet" = "inline",
): HTMLElement {
  const copy = (node: Node): Node | null => {
    if (!(node instanceof Element)) return node.cloneNode(false);
    if (!include(node as HTMLElement)) return null;
    const clone = node.cloneNode(false) as HTMLElement;
    if (styles === "inline") {
      const style = window.getComputedStyle(node);
      for (const property of Array.from(style)) {
        clone.style.setProperty(property, style.getPropertyValue(property));
      }
    }
    // Cloning a canvas leaves its bitmap blank. Fix the pixels before the
    // drawing lease is released and the next frame can repaint the chart.
    if (node instanceof HTMLCanvasElement) {
      const canvas = clone as HTMLCanvasElement;
      const context = canvas.getContext("2d");
      if (!context) throw new Error(t("export.fallbackCanvasFailed"));
      if (node.width && node.height) context.drawImage(node, 0, 0);
    }
    if (node instanceof HTMLInputElement) {
      (clone as HTMLInputElement).value = node.value;
      (clone as HTMLInputElement).checked = node.checked;
      if (styles === "stylesheet") {
        clone.setAttribute("value", node.value);
        clone.toggleAttribute("checked", node.checked);
      }
    }
    if (node instanceof HTMLTextAreaElement) {
      clone.textContent = node.value;
      return clone;
    }
    for (const child of Array.from(node.childNodes)) {
      const childCopy = copy(child);
      if (childCopy) clone.appendChild(childCopy);
    }
    if (node instanceof HTMLSelectElement) {
      const select = clone as HTMLSelectElement;
      select.value = node.value;
      if (styles === "stylesheet") {
        for (const [index, option] of Array.from(select.options).entries()) {
          option.toggleAttribute("selected", node.options[index]?.selected ?? false);
        }
      }
    }
    // Serialized HTML has no scroll position. Preserve the visible portion of
    // virtualized lists, including the sell side of the order book.
    if (styles === "stylesheet" && (node.scrollTop || node.scrollLeft)) {
      for (const child of Array.from(clone.children)) {
        if (child instanceof HTMLElement) child.style.translate = `${-node.scrollLeft}px ${-node.scrollTop}px`;
      }
    }
    return clone;
  };
  return copy(source) as HTMLElement;
}
