// The chart draws the borders of the entire series, then the inset bodies.
// Check canvas state once per border pass, before iterating visible bars.
export function canMergeCandleBorders(ctx: CanvasRenderingContext2D): boolean {
  return ctx.globalAlpha === 1
    && ctx.globalCompositeOperation === "source-over"
    && ctx.filter === "none"
    && ctx.shadowBlur === 0
    && ctx.shadowOffsetX === 0
    && ctx.shadowOffsetY === 0
    && ctx.getTransform?.().isIdentity === true;
}

type DrawBorder = (
  ctx: CanvasRenderingContext2D,
  x: number,
  y: number,
  width: number,
  height: number,
  thickness: number,
) => void;

const opaqueHex = /^#[0-9a-f]{6}$/i;

export function drawCandleBorder(
  ctx: CanvasRenderingContext2D,
  x: number,
  y: number,
  width: number,
  height: number,
  thickness: number,
  canMerge: boolean,
  bodyColor: string,
  borderColor: string,
  drawEdges: DrawBorder,
): void {
  // Keep the library's adjusted left edge. If an edge would extend outside
  // this rectangle (short doji or a clipped narrow bar), retain all four
  // original draws. The subsequent body pass and wick pass stay untouched.
  if (canMerge && bodyColor === borderColor && thickness >= 1
    && width >= 2 * thickness && height >= thickness && opaqueHex.test(bodyColor)) {
    ctx.fillRect(x, y, width, height);
    return;
  }
  drawEdges(ctx, x, y, width, height, thickness);
}
