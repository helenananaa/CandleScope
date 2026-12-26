import { useLayoutEffect, useRef } from "react";
import type { CSSProperties, KeyboardEvent, MutableRefObject, PointerEvent, SyntheticEvent } from "react";
import { t } from "../i18n/index.js";
import { Icon } from "./icons/Icon.js";
import { Button, IconButton } from "./ui/index.js";
import { ColorControl, StyleIcon } from "../features/drawings/DrawingStyleInputs.js";
import type { DrawingInteractionRuntime } from "../features/drawings/drawingInteractionController.js";
import type { ScreenPoint, TextDrawingPatch } from "../features/drawings/drawingTypes.js";

interface Props {
  editor: NonNullable<DrawingInteractionRuntime["inlineText"]>;
  box: ScreenPoint;
  inputRef: MutableRefObject<HTMLTextAreaElement | null>;
  value: string;
  onChange(value: string): void;
  onCommit(): boolean;
  onCancel(): boolean;
}

const clamp = (n: number, min: number, max: number) => Math.max(min, Math.min(max, n));
const stop = (event: SyntheticEvent) => event.stopPropagation();
const formats = ["bold", "italic", "underline"] as const;
type Grip = "move" | "resize";

export default function InlineTextEditor({ editor, box, inputRef, value, onChange, onCommit, onCancel }: Props) {
  const { draft, plot, caretPoint } = editor;
  const { fontSize = 14, fontFamily = "'Inter', 'Segoe UI', sans-serif", padding = 6, color = "#3b82f6" } = draft;
  const root = useRef<HTMLDivElement>(null);
  const bar = useRef<HTMLDivElement>(null);
  const mirror = useRef<HTMLSpanElement>(null);
  const initialized = useRef(false);
  const composing = useRef(false);
  const userSized = useRef(false);
  const manualWidth = useRef(draft.widthPx ?? null);
  const originalBackground = useRef(draft.bgColor);
  const drag = useRef<{ id: number; x: number; y: number; width: number; left: number; top: number } | null>(null);
  const left = (plot?.x ?? 0) + 26;
  const top = (plot?.y ?? 0) + 4;
  const right = (plot ? plot.x + plot.width : window.innerWidth) - 11;
  const bottom = (plot ? plot.y + plot.height : window.innerHeight) - 5;
  const maxWidth = Math.max(56, right - left);
  const textStyle: CSSProperties = {
    fontFamily, fontSize, padding, color, fontWeight: draft.bold ? "bold" : "normal",
    fontStyle: draft.italic ? "italic" : "normal", textDecoration: draft.underline ? "underline" : "none",
    textAlign: draft.align ?? "left",
  };

  useLayoutEffect(() => {
    const surface = root.current!, input = inputRef.current!, measure = mirror.current!, toolbar = bar.current!;
    // Measure the actual font, including IME text and explicit newlines. Keep
    // uncapped notes free of a stored width so they also shrink as text is erased.
    measure.style.display = "block";
    measure.style.width = "max-content";
    const natural = Math.ceil(measure.getBoundingClientRect().width) + 2;
    const cap = Math.min(320, maxWidth);
    const width = manualWidth.current === null ? clamp(natural, Math.min(104, cap), cap)
      : Math.min(manualWidth.current, maxWidth);
    measure.style.display = "none";
    surface.style.width = width + "px";
    toolbar.style.maxWidth = (maxWidth + 22) + "px";
    const toolbarHeight = toolbar.offsetHeight;
    // A temporary scrollbar would narrow the text and add a phantom line.
    const scroll = input.scrollTop;
    input.style.overflowY = "hidden";
    input.style.height = "auto";
    const contentHeight = input.scrollHeight;
    const height = Math.min(contentHeight, Math.max(36, bottom - top - toolbarHeight - 10));
    input.style.height = height + "px";
    if (height < contentHeight) {
      input.style.overflowY = "auto";
      input.scrollTop = scroll;
    }
    const x = clamp(box.x, left, right - width);
    const above = box.y - toolbarHeight - 9 >= top || box.y + height + toolbarHeight + 9 > bottom;
    const y = clamp(box.y, above ? top + toolbarHeight + 9 : top, bottom - height);
    surface.style.left = x + "px";
    surface.style.top = y + "px";
    toolbar.style.left = (clamp(x, left - 21, right - toolbar.offsetWidth) - x) + "px";
    toolbar.style.top = (above ? -toolbarHeight - 9 : height + 9) + "px";

    // Viewport changes may temporarily constrain the editor. Only a user edit
    // can change the saved box or its data anchor.
    if (userSized.current) {
      userSized.current = false;
      const widthPx = manualWidth.current ?? (natural > cap ? cap : null);
      if (widthPx !== (draft.widthPx ?? null)) editor.patch({ widthPx });
      if (x !== box.x || y !== box.y) editor.move({ x, y });
    }

    if (initialized.current) return;
    initialized.current = true;
    input.focus({ preventScroll: true });
    let offset = value.length;
    if (caretPoint) {
      // A textarea hides its text nodes. Hit-test an identically wrapped mirror
      // once, before paint, to retain the clicked character even on later lines.
      measure.style.display = "block";
      measure.style.width = width + "px";
      measure.style.pointerEvents = "auto";
      const range = document.caretRangeFromPoint(caretPoint.x, caretPoint.y);
      if (range?.startContainer === measure.firstChild) offset = range.startOffset;
      measure.style.display = "none";
      measure.style.pointerEvents = "none";
    }
    input.setSelectionRange(offset, offset);
  }, [box, editor, value, inputRef, top, left, right, bottom, maxWidth, caretPoint, draft.widthPx]);

  function patch(style: TextDrawingPatch) {
    if ("widthPx" in style || "fontSize" in style || "bold" in style || "italic" in style) userSized.current = true;
    editor.patch(style);
  }
  function resize(width: number | null) {
    manualWidth.current = width === null ? null : clamp(Math.round(width), 56, maxWidth);
    patch({ widthPx: manualWidth.current });
  }
  function position(x: number, y: number) {
    const el = root.current!;
    editor.move({ x: clamp(x, left, right - el.offsetWidth), y: clamp(y, top, bottom - el.offsetHeight) });
  }
  function handle(kind: Grip) {
    return {
      onPointerDown(event: PointerEvent<HTMLButtonElement>) {
        if (event.button !== 0 || drag.current) return;
        event.preventDefault();
        const el = root.current!;
        drag.current = { id: event.pointerId, x: event.clientX, y: event.clientY,
          width: el.offsetWidth, left: el.offsetLeft, top: el.offsetTop };
        event.currentTarget.setPointerCapture(event.pointerId);
      },
      onPointerMove(event: PointerEvent<HTMLButtonElement>) {
        const origin = drag.current;
        if (origin?.id !== event.pointerId) return;
        const dx = event.clientX - origin.x;
        if (kind === "move") position(origin.left + dx, origin.top + event.clientY - origin.y);
        else resize(origin.width + dx);
      },
      onLostPointerCapture() { drag.current = null; },
      onKeyDown(event: KeyboardEvent<HTMLButtonElement>) {
        if (kind === "resize" && event.key === "Home") { event.preventDefault(); resize(null); return; }
        const dx = Number(event.key === "ArrowRight") - Number(event.key === "ArrowLeft");
        const dy = Number(event.key === "ArrowDown") - Number(event.key === "ArrowUp");
        if (!dx && !dy) return;
        event.preventDefault();
        const el = root.current!, step = event.shiftKey ? 10 : 2;
        if (kind === "move") position(el.offsetLeft + dx * step, el.offsetTop + dy * step);
        else resize(el.offsetWidth + (dx - dy) * step);
      },
    };
  }

  function keyDown(event: KeyboardEvent<HTMLDivElement>) {
    event.stopPropagation();
    if (composing.current || event.nativeEvent.isComposing || event.keyCode === 229) return;
    if (event.key === "Escape") {
      if (root.current?.querySelector(":popover-open")) return;
      event.preventDefault();
      onCancel();
    } else if ((event.ctrlKey || event.metaKey) && event.target === inputRef.current) {
      if (event.key === "Enter") { event.preventDefault(); onCommit(); return; }
      const key = formats.find(field => field[0] === event.key.toLowerCase());
      if (key) { event.preventDefault(); patch({ [key]: !draft[key] }); }
    }
  }

  return <div ref={root} className="text-edit-overlay inline-text-editor export-exclude"
    onPointerDown={stop} onMouseDown={stop} onMouseUp={stop} onClick={stop} onDoubleClick={stop}
    onWheel={stop} onContextMenu={stop} onKeyDown={keyDown}
    onBlur={event => {
      const el = event.currentTarget;
      if (el.contains(event.relatedTarget)) return;
      setTimeout(() => {
        if (el.isConnected && !el.contains(document.activeElement) && !el.querySelector(":popover-open")) onCommit();
      }, 0);
    }}>
    <textarea ref={inputRef} className="text-edit-input" rows={1} spellCheck={false}
      aria-label={t("drawing.textNote")} placeholder={t("drawing.textEdit.placeholder")}
      value={value} onChange={event => { userSized.current = true; onChange(event.target.value); }}
      onCompositionStart={() => { composing.current = true; }} onCompositionEnd={() => { composing.current = false; }}
      style={{ ...textStyle, backgroundColor: draft.bgColor || undefined, caretColor: color }} />
    <span ref={mirror} className="inline-text-measure" aria-hidden="true" style={textStyle}>{value}</span>
    <IconButton className="inline-text-move" label={t("drawing.textEdit.move")} icon={<StyleIcon name="drag" />} {...handle("move")} />
    <IconButton className="inline-text-resize" label={t("drawing.textEdit.resize")} icon={<span />}
      {...handle("resize")} onDoubleClick={() => resize(null)} />
    <div ref={bar} className="selected-drawing-style-bar inline-text-tools"
      onMouseDown={event => { if (!(event.target instanceof HTMLInputElement)) event.preventDefault(); }}>
      <div className="selected-drawing-style-bar-main">
        <ColorControl color={color} label={t("format.textColor")} onCommit={color => patch({ color })} textInputRef={inputRef} />
        <span className="drawing-toolbar-divider" />
        <IconButton size="sm" label={t("format.smaller")} icon={<span>−</span>} disabled={fontSize <= 8}
          onClick={() => patch({ fontSize: Math.max(8, fontSize - 1) })} />
        <output aria-label={t("drawing.settings.fontSize")}>{fontSize}</output>
        <IconButton size="sm" label={t("format.larger")} icon={<Icon name="plus" size={15} />} disabled={fontSize >= 200}
          onClick={() => patch({ fontSize: Math.min(200, fontSize + 1) })} />
        <span className="drawing-toolbar-divider" />
        {formats.map((field, index) => <IconButton key={field} size="sm" label={t(`format.${field}`)}
          pressed={!!draft[field]} icon={<span className={`drawing-format-glyph drawing-format-${field}`}>{["B", "I", "U"][index]}</span>}
          onClick={() => patch({ [field]: !draft[field] })} />)}
        <IconButton size="sm" label={t("format.bgColor")} pressed={!!draft.bgColor}
          onClick={() => patch({ bgColor: draft.bgColor ? null : originalBackground.current || getComputedStyle(root.current!).getPropertyValue("--surface-overlay").trim() })}
          icon={<svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinejoin="round">
            <path d="m3 11 8-8 8 8-8 8zM6 2l6 6M3 11h16M3 22h18" /><path fill="currentColor" d="M20 14q-4 5 0 5t0-5Z" />
          </svg>} />
        <span className="drawing-toolbar-divider" />
        <IconButton size="sm" label={t("workspace.cancel")} icon={<Icon name="close" size={15} />} onClick={() => onCancel()} />
        <Button size="sm" variant="primary" icon={<Icon name="check" size={15} />} onClick={() => onCommit()}>{t("drawing.textEdit.done")}</Button>
      </div>
    </div>
  </div>;
}
