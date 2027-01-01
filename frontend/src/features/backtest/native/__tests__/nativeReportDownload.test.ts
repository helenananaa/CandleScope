import assert from "node:assert/strict";
import test from "node:test";
import { toastStore } from "../../../../components/ui/overlay/toastStore.js";
import { t } from "../../../../i18n/index.js";
import { nativeExportUrl } from "../nativeBacktestApi.js";
import { exportStrategyReport } from "../nativeReportDownload.js";

test("browser report downloads use the native, external and replay export routes", () => {
  assert.match(nativeExportUrl("a/b"), /\/native\/runs\/a%2Fb\/export$/);
  assert.match(nativeExportUrl("b", "CANDLESCOPE"), /\/external\/runs\/b\/export$/);
  assert.match(nativeExportUrl("c", "REPLAY"), /\/native\/replays\/c\/export$/);
});

test("desktop report saves notify only after completion, ignore repeat clicks and never navigate on failure", async context => {
  const previous = Object.getOwnPropertyDescriptor(globalThis, "window");
  const original = new Set(toastStore.list());
  context.after(() => {
    if (previous) Object.defineProperty(globalThis, "window", previous);
    else Reflect.deleteProperty(globalThis, "window");
    for (const toast of toastStore.list()) if (!original.has(toast)) toastStore.dismiss(toast.id);
  });
  const requests: string[][] = [];
  const desktop: Partial<NonNullable<Window["candlescopeDesktop"]>> = {};
  Object.defineProperty(globalThis, "window", { configurable: true, value: { candlescopeDesktop: desktop } });
  let complete!: () => void;
  desktop.saveStrategyReport = async (kind, id) => {
    requests.push([kind, id]);
    await new Promise<void>(resolve => { complete = resolve; });
    return { status: "saved", filename: "策略报告.json" };
  };
  const first = exportStrategyReport({ kind: "NATIVE", id: "one" });
  await exportStrategyReport({ kind: "NATIVE", id: "one" });
  assert.deepEqual(requests, [["NATIVE", "one"]]);
  assert.equal(toastStore.list().length, original.size);
  complete();
  await first;
  assert.equal(toastStore.list().at(-1)?.title, t("export.saved", { filename: "策略报告.json" }));
  assert.equal(toastStore.list().at(-1)?.tone, "success");

  desktop.saveStrategyReport = async () => ({ status: "cancelled" });
  await exportStrategyReport({ kind: "CANDLESCOPE", id: "two" });
  assert.equal(toastStore.list().length, original.size + 1);
  desktop.saveStrategyReport = async () => ({ status: "missing" });
  await exportStrategyReport({ kind: "REPLAY", id: "replay" });
  assert.equal(toastStore.list().at(-1)?.title, t("serverError.notFound"));
  desktop.saveStrategyReport = async () => { throw new Error("closed"); };
  await exportStrategyReport({ kind: "CANDLESCOPE", id: "two" });
  assert.equal(toastStore.list().at(-1)?.tone, "danger");
  assert.equal(toastStore.list().at(-1)?.title, t("export.saveFailed"));
});
