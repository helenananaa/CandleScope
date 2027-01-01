import type { AxisTime } from "../features/chart-representation/chartRepresentationTypes.js";
import { sourceTimeFromChartTime } from "../chart-adapter/chartTime.js";
import type { ChartDisplaySubscription } from "../features/market-data/chartDisplaySubscription.js";
import { memo, useCallback, useMemo, useSyncExternalStore } from "react";
import { t } from "../i18n/index.js";
import { useLocale } from "../i18n/useLocale.js";
import { formatIndicatorNotional } from "../chart-adapter/seriesLifecycle.js";
import type { IndicatorLine, MainSeriesCrosshairValue } from "../chart-adapter/chartAdapterTypes.js";
import type { IndicatorSubPane } from "../features/indicators/indicatorPaneProjection.js";
import {
  buildMarketSummary,
  formatPrice,
  formatPriceDiff,
  formatVolume,
} from "../features/market-data/marketDataView.js";
import type { KlineBar } from "../features/market-data/marketDataTypes.js";
import type { SeriesWindowView } from "../features/market-data/window/seriesWindowView.js";
import type { PaneCrosshairStore } from "./paneCrosshairStore.js";
import {
  groupChartPaneLegendValues,
  partialSeedLegendNotice,
  resolveChartPaneLegendValues,
  selectLegendPartialSeed,
  type ChartPaneLegendValue,
} from "./chartPaneLegendModel.js";

interface MainChartLegendProps {
  allowSourceCrosshairFallback: boolean;
  crosshairStore: PaneCrosshairStore;
  lines: readonly IndicatorLine[];
  seriesStore: SeriesWindowView | null;
  contractVolume?: boolean;
  displaySubscription?: ChartDisplaySubscription | null;
}

interface IndicatorPaneLabelsProps {
  collapsedPaneIds: readonly string[];
  crosshairStore: PaneCrosshairStore;
  linesByPaneId: ReadonlyMap<string, readonly IndicatorLine[]>;
  panes: readonly IndicatorSubPane[];
}

interface MainLegendData {
  close: number;
  high: number;
  low: number;
  open: number;
  volume: number | null;
}

function completeMainLegendData(
  value: MainSeriesCrosshairValue | KlineBar | null | undefined,
): MainLegendData | null {
  if (!value
    || typeof value.open !== "number" || !Number.isFinite(value.open)
    || typeof value.high !== "number" || !Number.isFinite(value.high)
    || typeof value.low !== "number" || !Number.isFinite(value.low)
    || typeof value.close !== "number" || !Number.isFinite(value.close)) {
    return null;
  }
  return {
    close: value.close,
    high: value.high,
    low: value.low,
    open: value.open,
    volume: typeof value.volume === "number" && Number.isFinite(value.volume) ? value.volume : null,
  };
}

function trimTrailingZeros(value: string): string {
  return value.includes(".") ? value.replace(/0+$/, "").replace(/\.$/, "") : value;
}

function formatGenericIndicatorValue(value: number): string {
  const absolute = Math.abs(value);
  if (absolute >= 1_000_000_000) return `${trimTrailingZeros((value / 1_000_000_000).toFixed(2))}B`;
  if (absolute >= 1_000_000) return `${trimTrailingZeros((value / 1_000_000).toFixed(2))}M`;
  if (absolute >= 1_000) return `${trimTrailingZeros((value / 1_000).toFixed(2))}K`;
  if (absolute >= 1) return trimTrailingZeros(value.toFixed(4));
  return trimTrailingZeros(value.toFixed(6));
}

function formatLegendValue(item: ChartPaneLegendValue): string {
  if (item.value === null) return "—";
  if (item.valueFormat === "notional") return formatIndicatorNotional(item.value);
  if (item.pane === "volume") return formatVolume(item.value);
  if (item.overlay) return formatPrice(item.value);
  return formatGenericIndicatorValue(item.value);
}

function useSeriesStoreVersion(seriesStore: SeriesWindowView | null, display?: ChartDisplaySubscription | null): number {
  const subscribe = useCallback((listener: () => void) => {
    if (!seriesStore) return () => undefined;
    return (display ?? seriesStore).subscribe(() => listener());
  }, [display, seriesStore]);
  const getSnapshot = useCallback(() => display?.getSnapshot() ?? Number(seriesStore?.version ?? 0), [display, seriesStore]);
  return useSyncExternalStore(subscribe, getSnapshot, () => 0);
}

function LegendValues({
  entries,
  showLineNames,
}: {
  entries: readonly ChartPaneLegendValue[];
  showLineNames: boolean;
}) {
  return (
    <span className="chart-legend-values">
      {entries.map((entry) => (
        <span className="chart-legend-value" key={entry.id}>
          {entry.color && <span className="chart-legend-swatch" style={{ backgroundColor: entry.color }} />}
          {showLineNames && <span className="chart-legend-line-name">{entry.label}</span>}
          <span className="chart-legend-number">{formatLegendValue(entry)}</span>
        </span>
      ))}
    </span>
  );
}

/** Values computed from the earliest stored bar may move once older history loads. */
function PartialSeedMarker({ notice }: { notice: string }) {
  return (
    <span className="chart-legend-seed-marker" role="img" aria-label={notice} title={notice}>
      ≈
    </span>
  );
}

function partialSeedNotice(entries: readonly ChartPaneLegendValue[]): string | null {
  const range = selectLegendPartialSeed(entries);
  return range ? partialSeedLegendNotice(range) : null;
}

export const MainChartLegend = memo(function MainChartLegend({
  allowSourceCrosshairFallback,
  crosshairStore,
  lines,
  seriesStore,
  contractVolume,
  displaySubscription,
}: MainChartLegendProps) {
  useLocale();
  const storeVersion = useSeriesStoreVersion(seriesStore, displaySubscription);
  const position = useSyncExternalStore(
    crosshairStore.subscribe,
    crosshairStore.getLegendSnapshot,
    crosshairStore.getLegendSnapshot,
  );
  const crosshairTime = position?.time ?? null;
  const crosshair = position?.value ?? null;
  const latestBar = useMemo(() => {
    void storeVersion;
    return seriesStore?.last() ?? null;
  }, [seriesStore, storeVersion]);
  const sourceCrosshairTime = sourceTimeFromChartTime(crosshairTime);
  const exactCrosshair = sourceCrosshairTime !== null
    && typeof crosshair?.time === "number"
    && crosshair.time === sourceCrosshairTime
    ? crosshair
    : null;
  const sourceCrosshairBar = useMemo(() => {
    if (sourceCrosshairTime === null || !allowSourceCrosshairFallback) return null;
    return seriesStore?.getByTime(sourceCrosshairTime) ?? null;
  }, [allowSourceCrosshairFallback, sourceCrosshairTime, seriesStore]);
  const mainData = completeMainLegendData(
    crosshairTime === null ? latestBar : (exactCrosshair || sourceCrosshairBar),
  );
  const marketSummary = mainData
    ? buildMarketSummary({
      close: mainData.close,
      high: mainData.high,
      low: mainData.low,
      open: mainData.open,
      ...(mainData.volume === null ? {} : { volume: mainData.volume }),
    })
    : null;
  const indicatorEntries = useMemo(
    () => resolveChartPaneLegendValues(lines, crosshairTime, { overlay: true }),
    [crosshairTime, lines],
  );
  const indicatorRows = useMemo(
    () => groupChartPaneLegendValues(indicatorEntries).map((row) => ({
      ...row,
      seedNotice: partialSeedNotice(row.entries),
    })),
    [indicatorEntries],
  );

  if (!mainData && indicatorEntries.length === 0) return null;
  const isUp = marketSummary?.isUp ?? true;
  const signedDiff = mainData ? `${isUp ? "+" : "-"}${formatPriceDiff(mainData.close - mainData.open)}` : "";
  const volume = formatVolume(mainData?.volume) + (contractVolume ? ` ${t("account.contracts")}` : "");
  const ariaLabel = mainData && marketSummary
    ? t("legend.mainAria", {
      open: formatPrice(mainData.open),
      high: formatPrice(mainData.high),
      low: formatPrice(mainData.low),
      close: formatPrice(mainData.close),
      volume,
      diff: signedDiff,
      change: marketSummary.priceChange.toFixed(2),
      amplitude: marketSummary.amplitude,
    })
    : t("legend.indicatorsAria");

  const fullLabel = [
    ariaLabel,
    ...indicatorEntries.map((entry) => `${entry.label} ${formatLegendValue(entry)}`),
    ...indicatorRows.flatMap((row) => row.seedNotice ? [row.seedNotice] : []),
  ].join("，");

  return (
    <div className="chart-main-legend pane-overlay-anchor" data-pane-id="main" role="group" aria-label={fullLabel} title={fullLabel} tabIndex={0}>
      {mainData && (
        <span className="chart-main-ohlcv" data-candle-direction={isUp ? "up" : "down"}>
          <span className="chart-main-range"><span className="chart-legend-key">O</span>{formatPrice(mainData.open)}</span>
          <span className="chart-main-range"><span className="chart-legend-key">H</span><strong>{formatPrice(mainData.high)}</strong></span>
          <span className="chart-main-range"><span className="chart-legend-key">L</span><strong>{formatPrice(mainData.low)}</strong></span>
          <span><span className="chart-legend-key">C</span><strong>{formatPrice(mainData.close)}</strong></span>
          <span className="chart-main-secondary"><span className="chart-legend-key">Vol</span>{volume}</span>
          {marketSummary && (
            <span>
              <span className="chart-legend-key">{t("legend.change")}</span>
              <strong>
                <span className="chart-main-change-absolute">{signedDiff} / </span>{isUp ? "+" : ""}{marketSummary.priceChange.toFixed(2)}%
              </strong>
            </span>
          )}
          {marketSummary && (
            <span className="chart-main-secondary"><span className="chart-legend-key">{t("legend.amplitude")}</span>{marketSummary.amplitude}%</span>
          )}
        </span>
      )}
      {indicatorRows.map((row) => (
        <div className="chart-main-indicator-row" key={row.id}>
          <LegendValues entries={row.entries} showLineNames />
          {row.seedNotice && <PartialSeedMarker notice={row.seedNotice} />}
        </div>
      ))}
    </div>
  );
});

const IndicatorPaneLabel = memo(function IndicatorPaneLabel({
  collapsed,
  crosshairTime,
  lines,
  pane,
}: {
  collapsed: boolean;
  crosshairTime: AxisTime | null;
  lines: readonly IndicatorLine[];
  pane: IndicatorSubPane;
}) {
  useLocale();
  const entries = useMemo(
    () => resolveChartPaneLegendValues(lines, crosshairTime),
    [crosshairTime, lines],
  );
  const noHistoricalData = crosshairTime !== null
    && entries.length > 0
    && entries.every((entry) => entry.value === null);
  const seedNotice = partialSeedNotice(entries);
  const valuesLabel = entries.length > 0
    ? `${pane.label}：${entries.map((entry) => `${entry.label} ${formatLegendValue(entry)}`).join("，")}`
    : pane.label;
  // Replay owns an indicator pane before its values exist; its preparation or
  // error status is the only content such a pane has.
  const statusLabel = pane.statusText ? `${valuesLabel} · ${pane.statusText}` : valuesLabel;
  const ariaLabel = seedNotice ? `${statusLabel}，${seedNotice}` : statusLabel;

  return (
    <div
      className="chart-pane-label indicator-pane-label pane-overlay-anchor"
      data-pane-collapsed={collapsed ? "true" : "false"}
      data-pane-id={pane.id}
      role="group"
      aria-label={ariaLabel}
      title={ariaLabel}
    >
      <span className="chart-pane-label-heading">{pane.label}</span>
      {pane.statusText && <span className="chart-pane-label-status" role="status">{pane.statusText}</span>}
      {entries.length > 0 && <LegendValues entries={entries} showLineNames={entries.length > 1} />}
      {seedNotice && <PartialSeedMarker notice={seedNotice} />}
      {noHistoricalData && <span className="chart-pane-label-status">{t("legend.noData")}</span>}
    </div>
  );
});

export const IndicatorPaneLabels = memo(function IndicatorPaneLabels({
  collapsedPaneIds,
  crosshairStore,
  linesByPaneId,
  panes,
}: IndicatorPaneLabelsProps) {
  const crosshairTime = useSyncExternalStore(
    crosshairStore.subscribe,
    crosshairStore.getSnapshot,
    crosshairStore.getSnapshot,
  );
  const collapsedIds = useMemo(() => new Set(collapsedPaneIds), [collapsedPaneIds]);

  return panes
    .filter((pane) => !pane.dataMarketPane)
    .map((pane) => (
      <IndicatorPaneLabel
        collapsed={collapsedIds.has(pane.id)}
        crosshairTime={crosshairTime}
        key={pane.id}
        lines={linesByPaneId.get(pane.id) || []}
        pane={pane}
      />
    ));
});
