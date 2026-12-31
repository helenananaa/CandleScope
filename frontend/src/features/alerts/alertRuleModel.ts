import type {
  AlertAction,
  AlertChannelState,
  AlertConditionDraft,
  AlertDefaultPayloadInput,
  AlertDraft,
  AlertExpression,
  AlertExpressionDraft,
  AlertExpressionDraftAction,
  AlertGroupDraft,
  AlertLogicalOperator,
  AlertPayloadBuildInput,
  AlertProductInput,
  AlertRight,
  AlertRule,
  AlertRulePayload,
  AlertHistoryEvent,
  AlertTarget,
} from "./alertTypes.js";
import { parseAlertExpression } from "./alertTypes.js";
import { getLocale, t, type MessageKey } from "../../i18n/index.js";
import {
  isLegacyKlineSeriesIdentity,
  klineSeriesIdentityField,
  klineSeriesIdentityFromWire,
  klineSeriesIdentityKey,
  resolveKlineSeriesIdentity,
  type KlineSeriesIdentityInput,
} from "../market-data/klineSeriesIdentity.js";

let nodeCounter = 0;

function createNodeId(prefix = "alert-node"): string {
  nodeCounter += 1;
  return `${prefix}-${Date.now().toString(36)}-${nodeCounter.toString(36)}`;
}

const SOURCE_FIXED_LABELS: Record<string, string> = {
  rsi: "RSI(14)",
  macdHist: "MACD Histogram",
  ma20: "MA(20)",
  pineAlert: "Pine alert",
};

const SOURCE_LABEL_KEYS: Record<string, MessageKey> = {
  close: "alert.field.close",
  last: "alert.field.last",
  open: "alert.field.open",
  high: "alert.field.high",
  low: "alert.field.low",
  volume: "alert.field.volume",
};

const ALERT_SOURCE_OPTIONS = [
  { value: "close" },
  { value: "last" },
  { value: "open" },
  { value: "high" },
  { value: "low" },
  { value: "volume" },
  { value: "rsi" },
  { value: "macdHist" },
  { value: "ma20" },
] as const;

const COMPARATOR_LABEL_KEYS: Record<string, MessageKey> = {
  crossesAbove: "alert.cmp.crossesAbove",
  crossesBelow: "alert.cmp.crossesBelow",
  ">": "alert.cmp.gt",
  "<": "alert.cmp.lt",
  ">=": "alert.cmp.gte",
  "<=": "alert.cmp.lte",
  "==": "alert.cmp.eq",
  "!=": "alert.cmp.neq",
  between: "alert.cmp.between",
  outsideRange: "alert.cmp.outside",
  percentChangeAbove: "alert.cmp.pctAbove",
  percentChangeBelow: "alert.cmp.pctBelow",
};

export const ALERT_COMPARATOR_OPTIONS = [
  { value: "crossesAbove" },
  { value: "crossesBelow" },
  { value: ">" },
  { value: "<" },
  { value: ">=" },
  { value: "<=" },
  { value: "==" },
  { value: "!=" },
  { value: "between" },
  { value: "outsideRange" },
  { value: "percentChangeAbove" },
  { value: "percentChangeBelow" },
] as const;

const RIGHT_TYPE_LABEL_KEYS: Record<string, MessageKey> = {
  number: "alert.rightKind.number",
  field: "alert.rightKind.field",
  indicator: "alert.rightKind.indicator",
};

export const ALERT_RIGHT_TYPE_OPTIONS = [
  { value: "number" },
  { value: "field" },
  { value: "indicator" },
] as const;

/**
 * Any builtin indicator output can be an alert value field, written as the
 * canonical key `ind:<NAME>:<output>:<param>=<value>,...` with every
 * calculation parameter in key order (the backend rejects other spellings).
 * `rsi`, `macdHist` and `ma20` remain aliases for their default parameters.
 */
export const ALERT_INDICATOR_FIELD_PREFIX = "ind:";

export type AlertIndicatorParamValue = string | number;

export interface AlertIndicatorField {
  name: string;
  output: string;
  params: Record<string, AlertIndicatorParamValue>;
}

const ALERT_INDICATOR_ALIASES: Record<string, AlertIndicatorField> = {
  rsi: { name: "RSI", output: "rsi", params: { period: 14, source: "close" } },
  macdHist: { name: "MACD", output: "hist", params: { fast: 12, signal: 9, slow: 26, source: "close" } },
  ma20: { name: "MA", output: "ma", params: { period: 20, source: "close" } },
};

// Positional order of numeric parameters in a label such as MACD(12, 26, 9).
const INDICATOR_LABEL_PARAM_ORDER: Record<string, string[]> = {
  MACD: ["fast", "slow", "signal"],
  BOLL: ["period", "mult"],
};

export function isExtensionAlertField(value: unknown): boolean {
  return typeof value === "string" && /^ext:[a-f0-9]{64}$/.test(value);
}

export function isAlertIndicatorField(value: unknown): value is string {
  return typeof value === "string"
    && (Object.hasOwn(ALERT_INDICATOR_ALIASES, value) || value.startsWith(ALERT_INDICATOR_FIELD_PREFIX)
        || isExtensionAlertField(value));
}

export function parseAlertIndicatorField(value: unknown): AlertIndicatorField | null {
  if (typeof value !== "string") return null;
  const alias = Object.hasOwn(ALERT_INDICATOR_ALIASES, value) ? ALERT_INDICATOR_ALIASES[value] : undefined;
  if (alias) return { ...alias, params: { ...alias.params } };
  if (!value.startsWith(ALERT_INDICATOR_FIELD_PREFIX)) return null;
  const parts = value.slice(ALERT_INDICATOR_FIELD_PREFIX.length).split(":");
  if (parts.length !== 3 || !parts[0] || !parts[1]) return null;
  const params: Record<string, AlertIndicatorParamValue> = {};
  for (const item of parts[2]!.split(",").filter(Boolean)) {
    const separator = item.indexOf("=");
    if (separator <= 0) return null;
    const text = item.slice(separator + 1);
    const number = Number(text);
    params[item.slice(0, separator)] = text !== "" && Number.isFinite(number) && String(number) === text ? number : text;
  }
  return { name: parts[0]!, output: parts[1]!, params };
}

export function alertIndicatorFieldKey(field: AlertIndicatorField): string {
  const params = Object.keys(field.params).sort()
    .map((key) => `${key}=${String(field.params[key])}`)
    .join(",");
  return `${ALERT_INDICATOR_FIELD_PREFIX}${field.name}:${field.output}:${params}`;
}

/** The canonical key of a field, resolving aliases; other values pass through. */
export function canonicalAlertField(value: string): string {
  const alias = Object.hasOwn(ALERT_INDICATOR_ALIASES, value) ? ALERT_INDICATOR_ALIASES[value] : undefined;
  return alias ? alertIndicatorFieldKey(alias) : value;
}

export function alertIndicatorFieldLabel(field: AlertIndicatorField): string {
  const order = INDICATOR_LABEL_PARAM_ORDER[field.name] ?? Object.keys(field.params).sort();
  const args = order
    .filter((key) => typeof field.params[key] === "number")
    .map((key) => String(field.params[key]));
  const source = field.params.source;
  if (typeof source === "string" && source !== "close") args.push(source);
  const base = args.length ? `${field.name}(${args.join(", ")})` : field.name;
  return field.output === field.name.toLowerCase() ? base : `${base} ${field.output}`;
}

export type AlertSourceLabels = ReadonlyMap<string, string>;

export function labelForSource(value: unknown, labels?: AlertSourceLabels): string {
  const key = typeof value === "string" ? value : "";
  if (isExtensionAlertField(key)) return labels?.get(key) ?? t("settings.category.plugins") + " · " + key.slice(4, 16);
  const messageKey = SOURCE_LABEL_KEYS[key];
  if (messageKey) return t(messageKey);
  if (SOURCE_FIXED_LABELS[key]) return SOURCE_FIXED_LABELS[key]!;
  const indicator = key.startsWith(ALERT_INDICATOR_FIELD_PREFIX) ? parseAlertIndicatorField(key) : null;
  return indicator ? alertIndicatorFieldLabel(indicator) : (key || "?");
}

export function alertPriceSourceOptions(current: string, indicatorsOnly = false): { value: string; label: string }[] {
  const options = indicatorsOnly ? [] : ALERT_SOURCE_OPTIONS.filter(({ value }) => !isAlertIndicatorField(value));
  const choices: { value: string; label: string }[] = options.map(({ value }) => ({ value, label: labelForSource(value) }));
  if (current === "pineAlert") choices.push({ value: current, label: labelForSource(current) });
  return choices;
}

/** Indicator fields an expression references, in first-use order. */
export function referencedAlertIndicatorFields(expression: AlertExpressionDraft): string[] {
  const fields: string[] = [];
  const visit = (node: AlertExpressionDraft) => {
    if (node.type === "group") {
      node.children.forEach(visit);
      return;
    }
    if (isAlertIndicatorField(node.left)) fields.push(node.left);
    if ((node.rightType === "field" || node.rightType === "indicator") && isAlertIndicatorField(node.rightValue)) {
      fields.push(node.rightValue);
    }
  };
  visit(expression);
  return [...new Set(fields)];
}

export function labelForComparator(value: unknown): string {
  const key = typeof value === "string" ? value : "";
  const messageKey = COMPARATOR_LABEL_KEYS[key];
  return messageKey ? t(messageKey) : (key || "?");
}

export function labelForRightType(value: unknown): string {
  const key = typeof value === "string" ? value : "";
  const messageKey = RIGHT_TYPE_LABEL_KEYS[key];
  return messageKey ? t(messageKey) : (key || "?");
}
const RANGE_COMPARATORS = new Set(["between", "outsideRange"]);
const PERCENT_CHANGE_COMPARATORS = new Set(["percentChangeAbove", "percentChangeBelow"]);

export function createConditionNode(overrides: Partial<AlertConditionDraft> = {}): AlertConditionDraft {
  return {
    id: createNodeId("condition"),
    type: "condition",
    not: false,
    left: "close",
    comparator: "crossesAbove",
    rightType: "number",
    rightValue: "",
    rangeMin: "",
    rangeMax: "",
    percentValue: "",
    ...overrides,
  };
}

export function createGroupNode(overrides: Partial<AlertGroupDraft> = {}): AlertGroupDraft {
  return {
    id: createNodeId("group"),
    type: "group",
    op: "AND",
    not: false,
    children: [],
    ...overrides,
  };
}

export function createDefaultExpressionDraft(price?: unknown): AlertGroupDraft {
  const threshold = Number(price);
  return createGroupNode({
    op: "AND",
    children: [
      createConditionNode({
        left: "close",
        comparator: "crossesAbove",
        rightType: "number",
        rightValue: Number.isFinite(threshold) ? String(threshold) : "",
      }),
    ],
  });
}

export function createDefaultAlertDraft({
  symbol = "",
  price,
}: { symbol?: string; interval?: string; price?: unknown } = {}): AlertDraft {
  return {
    name: t("alert.defaultName", { symbol: symbol || t("alert.unnamedSymbol") }),
    description: "",
    enabled: true,
    triggerOn: "bar_close",
    expression: createDefaultExpressionDraft(price),
    maxTriggerMode: "once",
    customMaxTriggers: 5,
    expiresMode: "never",
    customExpiresAt: "",
    afterTrigger: "auto-disable",
    cooldownMode: "30s",
    customCooldownSeconds: 60,
    messageTemplate: t("alert.defaultTemplate"),
    webhookUrl: "",
    channels: {
      in_app: true,
      browser: false,
      sound: false,
      webhook: false,
      history: true,
    },
  };
}

export function expressionDraftReducer(
  node: AlertExpressionDraft,
  action: AlertExpressionDraftAction,
): AlertExpressionDraft {
  if (!node || !action) return node;
  switch (action.type) {
    case "update-node":
      return updateNode(node, action.nodeId, (target) => applyDraftPatch(target, action.patch));
    case "add-condition":
      return updateNode(node, action.nodeId, (target) => target.type === "group" ? ({
        ...target,
        children: [...target.children, createConditionNode(action.initial || {})],
      }) : target);
    case "add-group":
      return updateNode(node, action.nodeId, (target) => target.type === "group" ? ({
        ...target,
        children: [...target.children, createGroupNode({ op: "AND", children: [createConditionNode()] })],
      }) : target);
    case "delete-node":
      return deleteNode(node, action.nodeId) || node;
    case "duplicate-node": {
      const clone = findNode(node, action.nodeId);
      return clone ? appendSibling(node, action.nodeId, cloneExpressionDraftNode(clone)) : node;
    }
    default:
      return node;
  }
}

/**
 * What sets a series apart from the exchange's own (ADR-DATA-002), for a
 * target label; empty for the exchange's own series.
 */
export function alertSeriesIdentityNote(
  exchange: string | undefined,
  identity: KlineSeriesIdentityInput | null | undefined,
): string {
  const route = exchange || "binance";
  if (isLegacyKlineSeriesIdentity(route, identity)) return "";
  const resolved = resolveKlineSeriesIdentity(route, identity);
  const parts: string[] = [];
  if (resolved.venue !== route.toLowerCase()) parts.push(resolved.venue.toUpperCase());
  if (resolved.volumeSemantics === "contract_count") parts.push(t("account.contracts"));
  if (resolved.priceAdjustment !== "raw") parts.push(resolved.priceAdjustment);
  if (!parts.length) parts.push(resolved.providerId);
  return parts.join(" · ");
}

/** A parsed target's series. Parsing already refused targets whose identity it cannot read. */
export function alertTargetSeriesIdentity(target: Partial<AlertTarget>): KlineSeriesIdentityInput {
  const exchange = target.exchange || "binance";
  return (target.identity && klineSeriesIdentityFromWire(exchange, target.identity))
    || resolveKlineSeriesIdentity(exchange);
}

/** The symbol a target watches, with its series when that is not the exchange's own. */
export function alertTargetLabel(target: Partial<AlertTarget>, fallback = "--"): string {
  const series = target.unreadableIdentity !== undefined
    ? "?"
    : alertSeriesIdentityNote(target.exchange, alertTargetSeriesIdentity(target));
  return `${target.symbol || fallback}${series ? ` · ${series}` : ""}`;
}

/**
 * A target as it is saved again. An identity this client cannot read goes
 * back as received, so the server refuses it instead of the rule quietly
 * moving to the exchange's own series.
 */
export function alertTargetForSave({ unreadableIdentity, ...target }: AlertTarget): AlertTarget {
  return unreadableIdentity === undefined
    ? target
    : { ...target, identity: unreadableIdentity as NonNullable<AlertTarget["identity"]> };
}

/** One product per series: the same symbol in another series is another product (ADR-DATA-002). */
export function alertProductKey(product: AlertProductInput): string {
  const exchange = product.exchange || "binance";
  const route = `${exchange}:${product.marketType || "spot"}:${product.symbol || ""}`;
  return isLegacyKlineSeriesIdentity(exchange, product)
    ? route
    : `${route}|${klineSeriesIdentityKey(exchange, product)}`;
}

export interface AlertRuleProduct extends AlertProductInput {
  symbol: string;
  marketType: string;
  exchange: string;
  key: string;
}

/**
 * The product a saved rule watches. A series this client cannot read is that
 * rule's own product, so editing the rule cannot move it to another series
 * unless the user picks one.
 */
export function alertRuleProduct(rule: Pick<AlertRule, "id" | "target">): AlertRuleProduct | null {
  const target = rule.target;
  if (!target?.symbol) return null;
  const route = {
    symbol: target.symbol,
    marketType: target.marketType || "spot",
    exchange: target.exchange || "binance",
  };
  if (target.unreadableIdentity !== undefined) {
    return { ...route, key: `${alertProductKey(route)}|unreadable:${rule.id}`, unreadableIdentity: target.unreadableIdentity };
  }
  const product = { ...route, ...alertTargetSeriesIdentity(target) };
  return { ...product, key: alertProductKey(product) };
}

export function buildAlertPayloadFromDraft({
  draft,
  product,
  fallbackSymbol,
  fallbackMarketType,
  fallbackExchange,
  fallbackSeriesIdentity,
  interval,
}: AlertPayloadBuildInput): AlertRulePayload {
  const symbol = product?.symbol || fallbackSymbol || "";
  const marketType = product?.marketType || fallbackMarketType || "spot";
  const exchange = product?.exchange || fallbackExchange || "binance";
  // A product names its own series; the fallback series belongs to the fallback symbol only.
  const identity = product ? product : fallbackSeriesIdentity;

  return {
    name: draft.name?.trim() || t("alert.defaultRuleName", { symbol: symbol || t("alert.unnamedSymbol") }),
    description: draft.description?.trim() || "",
    enabled: draft.enabled !== false,
    target: {
      exchange,
      marketType,
      symbol,
      interval: interval || "1m",
      // A saved series this client cannot read goes back as received; the server decides whether it still stands.
      ...(product?.unreadableIdentity !== undefined
        ? { identity: product.unreadableIdentity as NonNullable<AlertTarget["identity"]> }
        : klineSeriesIdentityField(exchange, identity)),
    },
    triggerOn: draft.triggerOn || "bar_close",
    expression: buildExpressionPayload(draft.expression),
    actions: buildActionsPayload(draft),
    cooldownMs: resolveCooldownMs(draft),
    expiresAt: resolveExpiresAt(draft.expiresMode, draft.customExpiresAt),
    maxTriggers: resolveMaxTriggers(draft),
    afterTrigger: normalizeAfterTrigger(draft.afterTrigger),
    tags: ["frontend-editor"],
  };
}

export function buildDefaultAlertRulePayload({
  product,
  fallbackSymbol,
  fallbackMarketType,
  fallbackExchange,
  fallbackSeriesIdentity,
  interval,
  price,
}: AlertDefaultPayloadInput): AlertRulePayload {
  const defaultDraftInput = {
    ...(product?.symbol || fallbackSymbol
      ? { symbol: product?.symbol || fallbackSymbol }
      : {}),
    ...(interval === undefined ? {} : { interval }),
    ...(price === undefined ? {} : { price }),
  };
  return buildAlertPayloadFromDraft({
    draft: createDefaultAlertDraft(defaultDraftInput),
    ...(product === undefined ? {} : { product }),
    ...(fallbackSymbol === undefined ? {} : { fallbackSymbol }),
    ...(fallbackMarketType === undefined ? {} : { fallbackMarketType }),
    ...(fallbackExchange === undefined ? {} : { fallbackExchange }),
    ...(fallbackSeriesIdentity === undefined ? {} : { fallbackSeriesIdentity }),
    ...(interval === undefined ? {} : { interval }),
  });
}

export function createDraftFromRule(rule: AlertRule): AlertDraft {
  const maxTriggers = Number(rule?.maxTriggers);
  const cooldownMs = Number(rule?.cooldownMs);
  return {
    name: rule?.name || "Untitled Alert",
    description: rule?.description || "",
    enabled: rule?.enabled !== false,
    triggerOn: rule?.triggerOn || "bar_close",
    expression: parseExpressionPayload(rule?.expression) || createDefaultExpressionDraft(),
    maxTriggerMode: rule?.maxTriggers == null ? "unlimited" : (maxTriggers === 1 ? "once" : (maxTriggers === 3 ? "3" : "custom")),
    customMaxTriggers: Number.isFinite(maxTriggers) && maxTriggers > 0 ? maxTriggers : 5,
    expiresMode: rule?.expiresAt ? "custom" : "never",
    customExpiresAt: rule?.expiresAt ? toDatetimeLocalValue(rule.expiresAt) : "",
    afterTrigger: rule?.afterTrigger === "keep"
      ? "keep"
      : (rule?.afterTrigger === "pause" ? "pause" : "auto-disable"),
    cooldownMode: cooldownMs === 0 ? "always" : (cooldownMs === 30_000 ? "30s" : (cooldownMs === 300_000 ? "5m" : "custom")),
    customCooldownSeconds: Number.isFinite(cooldownMs) && cooldownMs > 0 ? Math.round(cooldownMs / 1000) : 60,
    messageTemplate: messageTemplateFromActions(rule.actions)
      || t("alert.defaultTemplate"),
    webhookUrl: webhookUrlFromActions(rule.actions),
    channels: actionsToChannelState(rule?.actions),
  };
}

export function describeAlertRule(rule: AlertRule | null | undefined, labels?: AlertSourceLabels): string {
  const target = rule?.target;
  const interval = target?.interval || "--";
  return `${interval} ${describeExpression(rule?.expression, labels)}`;
}

export function describeExpression(expression: AlertExpression | unknown, labels?: AlertSourceLabels): string {
  let parsed: AlertExpression;
  try {
    parsed = parseAlertExpression(expression);
  } catch {
    return t("alert.noCondition");
  }
  if ("op" in parsed) {
    if (parsed.op === "NOT") {
      return t("alert.notExpr", { expr: describeExpression(parsed.children[0], labels) });
    }
    const glue = parsed.op === "AND" ? t("alert.andGlue") : t("alert.orGlue");
    const text = parsed.children.map(child => describeExpression(child, labels)).filter(Boolean).join(glue);
    return parsed.children.length > 1 ? `(${text})` : text || t("alert.emptyGroup");
  }
  const left = labelForSource(parsed.left, labels);
  const comparator = labelForComparator(parsed.comparator);
  const right = describeRight(parsed.right, labels);
  return `${left} ${comparator} ${right}`;
}

export function describeAlertChannels(rule: AlertRule | null | undefined): string {
  const channels = (rule?.actions || [])
    // Every hit is recorded in 触发历史, so the history action is not listed as a channel.
    .filter((action) => action.enabled !== false && action.type !== "history")
    .map((action) => {
      if (action.type === "in_app") return t("alert.channelShort.inApp");
      if (action.type === "browser") return t("alert.channelShort.browser");
      if (action.type === "sound") return t("alert.channelShort.sound");
      if (action.type === "webhook") return "Webhook";
      if (action.type === "telegram") return "Telegram";
      if (action.type === "email") return t("alert.channelShort.email");
      if (action.type === "trading_signal") return t("alert.channelShort.signal");
      return action.type;
    });
  return channels.length > 0 ? channels.join(" / ") : t("alert.noChannels");
}

export function formatAlertTime(timestampMs: unknown): string {
  const ts = Number(timestampMs);
  if (!Number.isFinite(ts) || ts <= 0) return "--";
  return new Date(ts).toLocaleString(getLocale());
}

function buildExpressionPayload(node: AlertExpressionDraft): AlertExpression {
  let payload: AlertExpression;
  if (node.type === "group") {
    payload = {
      op: node.op === "OR" ? "OR" : "AND",
      children: node.children.map(buildExpressionPayload),
    };
  } else {
    payload = {
      left: node.left || "close",
      comparator: node.comparator || ">",
      right: buildRightPayload(node),
    };
  }
  return node.not ? { op: "NOT", children: [payload] } : payload;
}

function buildRightPayload(node: AlertConditionDraft): AlertRight {
  if (RANGE_COMPARATORS.has(node.comparator)) {
    const min = Number(node.rangeMin);
    const max = Number(node.rangeMax);
    return {
      type: "range",
      min: Number.isFinite(min) ? min : 0,
      max: Number.isFinite(max) ? max : 0,
    };
  }
  if (PERCENT_CHANGE_COMPARATORS.has(node.comparator)) {
    const value = Number(node.percentValue);
    return {
      type: "percent",
      value: Number.isFinite(value) ? value : 0,
    };
  }
  const type = node.rightType;
  if (type === "number") {
    const value = Number(node.rightValue);
    return { type: "number", value: Number.isFinite(value) ? value : 0 };
  }
  return { type, value: node.rightValue || "close" };
}

function parseExpressionPayload(expression: unknown): AlertExpressionDraft | null {
  let parsed: AlertExpression;
  try {
    parsed = parseAlertExpression(expression);
  } catch {
    return null;
  }
  if ("op" in parsed) {
    if (parsed.op === "NOT") {
      const child = parseExpressionPayload(parsed.children[0]);
      return child ? { ...child, not: true } : null;
    }
    return createGroupNode({
      op: parsed.op,
      children: parsed.children.map(parseExpressionPayload).filter(isExpressionDraft),
    });
  }
  const right = parsed.right;
  const rightType = right.type === "field" || right.type === "indicator" ? right.type : "number";
  return createConditionNode({
    left: parsed.left,
    comparator: parsed.comparator,
    rightType,
    rightValue: "value" in right ? String(right.value) : "",
    rangeMin: right.type === "range" ? String(right.min) : "",
    rangeMax: right.type === "range" ? String(right.max) : "",
    percentValue: right.type === "percent" ? String(right.value) : "",
  });
}

function isExpressionDraft(value: AlertExpressionDraft | null): value is AlertExpressionDraft {
  return value !== null;
}

function messageTemplateFromActions(actions: AlertAction[]): string {
  for (const action of actions) {
    if (typeof action.config.template === "string") return action.config.template;
  }
  return "";
}

function webhookUrlFromActions(actions: AlertAction[]): string {
  for (const action of actions) {
    if (action.type === "webhook" && typeof action.config.url === "string") {
      return action.config.url;
    }
  }
  return "";
}

function applyDraftPatch(
  target: AlertExpressionDraft,
  patch: Partial<AlertExpressionDraft>,
): AlertExpressionDraft {
  if (target.type === "group") {
    const op = "op" in patch && (patch.op === "AND" || patch.op === "OR") ? patch.op : target.op;
    return {
      ...target,
      op,
      not: typeof patch.not === "boolean" ? patch.not : target.not,
    };
  }
  return {
    ...target,
    not: typeof patch.not === "boolean" ? patch.not : target.not,
    left: "left" in patch && typeof patch.left === "string" ? patch.left : target.left,
    comparator: "comparator" in patch && patch.comparator ? patch.comparator : target.comparator,
    rightType: "rightType" in patch && patch.rightType ? patch.rightType : target.rightType,
    rightValue: "rightValue" in patch && typeof patch.rightValue === "string" ? patch.rightValue : target.rightValue,
    rangeMin: "rangeMin" in patch && typeof patch.rangeMin === "string" ? patch.rangeMin : target.rangeMin,
    rangeMax: "rangeMax" in patch && typeof patch.rangeMax === "string" ? patch.rangeMax : target.rangeMax,
    percentValue: "percentValue" in patch && typeof patch.percentValue === "string"
      ? patch.percentValue
      : target.percentValue,
  };
}

function buildActionsPayload(draft: AlertDraft): AlertAction[] {
  const channels = draft.channels;
  return [
    { type: "in_app", enabled: channels.in_app !== false, config: { template: draft.messageTemplate || "" } },
    { type: "browser", enabled: Boolean(channels.browser), config: { template: draft.messageTemplate || "" } },
    { type: "sound", enabled: Boolean(channels.sound), config: {} },
    { type: "webhook", enabled: Boolean(channels.webhook), config: { url: draft.webhookUrl.trim() } },
  ];
}

function actionsToChannelState(actions: AlertAction[] = []): AlertChannelState {
  const state: AlertChannelState = {
    in_app: false,
    browser: false,
    sound: false,
    webhook: false,
    history: true,
  };
  for (const action of actions) {
    if (
      action.type === "in_app"
      || action.type === "browser"
      || action.type === "sound"
      || action.type === "webhook"
    ) {
      state[action.type] = action.enabled !== false;
    }
  }
  return state;
}

function resolveMaxTriggers(draft: AlertDraft): number | null {
  if (draft.afterTrigger === "keep") return null;
  if (draft.afterTrigger === "pause") return 1;
  const mode = draft.maxTriggerMode;
  const customValue = draft.customMaxTriggers;
  if (mode === "unlimited") return null;
  if (mode === "3") return 3;
  if (mode === "custom") {
    const value = Math.max(1, Math.floor(Number(customValue) || 1));
    return value;
  }
  return 1;
}

export function describeAlertDraftExpression(expression: AlertExpressionDraft, labels?: AlertSourceLabels): string {
  try {
    return describeExpression(buildExpressionPayload(expression), labels);
  } catch {
    return t("alert.noCondition");
  }
}

export function describeAlertDispatch(event: AlertHistoryEvent): string {
  if (!event.dispatch || event.dispatch.length === 0) return t("alert.historyOnly");
  return event.dispatch.map((outcome) => {
    const channel = outcome.type === "in_app"
      ? t("alert.channelShort.inApp")
      : (outcome.type === "browser"
        ? t("alert.channelShort.browser")
        : (outcome.type === "sound" ? t("alert.channelShort.sound") : (outcome.type === "webhook" ? "Webhook" : outcome.type)));
    const status = outcome.status === "delivered"
      ? t("alert.dispatch.delivered")
      : (outcome.status === "published"
        ? t("alert.dispatch.published")
        : (outcome.status === "queued"
          ? t("alert.dispatch.queued")
          : (outcome.status === "retrying"
            ? t("alert.dispatch.retrying")
            : (outcome.status === "unavailable" ? t("alert.dispatch.unavailable") : outcome.status))));
    return `${channel}: ${status}`;
  }).join(" / ");
}

function normalizeAfterTrigger(value: AlertDraft["afterTrigger"]): "auto_disable" | "keep" | "pause" {
  if (value === "keep" || value === "pause") return value;
  return "auto_disable";
}

function resolveCooldownMs(draft: AlertDraft): number {
  if (draft.cooldownMode === "always") return 0;
  if (draft.cooldownMode === "5m") return 300_000;
  if (draft.cooldownMode === "custom") {
    const seconds = Math.max(0, Math.floor(Number(draft.customCooldownSeconds) || 0));
    return seconds * 1000;
  }
  return 30_000;
}

function resolveExpiresAt(mode: AlertDraft["expiresMode"], customValue: string): number | null {
  if (mode === "1h") return Date.now() + 60 * 60 * 1000;
  if (mode === "today") {
    const end = new Date();
    end.setHours(23, 59, 59, 999);
    return end.getTime();
  }
  if (mode === "7d") return Date.now() + 7 * 24 * 60 * 60 * 1000;
  if (mode === "custom" && customValue) {
    const value = new Date(customValue).getTime();
    return Number.isFinite(value) ? value : null;
  }
  return null;
}

function toDatetimeLocalValue(timestampMs: number): string {
  const date = new Date(Number(timestampMs));
  if (!Number.isFinite(date.getTime())) return "";
  const offsetMs = date.getTimezoneOffset() * 60_000;
  return new Date(date.getTime() - offsetMs).toISOString().slice(0, 16);
}

function updateNode(
  node: AlertExpressionDraft,
  nodeId: string,
  updater: (node: AlertExpressionDraft) => AlertExpressionDraft,
): AlertExpressionDraft {
  if (node.id === nodeId) return updater(node);
  if (node.type !== "group") return node;
  return {
    ...node,
    children: (node.children || []).map((child) => updateNode(child, nodeId, updater)),
  };
}

function deleteNode(node: AlertExpressionDraft, nodeId: string): AlertExpressionDraft | null {
  if (node.id === nodeId) return null;
  if (node.type !== "group") return node;
  return {
    ...node,
    children: (node.children || [])
      .map((child) => deleteNode(child, nodeId))
      .filter(isExpressionDraft),
  };
}

function appendSibling(
  node: AlertExpressionDraft,
  nodeId: string,
  sibling: AlertExpressionDraft,
): AlertExpressionDraft {
  if (node.type !== "group") return node;
  const children = node.children || [];
  const index = children.findIndex((child) => child.id === nodeId);
  if (index >= 0) {
    return {
      ...node,
      children: [...children.slice(0, index + 1), sibling, ...children.slice(index + 1)],
    };
  }
  return {
    ...node,
    children: children.map((child) => appendSibling(child, nodeId, sibling)),
  };
}

function findNode(node: AlertExpressionDraft, nodeId: string): AlertExpressionDraft | null {
  if (node.id === nodeId) return node;
  if (node.type !== "group") return null;
  for (const child of node.children || []) {
    const found = findNode(child, nodeId);
    if (found) return found;
  }
  return null;
}

function cloneExpressionDraftNode(node: AlertExpressionDraft): AlertExpressionDraft {
  if (node.type === "group") {
    return createGroupNode({
      op: node.op,
      not: node.not,
      children: (node.children || []).map(cloneExpressionDraftNode),
    });
  }
  return createConditionNode({
    not: node.not,
    left: node.left,
    comparator: node.comparator,
    rightType: node.rightType,
    rightValue: node.rightValue,
    rangeMin: node.rangeMin,
    rangeMax: node.rangeMax,
    percentValue: node.percentValue,
  });
}

function describeRight(right: AlertRight, labels?: AlertSourceLabels): string {
  if (right.type === "range") return t("alert.rangeTo", { min: String(right.min ?? "?"), max: String(right.max ?? "?") });
  if (right.type === "percent") return `${right.value ?? "?"}%`;
  if (right.type === "number") return String(right.value ?? "?");
  return `${labelForRightType(right.type)}:${labelForSource(right.value, labels)}`;
}
