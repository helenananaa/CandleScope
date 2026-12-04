import { useEffect, useState, type ComponentProps } from "react";
import { StrategyResearchRunDetails } from "./StrategyResearchRunDetails.js";
import { RunResultSummary, RunResultTradeList } from "../backtest/runResult/RunResultViews.js";
import type { ShownRunResult } from "../backtest/runResult/useStrategyRunOverlay.js";
import { CHART_RUN_RESULT_VIEWS_ENABLED } from "../backtest/chart-tester/chartStrategyTesterFeature.js";
import { Badge, Button, Disclosure, InlineAlert, TabPanel, Tabs } from "../../components/ui/index.js";
import { t } from "../../i18n/index.js";
import {
  ChartStrategyResultContextBar,
  ChartStrategyResultOverview,
  ChartStrategyTradeList,
  TradeExplanationPopover,
  type TradeExplanationSelection,
} from "../backtest/chart-tester/ChartStrategyResultViews.js";
import { chartStrategyPricePrecision } from "../backtest/chart-tester/chartStrategyResultModel.js";
import type { ChartStrategyResultBundle } from "../backtest/chart-tester/chartStrategyResultCache.js";
import type { ChartStrategyTesterStaleReason } from "../backtest/chart-tester/chartStrategyTesterState.js";
import { useLocale } from "../../i18n/useLocale.js";
import type { StrategyResearchNetworkDiagnostics } from "./strategyResearchHostHealth.js";
import type { ChartContextResolution } from "../backtest/backtestApi.js";
import { useControlCommands } from "../app-control/useControlCommands.js";
import { HOST_STRATEGY_RESULT_TABS, hostStrategyResultCommands, type HostStrategyResultTab } from "../app-control/hostStrategyResultCommands.js";

export function StrategyResearchResultPanel({
  result,
  stale,
  staleReasons,
  barOnly,
  error,
  runStatus,
  network,
  onOpenAdvanced,
  onOpenReplay,
  onLocateTrade,
  dataResolution,
  sharedResult = null,
  manager = null,
  onRunCreated,
  onOpenVersion,
  requestedTab,
  onOpenCompare,
  controlScope = "strategy-research",
}: {
  /** The scope of this panel's `host-strategy-result:<scope>` control group; the page's host strategy uses the same one. */
  controlScope?: string;
  /** A tab the page asks for (`?mode=` names one, ADR-BACKTEST-015 P5c4); a new nonce asks again. */
  requestedTab?: { tab: "details"; nonce: number } | undefined;
  /** Where the full comparison of runs opens (the run history). */
  onOpenCompare?(): void;
  onRunCreated?: ComponentProps<typeof StrategyResearchRunDetails>["onRunCreated"];
  onOpenVersion?: ComponentProps<typeof StrategyResearchRunDetails>["onOpenVersion"];
  /** Loads the run's details (signal trace, export, replay review); without it the details tab is hidden. */
  manager?: ComponentProps<typeof StrategyResearchRunDetails>["manager"] | null;
  /** The run-result/1 of this run, loaded for the research overlay; the trades tab reads it (behind a flag). */
  sharedResult?: ShownRunResult | null;
  result: ChartStrategyResultBundle | null;
  stale: boolean;
  staleReasons: readonly ChartStrategyTesterStaleReason[];
  barOnly: boolean;
  error: string | null;
  runStatus: string;
  network: StrategyResearchNetworkDiagnostics | null;
  onOpenAdvanced?(): void;
  onOpenReplay?(): void;
  onLocateTrade?(timeMs: number): void;
  dataResolution?: ChartContextResolution | null;
}) {
  const locale = useLocale();
  const [activeTab, setActiveTab] = useState<HostStrategyResultTab>(() => requestedTab && manager ? requestedTab.tab : "overview");
  const requestedNonce = requestedTab?.nonce;
  useEffect(() => {
    if (requestedTab && manager) setActiveTab(requestedTab.tab);
    // Only a new request moves the tab; the user's own choice stays otherwise.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [requestedNonce]);
  // The research tools' details are this result's details tab (ADR-BACKTEST-015 P5c4).
  const openDetails = manager ? () => setActiveTab("details") : onOpenAdvanced;
  const [explanation, setExplanation] = useState<TradeExplanationSelection | null>(null);
  const tabs: readonly HostStrategyResultTab[] = manager ? HOST_STRATEGY_RESULT_TABS : ["overview", "trades"];
  useControlCommands(() => hostStrategyResultCommands({ scope: controlScope, result, runStatus, error, stale, staleReasons,
    tab: activeTab, tabs, selectTab: setActiveTab }));
  if (error !== null) {
    return <InlineAlert tone="danger">{error}</InlineAlert>;
  }
  const networkGuard = network !== null ? (
    <Disclosure className="strategy-research-network-guard" summary={t("strategy.network.summary")}>
      <div data-testid="strategy-research-network-guard">
        <p>{network.installed ? t("strategy.network.installed") : t("strategy.network.missing")}</p>
        {result !== null && <>
          <p>{t("strategy.network.policy", { policy: network.policy })}</p>
          <p>{t("strategy.network.blocked", { count: network.blockedAttempts })}</p>
        </>}
      </div>
    </Disclosure>
  ) : null;
  if (result === null) {
    return (
      <section className="strategy-research-result-empty" data-testid="strategy-research-result-panel" data-run-status={runStatus}>
        <h3>{t("strategy.resultSlot")}</h3>
        <p role="status">{t(runStatus === "NEEDS_DATA"
          ? "chartTester.status.needs_data"
          : runStatus === "RUNNING" || runStatus === "RESOLVING" ? "chartTester.status.running"
          : runStatus === "QUEUED" ? "chartTester.status.queued"
          : "chartTester.placeholder.trades")}</p>
        {runStatus === "NEEDS_DATA" && dataResolution && <>
          <p>{t("chartTester.status.needsDataDetail", { bars: dataResolution.materialize.estimated_bars ?? t("chartTester.unknown") })}</p>
          <p>{t("chartTester.settings.dateAbsolute", {
            start: dataResolution.coverage.requested_start_ms === null ? t("chartTester.unknown") : new Date(dataResolution.coverage.requested_start_ms).toLocaleString(locale),
            end: dataResolution.coverage.requested_end_ms === null ? t("chartTester.unknown") : new Date(dataResolution.coverage.requested_end_ms).toLocaleString(locale),
          })}</p>
        </>}
        {barOnly ? (
          <Badge className="strategy-research-fidelity">
            <span data-testid="strategy-research-bar-only-result">{t("chartTester.result.fidelityFast")}</span>
          </Badge>
        ) : null}
        {networkGuard}
      </section>
    );
  }
  const external = result.report.strategy?.external_provider;
  const tabsId = "strategy-research-result";
  return (
    <section
      className="strategy-research-result-panel"
      data-testid="strategy-research-result-panel"
      data-stale={stale ? "true" : "false"}
      data-stale-reasons={staleReasons.join(",")}
      data-fidelity={barOnly ? "BAR_APPROX" : result.run.fidelity_mode}
    >
      <ChartStrategyResultContextBar
        result={result}
        locale={locale}
        stale={stale}
        {...(openDetails ? { onOpenAdvanced: openDetails } : {})}
      />
      <div className="strategy-research-result-bar">
        <Tabs
          id={tabsId}
          label={t("strategy.resultSlot")}
          value={activeTab}
          onChange={setActiveTab}
          tabs={[
            { value: "overview", label: t("chartTester.tab.overview") },
            { value: "trades", label: t("chartTester.tab.trades") },
            ...(manager ? [{ value: "details" as const, label: t("researchResult.details") }] : []),
          ]}
        />
        <span className="strategy-research-result-meta">
          {barOnly ? (
            <Badge><span data-testid="strategy-research-no-precise">{t("chartTester.result.fidelityFast")}</span></Badge>
          ) : null}
          {external && <Badge tone="accent">
            <span data-testid="strategy-research-external-result">{t("research.external.model")} · {external.provider_id} · {external.provider_revision}</span>
          </Badge>}
          {onOpenReplay && <Button size="sm" onClick={onOpenReplay}>{t("report.replay")}</Button>}
        </span>
      </div>
      <TabPanel tabsId={tabsId} value={activeTab} className="strategy-research-result-body">
      {activeTab === "details" && manager ? <StrategyResearchRunDetails key={result.run.run_id} result={result} manager={manager}
          {...(onRunCreated ? { onRunCreated } : {})} {...(onOpenVersion ? { onOpenVersion } : {})} />
        : activeTab === "overview" ? <ChartStrategyResultOverview
        result={result}
        stale={stale}
        onOpenTrades={() => setActiveTab("trades")}
        {...(openDetails ? { onOpenAdvanced: openDetails } : {})}
        {...(manager ? { advancedLabel: t("researchResult.openDetails") } : {})}
        {...(onOpenCompare ? { onOpenCompare } : {})}
      /> : CHART_RUN_RESULT_VIEWS_ENABLED && sharedResult?.run.runId === result.run.run_id
        ? <div className="chart-strategy-result-overview" data-testid="run-result-views">
          <RunResultSummary result={sharedResult.result} locale={locale} pricePrecision={chartStrategyPricePrecision(result.chart.bars)} />
          <RunResultTradeList result={sharedResult.result} locale={locale} pricePrecision={chartStrategyPricePrecision(result.chart.bars)}
            onLocateTrade={(timeMs) => { if (!stale) onLocateTrade?.(timeMs); }} onSelectExplanation={setExplanation} />
        </div>
        : <ChartStrategyTradeList
        result={result}
        locale={locale}
        onLocateTrade={(timeMs) => { if (!stale) onLocateTrade?.(timeMs); }}
        onSelectExplanation={setExplanation}
      />}
      </TabPanel>
      {explanation && <TradeExplanationPopover selection={explanation} onClose={() => setExplanation(null)} />}
      {networkGuard}
    </section>
  );
}
