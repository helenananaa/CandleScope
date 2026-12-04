import assert from "node:assert/strict";
import test from "node:test";
import { act, createElement, useLayoutEffect } from "react";
import { createRoot } from "react-dom/client";
import { clearInheritedCaptureGuard, holdCaptureGuard, useCaptureGuardedReveal } from "./captureGuard.js";

// The host bridge: each report waits until the test answers it, like the main-process reply.
const reports: { shown: boolean; answer(ok: boolean): void }[] = [];
const scope = globalThis as Record<string, unknown>;
scope.window = globalThis;
scope.IS_REACT_ACT_ENVIRONMENT = true;
scope.HTMLIFrameElement ??= class {};
// Frames run only when a test waits, so each release timer starts before the wait's own timer
// and fires first however slowly the runner schedules callbacks.
const frames: (() => void)[] = [];
scope.requestAnimationFrame = (run: () => void) => frames.push(run);
scope.candlescopeDesktop = { reportControlCaptureGuard: (shown: boolean) => new Promise((resolve, reject) => {
  reports.push({ shown, answer: (ok) => (ok ? resolve({ ok: true }) : reject(new Error("CONTROL_IPC"))) });
}) };
const sent = () => reports.map((row) => row.shown);
const answerAll = () => { for (const row of reports) row.answer(true); };
const wait = (ms: number) => act(async () => {
  while (frames.length) for (const run of frames.splice(0)) run();
  await new Promise((resolve) => setTimeout(resolve, ms));
});

async function mountReveal(onError?: () => void) {
  const probe: { shown: boolean; set: (value: boolean | ((value: boolean) => boolean)) => void } = { shown: false, set: () => {} };
  function Probe() {
    const [shown, set] = useCaptureGuardedReveal(onError);
    useLayoutEffect(() => { probe.shown = shown; probe.set = set; });
    return null;
  }
  const noop = () => {};
  const document: Record<string, unknown> = { nodeType: 9, nodeName: "#document", activeElement: null, addEventListener: noop, removeEventListener: noop };
  const container = { nodeType: 1, nodeName: "DIV", tagName: "DIV", namespaceURI: "http://www.w3.org/1999/xhtml", ownerDocument: document, addEventListener: noop, removeEventListener: noop };
  document.documentElement = container; document.body = container;
  const root = createRoot(container as unknown as Element);
  await act(async () => { root.render(createElement(Probe)); });
  return { probe, unmount: () => act(async () => { root.unmount(); }) };
}

test("the secret renders only after the host refuses captures, and the refusal ends after a painted frame without it", async () => {
  reports.length = 0;
  const { probe, unmount } = await mountReveal();
  await act(async () => { probe.set((value) => !value); });
  assert.deepEqual(sent(), [true]);
  assert.equal(probe.shown, false, "nothing is rendered before the host has answered");
  await act(async () => { answerAll(); });
  assert.equal(probe.shown, true);
  await act(async () => { probe.set((value) => !value); });
  assert.equal(probe.shown, false);
  assert.deepEqual(sent(), [true], "captures stay refused until the hidden state has been painted");
  await wait(300);
  assert.deepEqual(sent(), [true, false]);
  await unmount();
});

test("hiding before the host answers never renders the secret; unmounting while shown releases after paint", async () => {
  reports.length = 0;
  const { probe, unmount } = await mountReveal();
  await act(async () => { probe.set(true); probe.set(false); });
  await act(async () => { answerAll(); });
  assert.equal(probe.shown, false);
  await wait(300);
  assert.deepEqual(sent(), [true, false]);
  await act(async () => { probe.set(true); });
  await act(async () => { answerAll(); });
  assert.equal(probe.shown, true);
  await unmount();
  assert.deepEqual(sent(), [true, false, true]);
  await wait(300);
  assert.deepEqual(sent(), [true, false, true, false]);
});

test("a reveal the host acknowledged but React batched with a hide is still released", async () => {
  reports.length = 0;
  const { probe, unmount } = await mountReveal();
  await act(async () => { probe.set(true); });
  await act(async () => {
    reports[0]!.answer(true);
    for (let turn = 0; turn < 5; turn += 1) await Promise.resolve();
    probe.set(false);
  });
  assert.equal(probe.shown, false);
  await wait(300);
  assert.deepEqual(sent(), [true, false]);
  await act(async () => { probe.set(true); });
  await act(async () => { reports[2]!.answer(true); });
  assert.equal(probe.shown, true);
  await unmount();
  await wait(300);
  assert.deepEqual(sent(), [true, false, true, false], "closing Settings ends the refusal");
});

test("a host that cannot record the guard keeps the secret hidden and reports the failure", async () => {
  reports.length = 0;
  let failures = 0;
  const { probe, unmount } = await mountReveal(() => { failures += 1; });
  await act(async () => { probe.set(true); });
  await act(async () => { reports[0]!.answer(false); });
  assert.equal(probe.shown, false);
  assert.equal(failures, 1);
  await wait(50);
  assert.deepEqual(sent(), [true, false]);
  await act(async () => { reports[1]!.answer(true); probe.set(true); });
  assert.deepEqual(sent(), [true, false, true], "a later attempt asks the host again");
  await act(async () => { reports[2]!.answer(true); });
  assert.equal(probe.shown, true);
  await unmount();
  await wait(300);
});

test("a desktop shell without the guard never shows the secret", async () => {
  const bridge = scope.candlescopeDesktop;
  scope.candlescopeDesktop = { aiControlSetMode: () => Promise.resolve() };
  let failures = 0;
  const { probe, unmount } = await mountReveal(() => { failures += 1; });
  try {
    await act(async () => { probe.set(true); });
    await wait(50);
    assert.equal(probe.shown, false);
    assert.equal(failures, 1);
  } finally { await unmount(); scope.candlescopeDesktop = bridge; }
});

test("a reloaded page clears an inherited refusal once, after painting, unless it shows a secret by then", async () => {
  reports.length = 0;
  const release = await (async () => { const held = holdCaptureGuard(); answerAll(); return held; })();
  clearInheritedCaptureGuard();
  clearInheritedCaptureGuard();
  await wait(1300);
  assert.deepEqual(sent(), [true], "a secret shown on the new page keeps captures refused");
  release();
  await wait(300);
  assert.deepEqual(sent(), [true, false]);
  clearInheritedCaptureGuard();
  await wait(1300);
  assert.deepEqual(sent(), [true, false]);
});
