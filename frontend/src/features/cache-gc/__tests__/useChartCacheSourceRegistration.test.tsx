import assert from "node:assert/strict";
import test from "node:test";
import { act, createElement } from "react";
import { createRoot } from "react-dom/client";

import { createChartCacheSourceSet } from "../chartCacheSources.js";
import type { ChartCacheSource, ChartCacheSourceSet } from "../chartCacheSources.js";
import { useChartCacheSourceRegistration } from "../useChartCacheSourceRegistration.js";
import type { GcVictim } from "../cacheGcTypes.js";

const scope = globalThis as Record<string, unknown>;
scope.window ??= globalThis;
scope.IS_REACT_ACT_ENVIRONMENT = true;
scope.HTMLIFrameElement ??= class {};

function windowSource(windowId: string, seriesKey: string, bars: number, trims: string[]): ChartCacheSource {
  const key = `${windowId}:${seriesKey}`;
  return {
    cacheDiagnostics: () => ({ totalBars: bars, estimatedBytes: bars * 200, entries: [{ key, bars, tier: "warm" }] }),
    trimCacheEntries: (victims: GcVictim[]) => {
      trims.push(...victims.map(victim => `${windowId}<-${victim.key}`));
      return { removedCount: victims.length, removedBars: bars, removedEstimatedBytes: bars * 200, removed: [], skipped: [] };
    },
  };
}

function Pane({ sources, source }: { sources: ChartCacheSourceSet; source: ChartCacheSource }) {
  useChartCacheSourceRegistration(sources, source);
  return null;
}

function mount() {
  const noop = () => {};
  const document: Record<string, unknown> = { nodeType: 9, nodeName: "#document", activeElement: null, addEventListener: noop, removeEventListener: noop };
  const container = { nodeType: 1, nodeName: "DIV", tagName: "DIV", namespaceURI: "http://www.w3.org/1999/xhtml", ownerDocument: document, addEventListener: noop, removeEventListener: noop };
  document.documentElement = container; document.body = container;
  return createRoot(container as unknown as Element);
}

test("every mounted pane counts once, follows its current window and leaves on unmount", async () => {
  const sources = createChartCacheSourceSet();
  const trims: string[] = [];
  const focused = windowSource("w-a", "BTC:1m", 100, trims);
  const background = windowSource("w-b", "ETH:1m", 300, trims);
  const root = mount();
  const render = (panes: Array<[string, ChartCacheSource]>) => act(async () => {
    root.render(panes.map(([key, source]) => createElement(Pane, { key, sources, source })));
  });

  await render([["a", focused], ["b", background]]);
  assert.equal(sources.snapshot().totalBars, 400, "the unfocused pane's window counts toward the budget");

  // The background pane switches series: its handlers change, the pane stays registered once.
  const switched = windowSource("w-b", "ETH:5m", 50, trims);
  await render([["a", focused], ["b", switched]]);
  const snapshot = sources.snapshot();
  assert.equal(snapshot.totalBars, 150);
  assert.deepEqual((snapshot.entries as Array<{ key: string }>).map(entry => entry.key), ["w-a:BTC:1m", "w-b:ETH:5m"]);
  sources.trim([{ owner: "chart-data-cache", key: "w-b:ETH:5m" } as GcVictim]);
  assert.deepEqual(trims, ["w-b<-w-b:ETH:5m"], "the pane trims through its current window");

  await render([["a", focused]]);
  assert.equal(sources.snapshot().totalBars, 100, "an unmounted pane no longer counts");
  await act(async () => { root.unmount(); });
  assert.equal(sources.snapshot().totalBars, 0);
});
