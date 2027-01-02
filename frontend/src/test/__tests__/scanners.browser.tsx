/** Real TS sidecar, authenticated desktop API, real scanner controls and a delayed renderer response. */
import { flushSync } from "react-dom";
import { createRoot } from "react-dom/client";
import { ScanDialog } from "../../features/plugins/ScanDialog.js";
import { unifiedManagementRequest } from "../../features/plugins/pluginPlatformApi.js";

const query = (selector: string) => document.querySelector<HTMLElement>(".indicator-scanner " + selector);
const rows = () => document.querySelectorAll("[data-scan-asset]").length;
const heap = () => (performance as Performance & { memory?: { usedJSHeapSize: number } }).memory?.usedJSHeapSize ?? null;

async function until(check: () => boolean, reason: string) {
  const end = performance.now() + 8000;
  while (!check()) {
    if (performance.now() > end) throw Error(reason + " · " + document.body.innerText.slice(0, 360));
    await new Promise(resolve => setTimeout(resolve, 15));
  }
}

export async function checkScanner(host: { sessionToken: string; csrfToken: string; revision: number }) {
  window.__CANDLESCOPE_PLUGIN_MANAGEMENT_V1__ = {
    apiBase: location.origin + "/api/v2/plugins", sessionToken: host.sessionToken, csrfToken: host.csrfToken,
  };
  const root = createRoot(document.getElementById("checks")!);
  const original = window.fetch;
  const click = (target: string) => flushSync(() => query(target)!.click());
  let requests = 0;
  let hold = false;
  let release: (() => void) | undefined;
  let aborted = false;
  window.fetch = async (url, init) => {
    if (!String(url).endsWith("/extensions/scan")) return original(url, init);
    requests++;
    const response = await original(url, init);
    if (hold) {
      await new Promise<void>(done => { release = done; });
      aborted = init?.signal?.aborted === true;
    }
    return response;
  };
  async function scan() {
    const before = requests;
    click("[data-scan-run]");
    await until(() => requests > before && rows() === 6, "Missing live results");
  }
  try {
    flushSync(() => root.render(<ScanDialog onClose={() => {}} />));
    await until(() => !!query("[data-scan-run]"), "Scanner not discovered");
    if (requests || rows()) throw Error("Opening the dialog spent quota");
    const start = performance.now();
    await scan();
    const firstScanMs = Math.round(performance.now() - start);
    if (!query('[data-scan-asset="ADA"] [data-state="value"]') || !query('[data-scan-asset="DOT"] [data-state="missing"]'))
      throw Error("Zero and missing values must be different");
    click(".scan-output [role=radio]:last-child");
    if (rows() !== 3) throw Error("Wrong match count");
    for (let i = 0; i < 32; i++) click("[data-scan-sort]");
    if (requests !== 1) throw Error("Local sorting read the source");
    hold = true;
    click("[data-scan-run]");
    await until(() => !!release, "No outstanding request");
    click('[data-scan-select="ETH"]');
    hold = false;
    release?.();
    await until(() => aborted, "Changing assets did not abort");
    if (rows()) throw Error("A late scanner response survived changing assets");
    click('[data-scan-select="ETH"]');
    const heapBefore = heap();
    const repeated = performance.now();
    for (let i = 0; i < 20; i++) await scan();
    const repeatMs = Math.round(performance.now() - repeated);
    const heapAfter = heap();
    const saved = localStorage.getItem("candlescope:scan-options:1") ?? "";
    if (!saved.includes("leaders") || /credentialRevision|instanceId|approvalId|snapshotId|receiptId|reading/.test(saved))
      throw Error("Unsafe scanner preference storage");
    await unifiedManagementRequest("/change", { action: "disable", id: "lab.activity-ts", revision: host.revision });
    await until(() => !query("[data-scan-run]") && !rows(), "Disabled scanner still visible");
    return { firstScanMs, repeatMs, requests, aborted, heapBefore, heapAfter, heapAfterDisable: heap() };
  } finally {
    release?.();
    root.unmount();
    window.fetch = original;
  }
}
