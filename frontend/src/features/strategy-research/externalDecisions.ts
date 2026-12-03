import { t } from "../../i18n/index.js";

/** One decision an external model gave on a bar of its run. */
export interface ExternalDecision {
  cursor: number;
  timeMs: number;
  /** What the model asked for, in the page's language. */
  label: string;
  reason: string;
}

function record(value: unknown): Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value) ? value as Record<string, unknown> : {};
}

function orderLabel(order: Record<string, unknown>): string {
  return [order.side, order.qty, order.type, order.limit_price, order.stop_price].filter((part) => part !== undefined).join(" ");
}

function decisionLabel(kind: unknown, payload: Record<string, unknown>): string {
  if (kind === "TARGET_POSITION") return `${t("replay.shell.position")} ${String(payload.targetExposure)}`;
  if (kind === "SIGNAL") {
    if (payload.direction === "LONG") return t("report.long");
    return payload.direction === "SHORT" ? t("report.short") : t("local.kind.exit");
  }
  return (Array.isArray(payload.intents) ? payload.intents.map(record) : [payload]).map(orderLabel).join("; ");
}

/** The decisions in recorded calls of an external model; calls without one (start, warm-up, close) are skipped. */
export function externalDecisions(items: ReadonlyArray<Record<string, unknown>>): ExternalDecision[] {
  return items.flatMap((item) => {
    const decision = record(record(item.reply).decision);
    const timeMs = record(record(item.payload).observation).event_time_ms;
    if (decision.kind === undefined || typeof timeMs !== "number") return [];
    const payload = record(decision.payload);
    return [{ cursor: Number(item.cursor), timeMs, label: decisionLabel(decision.kind, payload),
      reason: typeof payload.reasonCode === "string" ? payload.reasonCode : "" }];
  });
}

/** The decisions that ask for something else than the one before. */
export function changedDecisions(decisions: readonly ExternalDecision[]): ExternalDecision[] {
  return decisions.filter((decision, index) => decision.label !== decisions[index - 1]?.label);
}
