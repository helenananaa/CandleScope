import { getStrategyStorage } from "../../shared/strategyStorage.js";
import { readViewOptions, writeViewOptions } from "./studyViewPreferences.js";
import { positive, record } from "./extensionValidation.js";
import { unifiedBackgroundRequest, unifiedManagementRequest } from "./pluginPlatformApi.js";
import { scalar, type Value, type Widget, type Workspace } from "./workspaceCatalog.js";

export type Layout = { order: string[]; hidden: string[]; selections: Record<string, Value> };
export type DataRow = Record<string, Value | null>;

export function normalizeLayout(view: Workspace, raw: Record<string, unknown>): Layout {
  const ids = view.widgets.map(w => w.id);
  const list = (value: unknown) => Array.isArray(value)
    ? [...new Set((value as unknown[]).filter((k): k is string => typeof k === "string" && ids.includes(k)))] : [];
  const order = list(raw.order);
  const selections = record(raw.selections) ? raw.selections : {};
  return {
    order: [...order, ...ids.filter(k => !order.includes(k))],
    hidden: list(raw.hidden),
    selections: Object.fromEntries(view.controls.map(p => [p.id,
      p.choices.find(v => v === selections[p.id]) ?? p.default])),
  };
}

export function workspaceLayout(view: Workspace, scope: string, storage = getStrategyStorage()) {
  const match = (r: Record<string, unknown>) => r.scope === scope && r.viewKey === view.viewKey;
  return {
    load() {
      const rows = readViewOptions(storage, "workspace");
      return normalizeLayout(view, rows.find(match) ??
        rows.find(row => row.scope === "portable" && row.viewKey === view.viewKey) ?? {});
    },
    save(next: Layout) {
      const safe = normalizeLayout(view, next);
      const previous = readViewOptions(storage, "workspace").filter(r => !match(r));
      if (scope.length <= 512) writeViewOptions(storage, "workspace", [
        ...previous, { scope, viewKey: view.viewKey, ...safe },
      ]);
      return safe;
    },
  };
}

function target(view: Workspace, widget: Widget) {
  return { pluginId: view.pluginId, workspace: view.id, viewKey: view.viewKey, instanceId: view.instanceId,
    id: widget.method, reviewId: widget.link.reviewId };
}

export function rowsFor(widget: Widget, raw: unknown, expected: number): DataRow[] {
  const { outputs, maxRows } = widget.link.request;
  if (!record(raw) || raw.sequence !== expected || raw.protocol !== widget.link.protocol
    || !Array.isArray(raw.rows) || raw.rows.length > maxRows
    || !raw.rows.every((row: unknown) => record(row) && Object.keys(row).length === outputs.length
      && outputs.every(f => Object.hasOwn(row, f.id) && (scalar(row[f.id], f.type)
        || (row[f.id] === null && (f.type === "integer" || f.type === "number"))))))
    throw new Error("Invalid service data");
  return raw.rows as DataRow[];
}

export function inputsFor(widget: Widget, layout: Layout) {
  return Object.fromEntries(widget.link.request.inputs.map(f => [f.id, layout.selections[f.id]!]));
}

export async function command(view: Workspace, widget: Widget, inputs: Record<string, Value>, signal: AbortSignal) {
  if (!widget.link.approved || widget.link.request.mode !== "command") throw new Error("Method unavailable");
  const response = await unifiedManagementRequest("/extensions/service/command", {
    ...target(view, widget), action: "command", inputs, requestId: crypto.randomUUID().replaceAll("-", ""),
  }, signal);
  return rowsFor(widget, response, 1);
}

/** Pull one snapshot at a time. Only a user-started lease can request another. */
export function observe(
  view: Workspace, widget: Widget, inputs: Record<string, Value>, onRows: (rows: DataRow[], sequence: number) => void,
  fail: (error: unknown) => void, read = unifiedBackgroundRequest,
) {
  const controller = new AbortController();
  const { signal } = controller;
  const binding = target(view, widget);
  const spec = widget.link.request;
  let lease = "", sequence = 0;
  let timer: ReturnType<typeof setTimeout> | undefined;
  const path = "/extensions/service/read";
  function release() {
    clearTimeout(timer);
    if (!lease) return;
    const subscription = lease;
    lease = "";
    // An unacknowledged close has a bounded host expiry.
    void read(path, { ...binding, action: "close", subscription }).catch(() => {});
  }
  async function load() {
    try {
      const request = lease ? { action: "next", subscription: lease }
        : { action: spec.mode === "query" ? "query" : "open", inputs };
      const response = await read(path, { ...binding, ...request }, signal);
      if (spec.mode === "subscription") {
        if (!record(response) || typeof response.subscription !== "string" || !/^[a-f0-9]{32}$/.test(response.subscription)
          || (lease && lease !== response.subscription) || response.intervalMs !== spec.intervalMs
          || !positive(response.intervalMs, 60000)) throw new Error("Invalid subscription");
        lease = response.subscription;
      }
      if (signal.aborted) { release(); return; }
      onRows(rowsFor(widget, response, ++sequence), sequence);
      if (!signal.aborted && lease) timer = setTimeout(() => void load(), spec.intervalMs! + 10);
    } catch (error) {
      release();
      if (!signal.aborted) fail(error);
    }
  }
  if (widget.link.approved && spec.mode !== "command") void load();
  return () => { controller.abort(); release(); };
}
