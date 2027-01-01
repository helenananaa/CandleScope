import type { ReactNode } from "react";
import { DecimalInput, ConditionField, ConditionGroup, ResetConditions } from "../conditions/ConditionParts.js";
import { bpsToPercent, percentToBps } from "../conditions/costUnits.js";
import { Checkbox, Field, InlineAlert, Input, Select } from "../../../components/ui/index.js";
import { t } from "../../../i18n/index.js";
import { validStrategyRunSettings, type StrategyRunSettings, type StrategyExecutionOverrides } from "../../../shared/strategyRunSettings.js";

export function StrategyConditionsEditor({ settings, marketType, capitalAsset = "USDT", executionDefaults, preciseAvailable, preciseArchiveHint = true, rangeFixed = false, onChange, children }: {
  children?: ReactNode;
  settings: StrategyRunSettings;
  marketType: string;
  /** What custom execution starts from: the dataset's preset (A-share datasets, ADR-DATA-002 D2h). */
  executionDefaults?: StrategyExecutionOverrides | undefined;
  capitalAsset?: string | undefined;
  preciseAvailable?: boolean;
  preciseArchiveHint?: boolean;
  /** The data source fixes the range (exchange history chosen in the research workspace): no range control. */
  rangeFixed?: boolean;
  onChange(settings: StrategyRunSettings): void;
}) {
  const profile = settings.pythonBarExecution;
  const defaults = executionDefaults ?? {
    initialBalance: "10000", equityPercent: "10", leverage: "1", feeBps: marketType === "spot" ? "10" : "4", slippageBps: "1",
  };
  const values = settings.executionOverrides ?? defaults;
  const fields = [
    ["initialBalance", t("chartTester.settings.capital") + " · " + capitalAsset, undefined],
    ["equityPercent", t("conditions.size"), t("ux.signalSizingHint")],
    ["feeBps", t("strategyPanel.fee"), t("conditions.feeHelp")],
    ["slippageBps", t("ux.slippage") + " (%)", t("conditions.slipHelp")],
    ["leverage", t("backtest.leverage") + " · ×", undefined],
  ] as const;
  function reset() {
    const { executionOverrides: _removed, ...next } = settings;
    void _removed;
    if (!profile && !rangeFixed) { next.rangeMode = "ALL_AVAILABLE"; next.customRange = null; }
    if (preciseAvailable !== undefined && !profile) next.fidelityPreference = "FAST";
    onChange(next);
  }
  const canLeverage = marketType !== "spot" && !profile;
  const automatic = !settings.executionOverrides;
  const canReset = !automatic || (!profile && !rangeFixed && settings.rangeMode !== "ALL_AVAILABLE")
    || (preciseAvailable !== undefined && !profile && settings.fidelityPreference === "PRECISE");
  const dateValue = (value: number | undefined) => Number.isFinite(value) && value! > 0 ? new Date(value!).toISOString().slice(0, 16) : "";
  return <section className="strategy-conditions-editor bt-conditions" aria-label={t("chartTester.tab.settings")}>
    <div className="bt-conditions-top">
      <div className="bt-conditions-title">{t("conditions.basic")}</div>
      <ResetConditions disabled={!canReset} onReset={reset} />
    </div>
    <div className="bt-conditions-content">
    <div className="bt-conditions-basic">
    {profile && <p className="strategy-editor-note">{t("continuous.researchProfile", {
      output: t(profile.outputMode === "SIGNAL" ? "continuous.signal" : profile.outputMode === "ORDER_INTENT" ? "continuous.order" : "continuous.target"),
      model: profile.executionModel, warmup: profile.warmupBars,
    })}</p>}
    {preciseAvailable !== undefined && !profile && <>
      <Field label={t("chartTester.settings.fidelity")}>
        <Select size="sm" value={settings.fidelityPreference ?? "FAST"} onChange={(event) => onChange({
          ...settings, fidelityPreference: event.currentTarget.value === "PRECISE" ? "PRECISE" : "FAST",
        })}>
          <option value="FAST">{t("chartTester.settings.fast")}</option>
          <option value="PRECISE" disabled={!preciseAvailable}>{t("chartTester.settings.precise")}</option>
        </Select>
      </Field>
      {!preciseAvailable ? <p className="strategy-editor-note">{t("research.capability.tapeDenied")}</p>
        : preciseArchiveHint && settings.fidelityPreference === "PRECISE" && <p className="strategy-editor-note">{t("research.execution.preciseArchiveHint")}</p>}
    </>}
    {!rangeFixed && <><Field label={t("chartTester.settings.date")}>
      <Select size="sm" disabled={!!profile} value={settings.rangeMode} onChange={(event) => onChange({ ...settings, rangeMode: event.target.value as StrategyRunSettings["rangeMode"], customRange: event.target.value === "ALL_AVAILABLE" ? null : { startMs: 0, endMs: 0 } })}>
        <option value="ALL_AVAILABLE">{t("chartTester.settings.allAvailable")}</option><option value="CUSTOM">{t("ux.customRange")}</option>
      </Select>
    </Field>
    {settings.rangeMode === "CUSTOM" && <div className="bt-conditions-grid" data-pairs>
      {(["startMs", "endMs"] as const).map((key) => <Field key={key} label={t(key === "startMs" ? "ux.startUtc" : "ux.endUtc")}>
        <Input size="sm" type="datetime-local" value={dateValue(settings.customRange?.[key])} onInput={(event) => onChange({ ...settings, customRange: { startMs: settings.customRange?.startMs ?? 0, endMs: settings.customRange?.endMs ?? 0, [key]: event.currentTarget.value ? Date.parse(`${event.currentTarget.value}Z`) : 0 } })} />
      </Field>)}
    </div>}</>}
    <Checkbox checked={!automatic} label={t("ux.customExecution")}
      onChange={(event) => { const { executionOverrides: _removed, ...range } = settings; void _removed;
        onChange(event.target.checked ? { ...settings, executionOverrides: defaults } : range); }} />
    <div className="bt-conditions-grid" data-pairs>
      {fields.map(([key, label, help]) => {
        if (key === "leverage" && !canLeverage && Number(values.leverage) === 1) return null;
        if (key === "equityPercent" && profile && profile.outputMode !== "SIGNAL") return (
          <ConditionField key={key} label={label} help={help}>
            <Input size="sm" disabled value={t("conditions.script")} />
          </ConditionField>
        );
        const percent = key === "feeBps" || key === "slippageBps";
        const change = (raw: string) => onChange({ ...settings, executionOverrides: { ...values, [key]: raw } });
        return <ConditionField key={key} label={label} help={help}
          reset={!automatic && values[key] !== defaults[key] ? () => change(defaults[key]) : undefined}>
          <DecimalInput size="sm" name={key} step="any" min={key === "leverage" ? 1 : 0}
            max={key === "leverage" ? (canLeverage ? 125 : 1) : key === "equityPercent" ? 100 : undefined}
            disabled={automatic} value={percent ? bpsToPercent(values[key]) : values[key]}
            onChange={event => change(percent ? percentToBps(event.target.value) : event.target.value)} />
        </ConditionField>;
      })}
    </div>
    <small>{t(automatic ? "chartTester.settings.feePending" : "ux.customExecutionHint")}</small>
    </div>
    <div className="bt-conditions-more">
      <ConditionGroup title={t("conditions.orders")} icon="sliders" count={0} summary={t("conditions.script")}>
        <p className="bt-conditions-note">{t("ux.signalSizingHint")}</p>
        <p className="bt-conditions-note">{t("ux.positionFromCode")}</p>
        {marketType === "spot" && <p className="bt-conditions-note">{t("ux.spotCashHint")}</p>}
      </ConditionGroup>
      {children}
    </div>
    </div>
    {!validStrategyRunSettings(settings) && <InlineAlert tone="danger">{t("ux.invalidConditions")}</InlineAlert>}
  </section>;
}
