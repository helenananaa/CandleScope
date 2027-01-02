import { flushSync } from "react-dom";
import { createRoot } from "react-dom/client";
import { useChartPresentations } from "../../features/plugins/useChartPresentations.js";
import UnifiedPluginManager from "../../features/extensions/UnifiedPluginManager.js";
import { unifiedManagementRequest } from "../../features/plugins/pluginPlatformApi.js";

import { getUnifiedState, refreshUnified } from "../../features/extensions/unifiedRuntime.js";
const find = (selector: string) => document.querySelector<HTMLElement>(selector);
async function until(check: () => boolean, message: string) {
  const end = performance.now() + 8000;
  while (!check()) {
    if (performance.now() > end) throw Error(message + " · " + document.body.innerText.slice(-640));
    await new Promise(resolve => setTimeout(resolve, 20));
  }
}

export async function checkMethodWorkspaces(host: { sessionToken: string; csrfToken: string; revision: number; workspaces: string; surfaces?: boolean }) {
  const desk = host.surfaces ? "example.research-board" : "example.metrics-desk";
  const market: string[] = [];
  window.__CANDLESCOPE_PLUGIN_MANAGEMENT_V1__ = {
    apiBase: host.workspaces + "/api/v2/plugins", sessionToken: host.sessionToken, csrfToken: host.csrfToken,
  };
  const root = createRoot(document.getElementById("checks")!);
  const original = window.fetch;
  const stats = { samples: 0, commands: 0, leases: 0, renewals: 0, closes: 0, queries: 0 };
  window.fetch = async (url, init) => {
    const path = new URL(String(url), location.href).pathname;
    if (path.endsWith("/diagnostics")) stats.samples++;
    if (/service\/(read|command)$/.test(path)) {
      const body = JSON.parse(String(init?.body)) as { action: string };
      if (body.action === "command") stats.commands++;
      if (body.action === "open") stats.leases++;
      if (body.action === "next") stats.renewals++;
      if (body.action === "close") stats.closes++;
      if (body.action === "query") stats.queries++;
    }
    return original(url, init);
  };
  function Layout({ live }: { live: boolean }) {
    const menu = useChartPresentations({
      onMarket: target => market.push(target.symbol),
      scope: "methods:demo", enabled: true, chartType: "candlestick", mode: live ? "live" : "reference",
      interval: "1d", market: { exchange: "binance", marketType: "spot", symbol: "BTCUSDT" }, series: null,
    });
    return <>
      <div id="preview">{menu.control}<UnifiedPluginManager /></div>
      <div id="chart">{menu.panels}</div>
    </>;
  }
  const show = (id: number, live = true) => flushSync(() => root.render(<Layout key={id} live={live} />));
  const review = (id: string, owner = desk) =>
    '[data-extension-id="' + owner + '"] [data-series-link="' + desk + ':use-' + id + '"]';
  const widget = (id: string) => '[data-widget="' + id + '"]';
  const value = (id: string) => find(widget(id) + " .ext-method-metrics")?.textContent ?? "";
  async function approve(id: string) {
    // The chart and the management catalog load independently. A rendered
    // widget does not mean its provider review is already interactive.
    const pending = review(id) + '[data-service-state="pending"]';
    const checkbox = pending + " input[type=checkbox]:enabled";
    await until(() => !!find(checkbox), "Missing consent control " + id);
    if (!find(pending + " button:disabled")) throw Error("Could grant before consent " + id);
    find(checkbox)!.click();
    await until(() => !!find(review(id) + " button:enabled"), "Missing approval " + id);
    find(review(id) + " button:enabled")!.click();
    await until(() => !!find(review(id) + '[data-service-state="approved"]'), "Approval failed " + id);
  }
  try {
    if (host.surfaces) {
      await refreshUnified();
      if (getUnifiedState().views.length !== 2) throw Error("No signed realm " + JSON.stringify(getUnifiedState().errors));
    }
    show(1);
    await until(() => !!find(".ext-view-menu"), "Workspace unavailable");
    find(".ext-view-menu")!.click();
    await until(() => !!find('[role="menuitemcheckbox"]'), "No workspace menu item");
    find('[role="menuitemcheckbox"]')!.click();
    await until(() => !!find(widget("summary")), "Failed to open workspace");
    if (stats.queries || find("[data-workspace-command]")) throw Error("Called before approval");
    const start = performance.now();
    if (host.surfaces) {
      if (find("iframe") || find("[data-surface-start]")) throw Error("Unapproved document started");
      await approve("compare");
      await approve("pulse");
      const ranking = widget("compare");
      const pulse = widget("pulse");
      await until(() => !!find(ranking + " [data-surface-start]"), "Missing separate consent");
      if (find("iframe") || stats.leases || stats.queries) throw Error("Document started on grant");
      find(ranking + " [data-surface-start]")!.click();
      await until(() => !!find(ranking + " iframe"), "No frame");
      const frame = find(ranking + " iframe") as HTMLIFrameElement;
      if (frame.sandbox.value !== "allow-scripts" || frame.contentDocument || frame.referrerPolicy !== "no-referrer")
        throw Error("Unexpected frame environment");
      window.postMessage({ type: "select", row: 0, symbol: "UNTRUSTED" }, "*");
      const choice = ranking + " [data-surface-locate]";
      await until(() => !!find(choice)?.textContent?.includes("ETHUSDT"), "Missing sorted result");
      if (market.length || stats.commands || find(ranking + " table")?.textContent?.includes("sample"))
        throw Error("Page executed a command or received a hidden field");
      const expand = find("[data-workspace-expand]")!;
      expand.click();
      await until(() => !!find("[data-workspace-wide]"), "Cannot expand workspace");
      expand.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
      await until(() => !find("[data-workspace-wide]"), "Cannot leave expanded mode");
      if (find(ranking + " iframe") !== frame) throw Error("Resizing replaced the authorized page");
      const firstMs = Math.round(performance.now() - start);
      find(choice)!.click();
      await until(() => market.join() === "ETHUSDT", "Host did not confirm the pinned market");
      await until(() => !!find(pulse + " [data-surface-start]"), "No Canvas prompt");
      find(pulse + " [data-surface-start]")!.click();
      await until(() => !!find(pulse + ' [data-surface-revision="2"] .ext-surface-choice'), "No Canvas renewal");
      if (find(pulse + " [data-surface-locate]")) throw Error("Unmapped row could drive chart");
      const oldChoice = find(choice)!;
      find("[data-workspace-refresh]")!.click();
      await until(() => !!find(ranking + ' [data-surface-revision="2"]') && !!find(choice), "Query did not refresh");
      if (find(ranking + " iframe") !== frame || Number(stats.leases) !== 1 || !find(pulse + " iframe"))
        throw Error("Query refresh restarted the page or the stream");
      oldChoice.click();
      const authorizedChoice = find(choice)!;
      await until(() => !!find(review("compare", "example.research-source") + " button:enabled"), "Missing compare revoke");
      find(review("compare", "example.research-source") + " button")!.click();
      await until(() => !find(ranking + " iframe") && !find(choice), "Revoked page still visible");
      authorizedChoice.click();
      if (!find(pulse + " iframe")) throw Error("Unrelated subscription was lost");
      find(pulse + " [data-surface-stop]")!.click();
      await until(() => !find("iframe") && stats.closes === 1, "Lease not closed");
      show(2);
      await until(() => !!find(pulse + " [data-surface-start]"), "No workspace restore");
      if (market.join() !== "ETHUSDT" || find("iframe") || stats.commands || Number(stats.leases) !== 1)
        throw Error("Stale command, view, or automatic subscription");
      find(pulse + " [data-surface-start]")!.click();
      await until(() => !!find(pulse + ' .ext-surface-choice'), "Manual restart failed");
      await until(() => !!find(review("pulse", "example.research-source") + " button:enabled"), "Missing pulse revoke");
      find(review("pulse", "example.research-source") + " button")!.click();
      await until(() => !find("iframe") && !find("[data-surface-start]"), "Revoked subscription stayed open");
      return { market, firstMs, ...stats };
    }
    const group = '[data-extension-id="' + desk + '"] [data-read-group]';
    await until(() => !!find(group), "Missing batch of read approvals");
    find(group + " summary")!.click();
    if (!find(group + " button:disabled") || document.querySelectorAll(group + " > .extension-series > .extension-ledger").length !== 2)
      throw Error("Unexpected batch scopes or implicit consent");
    find(group + " input[type=checkbox]")!.click();
    await until(() => !!find(group + " button:enabled"), "Read group cannot be confirmed");
    find(group + " button:enabled")!.click();
    await until(() => ["summary", "compare"].every(id => !!find(review(id) + '[data-service-state="approved"]')),
      "Approval did not cover both visible reads");
    await until(() => value("summary").includes("43"), "No initial value");
    const firstMs = Math.round(performance.now() - start);
    if (find("[data-workspace-stream]")) throw Error("Implicit subscription grant");
    for (const id of ["pulse", "anchor"]) await approve(id);
    await until(() => !!find(".ext-method-table"), "No comparison");
    find("[data-workspace-command]")!.click();
    await until(() => value("anchor").includes("43"), "Command failed");
    const asset = find('[data-workspace-control="asset"]') as HTMLSelectElement;
    asset.value = "1";
    asset.dispatchEvent(new Event("change", { bubbles: true }));
    await until(() => value("summary").includes("ETH") && value("summary").includes("25")
      && value("summary").includes("43"), "Inputs or saved reference not linked");
    find("[data-workspace-stream]")!.click();
    await until(() => !!find('[data-workspace-sequence="2"] svg'), "No second subscription snapshot");
    find(widget("pulse") + " [data-workspace-up]")!.click();
    find(widget("compare") + " [data-workspace-fold]")!.click();
    await until(() => !find(".ext-method-table") && find("[data-widget]")?.dataset.widget === "pulse", "Layout edit");
    const saved = localStorage.getItem("candlescope:method-layout:1") ?? "";
    if (!saved.includes("ETH") || /reviewId|subscription|instanceId|credentialRevision|rows|approved|token/.test(saved))
      throw Error("Transient rights saved");
    show(2, false);
    await until(() => !find("[data-method-workspace]") && stats.closes === 1, "Closing leaked a subscription");
    show(3);
    await until(() => value("summary").includes("ETH"), "Restore lost selection");
    if (stats.commands !== 1 || stats.leases !== 1 || find(".ext-method-table") || find("[data-widget]")?.dataset.widget !== "pulse")
      throw Error("Restore triggered action or changed layout");
    if (stats.samples) throw Error("Diagnostics started without a request");
    await until(() => !!find("[data-plugin-diagnostics] > summary"), "No diagnostics entry");
    find("[data-plugin-diagnostics] > summary")!.click();
    const entry = '[data-runtime-plugin="example.metrics-service"] [data-sidecar-stats]';
    try {
      await until(() => !!find(entry)?.textContent?.includes("MiB"), "No isolated job metrics");
    } catch {
      throw Error("Missing runner snapshot " + stats.samples + " · " +
        find("[data-plugin-diagnostics]")?.innerText.slice(0, 380));
    }
    const save = HTMLAnchorElement.prototype.click;
    let exported: Promise<string> | undefined;
    try {
      HTMLAnchorElement.prototype.click = function () { exported = fetch(this.href).then(r => r.text()); };
      find("[data-export-diagnostics]")!.click();
      const body = await exported;
      if (!body?.includes("peakMemoryBytes") || /reviewId|BTCUSDT|ETHUSDT|instanceId|credentialRevision|receiptId/.test(body))
        throw Error("Diagnostic export is incomplete or includes private inputs");
    } finally {
      HTMLAnchorElement.prototype.click = save;
    }
    if (Number(stats.samples) !== 1) throw Error("Unrequested sampling");
    await until(() => !!find(review("summary", "example.metrics-service") + " button"), "Provider cannot revoke");
    find(review("summary", "example.metrics-service") + " button")!.click();
    await until(() => !!find(widget("summary") + ' [role="status"]') && !value("summary"), "Revoked widget retained data");
    if (!find("[data-workspace-command]")) throw Error("Sibling method removed");
    await unifiedManagementRequest("/change", { action: "disable", id: "example.metrics-service", revision: host.revision });
    await until(() => !!find(widget("anchor")) && !find("[data-workspace-command]")
      && !find("[data-workspace-stream]"), "Missing provider was not fenced");
    return { firstMs, ...stats };
  } finally {
    root.unmount();
    window.fetch = original;
    localStorage.removeItem("candlescope:method-layout:1");
    localStorage.removeItem("candlescope:chart-presentations:1");
  }
}
