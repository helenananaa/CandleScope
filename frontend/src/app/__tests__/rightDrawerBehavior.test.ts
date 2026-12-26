import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

const srcRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../..");
const drawerFiles = [
  "components/alerts/AlertsPanel.tsx",
  "features/indicators/IndicatorPanel.tsx",
  "features/chart-workspace/WorkspacePanel.tsx",
];

test("the three chart drawers share a single explicit-close surface", () => {
  for (const relativePath of drawerFiles) {
    const source = fs.readFileSync(path.join(srcRoot, relativePath), "utf8");
    assert.match(source, /<RightDrawer panel=/);
  }
  const drawer = fs.readFileSync(path.join(srcRoot, "components/RightDrawer.tsx"), "utf8");
  assert.match(drawer, /className="right-drawer-resize-handle"/);
  assert.match(drawer, /modalDrawer closeOnEscape=\{false\}/);
  assert.doesNotMatch(drawer, /right-drawer-overlay[^>]*on(?:Click|MouseDown|PointerDown)/);
  assert.match(drawer, /data-overlay-close="" onClick=\{onClose\}/);
});

test("the script editor keeps its own back action instead of a drawer close button", () => {
  const source = fs.readFileSync(path.join(srcRoot, "features/indicators/IndicatorPanel.tsx"), "utf8");
  assert.match(source, /customHeader=\{editing\}/);
  assert.match(source, /onBack=\{handleEditorBack\}/);
});

test("workspace Escape handling only cancels an active rename", () => {
  const source = fs.readFileSync(
    path.join(srcRoot, "features/chart-workspace/WorkspacePanel.tsx"),
    "utf8",
  );
  assert.match(source, /event\.key !== "Escape" \|\| !editingName/);
  assert.doesNotMatch(source, /event\.key !== "Escape"\) return;[\s\S]{0,260}onClose\(\)/);
});
