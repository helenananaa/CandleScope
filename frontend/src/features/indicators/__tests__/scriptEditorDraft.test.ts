import assert from "node:assert/strict";
import test from "node:test";
import { pineParamsForEditedSource, createScriptEditorDraft, editScriptEditorSource, scriptEditorSource, switchScriptEditorLanguage } from "../scriptEditorDraft.js";

test("new draft waits for the selected runtime's starter, including late discovery", () => {
  const draft = createScriptEditorDraft("", false);
  assert.equal(scriptEditorSource(draft, "", ""), "");
  assert.equal(scriptEditorSource(draft, "pyne", "indicator(overlay=True)"), "indicator(overlay=True)");
  assert.equal(scriptEditorSource(draft, "pine", "//@version=6"), "//@version=6");
});

test("language roundtrip uses separate templates and retains edited and empty drafts", () => {
  let draft = createScriptEditorDraft("", false);
  draft = editScriptEditorSource(draft, "pyne", "plot(close, 'Custom')");
  draft = switchScriptEditorLanguage(draft, "pyne", scriptEditorSource(draft, "pyne", "pyne starter"), "pine", "pine starter");
  assert.equal(scriptEditorSource(draft, "pine", "new starter"), "pine starter");
  draft = editScriptEditorSource(draft, "pine", "");
  draft = switchScriptEditorLanguage(draft, "pine", "", "pyne", "pyne starter");
  assert.equal(scriptEditorSource(draft, "pyne", "pyne starter"), "plot(close, 'Custom')");
  draft = switchScriptEditorLanguage(draft, "pyne", "plot(close, 'Custom')", "pine", "pine starter");
  assert.equal(scriptEditorSource(draft, "pine", "pine starter"), "");
});

test("saved and forked source is never replaced by the runtime's starter", () => {
  for (const saved of [true, false]) {
    const draft = createScriptEditorDraft("saved source", saved);
    assert.equal(scriptEditorSource(draft, "pine", "starter"), "saved source");
  }
  assert.equal(scriptEditorSource(createScriptEditorDraft("", true), "pine", "starter"), "");
});

test("editing before discovery preserves the user's source", () => {
  const draft = editScriptEditorSource(createScriptEditorDraft("", false), "", "plot(close)");
  assert.equal(scriptEditorSource(draft, "pyne", "starter from late catalog"), "plot(close)");
});

test("Pine draft drops numeric overrides after inputs are removed or inserted", () => {
  const first = 'length = input.int(20, "Length")';
  const second = 'source = input(close, "Source")';
  const plot = "plot(close)";
  const previous = [first, second, plot].join("\n");
  const params = { "1": 10, "2": "open", __pineHost: { live: true }, __pineAlerts: true };
  const host = { __pineHost: { live: true }, __pineAlerts: true };
  assert.deepEqual(pineParamsForEditedSource(previous, [first, plot].join("\n"), params), host);
  assert.deepEqual(pineParamsForEditedSource(previous, [second, previous].join("\n"), params), host);
  assert.deepEqual(pineParamsForEditedSource(previous, previous, params), params);
  assert.deepEqual(pineParamsForEditedSource(previous, previous.replace(plot, "plot(source)"), params), params);
  assert.deepEqual(pineParamsForEditedSource(plot, "plot(open)", params), host);
});

test("Pine draft keeps overrides when only a title or comment above the inputs changes", () => {
  const source = (title: string, option: string) => `indicator("${title}")\nmode = input.string("a", options=["a", "${option}"])\nplot(close)`;
  const params = { "1": "b" };
  assert.deepEqual(pineParamsForEditedSource(source("Old", "b"), source("A longer name", "b"), params), params);
  assert.deepEqual(pineParamsForEditedSource(source("Old", "b"), source("Old", "c"), params), {});
  const constant = (value: string) => `ALT = "${value}"\nmode = input.string("a", options=["a", ALT])`;
  assert.deepEqual(pineParamsForEditedSource(constant("b"), constant("c"), params), {});
});

test("Pine draft compares through the closing line of real multiline input calls", () => {
  const prefix = 'length = input.int(\n  20, "Length (input.fake))"\n) // end\n';
  const params = { "1": 10 };
  assert.deepEqual(pineParamsForEditedSource(prefix + 'plot(close) // input.fake()',
    prefix + 'plot(open, title="input()")', params), params);
  assert.deepEqual(pineParamsForEditedSource(prefix, prefix.replace("// end", "// changed"), params), params);
  assert.deepEqual(pineParamsForEditedSource(prefix, prefix.replace("20,", "30,"), params), {});
});
