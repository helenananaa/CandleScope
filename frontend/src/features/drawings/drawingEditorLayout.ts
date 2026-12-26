export interface EditorPoint { x: number; y: number }
export interface EditorSize { width: number; height: number }
export interface EditorRect extends EditorSize { left: number; top: number }

export function clampEditorPosition(point: EditorPoint, size: EditorSize, bounds: EditorSize, inset = 8): EditorPoint {
  const left = Math.min(inset, Math.max(0, bounds.width - size.width));
  const top = Math.min(inset, Math.max(0, bounds.height - size.height));
  return {
    x: Math.max(left, Math.min(point.x, bounds.width - size.width - inset)),
    y: Math.max(top, Math.min(point.y, bounds.height - size.height - inset)),
  };
}

/** A text palette should open away from the edited lines whenever space allows. */
export function placeEditorPopover(anchor: EditorRect, size: EditorSize, viewport: EditorSize, avoid?: EditorRect): EditorPoint {
  const below = Math.max(anchor.top + anchor.height, avoid ? avoid.top + avoid.height : 0) + 8;
  const above = Math.min(anchor.top, avoid?.top ?? anchor.top) - size.height - 8;
  const preferAbove = avoid && anchor.top < avoid.top && above >= 8;
  return clampEditorPosition({
    x: anchor.left + anchor.width - size.width,
    y: preferAbove || (below + size.height > viewport.height - 8 && above >= 8) ? above : below,
  }, size, viewport);
}
