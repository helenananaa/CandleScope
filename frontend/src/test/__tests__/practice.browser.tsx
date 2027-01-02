/** No Electron preload or fake native decision. Use the reviewed HTTP host. */
import { flushSync } from "react-dom";
import { createRoot } from "react-dom/client";
import { PracticeDesk } from "../../features/plugins/PracticeDesk.js";
import { PluginPlatformApiError, unifiedManagementRequest } from "../../features/plugins/pluginPlatformApi.js";

const target = "/extensions/practice";
const node = (name: string) => document.querySelector<HTMLElement>(".exercise-dialog [data-exercise-" + name + "]");
const click = (name: string) => flushSync(() => node(name)!.click());
const available = () => node("available")?.innerText.startsWith("10000") === true;
const ready = (name: string) => !!node(name) && !node(name)?.matches(":disabled");

async function until(check: () => boolean, reason: string) {
  const end = performance.now() + 9000;
  while (!check()) {
    if (performance.now() > end) throw Error(reason + " · " + document.body.innerText.slice(0, 300));
    await new Promise(resolve => setTimeout(resolve, 15));
  }
}

export async function checkPractice(host: { sessionToken: string; csrfToken: string; revision: number }) {
  window.__CANDLESCOPE_PLUGIN_MANAGEMENT_V1__ = {
    apiBase: location.origin + "/api/v2/plugins", sessionToken: host.sessionToken, csrfToken: host.csrfToken,
  };
  const root = createRoot(document.getElementById("checks")!);
  const original = window.fetch;
  const pid = "example.practice-ticket";
  const reference = { reviewId: "", digest: "" };
  let reads = 0, previews = 0, denied = 0;
  let hold = false, aborted = false;
  let release: (() => void) | undefined;
  window.fetch = async (url, init) => {
    if (!String(url).endsWith(target)) return original(url, init);
    const { action } = JSON.parse(String(init?.body)) as { action: string };
    const response = await original(url, init);
    if (action === "prepare") {
      previews++;
      const { reviewId, digest } = await response.clone().json() as typeof reference;
      Object.assign(reference, { reviewId, digest });
    } else if (action === "read") {
      reads++;
      if (hold) {
        await new Promise<void>(done => { release = done; });
        aborted = init?.signal?.aborted === true;
      }
    }
    return response;
  };
  try {
    if (window.candlescopeDesktop?.confirmPractice) throw Error("Expected a plain browser");
    flushSync(() => root.render(<PracticeDesk initial={pid} onClose={() => {}} />));
    await until(() => ready("grant"), "No practice card");
    if (reads || previews || node("available")) throw Error("Account accessed before selection");
    const start = performance.now();
    click("grant");
    await until(() => ready("arm") && available(), "Missing scoped balance");
    const firstViewMs = Math.round(performance.now() - start);
    click("arm");
    await until(() => ready("price"), "Missing rehearsal price");
    const input = node("price")!;
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(input, "60000");
    input.dispatchEvent(new Event("input", { bubbles: true }));
    await until(() => ready("prepare"), "Not ready for an order preview");
    const before = performance.now();
    click("prepare");
    await until(() => ready("confirm"), "Missing proposal");
    const firstPreviewMs = Math.round(performance.now() - before);
    if (!available() || !reference.digest || !node("net")?.innerText.includes("300.3"))
      throw Error("Preview changed the account or lost precision");
    try {
      await unifiedManagementRequest(target + "/decision", { action: "confirm", ...reference });
    } catch (error) {
      if (!(error instanceof PluginPlatformApiError) || error.code !== "PRACTICE_NATIVE_REQUIRED") throw error;
      denied = error.status;
    }
    if (denied !== 403) throw Error("Browser must not confirm a proposal");
    click("confirm");
    await until(() => !node("confirm") && available() && ready("refresh"), "Native decision unavailable");
    if (node("fill") || node("outcome")) throw Error("Browser simulated a successful confirmation");
    hold = true;
    click("refresh");
    await until(() => !!release, "No outstanding read");
    click("stop");
    hold = false;
    release?.();
    await until(() => aborted && !node("available") && ready("read"), "Late data after stop");
    click("read");
    await until(available, "Paused ledger must remain readable");
    await unifiedManagementRequest("/change", { action: "disable", id: pid, revision: host.revision });
    await until(() => !node("available") && !node("revoke"), "Disabled account still visible");
    return { firstViewMs, firstPreviewMs, denied, previews, reads, aborted };
  } finally {
    release?.();
    root.unmount();
    window.fetch = original;
  }
}
