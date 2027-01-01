import { createRoot } from "react-dom/client";
import { useState } from "react";
import { MarketplacePanel } from "../../features/plugins/PluginManagementSections.js";
import { activatePluginMarketplaceRelease, applyPluginMarketplaceRelease, fetchPluginMarketplaceCatalog,
  fetchPluginMarketplaceStatus, preparePluginMarketplaceRelease, refreshPluginMarketplace } from "../../features/plugins/pluginPlatformApi.js";
import type { PluginPlatformRuntime } from "../../features/plugins/pluginPlatformTypes.js";
import { structuralMock } from "../testHelpers.js";

export async function checkMarketUpdates(host: { sessionToken: string; csrfToken: string; marketplace: string }) {
  window.__CANDLESCOPE_PLUGIN_MANAGEMENT_V1__ = {
    apiBase: host.marketplace + "/api/v2/plugins", sessionToken: host.sessionToken, csrfToken: host.csrfToken,
  };
  const original = window.fetch;
  // The integration server, not the normal desktop port, owns the public catalog.
  window.fetch = (url, init) => {
    const parsed = new URL(String(url), location.href);
    return original(parsed.pathname.endsWith("/marketplace/catalog") ? host.marketplace + parsed.pathname : url, init);
  };
  const root = createRoot(document.getElementById("checks")!);
  let error: Error | null = null;
  const find = (selector: string) => document.querySelector<HTMLElement>(selector);
  const snapshot = () => Promise.all([fetchPluginMarketplaceCatalog(), fetchPluginMarketplaceStatus()]);
  async function until(test: () => boolean, why: string) {
    const end = performance.now() + 30000;
    while (!test()) {
      if (error) throw error;
      if (performance.now() > end) throw Error(why + " · " + document.body.innerText.slice(0, 480));
      await new Promise(resolve => setTimeout(resolve, 15));
    }
  }
  async function click(selector: string) {
    await until(() => !!find(selector + ":enabled"), selector);
    find(selector + ":enabled")!.click();
  }
  async function confirm() {
    const dialog = '[role="alertdialog"]';
    await until(() => !!find(dialog), "Missing approval dialog");
    const actions = find(dialog)!.querySelectorAll<HTMLButtonElement>("button");
    actions[actions.length - 1]!.click();
    await until(() => !find(dialog), "Approval did not close");
  }
  try {
    const initial = await snapshot();
    function Panel() {
      const [[catalog, status], set] = useState(initial);
      const [busy, setBusy] = useState<string | null>(null);
      const runtime = structuralMock<PluginPlatformRuntime>({
        view: { managementAvailable: true, marketplaceCatalog: catalog },
        actions: { refreshMarketplace: refreshPluginMarketplace, prepareMarketplaceRelease: preparePluginMarketplaceRelease,
          applyMarketplaceRelease: applyPluginMarketplaceRelease, activateMarketplaceRelease: activatePluginMarketplaceRelease,
          refresh: async () => {} },
      });
      return <div className="plugin-center">
        <MarketplacePanel runtime={runtime} status={status} busy={busy} run={async (key, operation) => {
          try { setBusy(key); await operation(); set(await snapshot()); }
          catch (cause) { error = cause instanceof Error ? cause : new Error(String(cause)); }
          finally { setBusy(null); }
        }} />
      </div>;
    }
    root.render(<Panel />);
    await click("[data-marketplace-refresh]");
    await click("[data-marketplace-prepare]");
    await until(() => !!find("[data-market-scope]"), "Missing scope");
    if (!find("[data-market-scope]")!.innerText.includes("volume")) throw Error("Incomplete permission review");
    await click("[data-marketplace-apply]");
    const start = performance.now();
    await click("[data-marketplace-activate]");
    await confirm();
    const auto = "[data-market-auto]";
    await until(() => !!find(auto + ' button[aria-pressed="false"]:enabled'), "Unexpected enrollment");
    const installMs = Math.round(performance.now() - start);
    await click(auto + " button");
    await confirm();
    const at = performance.now();
    await click("[data-market-check]");
    await until(() => !!find('[data-update-state="updated"]') && find(auto)!.innerText.includes("1.0.1"), "Update did not settle");
    const updateMs = Math.round(performance.now() - at);
    await click("[data-market-check]");
    await until(() => !!find('[data-update-state="review"]'), "Silent expansion");
    if (!find(auto)!.innerText.includes("1.0.1")) throw Error("Unapproved upgrade");
    await click("[data-market-check]");
    await until(() => !!find("[data-market-check]:enabled"), "Revocation still pending");
    await click(auto + " button");
    await until(() => !!find(auto + ' button[aria-pressed="false"]') && !!find("[data-market-check]:disabled"), "Disable failed");
    return { installMs, updateMs, checks: 3 };
  } finally {
    root.unmount();
    window.fetch = original;
  }
}
