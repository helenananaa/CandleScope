import { memo } from "react";
import type { ReactNode } from "react";
import { t, tPlural, translateMarketType, translateWsStatus } from "../i18n/index.js";
import { useLocale } from "../i18n/useLocale.js";
import MarketStatusBar from "./MarketStatusBar.js";
import MarketClock from "./MarketClock.js";
import { APP_VERSION } from "../shared/appVersion.js";
import type { TerminalHistoryGap } from "../features/market-data/klineContracts.js";
import { statusBarConnectionState, type ConnectionStatus } from "./statusBarState.js";

export type { ConnectionStatus } from "./statusBarState.js";

export interface StatusBarModel {
  connectionStatus: ConnectionStatus;
  historyOnly?: boolean;
  dataSource: string;
  exchangeLabel: string;
  marketLabel: string;
  wsStatus?: string;
  wsStatusLabel: string;
  barCount: number;
  loadingMoreLeft: boolean;
  hasMoreLeft: boolean;
  historyPreparing?: boolean;
  historyGap?: TerminalHistoryGap;
  indicatorComputing?: boolean;
  exchangeCatalogStatus: string;
  exchangeLimitations?: string[];
}

export interface StatusBarProps {
  status: StatusBarModel;
  extensions?: ReactNode;
  timezone?: string | undefined;
  onTimezoneChange?(zone: string): void;
}

function connectionLabel(status: StatusBarModel): string {
  if (status.historyOnly) return t("interval.historyOnly");
  if (status.wsStatus === "offline") return t("status.exchangeOffline", { exchange: status.exchangeLabel });
  if (status.connectionStatus === "connected") {
    if (status.wsStatus && status.wsStatus !== "live") return translateWsStatus(status.wsStatus);
    return t("status.connectedTo", { exchange: status.exchangeLabel });
  }
  if (status.connectionStatus === "loading") {
    return status.dataSource === "mock" ? t("status.mockDataMode") : t("status.loading");
  }
  if (status.connectionStatus === "disconnected") return t("status.disconnected");
  return status.connectionStatus;
}

function localizedMarketLabel(label: string): string {
  const normalized = label.trim().toLowerCase();
  return normalized === "spot" || normalized === "futures" || normalized === "swap"
    ? translateMarketType(normalized)
    : label;
}

function historyGapDetail(gap: TerminalHistoryGap): string {
  const utc = (seconds: number) => {
    const date = new Date(seconds * 1_000);
    return Number.isFinite(date.getTime()) ? date.toISOString().slice(0, 19).replace("T", " ") : String(seconds);
  };
  const start = utc(gap.range.start);
  const end = utc(gap.range.end);
  return `${t("status.historyGap")} · ${start === end ? start : `${start}–${end}`} UTC · ${gap.reason}`;
}

function StatusBar({ status, extensions, timezone, onTimezoneChange }: StatusBarProps) {
  useLocale();
  const historyGapLabel = status.historyGap ? historyGapDetail(status.historyGap) : null;
  const {
    dataSource,
    exchangeLabel,
    marketLabel,
    wsStatus,
    wsStatusLabel,
    barCount,
    loadingMoreLeft,
    hasMoreLeft,
    exchangeCatalogStatus,
    exchangeLimitations = [],
  } = status;
  const connectionStatus = statusBarConnectionState(status);
  const wsLabel = status.historyOnly ? t("interval.historyOnly") : wsStatus ? translateWsStatus(wsStatus) : wsStatusLabel;

  return (
    <MarketStatusBar
      source="live"
      connectionStatus={connectionStatus}
      left={<>
        <span title={wsStatus === "offline" ? t("status.ws.offlineDetail") : t("status.klineScopeDetail")}
          data-live-offline={wsStatus === "offline" ? "true" : undefined}>
          <span className={`status-dot ${connectionStatus}`} />
          {t("status.klineScope")} {connectionLabel(status)}
        </span>
        <span data-live-bar-count={barCount}>{tPlural("status.barCount", barCount)}</span>
        {status.historyPreparing && <span role="status" data-history-preparing="true">{t("preparation.title")}</span>}
        {historyGapLabel && (
          <span role="status" className="status-warning" data-history-gap="terminal" title={historyGapLabel}
            aria-label={historyGapLabel}>
            {t("status.historyGap")}
          </span>
        )}
        {status.indicatorComputing && <span role="status">{t("indicator.title")} {t("indicator.computing")}</span>}
        {loadingMoreLeft && <span className="status-accent">{t("status.loadingOlder")}</span>}
        {!hasMoreLeft && !loadingMoreLeft && <span>{t("status.noMoreHistory")}</span>}
        {dataSource === "mock" && (
          <span className="status-warning">
            {t("status.mockUnavailable", { exchange: exchangeLabel })}
          </span>
        )}
        {exchangeCatalogStatus === "fallback" && (
          <span className="status-warning">{t("status.exchangeCapabilitiesFallback")}</span>
        )}
        {exchangeLimitations.length > 0 && (
          <span title={exchangeLimitations.join(" | ")}>
            {tPlural("status.exchangeLimitationCount", exchangeLimitations.length)}
          </span>
        )}
      </>}
      right={<>
        <span className="status-market-info">
          {extensions}
          <span>{dataSource === "mock"
            ? t("status.demoMode")
            : `${exchangeLabel} ${localizedMarketLabel(marketLabel)}`}</span>
          <span title={t("status.klineScopeDetail")}>{t("status.klineScope")} {wsLabel}</span>
        </span>
        {onTimezoneChange && <MarketClock timezone={timezone || "Local"} onChange={onTimezoneChange} />}
        <span className="status-version">{`CandleScope v${APP_VERSION}`}</span>
      </>}
    />
  );
}

export default memo(StatusBar);
