import assert from "node:assert/strict";
import test from "node:test";
import { AppCommandRegistry } from "../app-control/commandRegistry.js";
import type { ControlRequest } from "../app-control/controlModel.js";
import { settingsPanelCommands, type SettingsPanelControl } from "./settingsPanelCommands.js";

function fixture(state: Partial<SettingsPanelControl> = {}) {
  const calls: string[] = [];
  const panel: SettingsPanelControl = { controlId: "s1", activeCategory: "network", allowedCategories: ["appearance", "network", "plugins"],
    backendFeaturesEnabled: true, dataWorkbenchEnabled: true, dataWorkbenchOpen: false, pluginBusy: false, unsavedChanges: false,
    selectCategory: (category) => calls.push(`category:${category}`), setDataWorkbenchOpen: (open) => calls.push(`workbench:${open}`),
    requestClose: () => calls.push("requestClose"), ...state };
  const registry = new AppCommandRegistry();
  registry.register(settingsPanelCommands(panel));
  const execute = (command: string, args = {}): ControlRequest => ({ id: command, method: "app.execute", params: { windowId: "w", groupId: "settings-panel:s1",
    command, args, requestId: command, expectedContext: registry.list()[0]!.contextToken } });
  const catalog = (name: string) => registry.list()[0]!.commands.find((row) => row.name === name) as { available: boolean; unavailableReason?: string };
  return { registry, panel, calls, execute, catalog };
}

test("close goes through the dialog's own close path when nothing is pending", async () => {
  const f = fixture();
  assert.equal(f.catalog("close").available, true);
  const result = await f.registry.execute(f.execute("close"), "w");
  assert.equal(result.state, "applied");
  assert.deepEqual(f.calls, ["requestClose"]);
});

test("close is refused, not discarded, with unsaved proxy edits or during plugin work", async () => {
  for (const [state, reason] of [[{ unsavedChanges: true }, "SETTINGS_UNSAVED_CHANGES"], [{ pluginBusy: true, unsavedChanges: true }, "SETTINGS_PLUGIN_BUSY"]] as const) {
    const f = fixture(state);
    assert.deepEqual([f.catalog("close").available, f.catalog("close").unavailableReason], [false, reason]);
    const result = await f.registry.execute(f.execute("close"), "w");
    assert.deepEqual([result.state, result.code, result.message, result.readiness], ["failed", "COMMAND_REJECTED", reason, "not-applied"]);
    assert.deepEqual(f.calls, []);
    const snapshot = (await f.registry.execute({ id: "read", method: "app.query", params: { windowId: "w", groupId: "settings-panel:s1", command: "inspect" } }, "w")).snapshot as Record<string, unknown>;
    assert.deepEqual([snapshot.unsavedChanges, snapshot.pluginBusy], [true, reason === "SETTINGS_PLUGIN_BUSY"]);
  }
});

test("categories stay put during plugin work, like the dialog's disabled navigation", async () => {
  const busy = fixture({ pluginBusy: true, activeCategory: "plugins" });
  assert.equal((await busy.registry.execute(busy.execute("category", { category: "network" }), "w")).message, "SETTINGS_PLUGIN_BUSY");
  assert.deepEqual(busy.calls, []);
  const idle = fixture();
  assert.equal((await idle.registry.execute(idle.execute("category", { category: "plugins" }), "w")).state, "applied");
  assert.deepEqual(idle.calls, ["category:plugins"]);
});
