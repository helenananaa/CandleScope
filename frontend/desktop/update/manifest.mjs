import { createPublicKey, verify } from "node:crypto";

export const MANIFEST = "windows-update.json";
export const MAX_MANIFEST = 32 * 1024;
export const MAX_MAP = 4 * 1024 * 1024;
export const setupName = version => 'CandleScope-' + version + '-windows-x64-setup.exe';

export function stable(version) {
  return typeof version === "string" && /^(0|[1-9]\d{0,5})\.(0|[1-9]\d{0,5})\.(0|[1-9]\d{0,5})$/.test(version);
}

export function compare(a, b) {
  if (!stable(a) || !stable(b)) throw new Error("Not a stable desktop version");
  const [x, y, z] = a.split(".").map(Number);
  const [i, j, k] = b.split(".").map(Number);
  return x - i || y - j || z - k;
}

function validFile(file, max) {
  return Number.isSafeInteger(file?.size) && file.size > 0 && file.size <= max
    && typeof file.sha256 === "string" && /^[0-9a-f]{64}$/.test(file.sha256);
}

function plain(text, limit) {
  if (typeof text !== "string" || text.length > limit) return false;
  for (const char of text) {
    const code = char.charCodeAt(0);
    if (code < 0x20 || code === 0x7f || (code >= 0x202a && code <= 0x202e)
      || (code >= 0x2066 && code <= 0x2069)) return false;
  }
  return true;
}

export function checkPolicy(policy, version) {
  if (!stable(version) || policy?.version !== version || !stable(policy.minimum)
    || compare(policy.minimum, version) > 0 || !["automatic", "confirm", "manual"].includes(policy.mode)
    || !plain(policy.instructions, 400) || (policy.mode !== "automatic" && !policy.instructions.trim())) {
    throw new Error("Review the Windows update policy for this release");
  }
}

function checkSignature(algorithm, data, pem, encoded) {
  const key = createPublicKey(pem);
  const sig = Buffer.from(encoded, "base64");
  if (key.asymmetricKeyType !== algorithm || sig.toString("base64") !== encoded
    || !verify(null, data, key, sig)) throw new Error("Invalid update signature: " + algorithm);
}

// Both independent signatures cover exactly the same bytes, including product, platform,
// policy and file hashes. The required algorithms and keys are fixed by the installed app.
// Neither the renderer nor the manifest can supply a URL, filesystem path or installer argument.
export function verifyManifest(bytes, expected, keys) {
  if (bytes.length > MAX_MANIFEST) throw new Error("Update manifest too large");
  const { payload, ed25519, mldsa65 } = JSON.parse(bytes.toString("utf8"));
  if (![payload, ed25519, mldsa65].every(value => typeof value === "string" && value.length)) {
    throw new Error("Both update signatures are required");
  }
  const data = Buffer.from(payload, "base64");
  if (data.toString("base64") !== payload) throw new Error("Invalid update payload");
  checkSignature("ed25519", data, keys.ed25519, ed25519);
  checkSignature("ml-dsa-65", data, keys.mldsa65, mldsa65);
  const manifest = JSON.parse(data.toString("utf8"));
  checkPolicy(manifest, expected);
  if (manifest.schema !== "candlescope.nsis.x64/ed25519+ml-dsa-65/v1" || !validFile(manifest.installer, 2 ** 31 - 1)
    || !validFile(manifest.blockmap, MAX_MAP) || !Array.isArray(manifest.notes)
    || manifest.notes.length > 3 || !manifest.notes.every(note => plain(note, 160))) {
    throw new Error("Invalid signed Windows release");
  }
  return manifest;
}

export function updateMode(manifest, current) {
  if (!stable(current) || compare(manifest.version, current) <= 0 || compare(current, manifest.minimum) < 0) return "manual";
  return manifest.mode;
}
