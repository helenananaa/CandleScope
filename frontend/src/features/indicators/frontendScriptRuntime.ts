import type { IndicatorComputeRequest, IndicatorLine, IndicatorPayloadEnvelope } from "./indicatorTypes.js";
import { frontendScriptSandboxDocument } from "./frontendScriptSandbox.js";

export const FRONTEND_SCRIPT_MAX_BARS = 50_000;
const MAX_MESSAGE = 1_048_576;

export function frontendScriptPayload(lines: IndicatorLine[] = [], error?: string): IndicatorPayloadEnvelope {
  return { ok: error === undefined, ...(error === undefined ? {} : { error: error.trim() || "Frontend script failed" }), lines,
    series: [], annotations: [], fills: [], legacyFills: [], markers: [], hlines: [],
    bgcolors: [], barcolors: [], signals: [], param_schema: [] };
}

export function validateFrontendScriptInput(request: IndicatorComputeRequest): void {
  if (typeof request.script !== "string" || !request.script.trim() || request.script.length > 65_536) {
    throw new Error("Frontend script must contain 1–65536 characters");
  }
  if (!Array.isArray(request.ohlcv) || !request.ohlcv.length || request.ohlcv.length > FRONTEND_SCRIPT_MAX_BARS) {
    throw new Error(`Frontend scripts support at most ${FRONTEND_SCRIPT_MAX_BARS} input bars`);
  }
  let previous = -Infinity;
  for (const bar of request.ohlcv) {
    if (![bar.time, bar.open, bar.high, bar.low, bar.close, bar.volume].every(value => typeof value === "number" && Number.isFinite(value))
      || !Number.isSafeInteger(bar.time) || bar.time <= previous || bar.volume < 0
      || bar.high < Math.max(bar.open, bar.close, bar.low) || bar.low > Math.min(bar.open, bar.close)) {
      throw new Error("Frontend script input must be ordered, finite OHLCV bars");
    }
    previous = bar.time;
  }
  if (JSON.stringify(request.params ?? {}).length > 32_768) throw new Error("Frontend script parameters are too large");
}

/** Validate untrusted output independently of the worker's plot helper. */
export function parseFrontendScriptOutput(encoded: unknown, request: IndicatorComputeRequest): IndicatorPayloadEnvelope {
  if (typeof encoded !== "string" || encoded.length > MAX_MESSAGE) throw new Error("Invalid frontend script output");
  const parsed: unknown = JSON.parse(encoded);
  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) throw new Error("Invalid frontend script output");
  const value = parsed as Record<string, unknown>;
  if (typeof value.error === "string") return frontendScriptPayload([], value.error.slice(0, 512));
  if (!Array.isArray(value.lines) || !value.lines.length || value.lines.length > 8) throw new Error("Invalid frontend script plots");
  const names = new Set<string>();
  const lines: IndicatorLine[] = value.lines.map((raw: unknown) => {
    if (!raw || typeof raw !== "object" || Array.isArray(raw)) throw new Error("Invalid frontend script plot");
    const line = raw as Record<string, unknown>;
    if (typeof line?.name !== "string" || !line.name.trim() || line.name.length > 80 || names.has(line.name)
      || !["main", "separate"].includes(String(line.pane)) || typeof line.color !== "string" || !/^#[\da-f]{6}$/i.test(line.color)
      || !Array.isArray(line.values) || line.values.length !== request.ohlcv.length) throw new Error("Invalid frontend script plot");
    names.add(line.name);
    const data = line.values.flatMap((item: unknown, index: number) => {
      if (item === null) return [];
      if (typeof item !== "number" || !Number.isFinite(item)) throw new Error("Invalid frontend script value");
      return [{ time: request.ohlcv[index]!.time, value: item }];
    });
    return { name: line.name, outputName: line.name, type: "line", pane: String(line.pane), color: line.color, data };
  });
  return frontendScriptPayload(lines);
}

/** Script time is the source clock; output codecs retain the ordered execution key. */
export function frontendScriptBars(request: IndicatorComputeRequest) {
  return request.ohlcv.map((row, index) => ({ ...row, time: row.sourceTime ?? row.time, index }));
}

function abortError(): DOMException { return new DOMException("Frontend script cancelled", "AbortError"); }

interface SandboxHost {
  frame: HTMLIFrameElement;
  ready: Promise<void>;
}
interface SandboxSlot {
  busy: boolean;
  host?: SandboxHost;
  idleTimer?: ReturnType<typeof setTimeout>;
}
export const FRONTEND_SCRIPT_CONCURRENCY = 2;
const slots: SandboxSlot[] = Array.from({ length: FRONTEND_SCRIPT_CONCURRENCY }, () => ({ busy: false }));
const waiting = new Set<() => void>();
const HOST_IDLE_MS = 30_000;
let startedComputations = 0;

function retireHost(slot: SandboxSlot): void {
  clearTimeout(slot.idleTimer);
  slot.host?.frame.remove();
  delete slot.host;
}

/** Release unused interpreters without interrupting another chart's work. */
export function releaseIdleFrontendScriptHosts(): void {
  for (const slot of slots) if (!slot.busy) retireHost(slot);
}

export function frontendScriptRuntimeDiagnostics() {
  return { hosts: slots.filter(slot => slot.host?.frame.isConnected).length,
    running: slots.filter(slot => slot.busy).length, queued: waiting.size, started: startedComputations };
}

function getHost(slot: SandboxSlot): SandboxHost {
  if (slot.host?.frame.isConnected) return slot.host;
  retireHost(slot);
  const frame = document.createElement("iframe");
  frame.hidden = true;
  frame.title = "Frontend indicator isolation";
  frame.setAttribute("sandbox", "allow-scripts");
  frame.referrerPolicy = "no-referrer";
  const ready = new Promise<void>(resolve => { frame.onload = () => resolve(); });
  const host = { frame, ready };
  slot.host = host;
  frame.srcdoc = frontendScriptSandboxDocument();
  document.body.append(frame);
  return host;
}

function isolatedCompute(slot: SandboxSlot, request: IndicatorComputeRequest, signal?: AbortSignal): Promise<IndicatorPayloadEnvelope> {
  if (signal?.aborted) return Promise.reject(abortError());
  validateFrontendScriptInput(request);
  startedComputations++;
  return new Promise((resolve, reject) => {
    const host = getHost(slot);
    const channel = new MessageChannel();
    let settled = false;
    let connected = false;
    let started = false;
    const finish = (result?: IndicatorPayloadEnvelope, error?: Error, workerStopped = false) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      signal?.removeEventListener("abort", abort);
      const release = (reusable: boolean) => {
        channel.port1.onmessage = null;
        channel.port1.close(); channel.port2.close();
        if (!reusable) retireHost(slot);
        if (error) reject(error); else resolve(result!);
      };
      if (connected && !workerStopped) {
        // Drain the trusted bootstrap's termination acknowledgement before
        // releasing the slot. If its document failed, destroying that owner
        // remains the bounded cleanup path.
        const cleanup = setTimeout(() => release(false), 250);
        channel.port1.onmessage = event => {
          if (event.data !== "stopped") return;
          clearTimeout(cleanup); release(true);
        };
        channel.port1.postMessage("stop");
      } else release(workerStopped);
    };
    const abort = () => finish(undefined, abortError());
    // Isolating/loading a trusted document is not user-script execution. The
    // bootstrap cannot dispatch user source until this host starts its timer.
    let timer = setTimeout(() => finish(frontendScriptPayload([], "Frontend script isolation did not start within 10 seconds")), 10_000);
    signal?.addEventListener("abort", abort, { once: true });
    channel.port1.onmessage = event => {
      if (!started && event.data === "ready") {
        started = true;
        clearTimeout(timer);
        timer = setTimeout(() => finish(frontendScriptPayload([], "Frontend script exceeded the 2 second execution limit")), 2_000);
        channel.port1.postMessage("run");
        return;
      }
      try { finish(parseFrontendScriptOutput(event.data, request), undefined, true); }
      catch (error) { finish(frontendScriptPayload([], error instanceof Error ? error.message : "Invalid frontend script output"), undefined, true); }
    };
    void host.ready.then(() => {
      if (settled) return;
      connected = true;
      host.frame.contentWindow?.postMessage({ script: request.script, bars: frontendScriptBars(request), params: request.params ?? {} }, "*", [channel.port2]);
    });
  });
}

/** Two reusable opaque hosts; every computation still gets a fresh Worker. */
export async function computeFrontendScript(request: IndicatorComputeRequest, signal?: AbortSignal): Promise<IndicatorPayloadEnvelope> {
  if (signal?.aborted) throw abortError();
  // Only admitted jobs create an iframe channel or copy bars into a Worker.
  // Keep later requests cancellable in FIFO order until either slot drains.
  const slot = await new Promise<SandboxSlot>((resolve, reject) => {
    const abort = () => {
      waiting.delete(enter);
      reject(abortError());
    };
    const enter = () => {
      waiting.delete(enter);
      signal?.removeEventListener("abort", abort);
      const available = slots.find(candidate => !candidate.busy)!;
      clearTimeout(available.idleTimer);
      available.busy = true;
      resolve(available);
    };
    if (slots.some(candidate => !candidate.busy)) enter();
    else { waiting.add(enter); signal?.addEventListener("abort", abort, { once: true }); }
  });
  try {
    return await isolatedCompute(slot, request, signal);
  } catch (error) {
    if (signal?.aborted) throw abortError();
    return frontendScriptPayload([], error instanceof Error ? error.message : "Frontend script failed");
  } finally {
    slot.busy = false;
    slot.idleTimer = setTimeout(() => retireHost(slot), HOST_IDLE_MS);
    waiting.values().next().value?.();
  }
}
