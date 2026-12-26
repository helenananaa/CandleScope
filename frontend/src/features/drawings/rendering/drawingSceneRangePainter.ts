import type { DrawingDisplayEntity, DrawingScreenDisplayList } from "./drawingDisplayList.js";
import type { RangeMeasureType, ScreenPoint } from "../drawingTypes.js";

/** Render projected measurements only; source-coordinate arithmetic stays outside paint. */
export function drawRangeSceneEntity(
  context: CanvasRenderingContext2D,
  entity: DrawingDisplayEntity,
  list: DrawingScreenDisplayList,
  horizontalPixelRatio: number,
  verticalPixelRatio: number,
): void {
  const spec = entity.renderSpec;
  if (spec?.op !== "range-measure" || entity.pointCount !== 4) return;
  const points = Array.from({ length: 4 }, (_, i) => ({
    x: Number(list.points[(entity.pointOffset + i) * 2]),
    y: Number(list.points[(entity.pointOffset + i) * 2 + 1]),
  }));
  const [a, b, labelA, labelB] = points;
  if (!a || !b || !labelA || !labelB || points.some((p) => !Number.isFinite(p.x) || !Number.isFinite(p.y))) return;
  context.save();
  context.scale(horizontalPixelRatio, verticalPixelRatio);
  paintRange(context, a, b, spec, {
    left: labelA.x, top: labelA.y, width: labelB.x - labelA.x, height: labelB.y - labelA.y,
  });
  context.restore();
}

export interface RangePaint {
  measureType: RangeMeasureType;
  strokeColor: string;
  lineWidthCssPx: number;
  selected: boolean;
  labelText: string;
}

/** Both canvases use CSS-pixel coordinates, including the live drag preview. */
export function paintRange(
  context: CanvasRenderingContext2D,
  a: ScreenPoint,
  b: ScreenPoint,
  spec: RangePaint,
  box: { left: number; top: number; width: number; height: number },
): void {
  context.save();
  context.strokeStyle = spec.strokeColor;
  context.fillStyle = spec.strokeColor;
  context.lineWidth = spec.lineWidthCssPx;
  const x = Math.min(a.x, b.x), y = Math.min(a.y, b.y);
  const width = Math.abs(b.x - a.x), height = Math.abs(b.y - a.y);
  context.globalAlpha = 0.14;
  context.fillRect(x, y, width, height);
  context.globalAlpha = 0.65;
  context.lineWidth = 1;
  context.setLineDash([3, 3]);
  context.strokeRect(x, y, width, height);
  context.setLineDash([]);
  context.globalAlpha = 1;
  context.lineWidth = spec.lineWidthCssPx;
  context.lineJoin = "round";
  const midX = (a.x + b.x) / 2, midY = (a.y + b.y) / 2;
  context.beginPath();
  if (spec.measureType !== "time" && height > 0) {
    const head = Math.sign(b.y - a.y) * Math.min(6, height / 3);
    context.moveTo(midX, a.y); context.lineTo(midX, b.y);
    context.moveTo(midX - 4, b.y - head); context.lineTo(midX, b.y); context.lineTo(midX + 4, b.y - head);
  }
  if (spec.measureType !== "price" && width > 0) {
    const head = Math.sign(b.x - a.x) * Math.min(6, width / 3);
    context.moveTo(a.x, midY); context.lineTo(b.x, midY);
    context.moveTo(b.x - head, midY - 4); context.lineTo(b.x, midY); context.lineTo(b.x - head, midY + 4);
  }
  context.stroke();
  context.beginPath();
  context.roundRect(box.left, box.top, box.width, box.height, 6);
  context.fillStyle = "#192437";
  context.fill();
  context.lineWidth = 1;
  context.stroke();
  context.textAlign = "center";
  context.textBaseline = "middle";
  for (const [i, text] of spec.labelText.split("\n").entries()) {
    context.fillStyle = i === 0 ? "#ffffff" : "#c9d9f0";
    context.font = i === 0 ? "bold 12px sans-serif" : "12px sans-serif";
    context.fillText(text, box.left + box.width / 2, box.top + 15 + i * 18, Math.max(1, box.width - 16));
  }
  if (spec.selected) {
    context.fillStyle = "#ffffff";
    context.lineWidth = 2;
    for (const point of [a, b]) {
      context.beginPath(); context.arc(point.x, point.y, 5, 0, Math.PI * 2);
      context.fill(); context.stroke();
    }
  }
  context.restore();
}
