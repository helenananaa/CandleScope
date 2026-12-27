import { createRoot } from "react-dom/client";
import { flushSync } from "react-dom";
import { useChartAppearanceOffer } from "../app/useChartAppearanceOffer.js";
import AlertsPanel from "../components/alerts/AlertsPanel.js";
import { toastStore } from "../components/ui/overlay/toastStore.js";
import { requestAlertPanelOpen } from "../features/alerts/alertDeliveryClient.js";
import { alertProductKey } from "../features/alerts/alertRuleModel.js";
import { useReplayEntryCapability } from "../features/replay/useReplayEntryCapability.js";
import { enabledCapabilities } from "../features/replay/__tests__/fixtures.js";
import { parseReplayCapabilities } from "../features/replay/replayParser.js";
import { CHART_APPEARANCE_OFFER_KEY } from "../features/settings/chartAppearanceSettings.js";
import { t } from "../i18n/index.js";
import { createDefaultChartWorkspace } from "../features/chart-workspace/chartWorkspaceStorage.js";
import { createChartWorkspaceLayoutTree } from "../features/chart-workspace/chartWorkspaceLayout.js";
import WorkspaceLayoutTree from "../features/chart-workspace/WorkspaceLayoutTree.js";
import WorkspaceCellLinkSelect from "../features/chart-workspace/WorkspaceCellLinkSelect.js";
import "../index.css";

const frame = () => new Promise(requestAnimationFrame);
const settle = async () => { await frame(); await frame(); await frame(); };

export async function checkWorkspaceAlerts() {
  const failures: string[] = [];
  const host = document.createElement("div");
  document.body.append(host);
  const root = createRoot(host);
  const originalFetch = window.fetch;
  const rule = {
    schemaVersion: 1, id: "sample", name: "Sample", description: "", enabled: true,
    target: { exchange: "binance", marketType: "spot", symbol: "BTCUSDT", interval: "30m" },
    triggerOn: "bar_close", expression: { left: "close", comparator: ">", right: { type: "number", value: 1 } },
    actions: [{ type: "in_app", enabled: true, config: {} }], cooldownMs: 0, expiresAt: null, maxTriggers: 1,
    afterTrigger: "auto_disable", tags: [], triggerCount: 0, lastTriggeredAt: null, createdAt: 1, updatedAt: 1,
  };
  let finishTest!: () => void;
  window.fetch = async (input, init) => {
    const url = String(input);
    if (url.endsWith("/alerts/evaluate")) {
      await new Promise<void>(resolve => { finishTest = resolve; });
      return Response.json({ result: true, trace: { path: "", kind: "condition", result: true,
        status: "ok", summary: "delayed hit", children: [] } });
    }
    if (init?.method && init.method !== "GET") throw new Error("Unexpected write");
    return Response.json(url.endsWith("/alerts/rules") ? [rule] : []);
  };
  let calls = 0;
  const api = { capabilities: async () => {
    if (++calls === 1) throw new Error("offline");
    return parseReplayCapabilities(enabledCapabilities());
  } };
  let adopted = false;
  function Shell({ workspace }: { workspace: string }) {
    useChartAppearanceOffer({ ready: true, workspace, charts: 1, shared: "light", appTheme: "dark",
      adopt: () => { adopted = true; } });
    return <span>{useReplayEntryCapability({ api }).state}</span>;
  }

  try {
    const session = { exchange: "gate", marketType: "swap.inverse", symbol: "BTC_USD",
      volumeSemantics: "contract_count", interval: "5m" } as const;
    requestAlertPanelOpen({ price: 123, session });
    flushSync(() => root.render(<AlertsPanel isOpen onClose={() => undefined}
      currentExchange="binance" currentSymbol="BTCUSDT" currentMarketType="spot" currentInterval="15m" displayPrice={50} />));
    await settle();
    const select = () => document.querySelectorAll<HTMLSelectElement>(".alert-field-row select");
    if (select()[0]?.value !== alertProductKey(session) || select()[1]?.value !== "5m"
      || document.querySelector<HTMLInputElement>('.alert-condition input[type="number"]')?.value !== "123") failures.push("lost chart draft");
    document.querySelectorAll<HTMLElement>('[role="tab"]')[1]!.click();
    await settle();
    Array.from(document.querySelectorAll("button")).find(item => item.textContent === t("alert.edit"))!.click();
    await settle();
    if (select()[1]?.value !== "30m") failures.push("wrong interval for saved alert");
    document.querySelector<HTMLButtonElement>(".alert-test-actions button:last-child")!.click();
    await settle();
    const condition = document.querySelector<HTMLInputElement>('.alert-condition input[type="number"]')!;
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(condition, "321");
    condition.dispatchEvent(new Event("input", { bubbles: true }));
    await settle();
    if (condition.value !== "321") throw new Error("Condition change did not reach the form");
    finishTest();
    await settle();
    if (document.querySelector(".alert-test-summary")?.textContent?.includes(t("alert.testHit"))) failures.push("stale test result");

    document.querySelector<HTMLButtonElement>(".alert-test-actions button:last-child")!.click();
    await settle();
    finishTest();
    await settle();
    if (!document.querySelector(".alert-test-summary")?.textContent?.includes(t("alert.testHit"))) failures.push("missing current test result");

    localStorage.removeItem(CHART_APPEARANCE_OFFER_KEY);
    flushSync(() => root.render(<Shell workspace="A" />));
    await settle();
    const action = toastStore.list().at(-1)!.action!;
    flushSync(() => root.render(<Shell workspace="B" />));
    action.onClick();
    if (adopted) failures.push("stale appearance offer");
    const deadline = performance.now() + 3500;
    while (host.textContent !== "enabled" && performance.now() < deadline) await frame();
    if (host.textContent !== "enabled" || calls !== 2) failures.push("capability did not recover");

    const workspace = createDefaultChartWorkspace();
    workspace.cells["cell-1"]!.linkGroupId = null;
    flushSync(() => root.render(
      <div style={{ width: 960, height: 320 }}>
        <WorkspaceLayoutTree tree={createChartWorkspaceLayoutTree("split-vertical")} maximizedCellId={null}
          onSplitRatioChange={() => {}} onCellDrop={() => {}}
          renderCell={(cellId) => (
            <div className="multi-chart-cell" data-density={cellId === "cell-1" ? "minimal" : "compact"}>
              <header className="multi-chart-cell-header">
                <span className="multi-chart-cell-market">
                  {workspace.cells[cellId]!.session.exchange} · {workspace.cells[cellId]!.session.marketType}
                </span>
                <WorkspaceCellLinkSelect document={workspace} cellId={cellId} disabled={false}
                  onChange={() => {}} onCreate={() => {}} />
                <span aria-hidden="true" style={{ flex: "0 0 320px" }} />
              </header>
            </div>
          )} />
      </div>,
    ));
    await settle();
    const pills = host.querySelectorAll(".workspace-cell-link-select");
    if (pills.length !== 2) failures.push("missing chart link controls");
    for (const pill of pills) {
      const header = pill.parentElement!.getBoundingClientRect();
      const rect = pill.getBoundingClientRect();
      const control = pill.querySelector("select")!;
      const select = control.getBoundingClientRect();
      if (rect.height <= 0 || rect.top <= header.top || rect.bottom >= header.bottom
        || select.top < rect.top || select.bottom > rect.bottom
        || control.scrollWidth > control.clientWidth) failures.push("clipped chart link control");
    }
    const splitter = host.querySelector<HTMLElement>(".workspace-split-handle-vertical")!;
    const divider = getComputedStyle(splitter, "::after");
    if (divider.backgroundColor === "rgba(0, 0, 0, 0)" || parseFloat(divider.height) < splitter.clientHeight
      || parseFloat(divider.width) >= splitter.clientWidth) failures.push("missing or oversized column divider");
    if (failures.length) throw new Error(failures.join(", "));
    return { passed: true };
  } finally {
    flushSync(() => root.unmount());
    window.fetch = originalFetch;
    host.remove();
  }
}
