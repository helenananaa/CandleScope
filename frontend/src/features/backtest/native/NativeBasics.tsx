import { useState } from "react";
import { Button, Input, SegmentedControl } from "../../../components/ui/index.js";
import { t } from "../../../i18n/index.js";
import { useLocale } from "../../../i18n/useLocale.js";
import { bpsToPercent, percentToBps } from "../conditions/costUnits.js";
import { DecimalInput, ConditionField } from "../conditions/ConditionParts.js";
import type { FollowRange } from "../follow/scriptFollow.js";
import type { NativeHostSettings } from "./nativeExecutionSettings.js";
import { defaultSma, manualBounds, recentDates, smaSource, type DateSelection, type QuickChange, type SmaSettings } from "./nativeQuickSettings.js";

export interface BasicsProps {
  sma: SmaSettings | null;
  host: NativeHostSettings | null;
  disabled: boolean;
  allowLoaded: boolean;
  range: DateSelection | null;
  loaded: FollowRange | null;
  onChange(change: QuickChange): void;
  onInvalid(invalid: boolean): void;
  onScript?: (() => void) | undefined;
}

export function NativeBasics({ sma, host, disabled, allowLoaded, range, loaded, onChange, onInvalid, onScript }: BasicsProps) {
  const locale = useLocale();
  // Unfinished values stay in the field and block submission. Never serialize
  // an empty number as zero or replace a hand-written script.
  const [invalid, setInvalid] = useState<Record<string, string>>({});
  const number = (name: string, label: string, value: number | string, fallback: number, min: number,
    max: number | undefined, change: (raw: string) => QuickChange, help?: string) => {
    const valid = (raw: string) => !!raw.trim() && Number.isFinite(+raw) && +raw >= min && (max == null || +raw <= max);
    const update = (raw: string) => {
      const next = { ...invalid };
      if (!valid(raw)) next[name] = raw;
      else {
        delete next[name];
        onChange(change(raw));
      }
      setInvalid(next);
      onInvalid(Object.keys(next).length > 0);
    };
    const raw = invalid[name] ?? String(value);
    return <ConditionField label={label} help={help} error={!valid(raw) ? t("conditions.invalid") : undefined}
      reset={!disabled && (invalid[name] !== undefined || +raw !== fallback) ? () => update(String(fallback)) : undefined}>
      <DecimalInput size="sm" name={name} min={min} max={max} step="any" disabled={disabled}
        value={raw} onChange={event => update(event.target.value)} />
    </ConditionField>;
  };
  const script = (patch: Partial<SmaSettings>) => sma ? {
    source: smaSource({ ...sma, ...(host ? { capital: host.initial_balance, fee: 0 } : {}), ...patch }),
  } : {};
  return <div className="bt-conditions-basic">
    <div className="bt-conditions-title">{t("conditions.basic")}</div>
    {range && <>
      {allowLoaded && <div className="bt-form-row">
        <span>{t("chartTester.settings.date")}</span>
        <SegmentedControl size="sm" label={t("chartTester.settings.date")} value={range.mode}
          options={[{ value: "loaded" as const, label: t("native.loadedRange"), disabled },
            { value: "manual" as const, label: t("ux.customRange"), disabled }]}
          onChange={mode => onChange({ range: { ...range, mode } })} />
      </div>}
      {range.mode === "loaded" ? <small>{loaded ? t("chartTester.settings.dateAbsolute", {
        start: new Date(loaded.start_time_ms).toLocaleString(locale, { timeZone: "UTC" }),
        end: new Date(loaded.end_time_ms).toLocaleString(locale, { timeZone: "UTC" }),
      }) + " UTC" : t("chartTester.run.waitingForChart")}</small> : <>
        <div className="bt-conditions-grid" data-pairs>
          <ConditionField label={t("preparation.startDate")}>
            <Input size="sm" disabled={disabled} type="date" value={range.start}
              onChange={event => onChange({ range: { ...range, start: event.target.value } })} />
          </ConditionField>
          <ConditionField label={t("preparation.endDate")} reset={disabled ? undefined : () => onChange({ range: recentDates(7) })}>
            <Input size="sm" disabled={disabled} type="date" value={range.end}
              onChange={event => onChange({ range: { ...range, end: event.target.value } })} />
          </ConditionField>
        </div>
        {!manualBounds(range) && <p className="bt-conditions-note" data-warning>{t("strategyPanel.badDate")}</p>}
      </>}
    </>}
    {(sma || host) && <div className="bt-conditions-grid" data-pairs>
      {number("capital", t("native.external.initial_balance"), host?.initial_balance ?? sma!.capital, defaultSma.capital, Number.MIN_VALUE,
        undefined, raw => ({ ...script({ capital: Number(raw) }), ...(host ? { hostSettings: { ...host, initial_balance: Number(raw) } } : {}) }))}
      {sma && number("size", t("conditions.size"), sma.size, defaultSma.size, 0.000001, 100,
        raw => script({ size: Number(raw) }), t("conditions.sizeHelp"))}
      {number("fee", t("strategyPanel.fee"), host ? bpsToPercent(host.taker_fee_bps) : sma!.fee, 0, 0, 10, raw =>
        host ? { hostSettings: { ...host, taker_fee_bps: Number(percentToBps(raw)) } } : script({ fee: Number(raw) }), t("conditions.feeHelp"))}
      {host && number("slippage", t("ux.slippage") + " (%)", bpsToPercent(host.slippage_bps), 0.01, 0, 10, raw =>
        ({ hostSettings: { ...host, slippage_bps: Number(percentToBps(raw)) } }), t("conditions.slipHelp"))}
      {sma && !host && <ConditionField label={t("ux.slippage")}>
        <Input size="sm" disabled value={t("conditions.script")} />
      </ConditionField>}
    </div>}
    {!sma && <div className="bt-condition-stack">
      <p className="bt-conditions-note">{host ? t("conditions.size") + " · " + t("conditions.script") : t("native.description")}</p>
      {onScript && <Button size="sm" variant="ghost" onClick={onScript}>{t("native.source")}</Button>}
    </div>}
  </div>;
}
