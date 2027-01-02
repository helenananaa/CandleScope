# Isolated research views

A restricted API 2 package may opt in with `requires.workspace` set to `"2"` and `requires.isolated-views` set to `"1"`. A workspace widget with `view: "surface"` binds a query or pull subscription to a distinct, signed `sandbox-view` HTML entry. It may use self-contained inline CSS, JavaScript, SVG and Canvas, including a prebuilt single-file web project. A separate provider exposes the typed redistributable rows. The consumer contains only data and isolated documents, with no startup hook, general permissions or direct command entry. The host never imports the document as an application module.

## Host boundaries

The ordinary service review and a separate foreground start control both apply. The user sees the package, method and columns before sharing. Only selected public columns from that binding are offered. Rendering requires a current verified asset, generation, workspace, service review and live instance. The view may propose a displayed row, request a bounded height or mark a result. It cannot pass an arbitrary market to the chart, invoke a method, execute commands, navigate the host, read the current chart history or access account data or credentials. Only a separate trusted foreground action may apply a signed chart target. A pinned market can be selected by the host when its key matches a text field in the latest authorized rows. Links expire on a new data generation. Automated or detached messages have no authority.

Closing a widget or panel, changing inputs, removing a grant, disabling a package or losing the document retires the channel and cancels the task. Reloads do not restart subscriptions or restore a view session. A native table remains available for inspection of approved results. View settings are bounded selections owned by the host. No plugin-provided HTML is inserted into the trusted page. Commands still require their own widget, approval and foreground click. Market installation of isolated author pages remains unavailable pending a separate distribution review.

## Delivery

The wire exchange uses `candlescope.workspace-view/1`. Bind once per document to a transferred MessagePort, require the exact handshake challenge and strictly increasing message numbers, and accept only declared message shapes. Enforce per-view limits and dispose on protocol failure. Contract tests use a synthetic ranking desk and a time chart. Interactive acceptance requires actual browser isolation and revocation checks.

## Try the two projects

Run these in an empty directory. The two source directories are independent packages. Use your own IDs for new work.

```sh
candlescope-plugin scaffold source --template research-source --plugin-id studio.source --name "Synthetic source" --peer-id studio.board
candlescope-plugin scaffold board --template research-board --plugin-id studio.board --name "Research desk" --peer-id studio.source
candlescope-plugin check source board --strict
candlescope-plugin lab-graph source board --report lab.html
```

The graph exercise checks the service wiring. Add `--commands` to include the explicit reference action in the disposable lab. It never renders an author page. To render in a dedicated test profile, sign each package, bundle the Python SDK with the provider and review the two installations. Open the chart's view menu in live mode. Grant the comparison and the stream separately. Start each document from its panel. Confirm a selected market in the host. Stopping the task releases the subscription and preserves the reviewed permission. Revoking the permission also removes the start control.

The board template includes the standalone `bridge.js` and TypeScript declarations. Load it as a classic script before your bundle. Bundle UI dependencies locally, without a development server, dynamic imports or a network fallback. Each UTF-8 HTML entry is bounded to 512 KiB. Keep React or Vue's production runtime in the signed package. Mount inside the frame, keep transient sorting and filtering in memory, and dispose listeners when unmounting.

```js
const stop = CandleView.subscribe((rows, frame) => {
  const list = document.querySelector("ol");
  list.replaceChildren();
  // Preserve the original row number after sorting or filtering.
  const ranked = rows.map((item, row) => ({ item, row }));
  ranked.sort((a, b) => b.item.score - a.item.score);
  for (const { item, row } of ranked) {
    const button = document.createElement("button");
    button.textContent = item.asset;
    button.onclick = () => frame.select(row);
    const li = document.createElement("li");
    li.append(button);
    list.append(li);
  }
});
addEventListener("pagehide", stop, { once: true });
```

The bridge follows the application’s light or dark palette by setting the root CSS color scheme. The host shares only that two-value preference and the permitted column values, with no theme files, host selectors or profile information. Each listener gets frozen, scalar-only snapshots. `frame.notice(row)` marks a row in the host with a local status. `frame.select(row)` proposes the corresponding row. A snapshot renders up to 64 rows, with 8 visible columns at most. Both callbacks refer to the supplied revision. Late callbacks are discarded. Keep control messages under 512 characters and 20 per second. A protocol violation or second navigation closes the session. Task progress, stop and restart remain trusted controls. The two sample views share the same bridge and no UI runtime dependency.
