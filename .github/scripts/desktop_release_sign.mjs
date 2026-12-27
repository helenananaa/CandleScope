// Used by the trusted stable-tag job only. Tests provide their own disposable key.
import { createHash, createPrivateKey, sign } from "node:crypto";
import { createReadStream } from "node:fs";
import { appendFile, readFile, writeFile } from "node:fs/promises";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { checkPolicy, MANIFEST, setupName, verifyManifest } from "../../frontend/desktop/update/manifest.mjs";
import { releaseNotesSection } from "./desktop_release.mjs";

export function summary(markdown) {
  const bullets = markdown.split(/\r?\n/).map(line => line.trim()).filter(line => /^[-*] /.test(line));
  return (bullets.length ? bullets : markdown.split(/\r?\n/).filter(line => !/^\s*[#|>]/.test(line)))
    .map(line => line.replace(/^[-*] /, "").replace(/\[([^\]]+)\]\([^)]+\)/g, "$1")
      .replace(/[*_~\x60\u202a-\u202e\u2066-\u2069]/g, "").replace(/\s+/g, " ").trim())
    .filter(Boolean).slice(0, 3).map(text => text.length > 160 ? text.slice(0, 159) + "…" : text);
}

async function digest(directory, name, checksums) {
  const hash = createHash("sha256");
  let size = 0;
  for await (const bytes of createReadStream(path.join(directory, name))) {
    size += bytes.length;
    hash.update(bytes);
  }
  const sha256 = hash.digest("hex");
  if (!checksums.includes(sha256 + "  " + name)) throw new Error("Release artifact checksum mismatch: " + name);
  return { size, sha256 };
}

function signature(algorithm, key, data) {
  if (!key) throw new Error("Missing update signing key for " + algorithm);
  const signer = createPrivateKey({ key: Buffer.from(key, "base64"), format: "der", type: "pkcs8" });
  if (signer.asymmetricKeyType !== algorithm) throw new Error("Wrong release key for " + algorithm);
  return sign(null, data, signer).toString("base64");
}

export async function signRelease({ directory, version, policy, notes, keys, publicKeys }) {
  checkPolicy(policy, version);
  const sums = path.join(directory, "SHA256SUMS");
  const checksums = (await readFile(sums, "utf8")).trim().split(/\r?\n/);
  const setup = setupName(version);
  const data = Buffer.from(JSON.stringify({
    schema: "candlescope.nsis.x64/ed25519+ml-dsa-65/v1", version, minimum: policy.minimum, mode: policy.mode,
    instructions: policy.instructions, notes: summary(notes),
    installer: await digest(directory, setup, checksums),
    blockmap: await digest(directory, setup + ".blockmap", checksums),
  }));
  const bytes = Buffer.from(JSON.stringify({
    payload: data.toString("base64"),
    ed25519: signature("ed25519", keys.ed25519, data),
    mldsa65: signature("ml-dsa-65", keys.mldsa65, data),
  }) + "\n");
  verifyManifest(bytes, version, publicKeys);
  await writeFile(path.join(directory, MANIFEST), bytes, { flag: "wx" });
  await appendFile(sums, createHash("sha256").update(bytes).digest("hex") + "  " + MANIFEST + "\n");
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const version = process.argv[3];
  const notes = releaseNotesSection(await readFile("RELEASE_NOTES.md", "utf8"), version);
  if (!notes) throw new Error("No release notes for this version");
  await signRelease({
    directory: process.argv[2], version, notes,
    keys: { ed25519: process.env.CANDLESCOPE_UPDATE_SIGNING_KEY, mldsa65: process.env.CANDLESCOPE_UPDATE_MLDSA65_KEY },
    policy: JSON.parse(await readFile(".github/desktop-update-policy.json", "utf8")),
    publicKeys: {
      ed25519: await readFile("frontend/desktop/update/public-key.pem"),
      mldsa65: await readFile("frontend/desktop/update/ml-dsa-65.pem"),
    },
  });
}
