import { contractDraftKeys, pineContractMetadata, quantityDecimalPlaces, type PineContractDraft } from "../../indicators/pineContractMetadata.js";
import { emptyAdvancedInputs, type AdvancedInputs } from "./nativeInputs.js";
import { defaultExecutionDraft, sameExecutionData, type NativeHostSettings } from "./nativeExecutionSettings.js";
import { defaultSma, smaSource, type SmaSettings } from "./nativeQuickSettings.js";
import { defaultWorkbenchAccount, type WorkbenchAccountDraft } from "./workbenchAccountInputs.js";

import type { NativeRun } from "./nativeBacktestApi.js";

export type RuleMarket = { exchange: string; marketType: string; symbol: string };
type CatalogItem = Record<string, unknown>;

/** The catalog search is fuzzy. Never apply a neighboring instrument's rules.
 * Show only a preview here. The engine binds the actual snapshot at run time. */
export function catalogPreview(raw: unknown, ref: RuleMarket): PineContractDraft | null {
  if (!raw || typeof raw !== "object" || !("symbols" in raw) || !Array.isArray(raw.symbols)) return null;
  const rows = raw.symbols.filter((row: CatalogItem) => row &&
    String(row.exchange).toLowerCase() === ref.exchange.toLowerCase() &&
    String(row.marketType).toLowerCase() === ref.marketType.toLowerCase() &&
    String(row.symbol).toUpperCase() === ref.symbol.toUpperCase());
  if (rows.length !== 1) return null;
  const match = rows[0] as CatalogItem;
  const positive = (val: unknown) => (typeof val === "string" || typeof val === "number")
    && Number.isFinite(Number(val)) && Number(val) > 0 ? String(val) : undefined;
  const priceTickSize = positive(match.priceTickSize);
  if (!priceTickSize) return null;
  const currency = match.quoteAsset || match.currency;
  const rules: PineContractDraft = { priceTickSize };
  if (typeof currency === "string" && /^[A-Z]{1,20}$/.test(currency)) rules.currency = currency;
  const multiplier = positive(match.contractMultiplier);
  if (multiplier) rules.pointValue = multiplier;
  try {
    const step = positive(match.quantityStep);
    if (step) {
      const places = quantityDecimalPlaces(step);
      rules.quantityStep = step;
      if (places <= 9) rules.quantityPrecision = String(places);
    }
    const minimum = positive(match.minQuantity);
    if (minimum) {
      quantityDecimalPlaces(minimum);
      rules.minContract = minimum;
    }
  } catch { /* The runtime validates the original catalog values, do not round them for the preview. */ }
  return rules;
}

export const countChanges = (...flags: unknown[]) => flags.filter(Boolean).length;
export const ruleCount = (inputs: PineContractDraft) => contractDraftKeys.filter(k => inputs[k]).length;
// Model dumps add null fields and an empty symbol table even when the user
// hasn't supplied any data. Treat those defaults like an empty editor.
function defined(value: unknown) {
  if (value == null) return {};
  if (typeof value !== "object" || Array.isArray(value)) return value;
  return Object.fromEntries(Object.entries(value as Record<string, unknown>).filter(([, entry]) => entry != null));
}

function environment(value: unknown) {
  const record = defined(value);
  if (!record || typeof record !== "object" || Array.isArray(record)) return record;
  const { chartMetadata, symbolMetadata, ...other } = record as Record<string, unknown>;
  const symbols = Object.entries(defined(symbolMetadata) as Record<string, unknown>);
  return { ...other, chartMetadata: defined(chartMetadata),
    symbolMetadata: Object.fromEntries(symbols.map(([name, entry]) => [name, defined(entry)])) };
}

export function advancedSettingsChanged(config: NativeRun["config"], draft: AdvancedInputs) {
  if (!config) return false;
  try {
    return !sameExecutionData(defined(config.context?.metadata), defined(pineContractMetadata(draft)))
      || !sameExecutionData(config.libraries ?? {}, JSON.parse(draft.libraries))
      || !sameExecutionData(config.currency_rates ?? null, draft.currencyRates?.trim() ? JSON.parse(draft.currencyRates) : null)
      || !sameExecutionData(environment(config.host_inputs), environment(JSON.parse(draft.hostInputs || "{}")));
  } catch { return true; }
}

export function developerChanges(value: AdvancedInputs) {
  const custom = (code?: string) => !!code?.trim() && code.trim() !== "{}";
  return countChanges(custom(value.libraries), custom(value.hostInputs), custom(value.currencyRates));
}

export function accountChanges(value: WorkbenchAccountDraft) {
  const defaults = defaultWorkbenchAccount();
  return countChanges(value.accountModel !== defaults.accountModel, value.leverage !== defaults.leverage,
    value.fundingMode !== defaults.fundingMode, value.uploaded, value.participationEnabled, value.participationRate !== defaults.participationRate);
}

export function withCatalogTick(value: AdvancedInputs, preview: PineContractDraft | null | undefined) {
  if (value.priceTickSize || !preview?.priceTickSize || !ruleCount(value)) return value;
  return { ...value, priceTickSize: preview.priceTickSize };
}

export function resetRules(value: AdvancedInputs) {
  const next = { ...value };
  for (const key of contractDraftKeys) delete next[key];
  return next;
}

// Arbitrary scripts, their input parameters and SMA signal periods belong to
// the editor. Resetting execution should never replace them with the example.
export function defaultConditions(sma: SmaSettings | null, source: string) {
  return {
    source: sma ? smaSource({ ...defaultSma, fast: sma.fast, slow: sma.slow }) : source,
    advanced: emptyAdvancedInputs(), account: defaultWorkbenchAccount(), execution: defaultExecutionDraft(),
  };
}

export function withoutOrderTick(value: NativeHostSettings) {
  const next = { ...value };
  delete next.price_tick;
  return next;
}
