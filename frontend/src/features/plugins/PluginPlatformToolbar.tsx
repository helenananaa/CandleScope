import type { PluginPlatformRuntime } from "./pluginPlatformTypes.js";
import { t } from "../../i18n/index.js";
import { useLocale } from "../../i18n/useLocale.js";
import { ControlButton } from "../../components/ui/index.js";

/** Opens the command palette when an active unified plugin offers commands. */
export default function PluginPlatformToolbar({ runtime }: { runtime: PluginPlatformRuntime }) {
  useLocale();
  if (runtime.view.registries.commandPalette.length === 0) return null;
  return (
    <div className="plugin-toolbar" data-plugin-slot="topToolbar">
      <ControlButton size="sm" data-plugin-command-palette onClick={runtime.actions.openPalette}>
        {t("plugin.host.commands")}
      </ControlButton>
    </div>
  );
}
