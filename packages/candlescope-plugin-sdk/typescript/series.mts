/**
 * CandleScope unified-entry/1 TypeScript adapter for permission-free,
 * published numeric series. Copy with the activity-scan-ts scaffold.
 */
import { readFileSync } from "node:fs";
import { stdin, stdout } from "node:process";

export interface Observation {
  eventTimeMs: number;
  availableAtMs: number;
  revision: number;
  values: Record<string, number | null>;
}
export type Reader = (source: string, asset: string, signal: AbortSignal) =>
  readonly Observation[] | Promise<readonly Observation[]>;

type Dict = Record<string, unknown>;
type Id = number | string;
type Request = { id: Id; method: string; params: Dict; generation: number };
const protocol = "candlescope.unified-entry/1";
const safe = (x: unknown): x is number => typeof x === "number" && Number.isSafeInteger(x) && x >= 0;
const object = (x: unknown): x is Dict => x !== null && typeof x === "object" && !Array.isArray(x);
const exact = (x: unknown, keys: string[]): x is Dict => object(x)
  && Object.keys(x).length === keys.length && keys.every(k => Object.hasOwn(x, k));
const validId = (id: unknown): id is Id => safe(id) || (typeof id === "string" && id.length > 0 && id.length <= 128);

function decode(line: Buffer): Request {
  const r: unknown = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(line));
  if (!exact(r, ["jsonrpc", "id", "method", "params", "generation"]) || r.jsonrpc !== "2.0"
      || !validId(r.id) || typeof r.method !== "string" || !safe(r.generation) || !object(r.params)) {
    throw new Error("Invalid unified frame");
  }
  return { id: r.id, generation: r.generation, method: r.method, params: r.params };
}

const limit = 1024 * 1024;
async function* requests(): AsyncGenerator<Request> {
  let rest = Buffer.alloc(0);
  for await (const chunk of stdin) {
    rest = Buffer.concat([rest, chunk]);
    let pos;
    while ((pos = rest.indexOf(10)) !== -1) {
      if (pos > limit) throw new Error("Frame too large");
      const line = rest.subarray(0, pos);
      rest = rest.subarray(pos + 1);
      yield decode(line);
    }
    if (rest.length > limit) throw new Error("Frame too large");
  }
  if (rest.length) throw new Error("Incomplete frame");
}

function send(r: Request, content: Dict) {
  const header = { jsonrpc: "2.0", id: r.id, generation: r.generation };
  let wire = JSON.stringify({ ...header, ...content });
  if (Buffer.byteLength(wire) > limit) wire = JSON.stringify({ ...header, result: { error: "INVALID_DATA" } });
  stdout.write(wire + "\n");
}
function refuse(r: Request, reason = "INVALID_CONTRACT", code = -32602) {
  send(r, { error: { code, message: reason, data: { code: reason } } });
}

type Fields = { assets: Set<string>; fields: string[] };
function checked(rows: readonly Observation[], allowed: Fields) {
  if (!Array.isArray(rows) || rows.length > 4096 || rows.length * allowed.fields.length > 16384)
    return { error: "INVALID_DATA" };
  const seen = new Set<string>();
  for (const row of rows) {
    if (!exact(row, ["eventTimeMs", "availableAtMs", "revision", "values"])
      || !safe(row.eventTimeMs) || !safe(row.availableAtMs) || !safe(row.revision)
      || row.availableAtMs < row.eventTimeMs || !exact(row.values, allowed.fields)
      || Object.values(row.values).some(v => v !== null && (typeof v !== "number" || !Number.isFinite(v)
        || (Number.isInteger(v) && !Number.isSafeInteger(v))))) return { error: "INVALID_DATA" };
    const key = row.eventTimeMs + "/" + row.revision;
    if (seen.has(key)) return { error: "INVALID_DATA" };
    seen.add(key);
  }
  return { observations: rows };
}

/** Only the host supplies the entry identity, markets, generation and cancellation. */
export async function serveSeries(entryId: string, read: Reader): Promise<void> {
  const manifest = JSON.parse(readFileSync("manifest.json", "utf8"));
  const sources = new Map<string, Fields>();
  for (const item of manifest.contributions) {
    if (item.kind !== "series-provider/1" || item.entryId !== entryId) continue;
    const c = item.configuration;
    sources.set(item.id, { assets: new Set(c.bindings.map((b: Dict) => b.asset)),
      fields: c.fields.map((field: Dict) => field.id) });
  }
  const busy = new Map<Id, { request: Request; abort: AbortController }>();
  let generation = 0;
  let activated = false;
  function cancel(id: Id) {
    const pending = busy.get(id);
    if (!pending) return false;
    busy.delete(id);
    pending.abort.abort();
    refuse(pending.request, "REQUEST_CANCELLED", -32800);
    return true;
  }
  async function invoke(r: Request, source: string, asset: string, allowed: Fields) {
    const abort = new AbortController();
    busy.set(r.id, { request: r, abort });
    try {
      const rows = await read(source, asset, abort.signal);
      if (!abort.signal.aborted) send(r, { result: checked(rows, allowed) });
    } catch {
      if (!abort.signal.aborted) send(r, { result: { error: "SERVICE_UNAVAILABLE" } });
    } finally {
      if (busy.get(r.id)?.abort === abort) busy.delete(r.id);
    }
  }
  try {
    for await (const r of requests()) {
      const p = r.params;
      if (busy.has(r.id)) throw new Error("Duplicate request");
      if (r.method === "activate") {
        const id = p.identity;
        if (activated || !exact(p, ["protocol", "identity", "storage", "capabilities"])
            || p.protocol !== protocol || typeof p.storage !== "string"
            || !Array.isArray(p.capabilities) || p.capabilities.length || !sources.size
            || !exact(id, ["pluginId", "version", "packageSha256", "generation", "entryId", "instanceId"])
            || id.pluginId !== manifest.id || id.version !== manifest.version || id.entryId !== entryId
            || typeof id.packageSha256 !== "string" || !/^sha256:[0-9a-f]{64}$/.test(id.packageSha256)
            || typeof id.instanceId !== "string" || !id.instanceId || !r.generation || id.generation !== r.generation) {
          refuse(r, "ACTIVATION_INVALID");
          continue;
        }
        activated = true;
        generation = r.generation;
        send(r, { result: { protocol, identity: id } });
      } else if (r.generation !== generation) {
        refuse(r, "GENERATION_MISMATCH", -32104);
      } else if (r.method === "shutdown" && exact(p, [])) {
        for (const id of busy.keys()) cancel(id);
        send(r, { result: { ok: true } });
        break;
      } else if (!generation) {
        refuse(r, "ACTIVATION_REQUIRED", -32103);
      } else if (r.method === "invoke") {
        const { contributionId: source, input, requestContext: ctx } = p;
        const allowed = typeof source === "string" ? sources.get(source) : undefined;
        if (!exact(p, ["contributionId", "input", "requestContext"]) || typeof source !== "string" || !allowed
          || !exact(input, ["operation", "asset"]) || input.operation !== "series.read"
          || typeof input.asset !== "string" || !allowed.assets.has(input.asset)
          || !object(ctx) || ctx.contributionId !== source || ctx.generation !== generation
          || ctx.userAction !== false || typeof ctx.traceId !== "string" || !ctx.traceId) {
          refuse(r);
        } else if (busy.size >= 4) {
          send(r, { result: { error: "BUSY" } });
        } else {
          void invoke(r, source, input.asset, allowed);
        }
      } else if (r.method === "cancel" && exact(p, ["requestId"]) && validId(p.requestId)) {
        send(r, { result: { cancelled: cancel(p.requestId), requestId: p.requestId } });
      } else if (r.method === "deactivate" && exact(p, ["reason"]) && typeof p.reason === "string") {
        for (const id of busy.keys()) cancel(id);
        generation = 0;
        send(r, { result: { ok: true } });
      } else refuse(r);
    }
  } finally {
    for (const pending of busy.values()) pending.abort.abort();
    busy.clear();
  }
}
