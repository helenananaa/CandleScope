import assert from "node:assert/strict";
import test from "node:test";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";

import { loadLocaleCatalog, setLocale } from "../../../i18n/index.js";
import { StrategyDataManager, type StrategyDataApi } from "../../market-data/manager/strategyDataManager.js";
import { ExternalModelsOff } from "../ResearchExternalModel.js";

test("with connections off the panel says where the switch is, in the current language", async () => {
  setLocale("en");
  assert.equal(renderToStaticMarkup(<ExternalModelsOff />),
    "<p>External model connections are off. Turn them on in the desktop app, in Markets → Settings → AI MCP.</p>");
  await loadLocaleCatalog("de");
  setLocale("de");
  assert.match(renderToStaticMarkup(<ExternalModelsOff />), /Märkte → Einstellungen → KI-MCP/);
  setLocale("zh-CN");
  assert.match(renderToStaticMarkup(<ExternalModelsOff />), /行情 → 设置 → AI MCP/);
});

test("the panel follows the running service, and asks for no models while connections are off", async () => {
  let listed = 0;
  const manager = (enabled: boolean) => new StrategyDataManager({
    capabilities: async () => ({ flags: { BACKTEST_EXTERNAL_PROVIDER_ENABLED: enabled } }),
    listStrategyRevisions: async () => { listed++; return [{ revision_id: "srv2_model", provider_kind: "EXTERNAL_PROVIDER" }]; },
  } as unknown as StrategyDataApi);
  assert.equal(await manager(false).externalModelRevisions(), null);
  assert.equal(listed, 0);
  assert.deepEqual((await manager(true).externalModelRevisions())?.map((row) => row.revision_id), ["srv2_model"]);
});
