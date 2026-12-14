import { LOCALES as lazyTestLocales, loadLocaleCatalog } from "../../../i18n/registry.js";

test.before(async () => { await Promise.all(lazyTestLocales.map(loadLocaleCatalog)); });

import assert from "node:assert/strict";
import test from "node:test";
import { setLocale } from "../../../i18n/index.js";
import {
  releaseChannelLabel,
  releaseChannelOrder,
  runtimeVerificationLabel,
} from "../pluginLabels.js";

test("plugin platform codes are named, and an unknown code stays visible", () => {
  setLocale("zh-CN");
  assert.equal(releaseChannelOrder(), "内部 → 本机试用 → 预览 → 稳定");
  setLocale("en");
  assert.equal(releaseChannelLabel("opted-in-local"), "Local opt-in");
  assert.equal(runtimeVerificationLabel("revoked"), "Revoked");
  assert.equal(runtimeVerificationLabel("some-new-state"), "some-new-state");
  assert.equal(releaseChannelLabel(undefined), "—");
});
