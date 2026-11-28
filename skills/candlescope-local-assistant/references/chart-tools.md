# Four-tool chart interface (light mode)

Use this only when the client has the four `candlescope_*` tools and no workflow tools, or the user explicitly wants this smaller grant. It reads chart configuration, changes interval or chart type, and pauses or steps one bar of an existing replay. It has no bars, screenshots, drawings, indicators, alerts, data, strategies or orders. For those, the user needs the workflow connection ([setup.md](setup.md)).

Rules for this interface: list views, then read the exact `windowId`/`viewId`. Send the latest `revision` as `expectedRevision` and a fresh UUID `operationId` with every change. Read again after a change. On `CONTROL_OUTCOME_UNKNOWN_READ_VIEW` or a timeout, read before anything else and never send another `next_bar` automatically.

## Desktop setup

Open CandleScope desktop → Markets / 行情 → Settings / 设置 → AI MCP. The replay page's compact settings dialog may show appearance options only; return to Markets to manage the shared MCP grant. Enable read access / 启用只读 to inspect. To make requested changes, acknowledge the app's control scope and choose Enable control / 启用控制.

Use Copy connection configuration / 复制连接配置 and import it using the local agent client's MCP settings. The app generates the real URL, random port and Bearer credential. Do not hard-code a port. Treat the copied configuration as a secret; never paste it into skill files, repository content, listings, screenshots or chat. Save it only to a user-chosen private local file if the fallback is needed (POSIX: mode 600).

The server binds `http://127.0.0.1:PORT/mcp`; the agent must run on the same computer. A remote/cloud agent cannot reach the user's machine through its own localhost. Do not expose this port publicly. Restarting the app, changing/reapplying permission mode or revoking access invalidates the old endpoint and token. Reconnect with the fresh configuration.

The copied JSON has `mcpServers.candlescope` with `type: http`, `url`, and `headers.Authorization`. Client-specific import syntax may differ; use that client's current settings UI/documentation. Do not overwrite unrelated MCP configuration.

## Tool arguments and receipts

Discover tools first; read mode advertises only the two read tools.

| Tool | Arguments |
| --- | --- |
| `candlescope_list_views` | `{}` |
| `candlescope_read_view` | `windowId`, `viewId` |
| `candlescope_set_chart` | `windowId`, `viewId`, `expectedRevision`, `operationId`, plus `interval` and/or `chartType` |
| `candlescope_replay_control` | the four mutation fields above, plus `action: pause` or `action: next_bar` |

Identifiers and revisions are opaque strings. An interval uses a positive integer and unit, e.g. `1m`, `5m`, `1h`, `1d`, `1w`, `1M` (uppercase M means calendar month). Syntactic validity does not guarantee the selected data source supports it. Common chart types: `candlestick`, `hollow-candlestick`, `heikin-ashi`, `renko`, `point-and-figure`, `kagi`, `line-break`, `bar`, `high-low`, `line`, `line-with-markers`, `step-line`, `area`, `baseline`, `histogram`.

List returns `{views: [...]}`. Read returns the target IDs, `revision`, `kind`, `session` (exchange, marketType, symbol, interval), `chartType`, `indicatorCount`, `active`, `linkGroupId`, `readiness`, and `replay` (`state`, `busy`, or null). A mutation receipt has `view`, `affectedViews`, `operationId` and `scope`. Check tool-level `isError` even when transport succeeds. The read interface exposes no cursor/financial ledger: it cannot independently prove an exact time delta or that simulated fills did not change.

## Python fallback (no third-party dependencies)

If native MCP tools are unavailable but local shell execution is available, use the shipped `scripts/local_mcp.py` with Python 3.10+. Resolve its path from this skill folder; it imports no sibling resources, so a distributor can run an unchanged temporary copy. It connects only to an explicitly supplied local endpoint, bypasses proxies, does not follow redirects, and never prints credentials.

Examples below use `PRIVATE_CONFIG` for the path to the user's copied JSON, and `SCRIPT` for this skill's script path. These names denote local paths, not literal credentials. Fill target IDs from `views`/`read`; use the latest revision exactly as returned.

```sh
python3 "$SCRIPT" --config "$PRIVATE_CONFIG" views
python3 "$SCRIPT" --config "$PRIVATE_CONFIG" read --window main-window --view cell-1
python3 "$SCRIPT" --config "$PRIVATE_CONFIG" set-chart --window main-window --view cell-1 --expected-revision "$REVISION" --interval 5m --chart-type line
python3 "$SCRIPT" --config "$PRIVATE_CONFIG" replay --window main-window --view cell-1 --expected-revision "$REVISION" --action next_bar
```

Alternatively provide `CANDLESCOPE_MCP_URL` and `CANDLESCOPE_MCP_TOKEN` securely in the process environment; omit `--config`. Do not put the token on a command line or print the environment.

The helper initializes and closes a new MCP session for each invocation, discovers tools, and reads the target before mutations. It requires the revision from the previous user-scope inspection, rather than silently updating a stale one. It generates an operation ID, sends a mutation at most once, and reads back successful changes. It does not acquire a controller or automatically pause. A replay `next_bar` requires a paused, non-busy replay; use a separate authorized pause first if needed.

Output is JSON. Exit 0 means the requested read or mutation and readback succeeded. Exit 2 means an error; inspect `error`, `outcome` and any `observed` readback. `outcome: unknown` means do not rerun a mutation blindly, especially replay. A new invocation opens a new session, so copying an old operation ID cannot deduplicate it. Native MCP is preferred when retry identity must be preserved.

## Example requests

- “查看我在 CandleScope 打开的图表是什么周期和图型。” → list/read only.
- “把 Binance BTCUSDT 那张图切到 5m 折线。” → resolve exact target, read, set, read back; disclose links if present.
- “暂停这个回放，然后往前一根。” → resolve replay, pause if necessary, fresh read, next_bar once, read back.
- “现在买入会赚吗？” → explain that this interface supplies configuration rather than prices or a prediction; request suitable market evidence if analysis is desired.
