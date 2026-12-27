# Releasing the desktop app

Pushing a version tag runs **Actions → Desktop release**. It builds every desktop
package, checks it, and opens a **draft** GitHub Release. Nothing becomes public
until a maintainer reviews the draft and publishes it.

| Package | Built on | File |
|---|---|---|
| macOS, Apple silicon | `macos-15` | `CandleScope-<version>-macos-arm64.dmg` and `.zip` |
| macOS, Intel | `macos-15-intel` | `CandleScope-<version>-macos-x64.dmg` and `.zip` |
| Windows 10/11, x64 | `windows-latest` | `CandleScope-<version>-windows-x64-setup.exe` and `CandleScope-<version>-windows-x64.zip` |

The release also carries the Windows installer's `.exe.blockmap`, `SHA256SUMS` and
`build-manifests.json`, which records the commit and CI run that produced each package.
Stable tagged releases include a signed `windows-update.json`.

## Steps

1. Set the release version in one PR and merge it.
   - `"version"` in `frontend/package.json`;
   - the two `"version"` fields at the top of `frontend/package-lock.json`;
   - `APP_VERSION` in `backend/app/core/version.py`.
   - For a stable release, set `version` in `.github/desktop-update-policy.json` and review the migration policy below.

   In the same PR, rename `## Unreleased` in `RELEASE_NOTES.md` to the version,
   for example `## 1.0.0 (2026-11-30)`, and start a new empty `## Unreleased` above it.
2. Tag the merge commit on `main` and push the tag:

   ```sh
   git fetch origin
   git tag v1.0.0 origin/main
   git push origin v1.0.0
   ```

   The tag must be `v` plus the version from step 1. A version with a suffix,
   such as `1.1.0-rc.1`, becomes a prerelease.
3. Wait for the run to finish, then open the draft from the run summary or
   **Releases**. Check the file list and notes, download a package and try it.
4. Choose **Publish release** and leave **Set as the latest release** ticked.
   The README's Download link and release badge follow the latest `v*` release.

Rerunning a failed tag run refreshes its own draft. Once a release is published,
the workflow refuses to replace it: fix the problem and tag a new version.

## What the run checks

- **Before building:** the tag, both version files and the release notes
  section all name the same version.
- **On each macOS build:**
  - It runs the desktop host tests.
  - It packages the app with the bundled Python.
  - It runs the backend regression list on that Python.
  - It unpacks the ZIP into a new folder, then launches and restarts the app from there.
- **On the Windows build:**
  - It runs the desktop host tests, packages the installer and the ZIP, and checks
    the sidecar and retired-Pyne rejection on the bundled Python.
  - It uses the qualified CCXT fork wheel, checked against the SHA-256 in
    `backend/ccxt-fork.lock.json`. The macOS jobs rebuild that pure-Python wheel
    from the pinned source and must match the same hash.
  - It installs silently into a folder with a space in its name, then launches and
    restarts the installed app. Only an eligible per-user NSIS installation should expose the update commands.
  - It uninstalls silently and confirms that user data in `%APPDATA%\CandleScope Replay` is kept.
  - It unpacks the ZIP into another folder with a space in its name, checks that
    `CandleScope.exe` and the bundled Python are at the expected places, then launches
    and restarts the app from there.
- **When assembling:**
  - Every package must come from the tagged commit and match the checksum that its
    build recorded.
  - The six packages and Windows block map must all be present.
  - For stable tag pushes the signing step verifies the installer and map again, signs
    the update manifest and checks both signatures against the public keys packaged with the app.

Pull requests that change the release workflow, and manual runs from
**Run workflow**, do all of this as a dry run. They upload the assembled release
as a workflow artifact without the signed update manifest and publish nothing.

## Windows update policy

The first release with this updater needs a one-time manual install. Existing 1.2.0
builds can only open a release page. Use a per-user x64 installation. ZIP builds,
all-users installations and macOS retain the link to the release page.

Review the policy **for every stable release**. A stale policy fails the tag check.
The minimum is the oldest **tested source version** that can directly migrate to this
target. Account for skipped releases. A version below that minimum always requires
manual steps. A major version bump alone does not decide compatibility.

| Field | Meaning |
|---|---|
| `version` | Exact destination version, with no leading v |
| `minimum` | Oldest supported direct upgrade, inclusive |
| `mode: automatic` | Background download permitted. The user still chooses when to install. |
| `mode: confirm` | Wait for a download click and display migration instructions before confirmation. |
| `mode: manual` | Offer the release page, with no in-app download or installation. |
| `instructions` | Plain text, at most 400 characters. Required for confirm and manual modes. |

Put the most important three changes first in the release notes as short Markdown bullets.
Use the manual mode for unsafe or unsupported migrations and explain the required
backup, intermediate release or configuration changes. The updater cannot invent a
data migration. Each new backend must still handle the supported older data formats.

## Update signing and trust

The desktop host pins the two SPKI public keys in `frontend/desktop/update/`.
The matching Actions secrets `CANDLESCOPE_UPDATE_SIGNING_KEY` (Ed25519) and
`CANDLESCOPE_UPDATE_MLDSA65_KEY` (ML-DSA-65) are independent base64 PKCS#8 DER
private keys. Use Node 24 with ML-DSA support. Only the stable-tag signing step
receives these secrets. Missing or mismatched keys fail the release. Never put
private keys into the checkout, logs, release artifacts or client configuration.

Both signatures cover the same exact payload, including product, architecture, schema,
version, policy, notes, hashes and file sizes. Clients require **both** signatures.
Protect tag creation, write access to workflows and repository secrets together.
Two algorithms in one job provide algorithm diversity, not independent approvals.
For key rotation, ship trust for the new pair through an update authenticated by
the old pair first. Losing a key without an overlap release requires a new manual
install from a trusted source. Never switch to accepting just one signature.

Test locally with `node --test .github/scripts/desktop_release*.test.mjs` and
`npm run test:desktop` from the frontend directory for the desktop suite. Tests
generate disposable keys. Review the signed metadata and run an isolated two-version
upgrade for changes to the installer or updater before publishing.

### Windows upgrade rehearsal

Use a disposable Windows account or VM with two builds and a test-only key pair
for each algorithm. Keep test keys out of production builds. Give the test app
its own application ID, product name, installer cache, registration and profile.
Do not install test builds over a working copy.

1. Install the older build in a folder with spaces. Save a workspace and a replay
   history tree with a nested path exceeding 260 characters under the backup ID.
   Leave the system long-path setting unchanged.
2. Offer the test release through a controlled release fixture. Check the range
   requests and compare the assembled installer with the signed file hash. Repeat
   without the old cache to check full download. Remove each signature in turn
   and confirm that installation is unavailable.
3. Cancel a restart, then schedule an update on exit and cancel it. Confirm that
   an unfinished download or a forced backend stop cannot start the installer.
4. Confirm restart. Compare every included cold profile file with its copy before
   the new process writes any data. Check the reopened workspace and backup marker.
   Updating on exit must leave the app closed.
5. Exercise an invalid installation receipt, an empty app archive and a failed
   first startup. Verify program rollback, explicit profile restoration and
   preservation of the failed startup's data. Uninstall the isolated test copy.

## Operating system code signing

The packages are not signed with a paid certificate:

- **macOS:** builds are ad-hoc signed, without an Apple Developer ID or
  notarization. Users allow the first launch in
  **System Settings → Privacy & Security → Open Anyway**.
- **Windows:** the installer and the ZIP are unsigned. Users choose
  **More info → Run anyway** in the SmartScreen prompt.

The release notes and both READMEs give these steps. Signing later needs:

- **macOS:** an Apple Developer Program membership, a Developer ID certificate and
  notarization credentials stored as repository secrets.
- **Windows:** a code signing certificate or signing service.

An in-app updater on macOS also needs a Developer ID signature. Until then, users
update by downloading the new release.
