import type { PluginCommandContribution, PluginRegistries } from "./pluginPlatformTypes.js";

export const EMPTY_PLUGIN_REGISTRIES: PluginRegistries = { commandPalette: [] };

/** The command palette lists the commands of active unified plugins, by id. */
export function buildPluginRegistries(
  unifiedCommands: PluginCommandContribution[] = [],
): PluginRegistries {
  if (unifiedCommands.length === 0) return EMPTY_PLUGIN_REGISTRIES;
  return {
    commandPalette: [...unifiedCommands].sort((left, right) => left.id.localeCompare(right.id)),
  };
}
