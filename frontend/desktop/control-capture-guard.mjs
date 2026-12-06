/**
 * Which windows may be showing a secret, such as the AI MCP bearer token in Settings.
 *
 * The renderer reports `shown` and waits for the reply before it renders the secret, and
 * reports `hidden` only after it has painted without it. A page reloaded while the flag was
 * set keeps it until the new page has painted. `chart.capture` takes a ticket before it asks
 * for a frame and checks the ticket after the frame arrives, so a secret that appeared at any
 * point during the capture refuses that frame, not only one visible before it started.
 */
export class ControlCaptureGuard {
  constructor() { this.windows = new Map(); }

  report(windowId, shown) {
    if (typeof shown !== "boolean") throw new TypeError("Capture guard state must be a boolean");
    const entry = this.windows.get(windowId) ?? { shown: false, epoch: 0 };
    if (entry.shown !== shown) { entry.shown = shown; entry.epoch += 1; }
    this.windows.set(windowId, entry);
  }

  /** null while the window may show a secret; otherwise a ticket for `unchanged`. */
  begin(windowId) {
    const entry = this.windows.get(windowId);
    return entry?.shown ? null : entry?.epoch ?? 0;
  }

  unchanged(windowId, ticket) {
    return ticket !== null && this.begin(windowId) === ticket;
  }
}
