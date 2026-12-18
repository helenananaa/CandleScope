import type { TestContext } from "node:test";
import { act } from "react";
import { createRoot } from "react-dom/client";

/** For hook-only fixtures that render no DOM nodes. */
export function hookRoot(t: TestContext) {
  const document = Object.assign(new EventTarget(), {
    nodeType: 9, nodeName: "#document", activeElement: null, visibilityState: "visible",
  });
  const values = new Map<string, string>();
  const localStorage = {
    getItem: (key: string) => values.get(key) ?? null,
    setItem: (key: string, value: string) => values.set(key, value),
    removeItem: (key: string) => values.delete(key),
  };
  const events = new EventTarget();
  const previous = new Map<string, PropertyDescriptor | undefined>();
  for (const [key, value] of Object.entries({
    window: globalThis, document, localStorage, HTMLIFrameElement: class {}, IS_REACT_ACT_ENVIRONMENT: true,
    addEventListener: events.addEventListener.bind(events), removeEventListener: events.removeEventListener.bind(events),
  })) {
    previous.set(key, Object.getOwnPropertyDescriptor(globalThis, key));
    Object.defineProperty(globalThis, key, { value, configurable: true });
  }
  const container = { nodeType: 1, nodeName: "DIV", tagName: "DIV", namespaceURI: "http://www.w3.org/1999/xhtml",
    ownerDocument: document, addEventListener() {}, removeEventListener() {} };
  const root = createRoot(container as unknown as Element);
  t.after(async () => {
    await act(async () => root.unmount());
    for (const [key, descriptor] of previous) {
      if (descriptor) Object.defineProperty(globalThis, key, descriptor);
      else Reflect.deleteProperty(globalThis, key);
    }
  });
  return root;
}
