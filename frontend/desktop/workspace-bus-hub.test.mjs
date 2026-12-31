import assert from "node:assert/strict";
import test from "node:test";

import {
  WorkspaceBusConflictError,
  WorkspaceBusHub,
} from "./workspace-bus-hub.mjs";

function snapshot(revision = 0, symbol = "BTCUSDT", schemaVersion = 9) {
  return {
    activeWorkspaceId: "workspace-default",
    workspaces: [{
      id: "workspace-default",
      name: "Default",
      createdAt: 1,
      updatedAt: revision + 1,
      document: {
        schemaVersion,
        revision,
        activeWindowId: "main-window",
        windows: { "main-window": { id: "main-window" } },
        cells: { "cell-1": { id: "cell-1", session: { symbol } } },
        linkGroups: {},
      },
    }],
  };
}

test("WorkspaceBus accepts current v9 snapshots and the v6/v7/v8 migration boundaries", () => {
  for (const schemaVersion of [6, 7, 8, 9]) {
    const hub = new WorkspaceBusHub();
    hub.register("main-window", () => {});
    assert.equal(hub.connect("main-window", snapshot(0, "BTCUSDT", schemaVersion)).ready, true);
  }
});

test("main window bootstraps one authoritative snapshot and secondary receives it", () => {
  const messages = [];
  const hub = new WorkspaceBusHub();
  hub.register("window-2", (message) => messages.push(["window-2", message]));
  assert.equal(hub.connect("window-2", snapshot()).ready, false);
  hub.register("main-window", (message) => messages.push(["main-window", message]));
  const connected = hub.connect("main-window", snapshot());
  assert.equal(connected.ready, true);
  assert.equal(connected.writerWindowId, "main-window");
  assert.equal(messages.some(([id, message]) => id === "window-2" && message.type === "snapshot"), true);
});

test("health broadcasts contain only ownership metadata regardless of document size", () => {
  const messages = [];
  const hub = new WorkspaceBusHub();
  hub.register("main-window", (message) => messages.push(message));
  hub.register("window-2", (message) => messages.push(message));
  const large = snapshot();
  large.workspaces[0].document.cells["cell-1"].notes = "x".repeat(100_000);
  hub.connect("main-window", large);
  messages.length = 0;
  hub.stateResult = () => { throw new Error("Health must not build or clone a persistent snapshot"); };
  hub.reportWindow("main-window", { focused: true, visible: true });
  hub.disconnect("main-window");
  assert.equal(messages.length, 3);
  assert.ok(messages.every((message) => message.type === "health" && !("snapshot" in message)));
  assert.ok(messages.every((message) => Buffer.byteLength(JSON.stringify(message)) < 300));
  assert.equal(messages.at(-1).writerWindowId, "window-2");
});

test("revision CAS accepts one writer and rejects a stale peer with authoritative details", () => {
  const hub = new WorkspaceBusHub();
  hub.register("main-window", () => {});
  hub.register("window-2", () => {});
  const base = hub.connect("main-window", snapshot());
  const committed = hub.commit("window-2", {
    expectedSequence: base.sequence,
    expectedRevisions: base.revisions,
    snapshot: snapshot(1, "ETHUSDT"),
  });
  assert.equal(committed.sequence, 1);
  assert.throws(() => hub.commit("main-window", {
    expectedSequence: base.sequence,
    expectedRevisions: base.revisions,
    snapshot: snapshot(1, "SOLUSDT"),
  }), (error) => (
    error instanceof WorkspaceBusConflictError
    && error.details.actualSequence === 1
    && error.details.actualRevisions["workspace-default"] === 1
  ));
  assert.equal(hub.diagnostics().counts.conflicts, 1);
});

test("stale disjoint window patches rebase without losing either update", () => {
  const base = snapshot();
  const document = base.workspaces[0].document;
  document.windows["window-2"] = { id: "window-2", layoutLocked: false };
  document.cells["cell-2"] = { id: "cell-2", session: { symbol: "BTCUSDT" } };
  const mainEdit = structuredClone(base);
  mainEdit.workspaces[0].document.revision = 1;
  mainEdit.workspaces[0].document.windows["main-window"].layoutLocked = true;
  const secondaryEdit = structuredClone(base);
  secondaryEdit.workspaces[0].document.revision = 1;
  secondaryEdit.workspaces[0].document.windows["window-2"].layoutLocked = true;

  const hub = new WorkspaceBusHub({ now: () => 10 });
  hub.register("main-window", () => {});
  hub.register("window-2", () => {});
  const connected = hub.connect("main-window", base);
  hub.commit("main-window", {
    expectedSequence: connected.sequence,
    expectedRevisions: connected.revisions,
    baseSnapshot: base,
    snapshot: mainEdit,
  });
  const rebased = hub.commit("window-2", {
    expectedSequence: connected.sequence,
    expectedRevisions: connected.revisions,
    baseSnapshot: base,
    snapshot: secondaryEdit,
  });
  const merged = rebased.snapshot.workspaces[0].document;
  assert.equal(merged.windows["main-window"].layoutLocked, true);
  assert.equal(merged.windows["window-2"].layoutLocked, true);
  assert.equal(merged.revision, 2);
  assert.equal(hub.diagnostics().counts.rebases, 1);
  assert.equal(hub.diagnostics().counts.conflicts, 0);
});

test("crosshair storms coalesce without changing persistent sequence", () => {
  let now = 100;
  let timer = null;
  const received = [];
  const hub = new WorkspaceBusHub({
    now: () => now,
    setTimer: (callback) => { timer = callback; return 1; },
    clearTimer: () => { timer = null; },
  });
  hub.register("main-window", () => {});
  hub.register("window-2", (message) => received.push(message));
  const base = hub.connect("main-window", snapshot());
  const event = (time) => ({
    workspaceId: "workspace-default",
    sourceWindowId: "main-window",
    sourceCellId: "cell-1",
    kind: "crosshair",
    payload: { time },
  });
  assert.equal(hub.publishLink("main-window", event(1)).coalesced, false);
  now += 1;
  assert.equal(hub.publishLink("main-window", event(2)).coalesced, true);
  assert.equal(hub.publishLink("main-window", event(3)).coalesced, true);
  now += 32;
  timer();
  assert.deepEqual(received.filter((message) => message.type === "link").map((message) => message.event.payload.time), [1, 3]);
  assert.equal(hub.diagnostics().sequence, base.sequence);
  assert.equal(hub.diagnostics().counts.commits, 0);
});

test("cross-window cursor drops overdue samples, clears immediately and resets on reconnect", () => {
  let now = 100;
  const timers = new Map();
  const received = [];
  let next = 0;
  const hub = new WorkspaceBusHub({
    now: () => now,
    setTimer: (callback, delay) => { timers.set(++next, { callback, delay }); return next; },
    clearTimer: id => timers.delete(id),
  });
  hub.register("main-window", () => {});
  hub.register("window-2", message => { if (message.type === "link") received.push(message.event.payload.time); });
  const publish = time => hub.publishLink("main-window", {
    workspaceId: "workspace-default", sourceWindowId: "main-window", sourceCellId: "cell-1",
    kind: "crosshair", payload: { time },
  });
  publish(1);
  now++;
  publish(2);
  const overdue = timers.get(1);
  assert.equal(overdue.delay, 15);
  now += 18;
  publish(3);
  assert.equal(timers.size, 0);
  publish(4);
  overdue.callback();
  assert.deepEqual(received, [1, 3]);
  publish(null);
  assert.equal(timers.size, 0);
  publish(5);
  publish(6);
  assert.equal(timers.size, 1);
  hub.disconnect("main-window");
  assert.equal(timers.size, 0);
  hub.register("main-window", () => {});
  publish(7);
  assert.deepEqual(received, [1, 3, null, 5, 7]);
  assert.equal(hub.diagnostics().pendingCrosshair, 0);
});

test("date seeks reach a second window immediately without changing workspace persistence", () => {
  const received = [];
  const hub = new WorkspaceBusHub();
  hub.register("main-window", () => {});
  hub.register("window-2", message => received.push(message));
  const connected = hub.connect("main-window", snapshot());
  const payload = { requestedTimeMs: 1_793_500_000_000 };
  assert.equal(hub.publishLink("main-window", {
    workspaceId: "workspace-default", sourceWindowId: "main-window", sourceCellId: "cell-1",
    kind: "dateSeek", payload,
  }).coalesced, false);
  assert.deepEqual(received.filter(message => message.type === "link").map(message => message.event.payload), [payload]);
  assert.equal(hub.diagnostics().sequence, connected.sequence);
  assert.equal(hub.diagnostics().counts.commits, 0);
});

test("study clock publishes return the same main-process order delivered to remote peers", () => {
  const received = [];
  const hub = new WorkspaceBusHub();
  hub.register("main-window", message => received.push(["main-window", message]));
  hub.register("window-2", message => received.push(["window-2", message]));
  const connected = hub.connect("main-window", snapshot());
  received.length = 0;
  const event = { workspaceId: "workspace-default", sourceWindowId: "main-window", sourceCellId: "cell-1",
    kind: "studyCursor", payload: { requestId: "cursor-1", studyId: "hs_saved", revision: 3, cursorMs: 600_000 } };
  const reply = hub.publishLink("main-window", event);
  assert.equal(reply.ok, true); assert.equal(reply.coalesced, false);
  assert.equal(reply.event.eventId, "link-1");
  assert.equal(received.length, 1); assert.equal(received[0][0], "window-2");
  assert.deepEqual(reply.event, received[0][1].event);
  const ack = hub.publishLink("window-2", { ...event, sourceWindowId: "window-2", sourceCellId: "cell-2",
    kind: "studyCursorResult", payload: { requestId: "cursor-1", order: 1, status: "moved" } });
  assert.deepEqual(ack, { ok: true, coalesced: false });
  const next = hub.publishLink("window-2", { ...event, sourceWindowId: "window-2", sourceCellId: "cell-2" });
  assert.equal(next.event.eventId, "link-3");
  assert.equal(hub.diagnostics().sequence, connected.sequence);
  assert.equal(hub.diagnostics().counts.commits, 0);
});

test("window crash removes health, pending events, and elects a recoverable writer", () => {
  const hub = new WorkspaceBusHub();
  hub.register("main-window", () => {});
  hub.register("window-2", () => {});
  hub.connect("main-window", snapshot());
  assert.equal(hub.disconnect("main-window"), true);
  assert.equal(hub.diagnostics().writerWindowId, "window-2");
  assert.equal(hub.register("main-window", () => {}).writerWindowId, "main-window");
  assert.equal(hub.connect("main-window", snapshot()).snapshot.workspaces[0].document.revision, 0);
});
