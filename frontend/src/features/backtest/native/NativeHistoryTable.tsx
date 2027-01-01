import { Icon } from "../../../components/icons/Icon.js";
import { Badge, OptionButton } from "../../../components/ui/index.js";
import { t } from "../../../i18n/index.js";
import { useLocale } from "../../../i18n/useLocale.js";
import { formatIntervalLabel } from "../../../utils/intervals.js";
import { researchStateTone } from "../research/researchStateTone.js";
import { researchStateLabel } from "../research/researchLabels.js";
import { formatReportPercent } from "./nativeReportAnalytics.js";
import type { HistoryItem } from "./nativeRunHistory.js";

export function NativeHistoryTable({ rows, label, active, busy, onShow }: {
  rows: HistoryItem[]; label: string; active: string | undefined; busy: boolean; onShow(id: string): void;
}) {
  const locale = useLocale();
  const shortDate = new Intl.DateTimeFormat(locale, { dateStyle: "short", timeStyle: "medium" });
  return <ul className="native-history-list" aria-label={label}>
    <li className="native-history-columns">
      <span>{t("trade.time")}</span><span>{t("strategyCompare.condition.symbol")} · {t("strategyCompare.condition.interval")}</span>
      <span>{t("indicator.param.fast")} / {t("indicator.param.slow")}</span><span>{t("replay.shell.position")}</span>
      <span>{t("native.external.initial_balance")}</span><span>{t("strategyPanel.return")}</span>
      <span>{t("chartTester.result.maxDrawdown")}</span><span>{t("chartTester.result.trades")}</span>
      <span>{t("research.replay.state")}</span><span />
    </li>
    {rows.map(item => <li key={item.run_id}>
      <OptionButton variant="row" className="native-history-row" disabled={busy} aria-current={active === item.run_id}
        title={t("ux.openResult")} onClick={() => onShow(item.run_id)}>
        <time dateTime={new Date(item.created_at_ms).toISOString()}>{shortDate.format(item.created_at_ms)}</time>
        <span title={item.symbol}>{item.symbol?.split(":").at(-1) ?? "—"}{item.interval && <> · {formatIntervalLabel(item.interval)}</>}</span>
        <span>{item.fast && item.slow ? `${item.fast} / ${item.slow}` : "—"}</span>
        <span title={t("strategyPanel.size")}>{formatReportPercent(item.size ?? null, locale)}</span>
        <span>{item.capital?.toLocaleString(locale, { maximumFractionDigits: 8 }) ?? "—"}</span>
        <span className={item.change ? item.change < 0 ? "negative" : "positive" : ""}>{formatReportPercent(item.change ?? null, locale)}</span>
        <span>{formatReportPercent(item.drawdown ?? null, locale)}</span>
        <span>{item.trades ?? "—"}</span>
        <Badge tone={researchStateTone(item.state === "INTERRUPTED" ? "FAILED" : item.state)}>{researchStateLabel(item.state)}</Badge>
        <Icon name="chevron-right" size={14} />
      </OptionButton>
    </li>)}
  </ul>;
}
