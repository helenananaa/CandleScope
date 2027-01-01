import { randomUUID } from "node:crypto";
import { open, rename, unlink } from "node:fs/promises";
import path from "node:path";

const active = new WeakSet();

function reportUrl(port, kind, id) {
  if (!Number.isInteger(port) || port < 1 || port > 65535 || typeof id !== "string") return null;
  const base = `http://127.0.0.1:${port}/api/v1/backtests`;
  if (kind === "REPLAY" && /^nr_[a-f0-9]{32}$/.test(id)) return `${base}/native/replays/${id}/export`;
  if ((kind === "NATIVE" || kind === "CANDLESCOPE") && /^native_[a-f0-9]{32}$/.test(id)) {
    return `${base}/${kind === "NATIVE" ? "native" : "external"}/runs/${id}/export`;
  }
  return null;
}

// The renderer supplies neither a URL nor a destination. Keep the download
// outside the page and only publish a complete file, even on overwrite.
export async function saveStrategyReport({ owner, dialog, port }, kind, id) {
  const url = reportUrl(port, kind, id);
  if (!url || !owner || owner.isDestroyed()) return { status: "failed" };
  if (active.has(owner)) return { status: "busy" };
  active.add(owner);
  const controller = new AbortController();
  const cancel = () => controller.abort();
  owner.once("closed", cancel);
  try {
    const choice = await dialog.showSaveDialog(owner, {
      defaultPath: `${id}.json`,
      filters: [{ name: "JSON", extensions: ["json"] }],
      properties: ["showOverwriteConfirmation", "createDirectory"],
    });
    if (choice.canceled || controller.signal.aborted) return { status: "cancelled" };
    const destination = choice.filePath;
    if (!destination || !path.isAbsolute(destination)) return { status: "failed" };

    const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(120_000)]);
    const response = await fetch(url, { redirect: "error", headers: { "Accept-Encoding": "identity" }, signal });
    if (response.status !== 200 || !response.body || !/^application\/json(?:;|$)/i.test(response.headers.get("content-type") ?? "")) {
      return { status: response.status === 404 ? "missing" : "failed" };
    }

    const temporary = path.join(path.dirname(destination), `.candlescope-${randomUUID()}.part`);
    const file = await open(temporary, "wx", 0o600);
    try {
      try {
        await file.writeFile(response.body, { signal });
        const { size } = await file.stat();
        const length = response.headers.get("content-length");
        if (!size || (length !== null && !response.headers.has("content-encoding") && size !== Number(length))) {
          throw new Error("Incomplete strategy report");
        }
        await file.sync();
      } finally {
        await file.close();
      }
      signal.throwIfAborted();
      await rename(temporary, destination);
    } catch (error) {
      await unlink(temporary);
      throw error;
    }
    return { status: "saved", filename: path.basename(destination) };
  } catch {
    return { status: controller.signal.aborted ? "cancelled" : "failed" };
  } finally {
    owner.off("closed", cancel);
    controller.abort();
    active.delete(owner);
  }
}
