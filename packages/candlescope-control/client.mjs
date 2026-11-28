import { statSync } from "node:fs";
import { readFile } from "node:fs/promises";
import path from "node:path";
import os from "node:os";

// Desktop profile folders under Electron's appData: the installed app
// (frontend/desktop/main.mjs sets userData to "CandleScope Replay"), then source development.
const PROFILE_FOLDERS = ["CandleScope Replay", "CandleScope"];

/**
 * Connection file of the running desktop app: CANDLESCOPE_CONTROL_FILE, then the
 * CANDLESCOPE_DESKTOP_USER_DATA profile, then the newest file among the installed and
 * source-development profiles (the installed profile when neither exists yet).
 */
export function defaultConnectionFile({ platform = process.platform, env = process.env, home = os.homedir(),
  modifiedAt = (file) => statSync(file, { throwIfNoEntry: false })?.mtimeMs } = {}) {
  if (env.CANDLESCOPE_CONTROL_FILE) return env.CANDLESCOPE_CONTROL_FILE;
  const paths = platform === "win32" ? path.win32 : path.posix;
  if (env.CANDLESCOPE_DESKTOP_USER_DATA) return paths.join(paths.resolve(env.CANDLESCOPE_DESKTOP_USER_DATA), "control", "connection.json");
  const base = platform === "win32" ? env.APPDATA
    : platform === "darwin" ? paths.join(home, "Library", "Application Support")
      : env.XDG_CONFIG_HOME || paths.join(home, ".config");
  if (!base) throw new Error("Use --connection to select the desktop connection file");
  const candidates = PROFILE_FOLDERS.map((folder) => paths.join(base, folder, "control", "connection.json"));
  let newest = null;
  for (const file of candidates) {
    const time = modifiedAt(file);
    if (time !== undefined && (!newest || time > newest.time)) newest = { file, time };
  }
  return newest?.file ?? candidates[0];
}

export class ControlClient {
  constructor(connectionFile = defaultConnectionFile()) { this.connectionFile = connectionFile; }
  async connect() {
    let raw;
    try { raw = await readFile(this.connectionFile, "utf8"); }
    catch (cause) {
      if (cause.code !== "ENOENT") throw cause;
      const error = new Error(`CandleScope AI control is offline: no connection file at ${this.connectionFile}. Open the desktop app, choose Settings > AI MCP, tick the optional desktop workflow tools and enable read access or control, then reconnect this MCP client. For another profile, pass --connection FILE or set CANDLESCOPE_CONTROL_FILE.`);
      error.code = "CONTROL_APP_OFFLINE";
      throw error;
    }
    if (Buffer.byteLength(raw) > 4096) throw new Error("Invalid connection file");
    const descriptor = JSON.parse(raw);
    const url = new URL(descriptor.endpoint);
    if (descriptor.schema !== "candlescope.control-connection/1" || url.protocol !== "http:"
      || url.hostname !== "127.0.0.1" || !url.port || url.username || url.password || url.pathname !== "/"
      || url.search || url.hash || !/^[a-f0-9]{64}$/.test(descriptor.token) || !/^[a-f0-9]{32}$/.test(descriptor.instanceId)) {
      throw new Error("Invalid local control connection file");
    }
    this.connection = descriptor;
    const result = await this.call("app.capabilities");
    if (result.instanceId !== descriptor.instanceId) throw new Error("Control instance changed; reconnect explicitly");
    return result;
  }
  async call(method, params = {}) {
    if (!this.connection) throw new Error("Connect to the running desktop instance first");
    const body = JSON.stringify({ method, params });
    if (Buffer.byteLength(body) > 64 * 1024) throw new Error("Control request exceeds 64 KiB");
    const response = await fetch(`${this.connection.endpoint}/call`, { method: "POST", redirect: "error",
      headers: { "Content-Type": "application/json", Authorization: `Bearer ${this.connection.token}` },
      body, signal: AbortSignal.timeout(35_000) });
    const reader = response.body?.getReader();
    if (!reader) throw new Error("Missing control response");
    const chunks = []; let size = 0;
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      size += value.length;
      if (size > 2 * 1024 * 1024) { await reader.cancel(); throw new Error("Control response exceeds 2 MiB"); }
      chunks.push(Buffer.from(value));
    }
    const result = JSON.parse(Buffer.concat(chunks).toString("utf8"));
    if (!response.ok || !result.ok) {
      const error = new Error(`${result.code ?? "CONTROL_ERROR"}: ${result.message ?? "Control request failed"}`);
      error.code = result.code; throw error;
    }
    return result.result;
  }
}
