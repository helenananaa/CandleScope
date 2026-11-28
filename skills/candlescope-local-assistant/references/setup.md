# Connecting an AI client to CandleScope

Give the user these steps when the CandleScope tools are missing or offline. Do the client-side part yourself only if the user asks and the client allows it.

## Requirements

- CandleScope desktop **1.0.0 or newer**, running on the same computer as the AI client. Older builds lack the workflow tools. A cloud or remote agent cannot reach it.
- An AI client that supports local stdio MCP servers (for example Codex, Claude Code, Claude Desktop or Cursor). No Node.js install is needed: the packaged app runs the adapter with its own runtime.

## In the app (the user does this)

1. Open CandleScope → **行情 / Markets** → **设置 / Settings** → **AI MCP**. The replay page's compact settings has no AI MCP section.
2. Tick **为本次授权启用可选的桌面工作流工具 / Enable optional desktop workflow tools for this permission session**.
3. Choose the access level:
   - **启用只读 / Enable read**: the AI can look (state, bars, reports, screenshots) but not change anything.
   - **启用控制 / Enable control**: tick the confirmation **允许本机客户端… / Allow this local client…**, then choose Enable control. The AI can do everything local or simulated.
4. In **桌面工作流连接（stdio）/ Desktop workflow connection (stdio)**, pick the format (**JSON** for most clients, **TOML** for Codex), then **复制连接配置 / Copy connection configuration**.

Real-money plugin trading (`app.live`) and plugin or Python trust (`app.trust`) are not in this panel. They exist only if the user starts the app with `--control-live` / `--control-trust`, and the app keeps its own previews and confirmations. Do not suggest these flags unless the user asks how.

## In the AI client (once)

The copied configuration defines one server named `candlescope` that runs the app's bundled adapter with a fixed connection-file path. It contains **no token**, so it can be saved permanently. Add it to the client's MCP settings without overwriting other servers:

- Codex: paste the TOML into `~/.codex/config.toml`.
- Claude Code: `claude mcp add-json candlescope '<the inner server object>'`, or add it to the project's `.mcp.json`.
- Claude Desktop / Cursor and other JSON clients: merge `mcpServers.candlescope` into the client's MCP JSON.

Client syntax changes over time. Follow the client's current documentation if these differ.

Many clients ask the user to approve each tool call that changes something. That is the client's own safety net, and keeping it on is a reasonable choice. A user who wants the AI to act without prompts can change the client's approval setting for the `candlescope` server, for example `default_tools_approval_mode` in Codex. Leave that decision to the user. Never change it yourself.

## Each app session

Access is always **off after the app restarts**. Changing mode or revoking it ends the session. After re-enabling in the app, **restart or reconnect the `candlescope` MCP server in the client** (the adapter does not silently reconnect to a new grant). The saved configuration stays valid.

`CONTROL_APP_OFFLINE` means the app is closed or access is off. `Control instance changed; reconnect explicitly` means the grant was renewed: reconnect the server.

## Shell fallback (no MCP support in the client)

The same adapter has a CLI. Take `command` and the adapter path from `args[0]` of the copied configuration, and run it with `ELECTRON_RUN_AS_NODE=1`:

```sh
ELECTRON_RUN_AS_NODE=1 "$COMMAND" "$ADAPTER" capabilities --connection "$CONNECTION_FILE"
ELECTRON_RUN_AS_NODE=1 "$COMMAND" "$ADAPTER" commands --window main-window --connection "$CONNECTION_FILE"
ELECTRON_RUN_AS_NODE=1 "$COMMAND" "$ADAPTER" query --params-file query.json --connection "$CONNECTION_FILE"
ELECTRON_RUN_AS_NODE=1 "$COMMAND" "$ADAPTER" execute --params-file execute.json --connection "$CONNECTION_FILE"
ELECTRON_RUN_AS_NODE=1 "$COMMAND" "$ADAPTER" request --id REQUEST_ID --connection "$CONNECTION_FILE"
ELECTRON_RUN_AS_NODE=1 "$COMMAND" "$ADAPTER" capture --window main-window --out chart.png --connection "$CONNECTION_FILE"
ELECTRON_RUN_AS_NODE=1 "$COMMAND" "$ADAPTER" upload --window main-window --file data.csv --connection "$CONNECTION_FILE"
ELECTRON_RUN_AS_NODE=1 "$COMMAND" "$ADAPTER" download --window main-window --id FILE_REF --out report.json --connection "$CONNECTION_FILE"
```

`$CONNECTION_FILE` is the path after `--connection` in the copied configuration. Never print or copy the contents of that file: it holds the session credential. Parameter files hold the same JSON as the MCP tool arguments. `open` and `configure` also take `--params-file`.

Even with MCP, use the CLI `upload` / `download` for local files when a shell is available. It chunks and verifies files, so you don't have to base64 them by hand.

## Older, smaller interface

The same panel also offers a four-tool HTTP connection (the plain **复制连接配置** under the chart access options). It only reads chart settings, changes interval or chart type, and pauses or steps replay. Its URL and token change on every restart or mode change. Prefer the workflow connection. If only that one is set up, see [chart-tools.md](chart-tools.md).
