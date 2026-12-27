import type { Fact } from "./accountApi.js";

/** Keep the DOM node that anchors the reader's scroll position across snapshots.
 * Only equal IDs need a tie-breaker, e.g. the same currency in two balance groups. */
export function keyedOverviewRows(items: readonly Fact[], field: "positionId" | "orderId" | "ccy") {
  const occurrences = new Map<string, number>();
  return items.map(item => {
    const value = item[field];
    const id = typeof value === "string" || typeof value === "number" ? String(value) : "";
    const occurrence = occurrences.get(id) ?? 0;
    occurrences.set(id, occurrence + 1);
    return { item, key: `${field}:${id}:${occurrence}` };
  });
}
