import test from "node:test";
import assert from "node:assert/strict";
import { createHash, createPublicKey, generateKeyPairSync } from "node:crypto";
import { mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { signRelease, summary } from "./desktop_release_sign.mjs";
import { checkPolicy, MANIFEST, setupName, updateMode, verifyManifest } from "../../frontend/desktop/update/manifest.mjs";

const version = "1.4.0";
const policy = { version, minimum: "1.2.1", mode: "automatic", instructions: "" };
const hash = value => createHash("sha256").update(value).digest("hex");
const newKeys = () => {
  const keys = {}, publicKeys = {};
  for (const [name, type] of [["ed25519", "ed25519"], ["mldsa65", "ml-dsa-65"]]) {
    const { privateKey, publicKey } = generateKeyPairSync(type);
    keys[name] = privateKey.export({ format: "der", type: "pkcs8" }).toString("base64");
    publicKeys[name] = publicKey.export({ format: "pem", type: "spki" });
  }
  return { keys, publicKeys };
};

async function fixture(t) {
  const directory = await mkdtemp(path.join(tmpdir(), "release-"));
  t.after(() => rm(directory, { recursive: true }));
  let sums = "";
  for (const name of [setupName(version), setupName(version) + ".blockmap"]) {
    await writeFile(path.join(directory, name), name);
    sums += hash(name) + "  " + name + "\n";
  }
  await writeFile(path.join(directory, "SHA256SUMS"), sums);
  return { directory, version, policy, notes: "## Heading\n- **New** feature\n- [Fix](docs/fix.md)", ...newKeys() };
}

test("production trust roots are distinct Ed25519 and ML-DSA-65 public keys", async () => {
  for (const [file, type] of [["public-key", "ed25519"], ["ml-dsa-65", "ml-dsa-65"]]) {
    const pem = await readFile(new URL("../../frontend/desktop/update/" + file + ".pem", import.meta.url), "utf8");
    assert.match(pem, /^-----BEGIN PUBLIC KEY-----/);
    assert.equal(createPublicKey(pem).asymmetricKeyType, type);
  }
});

test("both signatures cover the release, policy, summary and installer and map identities", async t => {
  const options = await fixture(t);
  await signRelease(options);
  const { directory, publicKeys } = options;
  const bytes = await readFile(path.join(directory, MANIFEST));
  const manifest = verifyManifest(bytes, version, publicKeys);
  assert.equal(manifest.installer.sha256, hash(setupName(version)));
  assert.equal(manifest.blockmap.sha256, hash(setupName(version) + ".blockmap"));
  assert.deepEqual(manifest.notes, ["New feature", "Fix"]);
  assert.ok((await readFile(path.join(directory, "SHA256SUMS"), "utf8")).includes(hash(bytes) + "  " + MANIFEST));
  assert.throws(() => verifyManifest(bytes, "1.4.1", publicKeys));
  const signed = JSON.parse(bytes);
  for (const name of ["ed25519", "mldsa65"]) {
    const other = newKeys();
    assert.throws(() => verifyManifest(bytes, version, { ...publicKeys, [name]: other.publicKeys[name] }));
    for (const value of [undefined, "", Buffer.alloc(64).toString("base64")]) {
      assert.throws(() => verifyManifest(Buffer.from(JSON.stringify({ ...signed, [name]: value })), version, publicKeys));
    }
  }
  const payload = Buffer.from(JSON.stringify({ ...manifest, minimum: "1.0.0" })).toString("base64");
  assert.throws(() => verifyManifest(Buffer.from(JSON.stringify({ ...signed, payload })), version, publicKeys));
});

test("cannot sign a mismatched artifact or emit a single-key or wrong-key release", async t => {
  const options = await fixture(t);
  await assert.rejects(signRelease({ ...options, keys: { ed25519: options.keys.ed25519 } }), /Missing/);
  await assert.rejects(signRelease({ ...options, keys: { mldsa65: options.keys.mldsa65 } }), /Missing/);
  await assert.rejects(signRelease({ ...options, publicKeys: newKeys().publicKeys }), /signature/);
  await writeFile(path.join(options.directory, setupName(version)), "changed");
  await assert.rejects(signRelease(options), /checksum/);
  await assert.rejects(readFile(path.join(options.directory, MANIFEST)), { code: "ENOENT" });
});

test("automatic, explicit confirmation, manual migrations and incompatible clients", () => {
  assert.equal(updateMode(policy, "1.2.1"), "automatic");
  for (const current of ["1.2.0", "1.4.0", "1.4.1", "1.2.1-beta", "unknown"]) {
    assert.equal(updateMode(policy, current), "manual");
  }
  for (const mode of ["manual", "confirm"]) {
    assert.throws(() => checkPolicy({ ...policy, mode }, version));
    const configured = { ...policy, mode, instructions: "Export the workspace first" };
    checkPolicy(configured, version);
    assert.equal(updateMode(configured, "1.3.0"), mode);
  }
  assert.throws(() => checkPolicy(policy, "1.4.1"));
  assert.throws(() => checkPolicy({ ...policy, mode: "unknown" }, version));
  assert.throws(() => checkPolicy({ ...policy, minimum: "1.9.1" }, version));
  assert.deepEqual(summary("- a\n- b\n- c\n- d"), ["a", "b", "c"]);
});
