import { act, createElement, useLayoutEffect } from "react";
import { createRoot } from "react-dom/client";
import type { TestContext } from "node:test";

/** A hook-only React root with no external browser or storage access. */
export async function mountMarketRuntime<T>(t: TestContext, useRuntime: () => T) {
  const scope = globalThis as Record<string, unknown>;
  const noop = () => {};
  const document: Record<string, unknown> = { nodeType: 9, nodeName: "#document", activeElement: null,
    addEventListener: noop, removeEventListener: noop };
  const container = { nodeType: 1, nodeName: "DIV", tagName: "DIV", namespaceURI: "http://www.w3.org/1999/xhtml",
    ownerDocument: document, addEventListener: noop, removeEventListener: noop };
  document.documentElement = container;
  document.body = container;
  const saved = new Map<string, PropertyDescriptor | undefined>();
  for (const [key, value] of Object.entries({ window: globalThis, HTMLIFrameElement: class {}, IS_REACT_ACT_ENVIRONMENT: true })) {
    saved.set(key, Object.getOwnPropertyDescriptor(scope, key));
    Object.defineProperty(scope, key, { configurable: true, value });
  }
  const root = createRoot(container as unknown as Element);
  let current: T;
  const publish = (next: T) => { current = next; };
  function Probe() {
    const value = useRuntime();
    useLayoutEffect(() => { publish(value); });
    return null;
  }
  t.after(async () => {
    await act(async () => root.unmount());
    for (const [key, descriptor] of saved) {
      if (descriptor) Object.defineProperty(scope, key, descriptor);
      else Reflect.deleteProperty(scope, key);
    }
  });
  const render = () => act(async () => root.render(createElement(Probe)));
  await render();
  return { render, read: () => current };
}
