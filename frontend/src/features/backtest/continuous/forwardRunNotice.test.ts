import assert from "node:assert/strict";
import test from "node:test";
import { setLocale } from "../../../i18n/index.js";
import { forwardRunNotice } from "./forwardRunNotice.js";

const waiting = (code: string, phase = "PAUSED") => ({ phase, error: { code, message: "server text" } });

test("a waiting run says why, with the place of the switch", () => {
  setLocale("en");
  const off = forwardRunNotice(waiting("EXTERNAL_PROVIDER_DISABLED"));
  assert.match(off!, /Markets → Settings → AI MCP/);
  assert.match(off!, /This run is waiting\. Turn them on, then restart CandleScope/);
  assert.match(forwardRunNotice(waiting("EXTERNAL_CONNECTION"))!, /waiting for its model program to connect/);
  assert.match(forwardRunNotice(waiting("CONTINUOUS_CAPACITY"))!, /continues by itself when another one stops/);
  assert.match(forwardRunNotice(waiting("EXTERNAL_CONNECTION_REVOKED", "CANCELLED"))!, /connection was revoked/);
  setLocale("zh-CN");
  assert.equal(forwardRunNotice(waiting("EXTERNAL_PROVIDER_DISABLED")),
    "外部模型连接已关闭。请在桌面版的 行情 → 设置 → AI MCP 中开启。这个运行正在等待。开启后重启 CandleScope，模型程序连上后会自动继续。");
  setLocale("en");
});

test("no notice for the user's own pause, a running run or another failure", () => {
  for (const run of [null, undefined, { phase: "PAUSED", error: null }, waiting("CONTINUOUS_SOURCE_GAP"),
    waiting("EXTERNAL_CONNECTION", "LIVE"), waiting("EXTERNAL_PROVIDER_DISABLED", "FAILED"),
    waiting("EXTERNAL_CONNECTION_REVOKED"), waiting("EXTERNAL_CONNECTION", "CANCELLED")]) {
    assert.equal(forwardRunNotice(run), null);
  }
});
