import assert from "node:assert/strict";
import test from "node:test";
import { createTrainingRunDraft } from "./trainingHubModel.js";
import { readHubDraft, writeHubDraft } from "./trainingHubDraftStorage.js";

test("draft restore retains exact fidelity and nullable random-start controls; rejects incompatible saved data", () => {
  let saved = "";
  const storage = { getItem: () => saved, setItem: (_key: string, text: string) => { saved = text; } };
  const draft = { ...createTrainingRunDraft(), startMode: "RANDOM" as const, requestedStartMs: null,
    accountDataMode: "HISTORICAL_EXACT" as const, name: "保留训练条件" };
  const value = { draft, submission: { identity: "frozen-request", key: "same-key-123" } };
  writeHubDraft(storage, "draft", value);
  assert.deepEqual(readHubDraft(storage, "draft"), value);
  saved = JSON.stringify({ version: 1, draft: { ...draft, accountDataMode: "UNKNOWN" } });
  assert.equal(readHubDraft(storage, "draft"), null);
  saved = JSON.stringify({ version: 1, draft: { ...draft, indicatorWarmupBars: "200" } });
  assert.equal(readHubDraft(storage, "draft"), null);
  saved = JSON.stringify({ version: 99, draft });
  assert.equal(readHubDraft(storage, "draft"), null);
});

test("restricted or corrupt browser storage does not prevent replay creation", () => {
  const blocked = { getItem: () => { throw new Error("denied"); }, setItem: () => { throw new Error("quota"); } };
  assert.equal(readHubDraft(blocked, "draft"), null);
  assert.doesNotThrow(() => writeHubDraft(blocked, "draft", { draft: createTrainingRunDraft(), submission: null }));
  assert.equal(readHubDraft({ getItem: () => "{bad", setItem() {} }, "draft"), null);
});


test("market random scope survives reload and older drafts retain range random behavior", () => {
  let saved = "";
  const storage = { getItem: () => saved, setItem: (_key: string, value: string) => { saved = value; } };
  const draft = { ...createTrainingRunDraft(), startMode: "RANDOM" as const, randomScope: "MARKET" as const, requestedStartMs: null };
  writeHubDraft(storage, "draft", { draft, submission: null });
  assert.equal(readHubDraft(storage, "draft")?.draft.randomScope, "MARKET");
  saved = JSON.stringify({ version: 1, draft: { ...draft, randomScope: undefined }, submission: null });
  assert.equal(readHubDraft(storage, "draft")?.draft.randomScope, "RANGE");
});

test("the max-leverage edit flag survives reload and older drafts keep only chosen values", () => {
  let saved = "";
  const storage = { getItem: () => saved, setItem: (_key: string, value: string) => { saved = value; } };
  const draft = { ...createTrainingRunDraft(), maxLeverage: "1", maxLeverageEdited: true };
  writeHubDraft(storage, "draft", { draft, submission: null });
  assert.equal(readHubDraft(storage, "draft")?.draft.maxLeverageEdited, true);
  const { maxLeverageEdited: _omitted, ...older } = draft;
  // Before the flag, any value but the old 3x default was the user's choice.
  saved = JSON.stringify({ version: 1, draft: older, submission: null });
  assert.equal(readHubDraft(storage, "draft")?.draft.maxLeverageEdited, true);
  assert.equal(readHubDraft(storage, "draft")?.draft.maxLeverage, "1");
  // The old 3x default of a spot draft moves to the spot default.
  saved = JSON.stringify({ version: 1, draft: { ...older, marketType: "spot", maxLeverage: "3" }, submission: null });
  assert.deepEqual(
    [readHubDraft(storage, "draft")?.draft.maxLeverage, readHubDraft(storage, "draft")?.draft.maxLeverageEdited],
    ["1", false],
  );
  saved = JSON.stringify({ version: 1, draft: { ...older, marketType: "futures", maxLeverage: "3" }, submission: null });
  assert.equal(readHubDraft(storage, "draft")?.draft.maxLeverage, "3");
  // A saved submission keeps the leverage it was submitted with, so a retry reuses its key.
  const submission = { identity: "submitted-request", key: "same-key-123" };
  saved = JSON.stringify({ version: 1, draft: { ...older, marketType: "spot", maxLeverage: "3" }, submission });
  assert.deepEqual(
    [readHubDraft(storage, "draft")?.draft.maxLeverage, readHubDraft(storage, "draft")?.submission],
    ["3", submission],
  );
  // Once the submission is finished, the untouched leverage is the market default again.
  saved = JSON.stringify({ version: 1, draft: { ...draft, marketType: "spot", maxLeverage: "3", maxLeverageEdited: false }, submission: null });
  assert.equal(readHubDraft(storage, "draft")?.draft.maxLeverage, "1");
  saved = JSON.stringify({ version: 1, draft: { ...draft, maxLeverageEdited: "yes" }, submission: null });
  assert.equal(readHubDraft(storage, "draft"), null);
});
