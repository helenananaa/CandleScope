import assert from "node:assert/strict";
import test from "node:test";
import { applyExternalModels, ExternalModelsApiError, externalModelsSession, getExternalModels, saveExternalModels } from "../externalModelsApi.js";

const session = { apiBase: "http://127.0.0.1:8123/api/v2/plugins", sessionToken: "s".repeat(40), csrfToken: "c".repeat(40) };
const status = { schemaVersion: 1, active: false, saved: true, environmentVariable: "BACKTEST_EXTERNAL_PROVIDER_ENABLED",
  environmentSet: false, restartRequired: true, startupFailed: false };

async function desktop(run: (setSession: (value: typeof session | null) => void) => Promise<void>) {
  const originalWindow = Object.getOwnPropertyDescriptor(globalThis, "window");
  const originalFetch = globalThis.fetch;
  let active: typeof session | null = session;
  Object.defineProperty(globalThis, "window", { configurable: true, value: { candlescopeDesktop: { getPluginManagementSession: () => active } } });
  try { await run((value) => { active = value; }); }
  finally {
    globalThis.fetch = originalFetch;
    if (originalWindow) Object.defineProperty(globalThis, "window", originalWindow);
    else Reflect.deleteProperty(globalThis, "window");
  }
}

test("the switch only talks to the loopback desktop service", async () => {
  await desktop(async (setSession) => {
    let calls = 0;
    globalThis.fetch = async () => { calls++; return Response.json(status); };
    for (const value of [null, { ...session, apiBase: "https://example.com/api/v2/plugins" },
      { ...session, apiBase: "http://127.0.0.1:8123/elsewhere" }, { ...session, csrfToken: session.sessionToken }]) {
      setSession(value);
      assert.equal(externalModelsSession(), null);
      await assert.rejects(getExternalModels(), /DESKTOP_SESSION_REQUIRED/);
      await assert.rejects(saveExternalModels(true), /DESKTOP_SESSION_REQUIRED/);
    }
    assert.equal(calls, 0);
  });
});

test("reading sends the session only; saving adds the CSRF token and user action", async () => {
  await desktop(async () => {
    const calls: [string, RequestInit | undefined][] = [];
    globalThis.fetch = async (url, init) => { calls.push([String(url), init]); return Response.json(status); };
    assert.deepEqual(await getExternalModels(), status);
    assert.deepEqual(await saveExternalModels(true), status);
    const [read, save] = calls;
    assert.equal(read![0], "http://127.0.0.1:8123/api/v1/settings/external-models");
    assert.equal(read![1]?.method, "GET");
    assert.deepEqual(read![1]?.headers, { "X-CandleScope-Plugin-Session": session.sessionToken });
    assert.equal(save![0], read![0]);
    assert.equal(save![1]?.method, "POST");
    assert.deepEqual(JSON.parse(String(save![1]?.body)), { enabled: true });
    assert.deepEqual(save![1]?.headers, { "X-CandleScope-Plugin-Session": session.sessionToken, "Content-Type": "application/json",
      "X-CandleScope-CSRF": session.csrfToken, "X-CandleScope-User-Action": "external-models.save" });
    for (const [, init] of calls) {
      assert.equal(init?.redirect, "error");
      assert.equal(init?.credentials, "omit");
      assert.equal(init?.cache, "no-store");
    }
  });
});

test("failures carry a code, and unexpected replies are refused", async () => {
  await desktop(async () => {
    const code = async (response: () => Response) => {
      globalThis.fetch = async () => response();
      const failure: unknown = await saveExternalModels(false).catch((error: unknown) => error);
      assert.ok(failure instanceof ExternalModelsApiError);
      return failure.code;
    };
    assert.equal(await code(() => Response.json({ error: { code: "EXTERNAL_MODELS_SET_BY_ENVIRONMENT" } }, { status: 409 })),
      "EXTERNAL_MODELS_SET_BY_ENVIRONMENT");
    assert.equal(await code(() => Response.json({ error: { code: "<script>" } }, { status: 409 })), "EXTERNAL_MODELS_UNAVAILABLE");
    assert.equal(await code(() => new Response("nope", { status: 503 })), "EXTERNAL_MODELS_UNAVAILABLE");
    for (const value of [null, {}, { ...status, schemaVersion: 2 }, { ...status, saved: "true" }, { ...status, environmentVariable: "x y" }]) {
      assert.equal(await code(() => Response.json(value)), "EXTERNAL_MODELS_RESPONSE_INVALID");
    }
    assert.equal(await code(() => { throw new TypeError("offline"); }), "EXTERNAL_MODELS_NETWORK_UNAVAILABLE");
  });
});

test("a lost reply is not a failed save when the service holds the choice, but a refused save is", async () => {
  await desktop(async () => {
    const apply = async (enabled: boolean, read: () => Response,
      save = (): Response => { throw new TypeError("reply lost"); }) => {
      globalThis.fetch = async (_url, init) => init?.method === "POST" ? save() : read();
      return applyExternalModels(enabled);
    };
    assert.deepEqual(await apply(true, () => Response.json(status)), { status, saved: true });
    // The connection dropped while the successful reply was being read.
    assert.deepEqual(await apply(true, () => Response.json(status), () => new Response('{"schemaVersion": 1, "act')),
      { status, saved: true });
    assert.deepEqual(await apply(false, () => Response.json(status)), { status, saved: false });
    const locked = { ...status, environmentSet: true };
    assert.deepEqual(await apply(true, () => Response.json(locked)), { status: locked, saved: false });
    assert.deepEqual(await apply(true, () => new Response("down", { status: 503 })), { status: null, saved: false });
    // The settings file can't be read or written: it reads as off, and "off" was not saved.
    const off = { ...status, saved: false };
    for (const refused of [Response.json({ error: { code: "EXTERNAL_MODELS_SAVE_FAILED" } }, { status: 409 }), new Response("", { status: 503 })]) {
      assert.deepEqual(await apply(false, () => Response.json(off), () => refused), { status: off, saved: false });
    }
    globalThis.fetch = async () => Response.json(status);
    assert.deepEqual(await applyExternalModels(true), { status, saved: true });
  });
});
