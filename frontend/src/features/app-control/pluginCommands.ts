import type { JsonValue, PluginPlatformRuntime } from "../plugins/pluginPlatformTypes.js";
import { command, type ControlCommandGroup } from "./commandRegistry.js";
import { bool, choice, empty, object, optional, record, text } from "./commandSchema.js";

/**
 * Plugin center commands for workflow control. Platform v2 installations are listed
 * read-only (ADR-PLUGIN-001 P4): only marketplace updates and unified commands act.
 */
export function pluginCommands(id: string, runtime: PluginPlatformRuntime): ControlCommandGroup {
  const { view: v, actions: a } = runtime;
  const manageable = () => v.managementAvailable;
  const plugin = (id: string) => { if (!v.catalog?.plugins.some((row) => row.id === id)) throw new Error("PLUGIN_UNAVAILABLE"); return id; };
  const target = object({ pluginId: text(128) });
  const state = () => ({ market: v.marketIdentity, catalog: v.catalog, marketplace: v.marketplaceCatalog, registries: v.registries,
    loading: v.loading, error: v.error, managementAvailable: v.managementAvailable, notice: v.notice,
    surfaces: { manager: v.managerOpen, palette: v.paletteOpen } });
  return { id: `plugins:${id}`, title: "Plugin management and declared commands", context: () => ({ market: v.marketIdentity, revision: v.catalog?.platform.registryRevision, loading: v.loading }), snapshot: state, commands: [
    command("refresh", "Refresh plugin catalogs and runtime state.", empty, () => a.refresh()),
    command("surface", "Open/close plugin UI surfaces.", object({ surface: choice(["manager", "palette"]), open: bool }), ({ surface, open }) => {
      if (surface === "manager") return open ? a.openManager() : a.closeManager();
      return open ? a.openPalette() : a.closePalette();
    }),
    command("invoke", "Invoke only an available command of an active unified plugin. Its schema and user-action checks still apply.", object({ id: text(128), input: optional(record) }), ({ id, input }) => {
      if (!v.registries.commandPalette.some((row) => row.id === id && row.available)) throw new Error("PLUGIN_COMMAND_UNAVAILABLE");
      return a.invokeCommand(id, input as Record<string, JsonValue> | undefined);
    }),
    command("detail", "Read a listed plugin's management, permission and trust status.", target, ({ pluginId }) => a.loadDetail(plugin(pluginId)), { readOnly: true, available: manageable }),
    command("marketplaceStatus", "Read marketplace status.", empty, () => a.loadMarketplaceStatus(), { readOnly: true, available: manageable }),
    command("refreshMarketplace", "Refresh a marketplace using the UI management action.", object({ marketplaceId: text(128) }), ({ marketplaceId }) => a.refreshMarketplace(marketplaceId), { available: manageable }),
    command("prepareMarketplace", "Prepare a marketplace release; does not activate it.", object({ pluginId: text(128), version: text(128) }), ({ pluginId, version }) => a.prepareMarketplaceRelease(pluginId, version), { available: manageable }),
    command("applyMarketplace", "Apply a prepared marketplace release with existing supply-chain guards.", target, ({ pluginId }) => a.applyMarketplaceRelease(pluginId), { available: manageable }),
    command("activateMarketplace", "Activate a prepared marketplace release.", target, ({ pluginId }) => a.activateMarketplaceRelease(pluginId), { available: manageable }),
  ] };
}
