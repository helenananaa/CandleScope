import { t } from "../../i18n/index.js";

/** One decision an external model gave on a bar of its run. */
export interface ExternalDecision {
  cursor: number;
  timeMs: number;
  kind: string;
  payload: Record<string, unknown>;
  reason: string;
}

function record(value: unknown): Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value) ? value as Record<string, unknown> : {};
}

function orderLabel(order: Record<string, unknown>): string {
  return [order.side, order.qty, order.type, order.limit_price, order.stop_price, order.tif,
    order.reduce_only ? "reduce_only" : undefined, order.oco_group ? `oco:${String(order.oco_group)}` : undefined,
  ].filter((part) => part !== undefined).join(" ");
}

/** What the model asked for, in the page's language. */
export function decisionLabel({ kind, payload }: Pick<ExternalDecision, "kind" | "payload">): string {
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
    if (typeof decision.kind !== "string" || typeof timeMs !== "number") return [];
    const payload = record(decision.payload);
    return [{ cursor: Number(item.cursor), timeMs, kind: decision.kind, payload,
      reason: typeof payload.reasonCode === "string" ? payload.reasonCode : "" }];
  });
}

/** Every order, and the targets and signals that differ from the one before. */
export function changedDecisions(decisions: readonly ExternalDecision[]): ExternalDecision[] {
  // An order is placed each time; a target or a signal stands until it changes.
  const standing = (decision: ExternalDecision | undefined) => decision?.payload.targetExposure ?? decision?.payload.direction;
  return decisions.filter((decision, index) => standing(decision) === undefined
    || standing(decision) !== standing(decisions[index - 1]));
}
