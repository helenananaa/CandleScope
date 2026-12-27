import { useLayoutEffect } from "react";
import { createPortal } from "react-dom";
import { coverDesktopCaption } from "./chartAppearanceSettings.js";

/** A non-interactive image of the Windows caption below a modal backdrop.
 * The actual minimize, maximize and close targets remain owned by Electron. */
export function DesktopModalCaption({ nativeDialog = false }: { nativeDialog?: boolean }) {
  useLayoutEffect(coverDesktopCaption, []);
  if (typeof window === "undefined" || !window.candlescopeDesktop?.integratedTitleBar) return null;
  const caption = (
    <div className="desktop-modal-caption" aria-hidden="true">
      <svg width="12" height="12" viewBox="0 0 12 12"><path d="M1 6.5h10" /></svg>
      <svg width="12" height="12" viewBox="0 0 12 12"><rect x="1.5" y="1.5" width="9" height="9" rx="1" /></svg>
      <svg width="12" height="12" viewBox="0 0 12 12"><path d="m1.5 1.5 9 9m0-9-9 9" /></svg>
    </div>
  );
  // showModal() puts the dialog above its ::backdrop. Keep the caption below
  // it, outside the dialog and any clipping or transformed chart ancestors.
  return nativeDialog ? createPortal(caption, document.body) : caption;
}
