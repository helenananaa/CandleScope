/** Sandboxed indicator frames navigate independently of the trusted document. */
export function trackControlWindowLifecycle(contents, disconnect) {
  contents.on("did-start-navigation", (_event, _url, isInPlace, isMainFrame) => {
    if (isMainFrame && !isInPlace) disconnect();
  });
  // A crashed renderer leaves its WebContents alive for a later reload.
  contents.on("render-process-gone", disconnect);
  contents.once("destroyed", disconnect);
}
