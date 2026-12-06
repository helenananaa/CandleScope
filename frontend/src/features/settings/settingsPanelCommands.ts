import { command, type ControlCommandGroup } from "../app-control/commandRegistry.js";
import { bool, choice, empty, object } from "../app-control/commandSchema.js";
import type { SettingsCategory } from "./settingsTypes.js";

export interface SettingsPanelControl {
    controlId: string;
    activeCategory: SettingsCategory;
    allowedCategories: readonly SettingsCategory[];
    backendFeaturesEnabled: boolean;
    dataWorkbenchEnabled: boolean;
    dataWorkbenchOpen: boolean;
    pluginBusy: boolean;
    unsavedChanges: boolean;
    selectCategory(category: SettingsCategory): void;
    setDataWorkbenchOpen(open: boolean): void;
    /** The dialog's own close path; it asks before discarding unsaved edits. */
    requestClose(): void;
}

/**
 * Settings as AI control sees it. Commands never discard what the user has not saved: closing
 * with unsaved proxy edits or during plugin work is refused with a reason, for the user to resolve.
 */
export function settingsPanelCommands(panel: SettingsPanelControl): ControlCommandGroup {
    const closeBlocked = () => panel.pluginBusy ? "SETTINGS_PLUGIN_BUSY" : panel.unsavedChanges ? "SETTINGS_UNSAVED_CHANGES" : null;
    return { id: `settings-panel:${panel.controlId}`, title: "Settings categories and tools",
        context: () => ({ activeCategory: panel.activeCategory, dataWorkbenchOpen: panel.dataWorkbenchOpen }),
        snapshot: () => ({ activeCategory: panel.activeCategory, allowedCategories: panel.allowedCategories, backendFeaturesEnabled: panel.backendFeaturesEnabled,
            dataWorkbenchEnabled: panel.dataWorkbenchEnabled, dataWorkbenchOpen: panel.dataWorkbenchOpen, pluginBusy: panel.pluginBusy, unsavedChanges: panel.unsavedChanges }),
        commands: [
            command("category", "Select an available settings category. Refused while a plugin operation runs (SETTINGS_PLUGIN_BUSY).", object({ category: choice(["appearance", "network", "exchanges", "dataSources", "data", "plugins", "about"]) }), ({ category }) => {
                if (!panel.allowedCategories.includes(category) || (!panel.backendFeaturesEnabled && category !== "appearance" && category !== "about")) throw new Error("CATEGORY_UNAVAILABLE");
                panel.selectCategory(category);
            }, { unavailableReason: () => panel.pluginBusy ? "SETTINGS_PLUGIN_BUSY" : null }),
            command("dataWorkbench", "Open/close the data workbench.", object({ open: bool }), ({ open }) => panel.setDataWorkbenchOpen(open), { available: () => panel.dataWorkbenchEnabled && panel.backendFeaturesEnabled }),
            command("close", "Close settings. Refused while the network proxy form has unsaved edits (SETTINGS_UNSAVED_CHANGES: ask the user to save or discard them) or a plugin operation runs (SETTINGS_PLUGIN_BUSY).", empty,
                () => panel.requestClose(), { unavailableReason: closeBlocked }),
        ] };
}
