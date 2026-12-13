import assert from "node:assert/strict";
import test, { type TestContext } from "node:test";
import React, { act, useLayoutEffect } from "react";
import { createRoot } from "react-dom/client";
import { resetSharedControlReadsForTests } from "../../../services/sharedControlRead.js";
import PluginPlatformSurfaces from "../PluginPlatformSurfaces.js";
import type { PluginPlatformRuntime } from "../pluginPlatformTypes.js";
import { usePluginPlatformRuntime } from "../usePluginPlatformRuntime.js";

// The real runtime hook and palette, polling a stubbed management API. There is no global
// `document`, so the palette's overlay renders in place inside a small fake element tree.
const apiBase = "http://127.0.0.1:8000/api/v2/plugins";
const pluginId = "candlescope.aho-corasick";
const instanceId = "b".repeat(32);
const identity = { pluginId, generation: 2, version: "0.2.1", packageSha256: `sha256:${"a".repeat(64)}` };
const command = { id: "search", title: "Search", entryId: "main", pluginId, identity, instanceId, exampleInput: { haystack: "example" } };

const scope = globalThis as Record<string, unknown>;
scope.window = globalThis;
scope.IS_REACT_ACT_ENVIRONMENT = true;
scope.HTMLIFrameElement ??= class {};
scope.addEventListener ??= () => {};
scope.removeEventListener ??= () => {};
scope.__CANDLESCOPE_PLUGIN_MANAGEMENT_V1__ = { apiBase, sessionToken: "a".repeat(32), csrfToken: "b".repeat(32) };

class FakeNode {
  parentNode: FakeNode | null = null;
  childNodes: FakeNode[] = [];
  nodeValue: string | null = null;
  constructor(readonly nodeType: number, readonly nodeName: string, readonly ownerDocument: FakeDocument | null) {}
  get firstChild(): FakeNode | null { return this.childNodes[0] ?? null; }
  get lastChild(): FakeNode | null { return this.childNodes.at(-1) ?? null; }
  get textContent(): string {
    return this.nodeType === 3 ? this.nodeValue ?? "" : this.childNodes.map((child) => child.textContent).join("");
  }
  set textContent(value: string) {
    if (this.nodeType === 3) { this.nodeValue = value; return; }
    for (const child of this.childNodes) child.parentNode = null;
    this.childNodes = [];
    if (value) this.appendChild(this.ownerDocument!.createTextNode(value));
  }
  appendChild(child: FakeNode) { return this.insertBefore(child, null); }
  insertBefore(child: FakeNode, before: FakeNode | null) {
    child.parentNode?.removeChild(child);
    const index = before ? this.childNodes.indexOf(before) : -1;
    if (index < 0) this.childNodes.push(child);
    else this.childNodes.splice(index, 0, child);
    child.parentNode = this;
    return child;
  }
  removeChild(child: FakeNode) {
    this.childNodes.splice(this.childNodes.indexOf(child), 1);
    child.parentNode = null;
    return child;
  }
  addEventListener() {}
  removeEventListener() {}
}

class FakeElement extends FakeNode {
  readonly attributes = new Map<string, string>();
  readonly style: Record<string, unknown> = { setProperty() {}, removeProperty() {} };
  readonly tagName: string;
  value = "";
  #defaultValue = "";
  constructor(name: string, readonly namespaceURI: string, document: FakeDocument) {
    super(1, name.toUpperCase(), document);
    this.tagName = this.nodeName;
  }
  // A textarea shows its default value until someone edits it.
  get defaultValue() { return this.#defaultValue; }
  set defaultValue(value: string) {
    if (this.value === this.#defaultValue) this.value = value;
    this.#defaultValue = value;
  }
  setAttribute(name: string, value: unknown) { this.attributes.set(name, String(value)); }
  setAttributeNS(_namespace: string, name: string, value: unknown) { this.setAttribute(name, value); }
  removeAttribute(name: string) { this.attributes.delete(name); }
  getAttribute(name: string) { return this.attributes.get(name) ?? null; }
  hasAttribute(name: string) { return this.attributes.has(name); }
  focus() {}
  blur() {}
}

class FakeDocument extends FakeNode {
  constructor() { super(9, "#document", null); }
  createElement(name: string) { return new FakeElement(name, "http://www.w3.org/1999/xhtml", this); }
  createElementNS(namespace: string, name: string) { return new FakeElement(name, namespace, this); }
  createTextNode(text: string) {
    const node = new FakeNode(3, "#text", this);
    node.nodeValue = text;
    return node;
  }
}

function elements(node: FakeNode): FakeElement[] {
  return node.childNodes.flatMap((child) => child instanceof FakeElement ? [child, ...elements(child)] : []);
}
const hasClass = (element: FakeElement, name: string) => (element.getAttribute("class") ?? "").split(" ").includes(name);

// React keeps each element's current props on the node; calling a handler stands in for the event.
function handlers(element: FakeElement): Record<string, (event?: unknown) => void> {
  const key = Object.keys(element).find((name) => name.startsWith("__reactProps$"));
  assert.ok(key, `${element.tagName} was not rendered by React`);
  return (element as unknown as Record<string, Record<string, (event?: unknown) => void>>)[key]!;
}

type CommandsReply = () => Response | Promise<Response>;

async function openCommandForm(t: TestContext) {
  t.mock.timers.enable({ apis: ["setInterval", "Date"] });
  resetSharedControlReadsForTests();
  let commandsReply: CommandsReply = () => Response.json({ commands: [command] });
  const invoked: unknown[] = [];
  const originalFetch = globalThis.fetch;
  globalThis.fetch = async (url, request) => {
    if (String(url) === `${apiBase}/manage/unified/commands`) return commandsReply();
    if (String(url) === `${apiBase}/manage/unified/commands/invoke`) {
      invoked.push((JSON.parse(String(request?.body)) as { input: unknown }).input);
      return Response.json({ identity, instanceId, result: { matches: 1 } });
    }
    return new Response(null, { status: 503 });
  };
  t.after(() => { globalThis.fetch = originalFetch; });

  const document = new FakeDocument();
  const container = document.createElement("div");
  document.appendChild(container);
  const root = createRoot(container as unknown as Element);
  let runtime: PluginPlatformRuntime | null = null;
  function Harness() {
    const value = usePluginPlatformRuntime({ exchange: "binance", marketType: "spot", symbol: "BTCUSDT", interval: "1m" });
    useLayoutEffect(() => { runtime = value; });
    return <PluginPlatformSurfaces runtime={value} />;
  }
  // Fetch replies and their bodies settle over several turns of the event loop.
  const settle = () => act(async () => {
    for (let turn = 0; turn < 20; turn += 1) await new Promise((resolve) => setImmediate(resolve));
  });
  await act(async () => { root.render(<Harness />); });
  await settle();
  t.after(() => act(async () => { root.unmount(); }));

  await act(async () => { runtime!.actions.openPalette(); });
  const row = elements(container).find((element) => hasClass(element, "ui-option") && element.textContent.includes("Search"));
  assert.ok(row, "the polled command is listed");
  await act(async () => { handlers(row).onClick?.(); });

  const view = {
    form: () => elements(container).find((element) => hasClass(element, "plugin-unified-command")),
    textarea: () => elements(container).find((element) => element.tagName === "TEXTAREA"),
    result: () => elements(container).find((element) => hasClass(element, "plugin-unified-command-result"))?.textContent,
  };
  assert.match(view.textarea()!.value, /"haystack": "example"/, "the form opens on the example input");
  const typed = '{"haystack": "typed"}';
  await act(async () => { handlers(view.textarea()!).onChange?.({ target: { value: typed } }); });
  await act(async () => { handlers(view.form()!).onSubmit?.({ preventDefault() {} }); });
  await settle();
  assert.deepEqual(invoked, [{ haystack: "typed" }]);
  assert.match(view.result() ?? "", /"matches": 1/);

  const poll = async (reply: CommandsReply) => {
    commandsReply = reply;
    t.mock.timers.tick(5_000);
    await settle();
  };
  return { view, typed, poll };
}

test("a failed command poll keeps the open form, its input and its last result", async (t) => {
  const { view, typed, poll } = await openCommandForm(t);

  await poll(() => new Response(null, { status: 503 }));
  assert.ok(view.form(), "a failed read does not withdraw the command");
  assert.equal(view.textarea()!.value, typed);
  assert.match(view.result() ?? "", /"matches": 1/);

  await poll(() => Promise.reject(new TypeError("fetch failed")));
  assert.equal(view.textarea()!.value, typed, "a network failure keeps it too");

  await poll(() => Response.json({ commands: [command] }));
  assert.equal(view.textarea()!.value, typed, "the next good read is the same command, so the form is not rebuilt");
  assert.match(view.result() ?? "", /"matches": 1/);
});

test("a successful command poll without the command closes its form", async (t) => {
  const { view, poll } = await openCommandForm(t);

  await poll(() => Response.json({ commands: [] }));
  assert.equal(view.form(), undefined);
  assert.equal(view.textarea(), undefined);
});

test("the retired trading notice names the kept folders and stays dismissed when another chart mounts", async (t) => {
  const notices = [
    { code: "PLUGIN_TRADING_FOUNDATION_RETIRED", message: "retired", switches: [], paths: ["live-broker-v1", "audit-v2/events"] },
    { code: "SOME_SWITCH_ONLY_NOTICE", message: "switch only", switches: ["X"], paths: [] },
  ];
  const runtime = {
    view: {
      catalog: { platform: { enabled: true, started: true, status: "running", registryRevision: 1, notices }, plugins: [] },
      registries: { commandPalette: [] },
      error: null,
      notice: null,
      paletteOpen: false,
    },
    actions: { openPalette() {}, closePalette() {}, clearNotice() {} },
  } as unknown as PluginPlatformRuntime;
  const switchOnly = {
    ...runtime,
    view: { ...runtime.view, catalog: { ...runtime.view.catalog!, platform: { ...runtime.view.catalog!.platform,
      notices: [{ code: "PLUGIN_TRADING_FOUNDATION_RETIRED", message: "retired", switches: ["S"], paths: [] }] } } },
  } as PluginPlatformRuntime;
  const document = new FakeDocument();
  const container = document.createElement("div");
  document.appendChild(container);
  const root = createRoot(container as unknown as Element);
  t.after(() => act(async () => { root.unmount(); }));
  const shown = (code: string) => elements(container).find((element) => element.getAttribute("data-plugin-platform-notice") === code);

  await act(async () => { root.render(<PluginPlatformSurfaces key="switch-only" runtime={switchOnly} />); });
  assert.doesNotMatch(shown("PLUGIN_TRADING_FOUNDATION_RETIRED")?.textContent ?? "", /\{paths\}|: -|：-/);

  await act(async () => { root.render(<PluginPlatformSurfaces key="first-chart" runtime={runtime} />); });
  const retired = shown("PLUGIN_TRADING_FOUNDATION_RETIRED");
  assert.match(retired?.textContent ?? "", /live-broker-v1, audit-v2\/events/);
  assert.equal(shown("SOME_SWITCH_ONLY_NOTICE")?.textContent, "switch only");
  await act(async () => { handlers(retired!).onClick?.(); });
  assert.equal(shown("PLUGIN_TRADING_FOUNDATION_RETIRED"), undefined);

  await act(async () => { root.render(<PluginPlatformSurfaces key="second-chart" runtime={runtime} />); });
  assert.equal(shown("PLUGIN_TRADING_FOUNDATION_RETIRED"), undefined, "a dismissed notice stays dismissed for the page");
  assert.ok(shown("SOME_SWITCH_ONLY_NOTICE"), "other notices are still shown");
});
