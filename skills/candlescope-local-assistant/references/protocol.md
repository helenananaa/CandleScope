# Workflow MCP protocol

## Tools

| Tool | Arguments | Use |
| --- | --- | --- |
| `app_capabilities` | `{}` | Instance, windows (`windowId`, `ready`), granted `scopes`, limits |
| `app_commands` | `{windowId}` | Mounted command groups with `context`, `contextToken`, command schemas |
| `app_query` | `{windowId, groupId, command, args?}` | `inspect` or any `readOnly` command |
| `app_execute` | `{windowId, groupId, command, args?, requestId, expectedContext}` | Any non-read-only command (Control) |
| `app_open` | `{windowId, page, requestId, search?}` | Open/focus `market`, `strategy`, `backtest`, `replay` or `local` (Control) |
| `workspace_inspect` | `{windowId}` | Workspace ID, revision, chart cells, runtime state |
| `workspace_configure` | `{requestId, workspaceId, windowId, expectedRevision, layout?, charts}` | Atomic layout + symbols + built-in indicators (Control) |
| `request_get` | `{requestId}` | Progress or final receipt of an earlier request; never re-runs it |
| `chart_capture` | `{windowId, maxSide?}` | PNG of the window (64–1600 px longest side, default 1024) |
| `file_read` | `{windowId, fileRef, ...}` | Read a committed file from an export or download |
| `file_begin` / `file_write` / `file_commit` / `file_remove` | see below | Send a file into the app (Control) |

`requestId`: 1–96 characters from `A-Z a-z 0-9 . _ : -`, starting with a letter or digit. Make it unique per mutation, e.g. `set-interval-<random>`.

## Receipts

`app_execute`, `app_open` and `workspace_configure` return `{requestId, state, final, ...}`.

| `state` | Meaning |
| --- | --- |
| `accepted` | Registered, not finished. Poll `request_get` until `final: true`. |
| `applied` | The action ran. `readiness: command-acknowledged` means only that the handler returned. |
| `ready` | Only `workspace_configure`: charts, history and indicator output are loaded and the workspace is saved. |
| `failed` | Read `code` and `message`. `readiness: not-applied` means nothing changed. |

`applied` + `readiness: unverified`, or `code: OUTCOME_UNKNOWN`, means the action probably or possibly happened but could not be confirmed. Inspect before deciding anything.

Many receipts include `output` (the command's return value) and a fresh `snapshot` and `contextToken` for the group. Async work (downloads, imports, backtests, saves, replay preparation) continues after `applied`. Inspect the group until its `busy`, `loading`, `importing`, job, `run.state` or `error` fields settle.

Receipts last only for the current app process: at most 1024 per grant, never evicted. After a restart, an old `requestId` tells you nothing.

## Context tokens and revisions

- Each group's `contextToken` changes whenever its target or relevant state changes (user action, session change, document edit, panel mount). `app_execute` with an old token fails with `CONTEXT_CONFLICT`.
- `workspace_configure` uses `workspaceId` + `expectedRevision` from `workspace_inspect`.
- Drawing `apply` uses the pane's `scopeKey` + `revision` from `drawings:<cellId>` inspect.
- Replay commands are additionally checked against the replay server's revision. The app supplies it; you just inspect the fresh state first.

## Groups you will meet

Group IDs embed a target. Read `app_commands` rather than assuming one.

| Page (`windowId`) | Typical groups |
| --- | --- |
| Markets (`main-window`) | `workspace`, `chart:<cellId>`, `drawings:<cellId>`, `panels:<cellId>`, `export:<cellId>`, `plugins:<cellId>`, `watchlist`, `settings`, `alert-notifications`; after `panels:<cellId>` `show`: `indicator-catalog:<id>`, `alerts:<id>`, chart strategy tester groups, `maintenance:<id>`, data workbench groups |
| Strategy / Backtest / Local data | `data-library`, `research`, `research-panels`, `host-strategy:<scope>`, `dataset-management:<id>`, `strategy-settings`; more after selecting a dataset or opening panels |
| Replay | `training-hub`, `preparation:<id>`, `settings`; after a run opens: `replay-initial-market`, `replay`, replay panels, `replay-integrity`, `replay-results:<id>` |

Group IDs with `_r_…_` suffixes are UI instance IDs. They change when the panel remounts, so always take them from a fresh `app_commands`.

`available: false` means the command exists but cannot run now (no data, wrong mode, feature off, loading). `requiredScope` names a grant you do not have.

## Files

Domain commands accept only window-bound `fileRef`s, never host paths.

- **Into the app.** With a shell, prefer the adapter CLI `upload` (see setup.md). It prints a `fileRef`. Without one:
  1. `file_begin {windowId, uploadId, name, mimeType, size, sha256}`. `uploadId` is your own stable ID for retries. `sha256` is lowercase hex of the whole file.
  2. `file_write {windowId, fileRef, offset, data}` for each chunk in order: `data` is base64 of up to 32,768 raw bytes, `offset` the byte position. Repeating an identical chunk is safe.
  3. `file_commit {windowId, fileRef}`.

  Then pass `fileRef` to the domain command (for example `data-library` `importCsv`).
- **Out of the app.** Export commands return a file reference. Use CLI `download` (verifies SHA256, never overwrites) or `file_read {windowId, fileRef, offset}` in 32 KiB steps.
- Limits: 32 MiB per file, 128 MiB in total, 64 references. Files expire after 30 idle minutes or on window reload/close. They cannot cross windows: upload to the window whose command will use it.

## Error codes

| Code | Meaning | Do |
| --- | --- | --- |
| `CONTROL_APP_OFFLINE` | App closed or access off | Ask the user to enable access (setup.md) |
| `SCOPE_DENIED` | Read-only grant | Ask for Control |
| `WINDOW_UNAVAILABLE`, `TARGET_UNMOUNTED` | Window closed, reloading or not ready | Re-read `app_capabilities`; reopen the page if the user wants |
| `GROUP_UNAVAILABLE`, `COMMAND_UNAVAILABLE` | Not mounted | Rediscover; open the panel or page |
| `COMMAND_DISABLED` | Mounted but unavailable now | Inspect for the reason |
| `CONTEXT_CONFLICT`, `CONTEXT_CHANGED` | State moved | Rediscover, re-inspect, re-decide |
| `CONTROL_BUSY` | Another mutation in flight | Wait, inspect, retry once |
| `REQUEST_ID_CONFLICT` | Reused a `requestId` with different params | Use a new one |
| `COMMAND_REJECTED` + message | Domain validation refused it | Fix arguments from the message and schema |
| `OUTCOME_UNKNOWN`, `WINDOW_TIMEOUT` | May have happened | Inspect and reconcile; don't repeat blindly |
| `REQUEST_LIMIT` | 1024 receipts used | User re-enables access in the app |
