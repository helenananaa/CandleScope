import { useCallback, useEffect, useRef, useState, type FormEvent } from "react";
import { flushSync } from "react-dom";
import { t } from "../../i18n/index.js";
import { useLocale } from "../../i18n/useLocale.js";
import { Button, IconButton, Popover } from "../ui/index.js";
import { Icon } from "../icons/Icon.js";
import { DEFAULT_HIGHLIGHTER_COLOR, MAX_HIGHLIGHTER_WIDTH } from "../../features/drawings/drawingModel.js";
import { DEFAULT_DRAWING_RENDER_COLOR } from "../../features/drawings/rendering/drawingRenderDefaults.js";

const FONT_SIZES = [10, 12, 14, 16, 18, 20, 24, 28, 32];
const COLOR_INPUT_FALLBACK_COMMIT_MS = 400;
const STROKE_COLORS = [
  DEFAULT_DRAWING_RENDER_COLOR, "#10b893", "#ed555f", "#f5af32", "#ab79ed", "#24b9db",
  "#ec78ac", "#fa824b", DEFAULT_HIGHLIGHTER_COLOR, "#99a1ae", "#242832",
];
const STROKE_WIDTHS = [1, 2, 3, 5, 8];
const HIGHLIGHTER_WIDTHS = [6, 12, 20, 32, MAX_HIGHLIGHTER_WIDTH];

export interface DrawingStyleControlsProps {
  strokeLabel: string;
  highlighter?: boolean;
  onOpenPositionSettings(): void;
  onPenColorChange(color: string): void;
  onPenSizeChange(size: number): void;
  onTextBoldChange?: (bold: boolean) => void;
  onTextFontSizeChange?: (size: number) => void;
  onTextItalicChange?: (italic: boolean) => void;
  penColor: string;
  penSize: number;
  positionSize: number;
  showFibonacciOptions: boolean;
  showLineOptions: boolean;
  showPenOptions: boolean;
  showPositionOptions: boolean;
  showShapeOptions: boolean;
  showTextOptions: boolean;
  textBold: boolean;
  textFontSize: number;
  textItalic: boolean;
}

function formatPositionSize(positionSize: number): string | number {
  if (positionSize < 1000) return positionSize;
  return `${(positionSize / 1000).toFixed(positionSize % 1000 === 0 ? 0 : 1)}K`;
}

/**
 * A native color input emits `input` continuously while its palette is open.
 * Keep intermediate values local so palette movement never becomes a full
 * drawing-document update; a final event, quiet fallback, or the next chart
 * pointerdown promotes the last color exactly once.
 */
function DrawingColorPicker({
  color,
  label,
  onColorCommit,
}: Readonly<{
  color: string;
  label: string;
  onColorCommit(color: string): void;
}>) {
  const inputRef = useRef<HTMLInputElement>(null);
  const onColorCommitRef = useRef(onColorCommit);
  const previewColorRef = useRef(color);
  const committedColorRef = useRef(color);
  const pendingCommitColorRef = useRef<string | null>(null);
  const fallbackCommitTimeoutRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const editingRef = useRef(false);
  const [previewColor, setPreviewColor] = useState(color);

  useEffect(() => {
    onColorCommitRef.current = onColorCommit;
  }, [onColorCommit]);

  useEffect(() => {
    if (editingRef.current) return;
    if (pendingCommitColorRef.current !== null) {
      if (pendingCommitColorRef.current === color) {
        pendingCommitColorRef.current = null;
      } else {
        // The parent has not yet accepted our last commit. Do not briefly
        // restore its stale value while the selected drawing catches up.
        return;
      }
    }
    if (committedColorRef.current === color) return;
    committedColorRef.current = color;
    previewColorRef.current = color;
    setPreviewColor(color);
  }, [color]);

  const clearFallbackCommit = useCallback(() => {
    if (fallbackCommitTimeoutRef.current === null) return;
    clearTimeout(fallbackCommitTimeoutRef.current);
    fallbackCommitTimeoutRef.current = null;
  }, []);

  const commitPreviewColor = useCallback((
    nextColor = previewColorRef.current,
    synchronously = false,
  ) => {
    clearFallbackCommit();
    editingRef.current = false;
    previewColorRef.current = nextColor;
    setPreviewColor((currentColor) => (
      currentColor === nextColor ? currentColor : nextColor
    ));
    if (committedColorRef.current === nextColor) return;
    committedColorRef.current = nextColor;
    pendingCommitColorRef.current = nextColor;
    const commit = () => onColorCommitRef.current(nextColor);
    if (synchronously) flushSync(commit);
    else commit();
  }, [clearFallbackCommit]);

  useEffect(() => {
    const input = inputRef.current;
    if (!input) return undefined;
    const handleNativeChange = () => commitPreviewColor(input.value, true);
    input.addEventListener("change", handleNativeChange);
    return () => input.removeEventListener("change", handleNativeChange);
  }, [commitPreviewColor]);

  const scheduleFallbackCommit = useCallback(() => {
    clearFallbackCommit();
    fallbackCommitTimeoutRef.current = setTimeout(() => {
      fallbackCommitTimeoutRef.current = null;
      commitPreviewColor();
    }, COLOR_INPUT_FALLBACK_COMMIT_MS);
  }, [clearFallbackCommit, commitPreviewColor]);

  useEffect(() => clearFallbackCommit, [clearFallbackCommit]);

  useEffect(() => {
    const commitBeforeDrawing = (event: PointerEvent) => {
      if (!editingRef.current || event.target === inputRef.current) return;
      // Some native color dialogs close without delivering `change` to the
      // page. A chart pointerdown must still see the last palette color.
      commitPreviewColor(previewColorRef.current, true);
    };
    window.addEventListener("pointerdown", commitBeforeDrawing, true);
    return () => window.removeEventListener("pointerdown", commitBeforeDrawing, true);
  }, [commitPreviewColor]);

  const handleInput = useCallback((event: FormEvent<HTMLInputElement>) => {
    const nextColor = event.currentTarget.value;
    editingRef.current = true;
    pendingCommitColorRef.current = null;
    previewColorRef.current = nextColor;
    setPreviewColor(nextColor);
    scheduleFallbackCommit();
  }, [scheduleFallbackCommit]);

  return (
    <input
      ref={inputRef}
      type="color"
      className="drawing-color-picker"
      aria-label={label}
      value={previewColor}
      onFocus={() => { editingRef.current = true; }}
      onInput={handleInput}
      onBlur={() => commitPreviewColor(previewColorRef.current, true)}
    />
  );
}

function StrokeStyleButton({
  strokeLabel, highlighter, showPenOptions, penColor, penSize, onPenColorChange, onPenSizeChange,
}: Pick<DrawingStyleControlsProps, "strokeLabel" | "highlighter" | "showPenOptions" | "penColor" | "penSize"
  | "onPenColorChange" | "onPenSizeChange">) {
  const anchor = useRef<HTMLButtonElement>(null);
  const [open, setOpen] = useState(false);
  const close = useCallback(() => setOpen(false), []);
  const maximum = highlighter ? MAX_HIGHLIGHTER_WIDTH : 10;
  const widths = highlighter ? HIGHLIGHTER_WIDTHS : STROKE_WIDTHS;
  const colorLabel = showPenOptions ? t("drawing.settings.freehandColor", { tool: strokeLabel }) : t("drawing.settings.lineColor");
  const widthLabel = t("drawing.settings.lineWidth", { size: penSize });
  const title = `${strokeLabel} · ${t("drawing.editor.style")}`;
  const custom = !STROKE_COLORS.includes(penColor.toLowerCase());
  return (
    <>
      <IconButton ref={anchor} className="drawing-stroke-trigger" data-drawing-action="stroke-style"
        label={`${title} · ${penColor} · ${widthLabel}`} aria-haspopup="dialog" aria-expanded={open}
        onClick={() => setOpen(value => !value)}
        icon={<span className="drawing-stroke-summary">
          <span style={{ backgroundColor: penColor, height: Math.min(10, penSize) }} />
          {penSize} px
        </span>} />
      <Popover open={open} anchorRef={anchor} placement="right-start" label={title} onClose={close}
        className="drawing-stroke-popover export-exclude">
        <div className="drawing-stroke-header">
          <strong title={strokeLabel}>{strokeLabel}</strong>
          <svg width="88" height="32" viewBox="0 0 88 32" aria-hidden="true">
            <path d={showPenOptions && !highlighter ? "M6 20 C30 -4 54 36 82 11" : "M13 18 L75 14"}
              fill="none" stroke={penColor} strokeWidth={Math.min(penSize, 22)}
              strokeLinecap={highlighter ? "square" : "round"} opacity={highlighter ? 0.5 : 1} />
          </svg>
          <IconButton size="sm" label={t("common.close")} icon={<Icon name="close" size={15} />} onClick={close} />
        </div>
        <div className="drawing-stroke-colors" role="group" aria-label={colorLabel}>
          {STROKE_COLORS.map(color => (
            <IconButton key={color} className="drawing-stroke-color" label={`${colorLabel} ${color}`}
              pressed={penColor.toLowerCase() === color} data-stroke-color={color}
              onClick={() => onPenColorChange(color)}
              icon={<span className="drawing-stroke-chip" style={{ backgroundColor: color }}>
                {penColor.toLowerCase() === color && <Icon name="check" size={14} />}
              </span>} />
          ))}
          <label className="drawing-stroke-custom" title={`${t("local.custom")} · ${penColor}`}>
            <span className="drawing-stroke-chip" style={custom ? { background: penColor } : undefined}>
              <Icon name="plus" size={15} />
            </span>
            <DrawingColorPicker color={penColor} label={`${t("local.custom")} · ${colorLabel}`} onColorCommit={onPenColorChange} />
          </label>
        </div>
        <div className="drawing-stroke-width" role="group" aria-label={widthLabel}>
          <span>{widthLabel}</span>
          <div className="drawing-stroke-presets">
            {widths.map(size => (
              <IconButton key={size} label={`${size} px`} pressed={penSize === size}
                data-stroke-width={size} onClick={() => onPenSizeChange(size)}
                icon={<span style={{ height: highlighter ? Math.round(size / 3) : size }} />} />
            ))}
          </div>
          <input type="range" className="drawing-size-slider" min="1" max={maximum}
            value={penSize} aria-label={widthLabel} aria-valuetext={`${penSize} px`}
            style={{ backgroundSize: `${(penSize - 1) * 100 / (maximum - 1)}% 4px, 100% 4px` }}
            onChange={event => onPenSizeChange(event.currentTarget.valueAsNumber)} />
        </div>
      </Popover>
    </>
  );
}

export default function DrawingStyleControls({
  strokeLabel,
  highlighter = false,
  onOpenPositionSettings,
  onPenColorChange,
  onPenSizeChange,
  onTextBoldChange,
  onTextFontSizeChange,
  onTextItalicChange,
  penColor,
  penSize,
  positionSize,
  showFibonacciOptions,
  showLineOptions,
  showPenOptions,
  showPositionOptions,
  showShapeOptions,
  showTextOptions,
  textBold,
  textFontSize,
  textItalic,
}: DrawingStyleControlsProps) {
  useLocale();
  return (
    <>
      {(showPenOptions || showLineOptions || showShapeOptions || showFibonacciOptions) && (
        <StrokeStyleButton strokeLabel={strokeLabel} highlighter={highlighter} showPenOptions={showPenOptions}
          penColor={penColor} penSize={penSize} onPenColorChange={onPenColorChange} onPenSizeChange={onPenSizeChange} />
      )}

      {showTextOptions && (
        <>
          <div className="drawing-tool-option" title={t("drawing.settings.textColor")}>
            <DrawingColorPicker color={penColor} label={t("drawing.settings.textColor")} onColorCommit={onPenColorChange} />
          </div>
          <div className="drawing-tool-option" title={t("drawing.settings.fontSize")}>
            <select
              className="drawing-font-size-select"
              value={textFontSize}
              onChange={(event) => onTextFontSizeChange?.(Number(event.target.value))}
            >
              {FONT_SIZES.map((size) => (
                <option key={size} value={size}>{size}px</option>
              ))}
            </select>
          </div>
          <div className="drawing-tool-option">
            <IconButton
              size="sm"
              label={t("drawing.settings.bold")}
              icon={<span className="drawing-format-glyph drawing-format-bold">B</span>}
              pressed={textBold}
              onClick={() => onTextBoldChange?.(!textBold)}
            />
          </div>
          <div className="drawing-tool-option">
            <IconButton
              size="sm"
              label={t("drawing.settings.italic")}
              icon={<span className="drawing-format-glyph drawing-format-italic">I</span>}
              pressed={textItalic}
              onClick={() => onTextItalicChange?.(!textItalic)}
            />
          </div>
        </>
      )}

      {showPositionOptions && (
        <div className="drawing-tool-option" title={t("drawing.settings.positionSize")}>
          <Button
            variant="ghost"
            size="sm"
            onClick={onOpenPositionSettings}
            title={t("drawing.settings.position")}
          >
            ${formatPositionSize(positionSize)}
          </Button>
        </div>
      )}
    </>
  );
}
