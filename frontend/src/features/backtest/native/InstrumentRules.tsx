import { useState } from "react";
import { Button, Input, InlineAlert } from "../../../components/ui/index.js";
import { t } from "../../../i18n/index.js";
import type { useCatalogPreview } from "./useCatalogPreview.js";
import { contractDraftKeys, type PineContractDraft } from "../../indicators/pineContractMetadata.js";
import { decimalText } from "../conditions/costUnits.js";
import { DecimalInput, ConditionField } from "../conditions/ConditionParts.js";
import { resetRules, ruleCount, withoutOrderTick, type RuleMarket } from "./conditionModel.js";
import type { AdvancedInputs } from "./nativeInputs.js";
import type { NativeHostSettings } from "./nativeExecutionSettings.js";

export function InstrumentRules({ market, historical, catalog, value, onChange, host, onHost, disabled }: {
  market: RuleMarket; catalog: ReturnType<typeof useCatalogPreview>; historical: boolean; value: AdvancedInputs; onChange(inputs: AdvancedInputs): void;
  host: NativeHostSettings | null; onHost(settings: NativeHostSettings): void; disabled: boolean;
}) {
  const { symbol, exchange } = market;
  const { preview, error, refresh } = catalog;
  const [editing, setEditing] = useState(false);
  const orderTick = host?.price_tick;
  const count = ruleCount(value) + Number(orderTick != null);
  const labelFor = (field: keyof PineContractDraft) => field === "currency" ? t("search.quoteAsset")
    : field === "priceTickSize" ? t("native.inputs.priceTick") : t(`native.inputs.${field}`);
  const display = (field: keyof PineContractDraft) => historical || !preview?.[field] ? "—"
    : field === "currency" ? preview[field] : decimalText(preview[field]);
  const automatic = !historical && !count && !editing && !!preview;
  if (!historical && preview === undefined && !count) return <small role="status">{t("status.loading")}</small>;
  const clear = () => {
    setEditing(false);
    onChange(resetRules(value));
    if (host && orderTick != null) onHost(withoutOrderTick(host));
  };
  function update(field: keyof PineContractDraft, raw: string) {
    const next = { ...value };
    if (raw) next[field] = field === "currency" ? raw.toUpperCase() : raw;
    else delete next[field];
    onChange(next);
  }
  return <>
    <div className="bt-form-row">
      <strong>{symbol} · {exchange.toUpperCase()}</strong>
      {automatic && <Button size="sm" disabled={disabled} onClick={() => setEditing(true)}>{t("indicator.customBadge")}</Button>}
      {!historical && exchange !== "local" && <Button size="sm" variant="ghost" disabled={disabled || preview === undefined}
        onClick={refresh}>{t("account.refresh")}</Button>}
    </div>
    {automatic ? <dl className="bt-rule-values">
      {contractDraftKeys.map(field => <div key={field}>
        <dt>{labelFor(field)}</dt><dd>{display(field)}</dd>
      </div>)}
    </dl> : <>
    {historical ? <p className="bt-conditions-note">{t("conditions.fromFile")}</p> : error
      ? <InlineAlert tone="warning">{t("replay.picker.catalogFailed")}</InlineAlert>
      : <p className="bt-conditions-note" data-warning={preview === null && !value.priceTickSize}>
        {preview === undefined ? t("status.loading") : preview ? t("conditions.catalog") : t("conditions.missing")}
      </p>}
    <div className="bt-conditions-grid">
      {contractDraftKeys.map(field => {
        if (historical && !value[field]) return null;
        const label = labelFor(field);
        return <ConditionField key={field} label={label} reset={!disabled && value[field] ? () => update(field, "") : undefined}>
          <Input size="sm" disabled={disabled || historical} value={value[field] ?? ""} name={field}
            inputMode={field === "currency" ? "text" : "decimal"} placeholder={display(field)}
            onChange={ev => update(field, ev.target.value)} />
        </ConditionField>;
      })}
      {host && !historical && <ConditionField label={t("native.external.price_tick")}
        reset={disabled || orderTick == null ? undefined : () => onHost(withoutOrderTick(host))}>
        <DecimalInput size="sm" min="0" step="any" disabled={disabled} value={orderTick ?? ""} name="orderTick"
          placeholder={value.priceTickSize || decimalText(preview?.priceTickSize ?? "") || "—"}
          onChange={event => onHost(event.target.value === "" ? withoutOrderTick(host) : { ...host, price_tick: Number(event.target.value) })} />
      </ConditionField>}
    </div>
    {(count > 0 || editing) && <Button size="sm" variant="ghost" disabled={disabled} onClick={clear}>{t("conditions.reset")}</Button>}
    </>}
  </>;
}
