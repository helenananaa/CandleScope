import type { DrawingDocument } from "./core/drawingDocument.js";
import type { ReorderDrawingsCommand } from "./core/drawingCommands.js";
import type { DrawingStylePatch } from "./drawingInteractionController.js";

/** null represents the chart in the UI only. No reserved drawing ID or placeholder entity. */
export type DrawingLayerId = string | null;
export type DrawingLayerPlacement = "front" | "back" | "above-chart" | "below-chart" | number;

export interface DrawingObjectApi {
  getObjectDocument(): DrawingDocument;
  subscribeObjectDocument(listener: () => void): () => void;
  selectObject(id: string): boolean;
  updateObject(id: string, patch: DrawingStylePatch): boolean;
  deleteObject(id: string): boolean;
  reorderObject(id: DrawingLayerId, placement: DrawingLayerPlacement, expected?: DrawingDocument): boolean;
  previewLayerOrder(order: ReorderDrawingsCommand | null, expected: DrawingDocument): void;
}

/** Panel rows are front to back, unlike the canonical paint order. */
export function drawingLayerRows(order: readonly string[], chartIndex: number): DrawingLayerId[] {
  const rows: DrawingLayerId[] = [...order];
  rows.splice(chartIndex, 0, null);
  return rows.reverse();
}

/** Numeric destinations are final panel row indices, including the chart. */
export function drawingLayerOrder(
  document: DrawingDocument,
  id: DrawingLayerId,
  placement: DrawingLayerPlacement,
): ReorderDrawingsCommand | null {
  const rows = drawingLayerRows(document.zOrder, document.chartIndex);
  const from = rows.indexOf(id);
  if (from < 0) return null;
  rows.splice(from, 1);
  let to: number;
  if (typeof placement === "number") to = placement;
  else if (placement === "front") to = 0;
  else if (placement === "back") to = rows.length;
  else {
    if (id === null) return null;
    to = rows.indexOf(null) + (placement === "above-chart" ? 0 : 1);
  }
  if (!Number.isSafeInteger(to) || to < 0 || to > rows.length) return null;
  if (from === to) return { type: "reorder", order: document.zOrder, chartIndex: document.chartIndex };
  rows.splice(to, 0, id);
  rows.reverse();
  return { type: "reorder", order: rows.filter(row => row !== null), chartIndex: rows.indexOf(null) };
}

export function drawingObjectOrder(document: DrawingDocument, id: string, placement: "front" | "back"): readonly string[] | null {
  return drawingLayerOrder(document, id, placement)?.order ?? null;
}
