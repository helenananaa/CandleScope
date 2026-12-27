import { Menu, type MenuItem } from "../../components/ui/index.js";
import { t } from "../../i18n/index.js";
import type { DrawingDocument } from "./core/drawingDocument.js";
import type { DrawingObjectApi } from "./drawingObjectApi.js";

export interface DrawingContextMenu {
  x: number;
  y: number;
  id: string;
  document: DrawingDocument;
  path?: { vertex: boolean; disabled: boolean; apply(): void };
  host?: HTMLElement;
}

export default function DrawingLayerMenu({ menu, onClose, reorder }: {
  menu: DrawingContextMenu;
  onClose(): void;
  reorder: DrawingObjectApi["reorderObject"];
}) {
  const { document, id, path, host } = menu;
  const index = document.zOrder.indexOf(id);
  const items: MenuItem[] = [];
  if (path) items.push({
    id: "path-vertex", label: t(path.vertex ? "drawing.path.remove" : "drawing.path.insert"),
    disabled: path.disabled, onSelect: path.apply,
  });
  items.push({
    id: "above-chart", label: t("drawing.layers.above"), separatorBefore: !!path,
    disabled: index >= document.chartIndex, onSelect: () => reorder(id, "above-chart", document),
  }, {
    id: "below-chart", label: t("drawing.layers.below"),
    disabled: index < document.chartIndex, onSelect: () => reorder(id, "below-chart", document),
  });
  return <Menu open anchorPoint={{ x: menu.x, y: menu.y }} onClose={onClose}
    {...(host ? { portalHost: host } : {})} label={t("drawing.objects.title")} items={items} />;
}
