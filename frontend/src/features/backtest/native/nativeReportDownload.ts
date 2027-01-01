import { dismissToast, notify } from "../../../components/ui/index.js";
import { t } from "../../../i18n/index.js";
import { nativeExportUrl, type NativeExecutionMode } from "./nativeBacktestApi.js";

export type ReportExport = { kind: NativeExecutionMode | "REPLAY"; id: string };

// A menu and an open report can refer to the same run. Keep one save per
// renderer, including while the OS is still displaying the file chooser.
let saving = false;
export async function exportStrategyReport({ kind, id }: ReportExport) {
  if (saving) return;
  const desktop = globalThis.window?.candlescopeDesktop;
  if (!desktop) {
    const link = document.createElement("a");
    link.href = nativeExportUrl(id, kind);
    link.download = "";
    link.click();
    return;
  }
  saving = true;
  let progress: number | undefined;
  const timer = setTimeout(() => {
    progress = notify({ title: t("export.saving"), durationMs: 0 });
  }, 600);
  try {
    const result = await desktop.saveStrategyReport?.(kind, id);
    if (result?.status === "cancelled" || result?.status === "busy") return;
    if (result?.status === "saved") {
      notify({ tone: "success", title: t("export.saved", { filename: result.filename }) });
    } else {
      notify({ tone: "danger", title: t(result?.status === "missing" ? "serverError.notFound" : "export.saveFailed") });
    }
  } catch {
    notify({ tone: "danger", title: t("export.saveFailed") });
  } finally {
    clearTimeout(timer);
    if (progress !== undefined) dismissToast(progress);
    saving = false;
  }
}
