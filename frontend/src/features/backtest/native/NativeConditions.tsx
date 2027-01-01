import { useState, type ComponentProps } from "react";
import { Button, Checkbox, Disclosure, Field, FileDrop, InlineAlert, SegmentedControl, Select } from "../../../components/ui/index.js";
import { t } from "../../../i18n/index.js";
import { ConditionGroup, Help, ResetConditions } from "../conditions/ConditionParts.js";
import { researchFidelityLabel } from "../research/researchLabels.js";
import { accountChanges, countChanges, developerChanges, ruleCount, type RuleMarket } from "./conditionModel.js";
import { InstrumentRules } from "./InstrumentRules.js";
import { DeveloperInputs, NativeAdvancedInputs } from "./NativeAdvancedInputs.js";
import { NativeBasics, type BasicsProps } from "./NativeBasics.js";
import { NativePreparationContexts } from "./NativePreparationContexts.js";
import { WorkbenchAccountSettings } from "./WorkbenchAccountSettings.js";
import type { NativeExecutionMode } from "./nativeBacktestApi.js";
import { BOOK_FIDELITIES, type AdvancedInputs } from "./nativeInputs.js";
import type { NativePreparationContext } from "./nativePreparationInputs.js";

interface Props extends BasicsProps {
  market: RuleMarket;
  allowNative: boolean;
  onEngine(mode: NativeExecutionMode): void;
  onReset(): void;
  account: ComponentProps<typeof WorkbenchAccountSettings>;
  onResetAccount(): void;
  order: {
    fidelity: string; fill: boolean; costs: boolean;
    onFidelity(value: string): void; onFill(value: boolean): void; onCosts(value: boolean): void;
    fileKey: number; fileState: "ready" | "loading" | "missing" | "invalid"; hasFile: boolean; bookFileNeeded: boolean;
    origin: string | null; onOrigin(value: string): void; onFile(file: File | null): void;
  };
  advanced: AdvancedInputs;
  onAdvanced(next: AdvancedInputs): void;
  canPrepare: boolean;
  prepared: NativePreparationContext[];
  onPrepared(value: NativePreparationContext[]): void;
  ruleError: boolean;
  rulesOpen: boolean;
  onRulesOpen(open: boolean): void;
  catalog: ComponentProps<typeof InstrumentRules>["catalog"];
}

function MatchingData({ order, disabled }: Pick<Props, "order" | "disabled">) {
  if (order.fidelity === "BAR_APPROX") return null;
  const help = order.fidelity === "BOOK_DEPTH" ? t("native.external.depthHint")
    : order.fidelity === "BOOK_SAMPLED" ? t("native.external.sampledHint") : t("native.external.dataHint");
  return <>
    {order.origin != null && order.fidelity === "TRADE_TAPE" && !order.hasFile &&
      <Field label={t("native.external.executionOrigin")}>
        <Select size="sm" disabled={disabled} value={order.origin} onChange={event => order.onOrigin(event.target.value)}>
          <option value="">{t("native.external.originRequired")}</option>
          <option value="binance-futures">{t("native.external.binanceUsdm")}</option>
        </Select>
      </Field>}
    <FileDrop key={order.fileKey} compact label={t("native.external.executionData")} hint=".json"
      accept="application/json,.json" disabled={disabled} onFiles={([file]) => order.onFile(file ?? null)} />
    {order.fileState === "missing" && <InlineAlert tone="warning">{t("native.external.uploadMissing")}</InlineAlert>}
    {order.fileState === "loading" && <small role="status">{t("status.loading")}</small>}
    {order.fileState === "invalid" && <InlineAlert tone="danger">{t("conditions.invalid")}</InlineAlert>}
    {(order.hasFile || order.fileState !== "ready") && <Button size="sm" variant="ghost" disabled={disabled}
      onClick={() => order.onFile(null)}>{t("native.external.clearUpload")}</Button>}
    <Disclosure summary={t("native.external.fidelity") + " · " + researchFidelityLabel(order.fidelity)}>
      <p className="bt-conditions-note">{help}</p>
    </Disclosure>
  </>;
}

export function NativeConditions(props: Props) {
  const { market, disabled, host, order, account, advanced, onAdvanced } = props;
  const [showData, setShowData] = useState(false);
  const [resetVersion, setResetVersion] = useState(0);
  const historical = !!host && account.value.accountModel === "LINEAR_PERP_ONE_WAY_V2";
  const accountCount = accountChanges(account.value);
  const showAccount = market.marketType !== "spot" || order.fidelity === "BAR_APPROX" || accountCount > 0;
  const rules = ruleCount(advanced) + Number(host?.price_tick != null);
  const extra = advanced.contexts.length + Number(!!advanced.magnifier) + props.prepared.length;
  const developer = developerChanges(advanced);
  const accuracyHelp = order.fidelity === "BAR_APPROX" ? t("conditions.barHelp")
    : order.fidelity === "TRADE_TAPE" ? t("conditions.tradeHelp") : t("conditions.bookHelp");
  const reset = () => { setResetVersion(n => n + 1); props.onInvalid(false); props.onReset(); };
  return <section className="bt-conditions" aria-label={t("chartTester.tab.settings")}>
    <div className="bt-conditions-top">
      <div className="bt-conditions-title">
        {t("strategyExecution.title")}
        <Help text={t(host ? "native.external.description" : "native.description")} />
      </div>
      <SegmentedControl size="sm" label={t("strategyExecution.title")} value={host ? "CANDLESCOPE" : "NATIVE"}
        options={[{ value: "NATIVE" as const, label: t("strategyExecution.script"), disabled: disabled || !props.allowNative },
          { value: "CANDLESCOPE" as const, label: t("strategyExecution.candleScope"), disabled }]}
        onChange={props.onEngine} />
      <ResetConditions disabled={disabled} onReset={reset} confirm />
    </div>
    <div className="bt-conditions-content">
      <NativeBasics key={resetVersion} {...props} />
      <div className="bt-conditions-more">
        {host && <>
          <div className="bt-form-row">
            <div className="bt-conditions-title">{t("native.external.fidelity")}<Help text={accuracyHelp} /></div>
            <Select aria-label={t("native.external.fidelity")} size="sm" disabled={disabled} value={order.fidelity}
              onChange={event => order.onFidelity(event.target.value)}>
              {["BAR_APPROX", "TRADE_TAPE", ...BOOK_FIDELITIES].map(key =>
                <option key={key} value={key}>{researchFidelityLabel(key)}</option>)}
            </Select>
          </div>
          <p className="bt-conditions-note" data-warning={order.bookFileNeeded}
            data-testid={order.bookFileNeeded ? "native-book-file-required" : undefined}>{accuracyHelp}</p>
          <MatchingData order={order} disabled={disabled} />
          <ConditionGroup title={t("conditions.orders")} icon="sliders" count={countChanges(order.fill, !order.costs)}>
            <Checkbox disabled={disabled} checked={order.fill} onChange={event => order.onFill(event.target.checked)}
              label={t("native.external.fillRecalculation")} description={t("native.external.fillHint")} />
            <Checkbox checked={order.costs} disabled={disabled} onChange={event => order.onCosts(event.target.checked)}
              label={t("native.cost.enable")} description={t("native.cost.enableHelp")} />
          </ConditionGroup>
          {showAccount && <ConditionGroup title={t("conditions.risk")} icon="wallet" count={accountCount} warning={!!account.error}>
            <WorkbenchAccountSettings {...account} error="" marketType={market.marketType} fidelity={order.fidelity} />
            {accountCount > 0 && <Button size="sm" variant="ghost" disabled={disabled}
              onClick={props.onResetAccount}>{t("conditions.reset")}</Button>}
          </ConditionGroup>}
          {account.error && <InlineAlert tone="warning">{account.error}</InlineAlert>}
        </>}
        {!host && <div className="bt-conditions-title">{t("replay.hub.sectionAdvanced")}</div>}
        <ConditionGroup title={t("conditions.rules")} icon="exchange" count={rules} onToggle={props.onRulesOpen}
          warning={props.ruleError || (!historical && props.catalog.error)} summary={historical ? t("conditions.fromFile") : props.catalog.error ? t("replay.picker.catalogFailed") : props.catalog.preview === null ? t("settings.diag.unset") : t("local.autoDetect")}>
          {props.rulesOpen && <InstrumentRules key={JSON.stringify([resetVersion, market.exchange, market.marketType, market.symbol, historical])} catalog={props.catalog}
            market={market} historical={historical} value={advanced} onChange={onAdvanced} disabled={disabled}
            host={host} onHost={hostSettings => props.onChange({ hostSettings })} />}
        </ConditionGroup>
        {props.ruleError && <InlineAlert tone="warning">{t("conditions.rules")} · {t("conditions.invalid")}</InlineAlert>}
        <ConditionGroup title={t("conditions.inputs")} icon="database" count={extra} onToggle={setShowData}>
          {showData && <>
            {(props.canPrepare || props.prepared.length > 0) && <NativePreparationContexts
              value={props.prepared} onChange={props.onPrepared} disabled={disabled} exchange={market.exchange}
              marketType={market.marketType} symbol={market.symbol} />}
            <strong>{t("native.inputs.addContext")}</strong>
            <NativeAdvancedInputs embedded native={!host} value={advanced} onChange={onAdvanced}
              language="pine" disabled={disabled} exchange={market.exchange} />
          </>}
        </ConditionGroup>
        <ConditionGroup title={t("conditions.developer")} icon="wrench" count={developer}>
          <DeveloperInputs key={resetVersion} value={advanced} onChange={onAdvanced} disabled={disabled} />
        </ConditionGroup>
      </div>
    </div>
  </section>;
}
