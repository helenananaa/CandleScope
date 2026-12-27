import type { PrimitiveCanvasTarget, PrimitivePaneRenderer } from "../drawingTypes.js";
import type { ReorderDrawingsCommand } from "../core/drawingCommands.js";
import {
  accumulateDrawingPerfFrameWork,
} from "../performance/drawingPerfCounters.js";
import type {
  DrawingDisplayEntity,
  DrawingFreehandRasterBitmap,
  DrawingFreehandRasterLayer,
  DrawingScreenDisplayList,
} from "./drawingDisplayList.js";
import { drawAngleSceneEntity } from "./drawingSceneAnglePainter.js";
import { drawRangeSceneEntity } from "./drawingSceneRangePainter.js";
import { drawPathSceneEntity } from "./drawingScenePathPainter.js";
import { drawChannelSceneEntity } from "./drawingSceneChannelPainter.js";
import { drawCalculatedSceneEntity } from "./drawingSceneCalculatedPainter.js";
import { arrowHeadScreenGeometry } from "../geometry/drawingToolGeometry.js";
import { drawFibonacciSceneEntity } from "./drawingSceneFibonacciPainter.js";
import { drawTextSceneEntity } from "./drawingSceneTextPainter.js";
import { drawPositionSceneEntity } from "./drawingScenePositionPainter.js";

function drawingPerfNow(): number {
  return typeof performance !== "undefined" && typeof performance.now === "function"
    ? performance.now()
    : Date.now();
}

function finitePoint(
  points: Readonly<Float64Array>,
  pointIndex: number,
): boolean {
  return Number.isFinite(points[pointIndex * 2])
    && Number.isFinite(points[pointIndex * 2 + 1]);
}

function drawLine(
  context: CanvasRenderingContext2D,
  entity: DrawingDisplayEntity,
  list: DrawingScreenDisplayList,
  horizontalPixelRatio: number,
  verticalPixelRatio: number,
): void {
  const spec = entity.renderSpec;
  if (!spec || spec.op !== "line") return;
  const anchorAIndex = entity.pointOffset + spec.anchorPointOffset;
  const anchorBIndex = anchorAIndex + 1;
  if (!finitePoint(list.points, anchorAIndex) || !finitePoint(list.points, anchorBIndex)) return;
  const ax = Number(list.points[anchorAIndex * 2]) * horizontalPixelRatio;
  const ay = Number(list.points[anchorAIndex * 2 + 1]) * verticalPixelRatio;
  const bx = Number(list.points[anchorBIndex * 2]) * horizontalPixelRatio;
  const by = Number(list.points[anchorBIndex * 2 + 1]) * verticalPixelRatio;
  const minimumRatio = Math.min(horizontalPixelRatio, verticalPixelRatio);
  const scaledWidth = spec.lineWidthCssPx * minimumRatio;
  let x1 = ax;
  let y1 = ay;
  let x2 = bx;
  let y2 = by;
  const unbounded = spec.lineType !== "line-segment";
  if (unbounded) {
    const mainIndex = (entity.pointOffset + spec.mainPointOffset) * 2;
    x1 = list.points[mainIndex]! * horizontalPixelRatio;
    y1 = list.points[mainIndex + 1]! * verticalPixelRatio;
    x2 = list.points[mainIndex + 2]! * horizontalPixelRatio;
    y2 = list.points[mainIndex + 3]! * verticalPixelRatio;
  }

  // Geometry is computed in CSS px so the head keeps its size at any DPR.
  const arrowHead = spec.arrowEnd
    ? arrowHeadScreenGeometry(
        { x: ax / horizontalPixelRatio, y: ay / verticalPixelRatio },
        { x: bx / horizontalPixelRatio, y: by / verticalPixelRatio },
        spec.lineWidthCssPx,
      )
    : null;
  if (arrowHead) {
    x2 = arrowHead.shaftEnd.x * horizontalPixelRatio;
    y2 = arrowHead.shaftEnd.y * verticalPixelRatio;
  }

  context.save();
  context.lineCap = unbounded ? "butt" : "round";
  context.lineJoin = "round";
  context.lineWidth = scaledWidth;
  context.strokeStyle = spec.strokeColor;
  context.beginPath();
  context.moveTo(x1, y1);
  context.lineTo(x2, y2);
  context.stroke();

  if (arrowHead) {
    context.fillStyle = spec.strokeColor;
    context.beginPath();
    context.moveTo(arrowHead.tip.x * horizontalPixelRatio, arrowHead.tip.y * verticalPixelRatio);
    context.lineTo(arrowHead.left.x * horizontalPixelRatio, arrowHead.left.y * verticalPixelRatio);
    context.lineTo(arrowHead.right.x * horizontalPixelRatio, arrowHead.right.y * verticalPixelRatio);
    context.closePath();
    context.fill();
  }

  if (spec.drawEndpointDots && !spec.arrowEnd && !spec.selected) {
    const dotRadius = Math.max(scaledWidth, 3 * minimumRatio);
    context.fillStyle = spec.strokeColor;
    context.globalAlpha = 0.5;
    context.beginPath();
    context.arc(ax, ay, dotRadius, 0, Math.PI * 2);
    context.fill();
    context.beginPath();
    context.arc(bx, by, dotRadius, 0, Math.PI * 2);
    context.fill();
    context.globalAlpha = 1;
  }

  if (spec.selected) {
    const handleRadius = 6 * minimumRatio;
    context.fillStyle = "#ffffff";
    context.strokeStyle = spec.strokeColor;
    context.lineWidth = 2 * minimumRatio;
    context.shadowColor = "rgba(0,0,0,0.3)";
    context.shadowBlur = 4 * minimumRatio;
    context.beginPath();
    context.arc(ax, ay, handleRadius, 0, Math.PI * 2);
    context.fill();
    context.stroke();
    context.beginPath();
    context.arc(bx, by, handleRadius, 0, Math.PI * 2);
    context.fill();
    context.stroke();
    context.shadowBlur = 0;
    context.strokeStyle = spec.selectionHighlightColor;
    context.lineWidth = Math.max(scaledWidth + 12 * minimumRatio, 16 * minimumRatio);
    context.beginPath();
    context.moveTo(ax, ay);
    context.lineTo(bx, by);
    context.stroke();
  }
  context.restore();
}

function appendAxisSegments(
  context: CanvasRenderingContext2D,
  entity: DrawingDisplayEntity,
  list: DrawingScreenDisplayList,
  segmentCount: number,
  horizontalPixelRatio: number,
  verticalPixelRatio: number,
): void {
  const spec = entity.renderSpec;
  if (!spec || spec.op !== "axis-line") return;
  for (let segmentIndex = 0; segmentIndex < segmentCount; segmentIndex += 1) {
    const firstIndex = entity.pointOffset + spec.segmentPointOffset + segmentIndex * 2;
    const secondIndex = firstIndex + 1;
    if (!finitePoint(list.points, firstIndex) || !finitePoint(list.points, secondIndex)) continue;
    context.moveTo(
      Number(list.points[firstIndex * 2]) * horizontalPixelRatio,
      Number(list.points[firstIndex * 2 + 1]) * verticalPixelRatio,
    );
    context.lineTo(
      Number(list.points[secondIndex * 2]) * horizontalPixelRatio,
      Number(list.points[secondIndex * 2 + 1]) * verticalPixelRatio,
    );
  }
}

function drawAxisLine(
  context: CanvasRenderingContext2D,
  entity: DrawingDisplayEntity,
  list: DrawingScreenDisplayList,
  horizontalPixelRatio: number,
  verticalPixelRatio: number,
): void {
  const spec = entity.renderSpec;
  if (!spec || spec.op !== "axis-line") return;
  const minimumRatio = Math.min(horizontalPixelRatio, verticalPixelRatio);
  const scaledWidth = spec.lineWidthCssPx * minimumRatio;
  context.save();
  context.lineCap = "round";
  context.lineJoin = "round";
  if (spec.selected) {
    context.strokeStyle = spec.selectionHighlightColor;
    context.lineWidth = Math.max(scaledWidth + 10 * minimumRatio, 12 * minimumRatio);
    context.beginPath();
    appendAxisSegments(
      context,
      entity,
      list,
      spec.segmentCount,
      horizontalPixelRatio,
      verticalPixelRatio,
    );
    context.stroke();
  }
  context.strokeStyle = spec.strokeColor;
  context.lineWidth = scaledWidth;
  context.beginPath();
  appendAxisSegments(
    context,
    entity,
    list,
    spec.segmentCount,
    horizontalPixelRatio,
    verticalPixelRatio,
  );
  context.stroke();

  if (spec.selected && spec.anchorPointOffset !== null) {
    const anchorIndex = entity.pointOffset + spec.anchorPointOffset;
    if (finitePoint(list.points, anchorIndex)) {
      const x = Number(list.points[anchorIndex * 2]) * horizontalPixelRatio;
      const y = Number(list.points[anchorIndex * 2 + 1]) * verticalPixelRatio;
      context.fillStyle = "#ffffff";
      context.strokeStyle = spec.strokeColor;
      context.lineWidth = 2 * minimumRatio;
      context.shadowColor = "rgba(0,0,0,0.3)";
      context.shadowBlur = 4 * minimumRatio;
      context.beginPath();
      context.arc(x, y, 6 * minimumRatio, 0, Math.PI * 2);
      context.fill();
      context.stroke();
      context.shadowBlur = 0;
    }
  }
  context.restore();
}

function beginShapePath(
  context: CanvasRenderingContext2D,
  shapeType: "rectangle" | "ellipse",
  left: number,
  top: number,
  width: number,
  height: number,
): void {
  context.beginPath();
  if (shapeType === "ellipse") {
    context.ellipse(
      left + width / 2,
      top + height / 2,
      Math.abs(width / 2),
      Math.abs(height / 2),
      0,
      0,
      Math.PI * 2,
    );
  } else {
    context.rect(left, top, width, height);
  }
}

function drawShapeHandle(
  context: CanvasRenderingContext2D,
  x: number,
  y: number,
  size: number,
): void {
  context.beginPath();
  context.rect(x - size / 2, y - size / 2, size, size);
  context.fill();
  context.stroke();
}

function drawShape(
  context: CanvasRenderingContext2D,
  entity: DrawingDisplayEntity,
  list: DrawingScreenDisplayList,
  horizontalPixelRatio: number,
  verticalPixelRatio: number,
  emptyDashScratch: number[],
  dashedScratch: number[],
  dottedScratch: number[],
): void {
  const spec = entity.renderSpec;
  if (!spec || spec.op !== "shape") return;
  const firstIndex = entity.pointOffset + spec.boxPointOffset;
  const secondIndex = firstIndex + 1;
  if (!finitePoint(list.points, firstIndex) || !finitePoint(list.points, secondIndex)) return;
  const firstX = Number(list.points[firstIndex * 2]) * horizontalPixelRatio;
  const firstY = Number(list.points[firstIndex * 2 + 1]) * verticalPixelRatio;
  const secondX = Number(list.points[secondIndex * 2]) * horizontalPixelRatio;
  const secondY = Number(list.points[secondIndex * 2 + 1]) * verticalPixelRatio;
  const left = Math.min(firstX, secondX);
  const top = Math.min(firstY, secondY);
  const width = Math.abs(secondX - firstX);
  const height = Math.abs(secondY - firstY);
  if (width < 0.5 || height < 0.5) return;
  const minimumRatio = Math.min(horizontalPixelRatio, verticalPixelRatio);
  // An extended zone paints to the pane edge; handles stay on its anchors.
  const extensionIndex = spec.extensionPointOffset === null
    ? null
    : entity.pointOffset + spec.extensionPointOffset + 1;
  const paintedRight = extensionIndex !== null && finitePoint(list.points, extensionIndex)
    ? Math.max(left + width, Number(list.points[extensionIndex * 2]) * horizontalPixelRatio)
    : left + width;
  const paintedWidth = paintedRight - left;

  context.save();
  context.lineCap = "round";
  context.lineJoin = "round";
  if (spec.fillPaintColor !== null) {
    context.fillStyle = spec.fillPaintColor;
    beginShapePath(context, spec.shapeType, left, top, paintedWidth, height);
    context.fill();
  }
  context.lineWidth = spec.lineWidthCssPx * minimumRatio;
  context.strokeStyle = spec.strokeColor;
  if (spec.lineStyle === "dashed") context.setLineDash(dashedScratch);
  else if (spec.lineStyle === "dotted") context.setLineDash(dottedScratch);
  if (paintedWidth > width) {
    // The open right side signals that the zone continues past the pane.
    context.beginPath();
    context.moveTo(paintedRight, top);
    context.lineTo(left, top);
    context.lineTo(left, top + height);
    context.lineTo(paintedRight, top + height);
  } else {
    beginShapePath(context, spec.shapeType, left, top, width, height);
  }
  context.stroke();
  context.setLineDash(emptyDashScratch);
  if (spec.midline) {
    const middleY = top + height / 2;
    context.save();
    context.globalAlpha = 0.75;
    context.lineWidth = Math.max(1, (spec.lineWidthCssPx / 2)) * minimumRatio;
    context.setLineDash(dashedScratch);
    context.beginPath();
    context.moveTo(left, middleY);
    context.lineTo(paintedRight, middleY);
    context.stroke();
    context.restore();
  }
  if (spec.label || spec.topPriceText || spec.bottomPriceText) {
    const fontPx = 11 * minimumRatio;
    const inset = 4 * minimumRatio;
    context.font = `${fontPx}px sans-serif`;
    context.fillStyle = spec.strokeColor;
    if (spec.label) {
      context.textAlign = "left";
      context.textBaseline = "top";
      context.fillText(spec.label, left + inset * 1.5, top + inset, Math.max(0, paintedWidth - inset * 3));
    }
    context.textAlign = "right";
    if (spec.topPriceText) {
      context.textBaseline = "bottom";
      context.fillText(spec.topPriceText, paintedRight - inset, top - inset / 2);
    }
    if (spec.bottomPriceText) {
      context.textBaseline = "top";
      context.fillText(spec.bottomPriceText, paintedRight - inset, top + height + inset / 2);
    }
  }

  if (spec.selected) {
    const middleX = left + width / 2;
    const middleY = top + height / 2;
    const handleSize = 7 * minimumRatio;
    context.fillStyle = "#ffffff";
    context.strokeStyle = "#3b82f6";
    context.lineWidth = 1.25 * minimumRatio;
    context.shadowColor = "rgba(0,0,0,0.3)";
    context.shadowBlur = 4 * minimumRatio;
    drawShapeHandle(context, left, top, handleSize);
    drawShapeHandle(context, middleX, top, handleSize);
    drawShapeHandle(context, left + width, top, handleSize);
    drawShapeHandle(context, left + width, middleY, handleSize);
    drawShapeHandle(context, left + width, top + height, handleSize);
    drawShapeHandle(context, middleX, top + height, handleSize);
    drawShapeHandle(context, left, top + height, handleSize);
    drawShapeHandle(context, left, middleY, handleSize);
    context.shadowBlur = 0;
  }
  context.restore();
}

function traceFreehandRun(
  context: CanvasRenderingContext2D,
  points: Readonly<Float64Array>,
  startPointIndex: number,
  endPointIndex: number,
  horizontalPixelRatio: number,
  verticalPixelRatio: number,
  linearPath: boolean,
): boolean {
  const length = endPointIndex - startPointIndex;
  if (length < 2 || !finitePoint(points, startPointIndex)) return false;
  context.moveTo(
    Number(points[startPointIndex * 2]) * horizontalPixelRatio,
    Number(points[startPointIndex * 2 + 1]) * verticalPixelRatio,
  );
  if (length === 2 || linearPath) {
    for (let pointIndex = startPointIndex + 1; pointIndex < endPointIndex; pointIndex += 1) {
      if (!finitePoint(points, pointIndex)) return false;
      context.lineTo(
        Number(points[pointIndex * 2]) * horizontalPixelRatio,
        Number(points[pointIndex * 2 + 1]) * verticalPixelRatio,
      );
    }
    return true;
  }
  for (let pointIndex = startPointIndex + 1; pointIndex < endPointIndex - 1; pointIndex += 1) {
    if (!finitePoint(points, pointIndex) || !finitePoint(points, pointIndex + 1)) return false;
    const x = Number(points[pointIndex * 2]) * horizontalPixelRatio;
    const y = Number(points[pointIndex * 2 + 1]) * verticalPixelRatio;
    const nextX = Number(points[(pointIndex + 1) * 2]) * horizontalPixelRatio;
    const nextY = Number(points[(pointIndex + 1) * 2 + 1]) * verticalPixelRatio;
    context.quadraticCurveTo(x, y, (x + nextX) / 2, (y + nextY) / 2);
  }
  const penultimate = endPointIndex - 2;
  const last = endPointIndex - 1;
  if (!finitePoint(points, penultimate) || !finitePoint(points, last)) return false;
  context.quadraticCurveTo(
    Number(points[penultimate * 2]) * horizontalPixelRatio,
    Number(points[penultimate * 2 + 1]) * verticalPixelRatio,
    Number(points[last * 2]) * horizontalPixelRatio,
    Number(points[last * 2 + 1]) * verticalPixelRatio,
  );
  return true;
}

function drawFreehand(
  context: CanvasRenderingContext2D,
  entity: DrawingDisplayEntity,
  list: DrawingScreenDisplayList,
  horizontalPixelRatio: number,
  verticalPixelRatio: number,
): void {
  const spec = entity.renderSpec;
  if (!spec || spec.op !== "freehand") return;
  const squareBrush = spec.brushShape === "square";
  const linearPath = squareBrush || spec.pathInterpolation === "linear";
  const endPointIndex = entity.pointOffset + entity.pointCount;
  context.save();
  context.lineCap = squareBrush ? "square" : "round";
  context.lineJoin = squareBrush ? "bevel" : "round";
  context.lineWidth = spec.lineWidthCssPx * Math.min(horizontalPixelRatio, verticalPixelRatio);
  context.globalCompositeOperation = spec.selected ? "source-over" : spec.compositeOperation;
  context.strokeStyle = spec.selected ? spec.selectionHighlightColor : spec.strokeColor;
  context.globalAlpha = spec.selected ? 0.6 : spec.opacity;
  context.beginPath();
  let traced = false;
  let runStart = -1;
  for (let pointIndex = entity.pointOffset; pointIndex <= endPointIndex; pointIndex += 1) {
    const finite = pointIndex < endPointIndex && finitePoint(list.points, pointIndex);
    if (finite && runStart < 0) runStart = pointIndex;
    if (finite || runStart < 0) continue;
    traced = traceFreehandRun(
      context,
      list.points,
      runStart,
      pointIndex,
      horizontalPixelRatio,
      verticalPixelRatio,
      linearPath,
    ) || traced;
    runStart = -1;
  }
  if (traced) context.stroke();
  context.restore();
}

function drawFreehandRasterLayer(
  context: CanvasRenderingContext2D,
  bitmap: ImageBitmap,
  layer: DrawingFreehandRasterLayer,
  horizontalPixelRatio: number,
  verticalPixelRatio: number,
): void {
  context.save();
  context.globalAlpha = layer.opacity;
  context.globalCompositeOperation = layer.compositeOperation;
  context.drawImage(
    bitmap,
    layer.sourceXPhysicalPx,
    layer.sourceYPhysicalPx,
    layer.sourceWidthPhysicalPx,
    layer.sourceHeightPhysicalPx,
    layer.destinationXCssPx * horizontalPixelRatio,
    layer.destinationYCssPx * verticalPixelRatio,
    layer.destinationWidthCssPx * horizontalPixelRatio,
    layer.destinationHeightCssPx * verticalPixelRatio,
  );
  context.restore();
}

/**
 * The synchronous commit plan can precede the new worker bitmap by a few
 * frames. Re-stroking old curves in that gap changes their antialiasing.
 * Keep the previous tiles only if every stroke they cover still paints the
 * same pixels at the same position in the new list. A tile may group strokes.
 */
function canKeepInkRaster(
  raster: DrawingFreehandRasterBitmap,
  previous: DrawingScreenDisplayList,
  next: DrawingScreenDisplayList,
): boolean {
  const a = previous.stamp;
  const b = next.stamp;
  if (a.scopeKey !== b.scopeKey || a.surfaceGeneration !== b.surfaceGeneration
    || a.viewportRevision !== b.viewportRevision || a.projectionRevision !== b.projectionRevision
    || a.lineageIndexRevision !== b.lineageIndexRevision || a.themeRevision !== b.themeRevision
    || a.dpr !== b.dpr || a.widthCssPx !== b.widthCssPx || a.heightCssPx !== b.heightCssPx
    || raster.bitmap.width !== raster.atlasWidthPhysicalPx || raster.bitmap.height !== raster.atlasHeightPhysicalPx) {
    return false;
  }
  for (const layer of raster.layers) {
    if (layer.entityIndex < next.chartIndex && layer.lastEntityIndex >= next.chartIndex) return false;
    for (let i = layer.entityIndex; i <= layer.lastEntityIndex; i += 1) {
      const before = previous.entities[i];
      const after = next.entities[i];
      if (!before || !after || before.id !== after.id || before.kind !== after.kind
        || before.geometryRevision !== after.geometryRevision || before.styleRevision !== after.styleRevision
        || before.pointCount !== after.pointCount) return false;
      const left = before.renderSpec;
      const right = after.renderSpec;
      if (left?.op !== "freehand" || right?.op !== "freehand"
        || left.selected !== right.selected || left.selectionHighlightColor !== right.selectionHighlightColor
        || left.strokeColor !== right.strokeColor || left.lineWidthCssPx !== right.lineWidthCssPx
        || left.opacity !== right.opacity || left.compositeOperation !== right.compositeOperation
        || left.brushShape !== right.brushShape || left.pathInterpolation !== right.pathInterpolation) return false;
      // Revisions alone do not identify projected coordinates or LOD gaps.
      // NaN separators compare equal only at identical positions.
      for (let k = 0; k < before.pointCount * 2; k += 1) {
        if (!Object.is(previous.points[before.pointOffset * 2 + k], next.points[after.pointOffset * 2 + k])) return false;
      }
    }
  }
  return true;
}

/** Pure canvas consumer: no document, projection, adapter, JSON, or React access. */
export class DrawingSceneRenderer implements PrimitivePaneRenderer {
  readonly #emptyDashScratch: number[] = [];
  readonly #dashedScratch = [6, 4];
  readonly #dottedScratch = [1, 4];
  readonly #onPainted: ((plan: DrawingScreenDisplayList) => void) | null;
  #plan: DrawingScreenDisplayList | null = null;
  #inkRaster: DrawingFreehandRasterBitmap | undefined;
  #preview: { scopeKey: string; revision: number; order: ReorderDrawingsCommand } | null = null;
  #previewIndices: number[] | null = null;
  #chartIndex = 0;
  #backgroundPainted: DrawingScreenDisplayList | null = null;

  constructor(onPainted: ((plan: DrawingScreenDisplayList) => void) | null = null) {
    this.#onPainted = onPainted;
  }

  setPlan(plan: DrawingScreenDisplayList | null): void {
    const previous = this.#inkRaster;
    let next = plan?.freehandRaster;
    if (!next && previous && this.#plan && plan && canKeepInkRaster(previous, this.#plan, plan)) {
      next = previous;
    }
    if (previous && previous.bitmap !== next?.bitmap) {
      try { previous.bitmap.close(); } catch { /* already released */ }
    }
    // Keep the exact incoming plan for hit testing and paint acknowledgements.
    this.#inkRaster = next;
    this.#plan = plan;
    this.#backgroundPainted = plan?.chartIndex === 0 ? plan : null;
    if (this.#preview && (this.#preview.scopeKey !== plan?.stamp.scopeKey
      || this.#preview.revision !== plan.stamp.documentRevision)) this.#preview = null;
    this.#resolveOrder();
  }

  /** Only reorder the already projected items. Never change the hit index or the saved revision on hover. */
  previewOrder(order: ReorderDrawingsCommand | null): boolean {
    if (!this.#plan || (!order && !this.#preview)) return false;
    const { scopeKey, documentRevision } = this.#plan.stamp;
    this.#preview = order ? { scopeKey, revision: documentRevision, order } : null;
    this.#resolveOrder();
    return true;
  }

  #resolveOrder(): void {
    const plan = this.#plan;
    this.#chartIndex = plan?.chartIndex ?? 0;
    this.#previewIndices = null;
    if (!plan || !this.#preview) return;
    const { order, chartIndex } = this.#preview.order;
    const byId = new Map(plan.entities.map((entity, index) => [entity.id, index]));
    this.#previewIndices = [];
    this.#chartIndex = 0;
    order.forEach((id, i) => {
      const index = byId.get(id);
      if (index === undefined) return;
      if (i < (chartIndex ?? 0)) this.#chartIndex++;
      this.#previewIndices!.push(index);
    });
  }

  plan(): DrawingScreenDisplayList | null {
    return this.#plan;
  }

  draw(target: PrimitiveCanvasTarget): void {
    this.drawLayer(target, "all");
  }

  drawLayer(target: PrimitiveCanvasTarget, layer: "below" | "above" | "all"): void {
    const plan = this.#plan;
    if (!plan) return;
    const indices = this.#previewIndices;
    const start = layer === "above" ? this.#chartIndex : 0;
    const end = layer === "below" ? this.#chartIndex : plan.entities.length;
    // LWC also repaints just the foreground for crosshair moves. A cursor
    // refresh must not issue a new full-scene paint receipt on every move.
    if (start === end && layer === "above" && this.#backgroundPainted !== plan) return;
    if (start === end && layer === "below") {
      if (!indices) this.#backgroundPainted = plan;
      return;
    }
    const startedAt = drawingPerfNow();
    if (end > start) {
      target.useBitmapCoordinateSpace((scope) => {
        const horizontalPixelRatio = scope.horizontalPixelRatio;
        const verticalPixelRatio = scope.verticalPixelRatio;
        // A drag can split a flattened worker tile. Use its source paths for
        // this transient frame, keeping the atlas alive for cancellation.
        const raster = indices ? undefined : this.#inkRaster;
        const matchingRaster = raster !== undefined
          && raster.widthCssPx === plan.stamp.widthCssPx
          && raster.heightCssPx === plan.stamp.heightCssPx
          && raster.dpr === plan.stamp.dpr
          && raster.bitmap.width === raster.atlasWidthPhysicalPx
          && raster.bitmap.height === raster.atlasHeightPhysicalPx
          ? raster
          : null;
        let rasterLayerCursor = 0;
        while (matchingRaster && rasterLayerCursor < matchingRaster.layers.length
          && matchingRaster.layers[rasterLayerCursor]!.entityIndex < start) rasterLayerCursor++;
        let rasterCoveredThroughEntityIndex = -1;
        this.#dashedScratch[0] = 6 * horizontalPixelRatio;
        this.#dashedScratch[1] = 4 * horizontalPixelRatio;
        this.#dottedScratch[0] = horizontalPixelRatio;
        this.#dottedScratch[1] = 4 * horizontalPixelRatio;
        for (let i = start; i < end; i += 1) {
          const entityIndex = indices ? indices[i]! : i;
          if (entityIndex <= rasterCoveredThroughEntityIndex) continue;
          const entity = plan.entities[entityIndex];
          if (!entity) continue;
          const op = entity.renderSpec?.op;
          if (op === "line") {
            drawLine(
              scope.context,
              entity,
              plan,
              horizontalPixelRatio,
              verticalPixelRatio,
            );
          } else if (op === "axis-line") {
            drawAxisLine(
              scope.context,
              entity,
              plan,
              horizontalPixelRatio,
              verticalPixelRatio,
            );
          } else if (op === "path") {
            drawPathSceneEntity(scope.context, entity, plan, horizontalPixelRatio, verticalPixelRatio);
          } else if (op === "channel") {
            drawChannelSceneEntity(scope.context, entity, plan, horizontalPixelRatio, verticalPixelRatio);
          } else if (op === "calculated") {
            drawCalculatedSceneEntity(scope.context, entity, plan, horizontalPixelRatio, verticalPixelRatio);
          } else if (op === "range-measure") {
            drawRangeSceneEntity(scope.context, entity, plan, horizontalPixelRatio, verticalPixelRatio);
          } else if (op === "angle") {
            drawAngleSceneEntity(
              scope.context,
              entity,
              plan,
              horizontalPixelRatio,
              verticalPixelRatio,
            );
          } else if (op === "fibonacci") {
            drawFibonacciSceneEntity(
              scope.context,
              entity,
              plan,
              horizontalPixelRatio,
              verticalPixelRatio,
            );
          } else if (op === "text") {
            drawTextSceneEntity(
              scope.context,
              entity,
              plan,
              horizontalPixelRatio,
              verticalPixelRatio,
            );
          } else if (op === "position") {
            drawPositionSceneEntity(
              scope.context,
              entity,
              plan,
              horizontalPixelRatio,
              verticalPixelRatio,
            );
          } else if (op === "shape") {
            drawShape(
              scope.context,
              entity,
              plan,
              horizontalPixelRatio,
              verticalPixelRatio,
              this.#emptyDashScratch,
              this.#dashedScratch,
              this.#dottedScratch,
            );
          } else if (op === "freehand") {
            const layer = matchingRaster?.layers[rasterLayerCursor];
            if (matchingRaster && layer?.entityIndex === entityIndex) {
              drawFreehandRasterLayer(
                scope.context,
                matchingRaster.bitmap,
                layer,
                horizontalPixelRatio,
                verticalPixelRatio,
              );
              rasterCoveredThroughEntityIndex = layer.lastEntityIndex;
              rasterLayerCursor += 1;
              continue;
            }
            drawFreehand(
              scope.context,
              entity,
              plan,
              horizontalPixelRatio,
              verticalPixelRatio,
            );
          }
        }
      });
    }
    const durationMs = Math.max(0, drawingPerfNow() - startedAt);
    accumulateDrawingPerfFrameWork({
      drawingMainThreadMs: durationMs,
      sceneProjectPaintMs: durationMs,
    });
    // A non-null empty display list is still a visible scene state: invoking
    // draw proves that the chart consumed that exact empty revision. Null
    // means no scene is published and therefore cannot acknowledge anything.
    if (indices || plan !== this.#plan) return;
    if (layer === "below") {
      this.#backgroundPainted = plan;
    } else if (layer === "all" || this.#backgroundPainted === plan) {
      this.#backgroundPainted = null;
      this.#onPainted?.(plan);
    }
  }
}
