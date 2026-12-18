import assert from "node:assert/strict";
import test from "node:test";
import { act, createElement, useEffect } from "react";
import { createRoot } from "react-dom/client";

import type { MarketDataManagerCore } from "../../market-data/manager/marketDataManagerCore.js";
import { ReplayDataContext } from "../replayDataContext.js";
import { useReplayTradeFlow, type ReplayTradeFlowRuntime } from "../useReplayTradeFlow.js";

const scope = globalThis as Record<string, unknown>;
scope.window ??= globalThis;
scope.IS_REACT_ACT_ENVIRONMENT = true;
scope.HTMLIFrameElement ??= class {};

function mount() {
  const noop = () => {};
  const document: Record<string, unknown> = { nodeType: 9, nodeName: "#document", activeElement: null, addEventListener: noop, removeEventListener: noop };
  const container = { nodeType: 1, nodeName: "DIV", tagName: "DIV", namespaceURI: "http://www.w3.org/1999/xhtml", ownerDocument: document, addEventListener: noop, removeEventListener: noop };
  document.documentElement = container; document.body = container;
  return createRoot(container as unknown as Element);
}

test("the trade-flow panel waits out a cursor command and then loads its end once", async () => {
  // Each page request is recorded and left pending; the panel's own abort is
  // what a stale page looks like to the server.
  const requests: AbortSignal[] = [];
  const lease = {
    retain: () => () => undefined,
    request: (_load: unknown, signal: AbortSignal) => { requests.push(signal); return new Promise(() => undefined); },
  };
  const manager = { replay: { createOperations: () => lease } } as unknown as MarketDataManagerCore;
  function Panel({ revealedSequence, paused }: { revealedSequence: number; paused: boolean }) {
    useReplayTradeFlow({ runId: "run-1", trackId: "track-1", sourceKind: "agg_trade", revealedSequence, paused });
    return null;
  }
  const root = mount();
  const render = (revealedSequence: number, paused: boolean) => act(async () => {
    root.render(createElement(ReplayDataContext.Provider, { value: manager },
      createElement(Panel, { revealedSequence, paused })));
  });
  try {
    await render(10, false);
    assert.equal(requests.length, 1);
    await render(11, true);
    assert.equal(requests[0]!.aborted, true);
    for (const sequence of [500, 9_000, 40_000]) await render(sequence, true);
    assert.equal(requests.length, 1);
    await render(40_000, false);
    assert.equal(requests.length, 2);
    assert.equal(requests[1]!.aborted, false);
    // Ordinary playback still follows every revealed frame.
    await render(40_001, false);
    assert.equal(requests.length, 3);
    assert.equal(requests[1]!.aborted, true);
  } finally {
    await act(async () => { root.unmount(); });
  }
});

test("the trade-flow panel keeps its page when a command reveals no trade on its track", async () => {
  const requests: number[] = [];
  const lease = {
    retain: () => () => undefined,
    request: (_load: unknown, signal: AbortSignal) => {
      requests.push(requests.length);
      if (signal.aborted) return Promise.reject(new DOMException("aborted", "AbortError"));
      return Promise.resolve({
        continuity: { after_sequence: 0, data_epoch: "epoch" },
        next_cursor: { source_sequence: 10, data_epoch: "epoch" },
        tape: [{ source_sequence: 10, cvd_delta: "1.5" }], page_flow: { delta: "1.5" }, fidelity: "EXACT_AGG_TRADE",
      });
    },
  };
  const manager = { replay: { createOperations: () => lease } } as unknown as MarketDataManagerCore;
  const shown: { current: ReplayTradeFlowRuntime | null } = { current: null };
  function Panel({ revealedSequence, paused }: { revealedSequence: number; paused: boolean }) {
    const flow = useReplayTradeFlow({ runId: "run-1", trackId: "track-1", sourceKind: "agg_trade", revealedSequence, paused });
    useEffect(() => { shown.current = flow; });
    return null;
  }
  const root = mount();
  const render = (revealedSequence: number, paused: boolean) => act(async () => {
    root.render(createElement(ReplayDataContext.Provider, { value: manager },
      createElement(Panel, { revealedSequence, paused })));
  });
  try {
    await render(10, false);
    assert.equal(requests.length, 1);
    assert.equal(shown.current?.pageDelta, "1.5");
    // A clock-only advance: the command ends at the sequence already shown.
    await render(10, true);
    await render(10, false);
    assert.equal(requests.length, 1);
    assert.equal(shown.current?.state, "CONTIGUOUS");
    assert.equal(shown.current?.pageDelta, "1.5");
  } finally {
    await act(async () => { root.unmount(); });
  }
});
