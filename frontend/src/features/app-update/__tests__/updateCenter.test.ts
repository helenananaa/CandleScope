import assert from "node:assert/strict";
import test from "node:test";
import { createUpdateCenter, type UpdateBridge, type UpdateCommand, type UpdateState } from "../updateCenter.js";
import { createUpdateCheckPreferences } from "../updateCheckPreferences.js";
import type { AvailableRelease } from "../releaseModel.js";

const offer = { version: "1.2.1", url: "https://github.com/helenananaa/CandleScope/releases/tag/v1.2.1" };
const settle = () => new Promise<void>(resolve => setImmediate(resolve));

function harness(mode: UpdateState["mode"] = "automatic", installed = true) {
  const preferences = createUpdateCheckPreferences(() => null);
  const replies: UpdateCommand[] = [];
  let release: AvailableRelease | null | Error = offer;
  let listener: ((state: UpdateState) => void) | undefined;
  const bridge: UpdateBridge = {
    async updateCommand(action, version) {
      replies.push(action);
      if (!version) return { phase: "idle" };
      switch (action) {
        case "prepare": return { phase: mode === "manual" ? "manual" : "available", mode, version };
        case "download": return { phase: "ready", mode, version };
        case "exit": return { phase: "scheduled", mode, version };
        case "unschedule": return { phase: "ready", mode, version };
        default: return { phase: "idle" };
      }
    },
    onUpdateState(callback) { listener = callback; return () => { listener = undefined; }; },
  };
  const center = createUpdateCenter("1.2.0", preferences, async () => {
    if (release instanceof Error) throw release;
    return release;
  });
  const disconnect = center.connect(installed ? bridge : undefined);
  return { center, preferences, replies, disconnect, emit: (state: UpdateState) => listener?.(state),
    respond(value: typeof release) { release = value; } };
}

test("compatible background release downloads but never installs or quits on its own", async () => {
  const h = harness();
  await h.center.offer(offer, true);
  assert.deepEqual(h.replies, ["healthy", "prepare", "download"]);
  assert.equal(h.center.get().state.phase, "ready");
  assert.equal(h.center.get().visible, true);
  h.center.dismiss();
  assert.equal(h.center.get().visible, false);
  assert.equal(h.center.get().state.phase, "ready");
  await h.center.action("exit");
  assert.equal(h.center.get().state.phase, "scheduled");
  await h.center.check();
  assert.equal(h.center.get().state.phase, "scheduled");
  await h.center.action("unschedule");
  assert.equal(h.center.get().state.phase, "ready");
  h.disconnect();
});

test("unsupported builds, manual migrations and explicit confirmation never auto-download", async () => {
  for (const [mode, installed] of [["manual", true], ["confirm", true], ["automatic", false]] as const) {
    const h = harness(mode, installed);
    await h.center.offer(offer, true);
    assert.equal(h.center.get().state.phase, mode === "confirm" ? "available" : "manual");
    assert.equal(h.replies.includes("download"), false);
    h.disconnect();
  }
});

test("manual check works when checks are off, shows skipped releases and reports errors", async () => {
  const h = harness();
  h.center.setEnabled(false);
  h.preferences.skipVersion(offer.version);
  await h.center.check();
  assert.equal(h.center.get().state.phase, "available");
  assert.equal(h.center.get().visible, false);
  assert.equal(h.replies.includes("download"), false);
  h.respond(null);
  await h.center.check();
  assert.equal(h.center.get().state.phase, "current");
  h.respond(new Error("offline"));
  await h.center.check();
  assert.equal(h.center.get().state.phase, "checkFailed");
  h.disconnect();
});

test("skip cancels and persists while closing and progress do not skip", async () => {
  const h = harness();
  h.center.setAutoDownload(false);
  await h.center.offer(offer, true);
  assert.equal(h.center.get().state.phase, "available");
  h.center.dismiss(true);
  h.emit({ phase: "downloading", version: offer.version, received: 1, total: 4, kind: "delta" });
  assert.equal(h.center.get().visible, false);
  assert.deepEqual(h.preferences.get().skippedVersions, []);
  await h.center.cancel(true);
  assert.equal(h.center.get().state.phase, "idle");
  assert.deepEqual(h.preferences.get().skippedVersions, [offer.version]);
  assert.equal(h.replies.at(-1), "cancel");
  h.disconnect();
});

test("disabling downloads interrupts an automatic transfer and unsubscribing drops later progress", async () => {
  const h = harness();
  await h.center.offer(offer, true);
  h.emit({ phase: "downloading", version: offer.version });
  h.center.setAutoDownload(false);
  await settle();
  assert.equal(h.replies.at(-1), "cancel");
  h.disconnect();
  h.emit({ phase: "ready", version: offer.version });
  assert.equal(h.center.get().state.phase, "idle");
});
