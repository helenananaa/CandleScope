interface DrawingTextMeasureRequest {
  readonly text: string;
  readonly fontFamily: string;
  readonly fontSize: number;
  readonly bold: boolean;
  readonly italic: boolean;
  readonly fontWeight?: number | "normal" | "bold";
}

let drawingTextMeasureContext: CanvasRenderingContext2D | null | undefined;

export function measureDrawingText(
  request: DrawingTextMeasureRequest,
): Readonly<{ width: number }> | null {
  if (typeof document === "undefined"
    || typeof request.text !== "string"
    || typeof request.fontFamily !== "string"
    || request.fontFamily.length === 0
    || !Number.isFinite(request.fontSize)
    || request.fontSize <= 0) return null;
  if (drawingTextMeasureContext === undefined) {
    drawingTextMeasureContext = document.createElement("canvas").getContext("2d");
  }
  const context = drawingTextMeasureContext;
  if (!context) return null;
  const weight = request.fontWeight ?? (request.bold ? "bold" : "normal");
  context.font = `${request.italic ? "italic " : ""}${weight} ${request.fontSize}px ${request.fontFamily}`;
  const width = context.measureText(request.text).width;
  return Number.isFinite(width) && width >= 0 ? Object.freeze({ width }) : null;
}
