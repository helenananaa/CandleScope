/**
 * drawingKeyboardController — keyboard lifecycle for drawings.
 *
 * Handles the global Escape / Delete / Backspace shortcuts for the active
 * drawing tools and the current selection. Extracted from the main interaction
 * controller so keyboard handling is not interleaved with pointer drawing.
 *
 * Escape cancels an in-progress placement or clears the current selection;
 * Delete / Backspace removes the selected drawing (unless an input is focused).
 * Text-edit keystrokes are intentionally not intercepted here — while a text
 * editor is active (editingTextIdRef set) this handler bails out early.
 */
import { useEffect } from "react";
import { hasOpenOverlay } from "../../components/ui/overlay/overlayRuntime.js";
import type { Dispatch, MutableRefObject, SetStateAction } from "react";
import { EMPTY_SELECTED_TEXT_UI } from "./drawingSelectionController.js";
import type { SelectedTextUi } from "./drawingSelectionController.js";
import type { DrawingPrimitive } from "./drawingTypes.js";
import type { DrawingCommand } from "./core/drawingCommands.js";
import { ownsDrawingKeyboard } from "./drawingKeyboardOwnership.js";

export interface UseDrawingKeyboardOptions {
  active: boolean;
  chartContainerRef: MutableRefObject<HTMLElement | null>;
  anchorDataRef: MutableRefObject<unknown | null>;
  beforeTerminalMutation(): boolean;
  selectedIdRef: MutableRefObject<string | null>;
  editingTextIdRef: MutableRefObject<string | null>;
  primitivesRef: MutableRefObject<DrawingPrimitive[]>;
  removePreview(): boolean;
  deselectAll(): void;
  detachPrim(primitive: DrawingPrimitive): boolean | void;
  persistDrawings(commands: readonly DrawingCommand[]): boolean | void;
  setSelectedPrimId: Dispatch<SetStateAction<string | null>>;
  setSelectedTextUi: Dispatch<SetStateAction<SelectedTextUi>>;
  hasActiveFreehandStroke?: (() => boolean) | null;
  cancelActiveFreehandStroke?: (() => boolean) | null;
  hasActiveInteractionGesture?: (() => boolean) | null;
  cancelActiveInteractionGesture?: (() => boolean) | null;
  exitObjectEditing?: (() => boolean) | null;
  pathDraftKey?: (key: "Enter" | "Backspace" | "Escape") => boolean;
  deleteSelected?: (() => void) | null;
}

export function handleDrawingEscape({
  hasActiveFreehandStroke,
  cancelActiveFreehandStroke,
  hasAnchor,
  hasSelection,
  removePreview,
  deselectAll,
  preventDefault,
  hasActiveInteractionGesture = false,
  cancelActiveInteractionGesture = () => true,
  exitObjectEditing = () => false,
}: Readonly<{
  hasActiveFreehandStroke: boolean;
  cancelActiveFreehandStroke(): boolean;
  hasAnchor: boolean;
  hasSelection: boolean;
  removePreview(): void;
  deselectAll(): void;
  preventDefault(): void;
  hasActiveInteractionGesture?: boolean;
  cancelActiveInteractionGesture?: () => boolean;
  exitObjectEditing?: () => boolean;
}>): void {
  if (hasActiveFreehandStroke) {
    cancelActiveFreehandStroke();
    preventDefault();
    return;
  }
  if (exitObjectEditing()) {
    preventDefault();
    return;
  }
  if (hasActiveInteractionGesture) {
    cancelActiveInteractionGesture();
    preventDefault();
    return;
  }
  if (hasAnchor) removePreview();
  else if (hasSelection) deselectAll();
}

export function subscribeDrawingKeyboard({
  active,
  chartContainerRef,
  anchorDataRef,
  beforeTerminalMutation,
  selectedIdRef,
  editingTextIdRef,
  primitivesRef,
  removePreview,
  deselectAll,
  detachPrim,
  persistDrawings,
  setSelectedPrimId,
  setSelectedTextUi,
  hasActiveFreehandStroke = null,
  cancelActiveFreehandStroke = null,
  hasActiveInteractionGesture = null,
  cancelActiveInteractionGesture = null,
  pathDraftKey,
  deleteSelected = null,
  exitObjectEditing = null,
}: UseDrawingKeyboardOptions): (() => void) | undefined {
  const container = chartContainerRef.current;
  if (!active || !container) return undefined;
  const document = container.ownerDocument;
  const elementClass = document.defaultView?.Element;

  const handleKeyDown = (e: KeyboardEvent): void => {
    // Don't intercept if editing text
    if (editingTextIdRef.current || e.defaultPrevented || !ownsDrawingKeyboard(container)) return;

    if ((e.key === "Escape" || e.key === "Backspace" || e.key === "Enter") && !hasOpenOverlay()
      && !(elementClass && e.target instanceof elementClass && e.target.closest('dialog, input, textarea, select, [contenteditable="true"]'))
      && pathDraftKey?.(e.key)) {
      e.preventDefault();
      e.stopPropagation();
      return;
    }

    if (e.key === "Escape") {
      // Editors own their Escape, and an open drawer or dialog closes first; closing a panel must not also exit the tool.
      if (hasOpenOverlay()) return;
      if (elementClass && e.target instanceof elementClass && e.target.closest('dialog, input, textarea, select, [contenteditable="true"]')) return;
      handleDrawingEscape({
        exitObjectEditing: () => exitObjectEditing?.() === true,
        hasActiveFreehandStroke: hasActiveFreehandStroke?.() === true,
        cancelActiveFreehandStroke: () => cancelActiveFreehandStroke?.() !== false,
        hasActiveInteractionGesture: hasActiveInteractionGesture?.() === true,
        cancelActiveInteractionGesture: () => cancelActiveInteractionGesture?.() !== false,
        hasAnchor: anchorDataRef.current !== null,
        hasSelection: selectedIdRef.current !== null,
        removePreview,
        deselectAll,
        preventDefault: () => e.preventDefault(),
      });
    }
    if ((e.key === "Delete" || e.key === "Backspace") && selectedIdRef.current) {
      // Don't delete if focused on an input
      if (document.activeElement?.tagName === "INPUT" || document.activeElement?.tagName === "TEXTAREA") return;
      if (deleteSelected) {
        deleteSelected();
        e.preventDefault();
        return;
      }
      // This terminal barrier retires transient credentials and verifies the
      // rendered symbol owns the active document before detach can happen.
      if (!beforeTerminalMutation()) return;

      const id = selectedIdRef.current;
      const idx = primitivesRef.current.findIndex((p) => p.id === id);
      if (idx >= 0) {
        const primitive = primitivesRef.current[idx];
        if (!primitive) return;
        if (primitive._series && detachPrim(primitive) === false) return;
        primitivesRef.current.splice(idx, 1);
        if (persistDrawings([Object.freeze({ type: "delete", id })]) === false) return;
      }
      selectedIdRef.current = null;
      setSelectedPrimId(null);
      setSelectedTextUi(EMPTY_SELECTED_TEXT_UI);
    }
  };

  document.addEventListener("keydown", handleKeyDown);
  return () => document.removeEventListener("keydown", handleKeyDown);
}

export function useDrawingKeyboard(options: UseDrawingKeyboardOptions): void {
  useEffect(() => subscribeDrawingKeyboard(options), [options]);
}

export default useDrawingKeyboard;
