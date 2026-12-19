import { observeMarketWindowVisibility } from "../market-data/marketWindowVisibility.js";

/** A hidden renderer can queue transition events for controls already removed on reconnect. */
export function bindReplayBackgroundMotion(
  root: Pick<Element, "toggleAttribute" | "removeAttribute">,
  observe = observeMarketWindowVisibility,
): () => void {
  const attribute = "data-replay-background";
  const release = observe((visible) => root.toggleAttribute(attribute, !visible));
  return () => {
    release();
    root.removeAttribute(attribute);
  };
}
