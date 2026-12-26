import type { ScreenPoint } from "../drawingTypes.js";
import { formatDrawingPositionPrice } from "../drawingPositionPresentation.js";
import type { TextDrawingRenderEntity } from "./drawingRenderDefaults.js";

/** Deterministic approximation when a canvas is unavailable. */
export function fallbackTextWidth(text: string, fontSize: number): number {
  return [...text].reduce((width, character) =>
    width + (character.charCodeAt(0) > 0xff ? fontSize : fontSize * 0.62), 0);
}

function wrapTextLine(
  line: string,
  maxWidth: number | null,
  measure: (text: string) => number,
): string[] {
  if (!line) return [""];
  if (maxWidth === null || maxWidth <= 0 || measure(line) <= maxWidth) return [line];
  const output: string[] = [];
  let buffer = "";
  for (const token of line.split(/(\s+)/)) {
    const candidate = buffer + token;
    if (measure(candidate) <= maxWidth) {
      buffer = candidate;
      continue;
    }
    if (buffer) output.push(buffer.trimEnd());
    buffer = "";
    if (measure(token) <= maxWidth) {
      buffer = token;
      continue;
    }
    let chunk = "";
    for (const character of token) {
      if (!chunk || measure(chunk + character) <= maxWidth) {
        chunk += character;
      } else {
        output.push(chunk);
        chunk = character;
      }
    }
    buffer = chunk;
  }
  if (buffer) output.push(buffer.trimEnd());
  return output.length > 0 ? output : [""];
}

/** Screen gap between a price label's anchor and its box. */
export const PRICE_LABEL_OFFSET_CSS_PX = Object.freeze({ x: 10, y: 12 });

/** A price label sits up and to the right of its anchor; other text boxes start at it. */
function priceLabelBox(
  anchor: ScreenPoint,
  width: number,
  height: number,
  priceLabel: boolean,
): ScreenPoint {
  return priceLabel
    ? { x: anchor.x + PRICE_LABEL_OFFSET_CSS_PX.x, y: anchor.y - PRICE_LABEL_OFFSET_CSS_PX.y - height }
    : anchor;
}

/** The leader leaves the box at its nearest border point; a target inside the box has none. */
function textLeaderStart(
  pointer: ScreenPoint,
  left: number,
  top: number,
  right: number,
  bottom: number,
): ScreenPoint | null {
  const x = Math.min(Math.max(pointer.x, left), right);
  const y = Math.min(Math.max(pointer.y, top), bottom);
  return x === pointer.x && y === pointer.y ? null : { x, y };
}

/** The interaction canvas and retained scene share wrapping, padding and leader geometry. */
export function layoutDrawingText(
  style: TextDrawingRenderEntity["style"],
  price: number,
  anchor: ScreenPoint,
  targetPoint: ScreenPoint | null,
  measure: (text: string) => number,
  selected = false,
) {
  const priceLabel = style.priceLabel;
  const padding = style.padding;
  const innerWidthCap = style.widthPx
    ? Math.max(0, style.widthPx - 2 * padding)
    : null;
  // A price label reads its anchor's source price, never a stored string.
  const content = priceLabel
    ? formatDrawingPositionPrice(price)
    : style.text;
  const lines = content.split("\n").flatMap(
    (line) => wrapTextLine(line, innerWidthCap, measure),
  );
  const measuredLines = lines.map((text) => Object.freeze({
    text,
    widthCssPx: measure(text),
  }));
  const measuredWidth = measuredLines.reduce(
    (width, line) => Math.max(width, line.widthCssPx),
    0,
  );
  const innerWidth = innerWidthCap ?? measuredWidth;
  const lineHeight = style.fontSize * 1.3;
  const width = innerWidth + padding * 2;
  const height = measuredLines.length * lineHeight + padding * 2;
  const box = priceLabelBox(anchor, width, height, priceLabel);
  const right = box.x + width;
  const bottom = box.y + height;
  const pointer = priceLabel ? anchor : targetPoint;
  const leader = pointer ? textLeaderStart(pointer, box.x, box.y, right, bottom) : null;
  return Object.freeze({
    box: Object.freeze({ x: box.x, y: box.y, width, height }),
    right, bottom, pointer, leader, hasTargetHandle: !!leader && !priceLabel,
    renderSpec: Object.freeze({
      op: "text" as const,
      strokeColor: style.color,
      lineWidthCssPx: Math.max(1, style.borderWidth),
      selected,
      boxPointOffset: 0,
      lines: Object.freeze(measuredLines),
      textColor: style.color,
      fontSizeCssPx: style.fontSize,
      fontFamily: style.fontFamily,
      bold: style.bold,
      italic: style.italic,
      underline: style.underline,
      align: style.align,
      backgroundColor: style.bgColor,
      borderColor: style.borderColor,
      borderWidthCssPx: style.borderWidth,
      paddingCssPx: padding,
      lineHeightCssPx: lineHeight,
      selectionColor: "#3b82f6",
      ...(pointer && leader ? {
        leaderPointOffset: 2,
        leaderColor: style.borderColor ?? style.bgColor ?? style.color,
      } : {}),
    }),
  });
}
