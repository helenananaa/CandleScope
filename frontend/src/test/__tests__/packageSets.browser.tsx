import { createRoot } from "react-dom/client";
import { flushSync } from "react-dom";
import UnifiedPluginManager from "../../features/extensions/UnifiedPluginManager.js";

const find = <T extends HTMLElement>(selector: string) => document.querySelector<T>(selector);
const pause = () => new Promise(resolve => setTimeout(resolve, 30));
async function until(check: () => boolean, message: string) {
  const end = performance.now() + 12000;
  while (!check()) {
    if (performance.now() > end) throw Error(message + " · " + document.body.innerText.slice(-540));
    await pause();
  }
}

export async function checkPackageSets(host: { sessionToken: string; csrfToken: string; sets: { api: string; key: string } }) {
  window.__CANDLESCOPE_PLUGIN_MANAGEMENT_V1__ = {
    apiBase: host.sets.api + "/api/v2/plugins", sessionToken: host.sessionToken, csrfToken: host.csrfToken,
  };
  const root = createRoot(document.getElementById("checks")!);
  let changes = 0;
  const downloads: Promise<File>[] = [];
  const save = HTMLAnchorElement.prototype.click;
  HTMLAnchorElement.prototype.click = function () {
    const name = this.download;
    downloads.push(fetch(this.href).then(async r => new File([await r.blob()], name)));
  };
  const file = () => find<HTMLInputElement>('input[type="file"]')!;
  const confirm = () => find<HTMLButtonElement>("[data-set-apply]")!;
  async function select(files: File[]) {
    await until(() => !!file() && !file().disabled, "Cannot select packages");
    const input = new DataTransfer();
    for (const item of files) input.items.add(item);
    file().files = input.files;
    file().dispatchEvent(new Event("change", { bubbles: true }));
    await until(() => !!find("[data-set-plan]") && !file().disabled, "Missing plan");
  }
  async function choose(version: string) {
    const files = await Promise.all(["demo.beta", "demo.alpha"].map(async id => {
      const name = id + "-" + version + ".cspkg";
      return new File([await (await fetch("/artifacts/" + name)).blob()], name);
    }));
    await select(files);
  }
  async function approve(first: boolean) {
    const n = changes;
    const members = [...document.querySelectorAll("[data-set-member]")];
    if (members.length !== 2 || !confirm().disabled) throw Error("Unsafe default");
    for (const member of members) {
      if (!confirm().disabled) throw Error("Previous approval reused");
      const input = member.querySelector<HTMLInputElement>("[data-local-review] input");
      if (!!input !== first) throw Error("Unexpected fingerprint policy");
      const checkbox = member.querySelector<HTMLInputElement>("input[type=checkbox]")!;
      if (input) {
        if (!checkbox.disabled || input.value) throw Error("Auto-filled fingerprint");
        Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(input, host.sets.key);
        input.dispatchEvent(new Event("input", { bubbles: true }));
      }
      await until(() => !checkbox.disabled, "Fingerprint not accepted");
      checkbox.click();
    }
    await until(() => !confirm().disabled, "Cannot approve group");
    confirm().click();
    await until(() => changes === n + 1 && !find("[data-set-plan]") && !file().disabled, "Set switch failed");
  }
  try {
    flushSync(() => root.render(<UnifiedPluginManager installOnly onInstalled={() => changes++} />));
    await choose("1.0.0");
    await approve(true);
    find("[data-package-sets] summary")!.click();
    find("[data-package-sets] button")!.click();
    await until(() => downloads.length === 1, "No version lock");
    const lock = await downloads[0]!;
    const contents = await lock.text();
    if (contents.includes(host.sets.key) || /decision|receiptId|isolationId|scopeSha/.test(contents)) throw Error("Authority leaked");
    await choose("1.1.0");
    await approve(false);
    await select([lock]);
    await approve(false);
    await select([lock]);
    if (confirm() || find("[data-set-member]")) throw Error("Reactivated an unchanged installation");
    await pause();
    return { changes, checked: ["set-plan", "approval", "export", "switch", "restore", "no-op"] };
  } finally {
    root.unmount();
    HTMLAnchorElement.prototype.click = save;
  }
}
