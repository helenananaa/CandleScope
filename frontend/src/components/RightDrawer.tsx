import type { KeyboardEventHandler, ReactNode } from "react";
import { t } from "../i18n/index.js";
import { useRightDrawerResize } from "../shared/useRightDrawerResize.js";
import { Icon } from "./icons/Icon.js";
import { IconButton } from "./ui/Button.js";
import { OverlayLayer } from "./ui/Overlays.js";

const sizes = {
  indicator: { initialWidth: 400, minWidth: 350 },
  alert: { initialWidth: 520, minWidth: 430 },
  workspace: { initialWidth: 430, minWidth: 360 },
};

interface RightDrawerProps {
  panel: keyof typeof sizes;
  title: string;
  label?: string;
  closeLabel: string;
  onClose(): void;
  onKeyDown?: KeyboardEventHandler<HTMLElement>;
  status?: ReactNode;
  /** The script editor supplies its own header and back action. */
  customHeader?: boolean;
  children: ReactNode;
}

/** Chart management drawers stay open until explicitly dismissed. */
export function RightDrawer({ panel, title, label, closeLabel, onClose, onKeyDown, status,
  customHeader, children }: RightDrawerProps) {
  const { width, isResizing, resizeHandleProps } = useRightDrawerResize({
    ...sizes[panel], storageKey: `candlescope-${panel}-drawer-width`,
  });
  return (
    <OverlayLayer kind="drawer" side="right" modalDrawer closeOnEscape={false} onClose={onClose}>
      <div className={`${panel}-panel-overlay right-drawer-overlay${isResizing ? " is-resizing" : ""}`}>
        <aside className={`${panel}-panel right-drawer`} role="dialog" aria-modal="true"
          aria-label={label ?? title} onKeyDown={onKeyDown} style={{ width }}>
          <div {...resizeHandleProps} className="right-drawer-resize-handle" aria-label={t("rail.resizeWidth")} />
          {!customHeader && (
            <header className="right-drawer-header">
              <div className="right-drawer-heading">
                <h3>{title}</h3>
                {status}
              </div>
              <IconButton className={panel === "indicator" ? "indicator-panel-close" : undefined}
                label={closeLabel} icon={<Icon name="close" size={16} />} data-overlay-close="" onClick={onClose} />
            </header>
          )}
          {children}
        </aside>
      </div>
    </OverlayLayer>
  );
}
