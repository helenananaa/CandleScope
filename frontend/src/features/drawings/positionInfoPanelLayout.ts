import type {
  PositionInfoPanelAnchor,
  PositionInfoPanelOffset,
} from "./drawingTypes.js";

export const POSITION_INFO_PANEL_GAP = 8;

/** Rendering and the first drag must start at the same saved offset. */
export function positionInfoPanelOffset(
  offset: PositionInfoPanelOffset | null | undefined,
): Readonly<PositionInfoPanelOffset> {
  const x = Number(offset?.x);
  const y = Number(offset?.y);
  return Object.freeze({
    ...(offset?.anchor === "left" ? { anchor: "left" as const } : {}),
    x: Number.isFinite(x) ? x : 0,
    y: Number.isFinite(y) ? y : 0,
  });
}

export function positionInfoPanelAnchor(
  offset: PositionInfoPanelOffset | null | undefined,
): PositionInfoPanelAnchor {
  return offset?.anchor === "left" ? "left" : "right";
}

/** Resolve the panel's left edge in the same coordinate space as the position. */
export function positionInfoPanelLeft(
  positionLeft: number,
  positionRight: number,
  panelWidth: number,
  offset: PositionInfoPanelOffset,
  horizontalScale = 1,
): number {
  const anchorX = positionInfoPanelAnchor(offset) === "left"
    ? positionLeft
    : positionRight;
  return anchorX
    - panelWidth
    - POSITION_INFO_PANEL_GAP * horizontalScale
    + offset.x * horizontalScale;
}

/**
 * Anchor the panel's right edge to the nearer end of the entry line.
 * Convert the offset at drag time so zooming never reselects the anchor.
 */
export function draggedPositionInfoPanelOffset({
  deltaX,
  deltaY,
  original,
  positionLeft,
  positionRight,
}: Readonly<{
  deltaX: number;
  deltaY: number;
  original: PositionInfoPanelOffset;
  positionLeft: number;
  positionRight: number;
}>): PositionInfoPanelOffset {
  const width = Math.max(0, positionRight - positionLeft);
  const previousAnchor = positionInfoPanelAnchor(original);
  const originalRightOffset = previousAnchor === "left"
    ? original.x - width
    : original.x;
  const rightOffset = originalRightOffset + deltaX;
  const fromMidpoint = rightOffset - POSITION_INFO_PANEL_GAP + width / 2;
  const anchor = fromMidpoint === 0 ? previousAnchor : fromMidpoint < 0 ? "left" : "right";
  const x = anchor === "left" ? rightOffset + width : rightOffset;
  const y = original.y + deltaY;
  return anchor === "left" ? { anchor, x, y } : { x, y };
}
