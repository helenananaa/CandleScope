# Desktop updates

The main desktop window checks GitHub at startup and at most once every 24 hours.
The browser does not check. Only published stable CandleScope tags are offered.
Plugin releases, prereleases and drafts are excluded.

## User controls

Settings → About has a manual check, a check schedule switch and, on supported
Windows installations, an automatic download switch. A manual check also shows
a skipped release and always waits for a download click. The close button hides
the notice for the session. Remind later shows it again in four hours while the
app stays open. Skip persists for that version. A closed notice remains available
in Settings. Only confirming restart or install on exit arms an update.
A scheduled install can be cancelled before quitting.

## Trust and download

- The renderer requests a stable version, never an executable, URL or directory.
  The managed main frame alone can call the privileged IPC handlers.
- The per-user NSIS receipt must match the running x64 app, its location and its
  version. ZIP and unsupported installs use the existing GitHub link. A nonstandard
  external data directory cannot safely be snapshotted and requires manual installation.
- The host downloads the exact tag's manifest from the fixed repository and checks
  both pinned signatures before interpreting it. Unverified or incompatible releases
  stay manual. See [release policy](../../../../docs/DESKTOP_RELEASE.md).
- The downloader uses electron-builder v2 block maps. It validates the previous
  cached installer, requests changed byte ranges and verifies the reconstructed
  installer. Missing caches, unavailable ranges and invalid maps fall back to a full
  download. The signed whole-file hash and size are mandatory in both paths.
  Cancelling clears the partial download. The network stack uses the system proxy.
- The release page is opened through the existing support-link allowlist. The app
  never runs release notes, external commands from manifests or unverified installers.

## Recovery

After the app closes its windows and stops services, a small .NET Framework helper
waits for the parent to exit. It checks the installer again while holding a read lock,
checks the per-user registration, snapshots the profile and copies the app to a
temporary sibling. A backup or validation failure stops installation. Allow free space
for the download, the app copy, installation and the profile backup, including local
market data. Cache folders, logs and the update working directory are excluded.
External storage and operating-system credentials are outside the snapshot.

A failed installer or mismatched receipt triggers program rollback. On the first
startup, a host boot error offers to restore the program and data. When accepted,
the failed startup's files are kept in `after-update`. A successful startup needs both
the desktop host and renderer to acknowledge readiness before removing the previous
program copy. The last successful cold backup is retained in
`%APPDATA%\CandleScope Replay\updates-v1\backups\<id>\profile`.
The first line of `last-backup` identifies it. If the application cannot start at all,
keep copies of the whole profile and backups before reinstalling. Restore only with
the app closed and a version that supports the saved data.
