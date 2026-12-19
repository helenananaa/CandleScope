import assert from "node:assert/strict";
import test from "node:test";
import { bindReplayBackgroundMotion } from "../replayBackgroundMotion.js";

test("a hidden run suspends motion immediately and restores it on show and teardown", () => {
  const attributes = new Set<string>();
  let update!: (visible: boolean) => void;
  let released = false;
  const dispose = bindReplayBackgroundMotion({
    toggleAttribute(name, force) {
      if (force) attributes.add(name);
      else attributes.delete(name);
      return attributes.has(name);
    },
    removeAttribute(name) { attributes.delete(name); },
  }, (listener) => {
    update = listener;
    update(false);
    return () => { released = true; };
  });
  assert.deepEqual([...attributes], ["data-replay-background"]);
  update(true);
  assert.equal(attributes.size, 0);
  update(false);
  assert.equal(attributes.size, 1);
  dispose();
  assert.equal(released, true);
  assert.equal(attributes.size, 0);
});
