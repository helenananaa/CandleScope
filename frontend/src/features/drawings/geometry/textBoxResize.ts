import type { DrawingDragDescriptor } from "../drawingDragResizeController.js";
import type { ScreenPoint } from "../drawingTypes.js";

/** Project the pointer onto the text diagonal, keeping the fixed padding out
 * of the scale. A small vertical wobble on a long sentence has little weight.
 * Always derive width from the rounded font size to avoid wrap drift. */
export function scaledTextSize(
  drag: Extract<DrawingDragDescriptor, { type: "text-handle" }>,
  pos: ScreenPoint,
  padding: number,
) {
  const { handle, origBox, origFontSize, origWidthPx, startMouse } = drag;
  const horizontal = handle === "t" || handle === "b" ? 0
    : (handle === "tl" || handle === "bl" ? -1 : 1);
  const vertical = handle === "tl" || handle === "tr" || handle === "t" ? -1 : 1;
  const inset = padding * 2;
  const w = horizontal * Math.max(1, origBox.width - inset);
  const h = vertical * Math.max(1, origBox.height - inset);
  const delta = ((pos.x - startMouse.x) * w + (pos.y - startMouse.y) * h) / (w * w + h * h);
  const fontSize = Math.max(8, Math.min(200, Math.round(origFontSize * (1 + delta))));
  const widthPx = origWidthPx === null ? null
    : Math.max(20, (origWidthPx - inset) * (fontSize / origFontSize) + inset);
  return { fontSize, widthPx };
}
