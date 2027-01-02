/** Self-contained bridge for signed workspace HTML. Include before the author's UI. */
(() => {
  "use strict";
  const protocol = "candlescope.workspace-view/1";
  const challenge = location.hash.slice(1);
  if (parent === window || !/^[a-f0-9]{32}$/.test(challenge)) return;
  const { port1, port2 } = new MessageChannel();
  let sequence = 0, revision = 0;
  const send = (type, fields) => port1.postMessage(JSON.stringify({ challenge, type, sequence: ++sequence, ...fields }));
  const handlers = new Set();
  let latest;
  function deliver(handler) {
    const shown = revision;
    const select = row => { if (shown === revision) send("select", { revision: shown, row }); };
    const notice = row => { if (shown === revision) send("notice", { revision: shown, row }); };
    handler(latest, { select, notice, revision: shown });
  }
  Object.defineProperty(window, "CandleView", { value: Object.freeze({
    subscribe(handler) {
      if (typeof handler !== "function" || handlers.size >= 8) throw Error("Expected a view handler");
      handlers.add(handler);
      if (latest) deliver(handler);
      return () => handlers.delete(handler);
    },
    height(height) { send("height", { height }); },
  }) });
  port1.onmessage = ({ data }) => {
    if (!data || data.protocol !== protocol || data.challenge !== challenge) return;
    if (data.scheme === "dark" || data.scheme === "light") document.documentElement.style.colorScheme = data.scheme;
    if (data.revision !== revision + 1 || !Array.isArray(data.rows)) return;
    revision = data.revision;
    latest = Object.freeze(data.rows.map(row => Object.freeze(row)));
    for (const handler of handlers) deliver(handler);
  };
  window.addEventListener("pagehide", () => { port1.close(); handlers.clear(); }, { once: true });
  parent.postMessage(protocol + "#" + challenge, "*", [port2]);
  send("ready", {});
})();
