import { enums, isSurfaceMessage, type Surface, type SurfaceMessage } from "./publicProtocol.js";
import type { Widget } from "./workspaceCatalog.js";
import type { DataRow } from "./workspaceState.js";

export const VIEW_PROTOCOL = enums.ViewProtocol[0];

export function readPacket(raw: unknown, challenge: string, sequence: number, revision: number, count: number) {
  if (typeof raw !== "string" || raw.length > 512) return null;
  let data: unknown;
  try { data = JSON.parse(raw); } catch { return null; }
  if (!isSurfaceMessage(data) || data.challenge !== challenge || data.sequence !== sequence) return null;
  if ((data.type === "ready") !== (sequence === 1)) return null;
  if (data.type === "ready") return Object.keys(data).length === 3 ? data : null;
  if (data.type === "height") return Object.keys(data).length === 4 && data.height !== undefined ? data : null;
  if (data.revision !== revision || !revision || Object.keys(data).length !== 5 || data.row === undefined
      || data.row >= count) return null;
  return data;
}

export function displayRows(widget: Widget, rows: DataRow[]) {
  return rows.map(row => Object.fromEntries(widget.columns.map(key => [key, row[key] ?? null])));
}

export function chartTarget(surface: Surface, row?: DataRow) {
  const key = surface.focusColumn && row?.[surface.focusColumn];
  return typeof key !== "string" ? undefined : surface.markets?.find(m => m.key === key);
}

/** The verified, opaque child offers a private port. No ambient window RPC is accepted. */
export function connectSurface(
  frame: HTMLIFrameElement, challenge: string,
  receive: (msg: SurfaceMessage) => void, disconnect: () => void,
) {
  let port: MessagePort | null = null;
  let closed = false, sequence = 0, count = 0, revision = 0, messages = 0;
  let since = performance.now();
  const palette = () => getComputedStyle(document.documentElement).colorScheme === "light" ? "light" : "dark";
  const appearance = new MutationObserver(() => {
    if (!closed && port && revision) port.postMessage({ protocol: VIEW_PROTOCOL, challenge, scheme: palette() });
  });
  const timer = setTimeout(fail, 10000);
  function close() {
    if (closed) return;
    closed = true;
    clearTimeout(timer);
    window.removeEventListener("message", handshake);
    appearance.disconnect();
    if (port) { port.onmessage = null; port.onmessageerror = null; port.close(); }
    port = null;
  }
  function fail() {
    if (closed) return;
    close();
    disconnect();
  }
  function handshake(event: MessageEvent) {
    if (closed || port || event.origin !== "null" || event.source !== frame.contentWindow
        || event.data !== VIEW_PROTOCOL + "#" + challenge || event.ports.length !== 1) return;
    window.removeEventListener("message", handshake);
    port = event.ports[0]!;
    port.onmessageerror = fail;
    port.onmessage = packet => {
      if (closed) return;
      const now = performance.now();
      if (now - since >= 1000) { since = now; messages = 0; }
      const request = readPacket(packet.data, challenge, sequence + 1, revision, count);
      if (!request || ++messages > 20 || packet.ports.length) { fail(); return; }
      sequence++;
      if (request.type === "ready") clearTimeout(timer);
      receive(request);
    };
    appearance.observe(document.documentElement, { attributes: true, attributeFilter: ["data-theme"] });
    port.start();
  }
  window.addEventListener("message", handshake);
  return {
    close,
    send(rows: ReturnType<typeof displayRows>) {
      if (!port || closed || !sequence) return;
      count = rows.length;
      port.postMessage({ protocol: VIEW_PROTOCOL, challenge, scheme: palette(), revision: ++revision, rows });
    },
  };
}
