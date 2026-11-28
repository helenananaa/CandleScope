import assert from "node:assert/strict";
import test from "node:test";
import path from "node:path";
import { defaultConnectionFile } from "./client.mjs";

const macBase = "/Users/me/Library/Application Support";
const installedMac = path.posix.join(macBase, "CandleScope Replay", "control", "connection.json");
const developmentMac = path.posix.join(macBase, "CandleScope", "control", "connection.json");
const missing = () => undefined;

test("default connection file follows the installed app profile when no desktop profile is running", () => {
  assert.equal(defaultConnectionFile({ platform: "darwin", env: {}, home: "/Users/me", modifiedAt: missing }), installedMac);
  assert.equal(defaultConnectionFile({ platform: "win32", env: { APPDATA: "C:\\Users\\me\\AppData\\Roaming" }, home: "C:\\Users\\me", modifiedAt: missing }),
    "C:\\Users\\me\\AppData\\Roaming\\CandleScope Replay\\control\\connection.json");
  assert.equal(defaultConnectionFile({ platform: "linux", env: { XDG_CONFIG_HOME: "/xdg" }, home: "/home/me", modifiedAt: missing }),
    "/xdg/CandleScope Replay/control/connection.json");
  assert.equal(defaultConnectionFile({ platform: "linux", env: {}, home: "/home/me", modifiedAt: missing }),
    "/home/me/.config/CandleScope Replay/control/connection.json");
});

test("default connection file uses the source-development profile when only it, or its newer file, exists", () => {
  assert.equal(defaultConnectionFile({ platform: "darwin", env: {}, home: "/Users/me",
    modifiedAt: (file) => file === developmentMac ? 1 : undefined }), developmentMac);
  assert.equal(defaultConnectionFile({ platform: "darwin", env: {}, home: "/Users/me",
    modifiedAt: (file) => file === developmentMac ? 20 : 10 }), developmentMac);
  assert.equal(defaultConnectionFile({ platform: "darwin", env: {}, home: "/Users/me",
    modifiedAt: (file) => file === developmentMac ? 10 : 20 }), installedMac);
  assert.equal(defaultConnectionFile({ platform: "win32", env: { APPDATA: "C:\\Roaming" }, home: "C:\\Users\\me",
    modifiedAt: (file) => file === "C:\\Roaming\\CandleScope\\control\\connection.json" ? 1 : undefined }),
  "C:\\Roaming\\CandleScope\\control\\connection.json");
});

test("explicit connection file and desktop profile overrides win over discovery", () => {
  const unexpected = () => assert.fail("profile discovery must not run");
  assert.equal(defaultConnectionFile({ platform: "darwin", env: { CANDLESCOPE_CONTROL_FILE: "/tmp/c.json", CANDLESCOPE_DESKTOP_USER_DATA: "/p" },
    home: "/Users/me", modifiedAt: unexpected }), "/tmp/c.json");
  assert.equal(defaultConnectionFile({ platform: "darwin", env: { CANDLESCOPE_DESKTOP_USER_DATA: "/qa/profile" }, home: "/Users/me", modifiedAt: unexpected }),
    "/qa/profile/control/connection.json");
  assert.equal(defaultConnectionFile({ platform: "win32", env: { CANDLESCOPE_DESKTOP_USER_DATA: "D:\\qa\\profile" }, home: "C:\\Users\\me", modifiedAt: unexpected }),
    "D:\\qa\\profile\\control\\connection.json");
});

test("Windows without APPDATA asks for an explicit connection file", () => {
  assert.throws(() => defaultConnectionFile({ platform: "win32", env: {}, home: "C:\\Users\\me", modifiedAt: missing }), /--connection/);
});
