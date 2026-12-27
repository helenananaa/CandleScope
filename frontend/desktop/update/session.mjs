import { compare, stable, updateMode } from "./manifest.mjs";
import { download, fetchManifest, matches } from "./download.mjs";

// Only the desktop main process owns the selected manifest, installer and quit intent.
// A notification or a completed download must never arm installation on its own.
export class UpdateSession {
  state = { phase: "idle" };
  target = null;
  installer = null;
  intent = null;
  pending = null;
  closed = false;

  constructor(options) {
    this.options = options;
  }

  send(phase, details = {}) {
    const release = this.target ? {
      version: this.target.version, notes: this.target.notes, instructions: this.target.instructions,
      mode: updateMode(this.target, this.options.current), size: this.target.installer.size,
    } : {};
    this.state = { phase, ...release, ...details };
    if (!this.closed) this.options.publish(this.state);
    return this.state;
  }

  async command(action, version) {
    if (this.closed) throw new Error("Update session closed");
    if (action === "state") return this.state;
    if (action === "cancel" && !this.intent) {
      if (this.state.phase === "confirming") return this.state;
      this.pending?.controller.abort();
      await this.pending?.task;
      this.target = null;
      this.installer = null;
      return this.send("idle");
    }
    if (this.pending) return this.state;
    if (this.intent) {
      if (action === "unschedule" && this.intent === "exit") {
        this.intent = null;
        return this.send("ready");
      }
      return this.state;
    }
    if (!stable(version) || compare(version, this.options.current) <= 0) throw new Error("Invalid upgrade target");
    if (action !== "prepare" && this.target?.version !== version) throw new Error("Stale update command");
    const controller = new AbortController();
    const task = this.run(action, version, controller.signal);
    this.pending = { controller, task };
    try { return await task; }
    finally { if (this.pending?.task === task) this.pending = null; }
  }

  async run(action, version, signal) {
    const client = { ...this.options, signal };
    if (action === "prepare") {
      this.target = null;
      this.installer = null;
      this.send("checking", { version });
      try {
        const target = await fetchManifest(client, version);
        signal.throwIfAborted();
        this.target = target;
        return this.send(updateMode(target, client.current) === "manual" ? "manual" : "available");
      } catch {
        return signal.aborted ? this.state : this.send("unverified", { version });
      }
    }
    if (action === "download" && ["available", "failed"].includes(this.state.phase)) {
      this.send("downloading");
      try {
        this.installer = await download(client, this.target, (kind, received, total) => {
          if (!signal.aborted) this.send(kind === "verifying" ? "verifying" : "downloading", { kind, received, total });
        });
        signal.throwIfAborted();
        return this.send("ready");
      } catch {
        return signal.aborted ? this.state : this.send("failed");
      }
    }
    if ((action === "restart" || action === "exit") && this.state.phase === "ready") {
      this.send("confirming");
      try {
        if (!await client.confirm(action, this.target)) return this.send("ready");
        signal.throwIfAborted();
        if (!await matches(this.installer, this.target.installer, signal)) throw new Error("Installer changed");
        signal.throwIfAborted();
        this.intent = action;
        const state = this.send(action === "exit" ? "scheduled" : "restarting");
        if (action === "restart") client.quit();
        return state;
      } catch {
        this.intent = null;
        return this.send("failed");
      }
    }
    throw new Error("Update is not ready for this action");
  }

  async shutdown(clean) {
    this.closed = true;
    this.pending?.controller.abort();
    await this.pending?.task.catch(() => {});
    if (!this.intent) return;
    if (!clean) throw new Error("Cannot update after an incomplete shutdown");
    const restart = this.intent === "restart";
    this.intent = null;
    await this.options.handoff(this.target, this.installer, restart);
  }
}
