import assert from "node:assert/strict";
import test from "node:test";

import { DESKTOP_IPC, validateAppearancePayload } from "./ipc-contract.mjs";

test("appearance payloads accept only a #rrggbb background", () => {
  assert.equal(DESKTOP_IPC.appearance, "candlescope:desktop:appearance");
  assert.deepEqual(validateAppearancePayload({ background: "#0D0E10" }), { background: "#0d0e10" });
  for (const bad of [null, "#fff", { background: "#fff" }, { background: "red" }, { background: "url(x)" }, { background: 1 }]) {
    assert.throws(() => validateAppearancePayload(bad), /#rrggbb/);
  }
});

test("title bar colors are validated and renderer-supplied geometry is ignored", () => {
  const background = "#ffffff";
  const titleBar = { color: "#F7F7F8", symbolColor: "#17181B", height: 999 };
  assert.deepEqual(validateAppearancePayload({ background, titleBar }), {
    background, titleBar: { color: "#f7f7f8", symbolColor: "#17181b" },
  });
  for (const invalid of [null, {}, { ...titleBar, color: "red" }, { ...titleBar, symbolColor: "#aaa" }]) {
    assert.throws(() => validateAppearancePayload({ background, titleBar: invalid }), /#rrggbb/);
  }
});

test("only an explicit boolean requests the Settings caption treatment", () => {
  const titleBar = { color: "#f7f7f8", symbolColor: "#17181b" };
  for (const blurred of [true, false, 1, "true"]) {
    const result = validateAppearancePayload({ background: "#ffffff", titleBar: { ...titleBar, blurred } });
    assert.deepEqual(result.titleBar, blurred === true ? { ...titleBar, blurred: true } : titleBar);
  }
});
