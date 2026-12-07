# Recipes by area

Each recipe names groups and commands as the app registers them. Always take the actual group ID, `contextToken` and schema from a fresh `app_commands`; IDs ending in `_r_…_` change between mounts. "Execute" means `app_execute` with a fresh `requestId` and the group's current `contextToken`, then verify.

## Charts and layout (Markets, `main-window`)

- **What's open.** `workspace_inspect` lists cells with session, interval, indicators and runtime (`marketReady`, `loading`, `barCount`, `error`). For one chart: `app_query` `chart:<cellId>` `inspect`.
- **Recent prices.** `app_query` `chart:<cellId>` `bars {limit: 1..500}` returns the tail of the loaded bars. `time` is in UNIX seconds, and the last bar may be open (`is_closed: false`). Quote it as the latest loaded bar, not a live tick.
- **Symbol / market / interval.** `chart:<cellId>` `session {exchange, marketType, symbol, interval}`. For an interval alone, use `interval {interval}`. Intervals are canonical (`1m 5m 15m 1h 4h 1d 1w 1M`; use `1h`, never `60m`). Linked charts follow their link group. Mention that when the target is linked.
- **Chart type.** `chart:<cellId>` `settings {chartType}`. Types: candlestick, hollow-candlestick, heikin-ashi, renko, point-and-figure, kagi, line-break, bar, high-low, line, line-with-markers, step-line, area, baseline, histogram.
- **Layouts.** `workspace` `setLayout {layout}` (single, split-vertical, split-horizontal, main-confirmation, quad, grid-6/8/9/12/16), `splitCell`, `swapCells`, `toggleMaximize`, `setLinkGroup`. New cells appear under new `chart:<cellId>` groups: rediscover.
- **One-shot multi-chart setup.** `workspace_inspect` → `workspace_configure {requestId, workspaceId, windowId, expectedRevision, layout, charts: [{session, indicators: [{name: "EMA", period: 20}]}]}` with layout single, split-vertical, split-horizontal or quad. Exchanges are binance or okx, market types spot or futures, indicators MA/EMA/RSI (≤ 8 per chart). It **replaces** each chart's indicator list with new, visible MA/EMA/RSI entries (period only), sets each chart's session to just exchange, market type, symbol and interval (other session settings such as price adjustment, series variant or data provider return to defaults), and unlinks configured charts (dropping their crosshair, date-range and other links). A bigger layout reuses hidden cells (inspect `workspace` to see them), so a layout that looks fresh may overwrite their indicators. Use it only for a fresh setup. To add or replace indicators on existing charts, use the per-chart route below and the Indicators steps. Poll `request_get` until `final`. `ready` means data and indicators are loaded. `applied` with `READINESS_TIMEOUT` means the change was applied but not confirmed: a chart has not loaded (slow history, or hidden behind a maximized one) or the save is still pending. Check the indicator lists and the persistence state with `workspace_inspect` (durably saved only when its state is saved and its mode is not memory), tell the user what is confirmed, and don't repeat the request.
- **Adding to charts that already have indicators.** Only if the layout must change, `workspace` `setLayout {layout}` (it resets split ratios and any maximized chart) and rediscover. Inspect `workspace`: it lists every cell, including ones the layout hides, with its link group, and what each link group copies (market, interval, indicators, crosshair and more). Before the first write, check where your edits will spread. If they would change charts the user did not ask about, or make charts the same that should differ, ask the user before unlinking (`setLinkGroup {cellIds, groupId: null}`). Then per chart, change only what differs from the request: `chart:<cellId>` `interval {interval}` for the interval alone, `session` only for another market or series (series fields it omits, such as price adjustment or data provider, return to defaults: take the chart's full session from the workspace inspect above and pass the ones that still apply), and inspect that the chart shows it (a just-mounted chart can acknowledge it without switching yet). Then, for each requested indicator: if the chart has it with the same parameters, leave it (show it with `indicatorVisibility` if hidden), otherwise `addIndicator` (see Indicators). Any indicator change on a linked chart (adding, showing, parameters) can spread through its link group and rebuild the linked charts' lists to match; the default group links indicator definitions, so one chart's whole list, existing indicators included, is copied to the others. Check the linked charts before each change: ask the user first when it would remove or duplicate an indicator or change a visible chart the user did not ask about; when it only copies indicators onto hidden charts, or copies ones the user did not ask for onto the charts the user asked to change (a new profile keeps hidden cells in the default group), say so in your answer and offer to unlink. Inspect every chart at the end.
- **Navigate in time.** `chart:<cellId>` `visibleTimeRange {from, to}` (UNIX seconds), `restoreLatestWindow`, `loadMoreLeft`.
- **Screenshot.** `chart_capture {windowId: "main-window"}`. Use it to check visual results or when the user asks what the chart looks like.

## Indicators

1. `panels:<cellId>` `show {panel: "indicators", visible: true}`, then rediscover. An `indicator-catalog:<id>` group appears. Its context lists `presets` (e.g. ma, ema, macd, rsi, boll, atr, vol) and `active`.
2. Add: `indicator-catalog:<id>` `addPreset {presetId}` adds a preset once, with default parameters. For a built-in with other parameters or a second copy (EMA 20 and EMA 60), use `chart:<cellId>` `addIndicator {id, name, engineName, kind: "builtin", params, visible: true}` with a new `id` for each, e.g. `{id: "ema-20-<unique>", name: "EMA", engineName: "EMA", kind: "builtin", params: {period: 20}, visible: true}`. A custom preset is added from the catalog as above, then changed as in step 3.
3. Change parameters: inspect `chart:<cellId>` and take the indicator's `id` and current `params` from `indicators`. Then `chart:<cellId>` `indicatorParams {indicatorId, params}`, keeping the parameter names you read.
4. Remove or hide: `chart:<cellId>` `removeIndicator {indicatorId}` / `indicatorVisibility`. Removing also deletes the drawings in that indicator's pane: check `drawings:<cellId>` first (a hidden indicator's pane is not listed, so treat it as unknown) and ask the user unless the pane is listed and empty.
5. Inspect `chart:<cellId>` until `computing` is false. Check each indicator for errors.

Only one chart panel is open at a time. Opening another one closes the previous panel and unmounts its group.

Custom Pine indicators: `indicator-catalog` `saveCustom` (language `pine`, securityMode `safe` or `research`), then `addPreset`. The adapter never enables unsafe execution.

## Drawings

1. `app_query` `drawings:<cellId>` `inspect`. Each pane has `paneId`, `ready`, `scope` (the `scopeKey`), `revision` and existing `entities`. If a pane isn't ready, execute `prepare {paneId}`, rediscover and inspect again.
2. Execute `apply {paneId, scopeKey, expectedRevision, commands: [...]}`. It is atomic: all commands succeed or none.
   - Horizontal line at a price: `{type: "create", entity: {id: "<new unique id>", kind: "axis-line", geometry: {kind: "axis-line", axisLineType: "horizontal", dataPoint: {time: T, price: P}}, style: {kind: "axis-line", color: "#f59e0b", lineWidth: 2}}}`. `axisLineType` `vertical` marks a time; `cross` marks both.
   - Trend segment: `kind: "line"`, `geometry: {kind: "line", lineType: "line-segment", dataPoints: [{time, price}, {time, price}]}`, `style: {kind: "line", color, lineWidth}`. `lineType` can also be `line-ray` or `line-infinite`. Use `time` values (UNIX seconds) of real bars from `chart:<cellId>` `bars`.
   - For other kinds (ray, channel, fibonacci, position, shape, text), copy the structure of an existing entity from `inspect`. If none exists, follow the schema description. The engine validates every field.
   - Edit with `move`/`resize {id, geometry}`, `update-style {id, patch}`, `delete {id}`.
3. Inspect again: confirm the entity and the new `revision`. Optionally `chart_capture`.

`drawings:<cellId>` `clear` removes all drawings on the chart; treat it as a deletion. Undo/redo exist (`undo`, `redo`). Replay review drawings may be read-only.

## Alerts

1. `panels:<cellId>` `show {panel: "alerts", visible: true}`, then rediscover and find `alerts:<id>`. Its context holds the current `draft` and `rules`.
2. Pick the target: `target {productKey, interval}` (product keys come from inspect or the watchlist, e.g. `spot:BTCUSDT`).
3. `draft {...}` patches fields. An expression is a tree:
   `{id: "g1", type: "group", op: "AND", not: false, children: [{id: "c1", type: "condition", not: false, left: "close", comparator: "crossesAbove", rightType: "number", rightValue: "60000", rangeMin: "", rangeMax: "", percentValue: ""}]}`.
   Copy comparator names and `left` operands from the current draft or inspect state. Set `triggerOn` (`realtime`, `bar_update`, `bar_close`), `maxTriggerMode`, `expiresMode`, `cooldownMode` and `channels` as asked.
4. `test` (optional), then `save`. Inspect: the rule appears in `rules`. Turn rules on or off with `enabled {ruleId, enabled}`. `delete` is a deletion.

Browser or system notification permission is the user's OS-level choice. Say so if they want it.

## Watchlists

`watchlist` inspect gives lists with canonical symbol keys (`spot:BTCUSDT`, `futures:BTCUSDT`, `okx:spot:BTC-USDT`). Commands: `create {name, color?}` (the new list's `id` is in the output or the next inspect), `addSymbol {listId, symbolKey, providerId?, venue?, assetClass?, seriesVariant?, priceAdjustment?, sessionVariant?, volumeSemantics?}` (pass a search row's series fields when the row is not the exchange's own series, such as Twelve Data symbols or Gate inverse contracts; without them the row opens the series already saved for that key, else the exchange's own), `removeSymbol`, `setSymbols` (replaces the list), `reorder`, `prices` (read), `export` / `import`. Use key formats exactly as inspect shows them.

## Settings

`settings` `appearance {theme, upColor, downColor, timezone, locale}`; `cache` for cache presets. The strategy, backtest and local pages have the same controls under `strategy-settings`. Network, proxy, exchange and data-management settings live in panels (`panels:<cellId>` `show {panel: "settings"}`), and maintenance groups appear there. Confirm with the user before changing network/proxy settings or running maintenance cleanup.

## Data: CSV import and datasets (Local data / Strategy pages)

1. `app_open {page: "local"}` and wait for the window, or use the strategy page.
2. Get a `fileRef` in **that** window: CLI `upload --window <thatWindowId> --file <path>`, or `file_begin`/`file_write`/`file_commit` (protocol.md).
3. `data-library` `importCsv {fileRef, name, symbol, interval, timezone, timestampUnit (auto|s|ms|iso), volumeRequired, columns?}`. Map `columns` when the header names are not time/open/high/low/close/volume.
4. Inspect `data-library` until `importing` is false. Check the new dataset in `datasets` and any error. `revisions`/`compareRevisions` show quality.
5. `trash {datasetId, confirmed: true}` is recoverable (`trashList`, `restore`). Still confirm with the user unless they named that dataset.

Exchange history downloads happen in the data workbench (`panels:<cellId>` `show {panel: "settings"}` → data-management groups such as `data-workbench:<id>` / `manual-history:<id>`). Plan first, inspect the plan, then start; inspect jobs for progress.

## Strategies and backtests

**Backtest on a chart's market data (gives readable results):**
1. On the Markets page, `panels:<cellId>` `show {panel: "strategy"}`, then rediscover. Groups appear: `strategies:<scope>` (strategy collection), `strategy-mode:<scope>`, `native:<scope>:<mode>` (draft, run and report), `host-chart-strategy:<scope>` and `strategy-comparison:<id>`. Step 2 saves the script into the strategy selected in `strategies:<scope>`. To test a saved Pine strategy the user named, `select {id}` it there and rediscover. To test a new script when the list is empty or another strategy is selected, first `add` there (it creates and selects a new one) and rediscover. The default strategy's group is `native:<scope>:<mode>`, any other's `native:<scope>:strategy:<id>:<mode>`; steps 2–4 use the selected one's. Change an existing strategy only when the user asks. `strategy-mode:<scope>` `mode` switches the panel between the Pine list (`NATIVE`) and host drafts (`CANDLESCOPE`: `host-chart-strategy:<scope>` with `selectDraft`, where saved Python drafts are; inspect first and skip `selectDraft` when that draft is already attached, since selecting it again resets its run settings); each editor's groups appear only in its mode, so rediscover after switching. Before any run, inspect the group you will run and check that its language, source and settings are what the user asked for (a derived chart type such as Heikin Ashi can load another mode's draft); if not, ask.
2. `native:<scope>:<mode>`: `draft {source, parameters?}` with a Pine `strategy(...)` script. `hostSettings`, `fidelity` and the range commands set capital, costs and precision.
3. `run`, then inspect until `run.state` is final and there is no `busy` or `error`. Only `COMPLETED` has results; report any other final state as a failed run. If the panel stays idle with the same `run` as before (no new `runId`), no run started: say so. If `busy` clears with an `error`, stop polling: with no `run` the run did not start; with `run` still `QUEUED` or `RUNNING` its outcome could not be checked. Report which. Data preparation can take a while: report progress.
4. Read results. `inspect` has run state and settings but no summary numbers. Use `report {section, offset, limit}`, and quote figures only when its `runId` is the run you started (`run.runId`) and `stale` is false (an older run's report can remain after a failed rerun):
   - `trades` in `NATIVE` mode: one row per trade with entry, exit, qty and `profit`; rows with an exit are closed trades (the last may still be open). In `CANDLESCOPE` mode the rows are fills, so take the closed-trade count from the Overview (below) or the exported report's `closed_trades`.
   - `equity`: the equity curve. Compute return and max drawdown from it and say that you computed them.
   - `orders`, `bars`, `graphics` are also available.
   To show the app's own summary, run `tab {tab: "overview"}` and then `chart_capture`; prefer those figures when they are visible. `exportReport` returns a file. `strategy-comparison` compares runs (`inspectRun`).

**Backtest on an imported dataset (research pages):**
- Open `strategy` or `backtest`, bind the dataset with `research` `selectDataset {datasetId}` (`data-library` `select` only highlights it in the library), rediscover, and check that `research` shows that dataset as the source.
- A saved strategy the user names: look in both editors (the Pine list in `strategies:<scope>` while `research` `nativeMode` is on; host drafts, Pine or Python, in `host-strategy:<scope>` `selectDraft` while it is off) and use the editor where you found it. If the user's draft is not listed, say the app does not offer it to commands here; don't run a substitute. The Pine list is the default only for a new script.
- Pine (use this unless the user asks for Python): `research` `nativeMode {native: true}`, rediscover, then follow the chart route from the strategy choice at the end of step 1 through step 4, with `strategy-research-native` as `<scope>`. This route always covers the whole dataset (its range commands are unavailable while a dataset is selected): if the user asked for part of it, say so and ask before running.
- Python: `research` `nativeMode {native: false}` if it is on, rediscover. `host-strategy:<scope>` gives `template`, `source`, `configure`, `run`. `source` edits the selected draft, so for a new script first `template {templateId}` with a Python template (it creates a new draft) and inspect that the selected draft is that new Python one. Edit an existing draft only when the user asks. `configure {rangeMode: "CUSTOM", customRange: {startMs, endMs}, …}` limits the dates (UTC epoch milliseconds). FAST includes a bar that opens exactly at the end time, PRECISE does not: to stop before a bar, end at its open minus 1 ms for FAST and at its open for PRECISE. A bar that overlaps the start is used whole, so start at a bar's open, or ask the user how to treat a partial first bar. The result does not show its first and last bars, so tell the user the range you set. `configure` replaces all run settings, so send the current ones (inspect shows them) with only your change. Then stop: the user reviews the code, ticks the confirmation (see General) and clicks Run in the app, or tells you to `run` once confirmed. Inspect `runStatus` until `COMPLETED`.
- Read results: rediscover, then inspect `host-strategy-result:<scope>` (same scope as `host-strategy`). `summary` has `totalReturn`, `maxDrawdown`, `netPnl`, `realizedNetPnl`, `tradeCount`, `winRate`, `fees`. Values are as reported: ratios stay ratios (0.042 = 4.2%), amounts are decimal strings in `quoteAsset`, and `{value: null, reason}` means the report has no figure, so say so. Check `summary.runId` is the run you started and `stale` is false.
  - `host-strategy-result:<scope>` `report {section, offset, limit}` pages `trades`, `fills`, `orders`, `rejectedOrders` or `equity` (at most 500 rows; `total` is the full count).
  - `host-strategy-result:<scope>` `tab {tab}` shows `overview`, `trades` or `details` to the user (only the tabs listed in `tabs`).
- Builds without `host-strategy-result` (CandleScope 1.0.1): no command returns the summary or switches the result tabs. Use `chart_capture` if the Overview tab is visible. Otherwise tell the user which tab to open and capture again, or offer the chart route above. Don't invent the numbers.

General:
- Languages: Pine and Python strategies only. Retired Pyne is rejected; do not translate it.
- Python drafts in the strategy editors (chart strategy panel, research `host-strategy`) run as local Python outside the sandbox, with access to the files that process can reach. Before a run the user ticks a confirmation in the app; it resets whenever the source changes, and no command can tick it. Without it the run fails with `Confirm local Python permissions before running` (`TRUSTED_LOCAL_UNCONFIRMED`). Use Python only when the user asks for it: write the code, then ask the user to review it and confirm in the app. Don't run Pine in its place unless the user agrees.
- Saved Python bundles (`python-studio`) default to sandbox mode (`sandbox`), which runs only where the platform has a sandbox (Windows); elsewhere a run fails with `SANDBOX_UNAVAILABLE`, so tell the user. Their trusted mode (`trustedLocal`) needs `app.trust` and the user's explicit yes; never switch to it as a fallback.
- Report results as the app computed them: return, drawdown, trade count, warnings. A backtest is not a prediction.

## Replay training (Replay page)

1. `app_open {page: "replay"}` → wait for the window → `training-hub` inspect lists runs (`runs: [[runId, state], …]`).
2. **Continue an existing run:** `continueRun {runId}`. **Create one:** `openCreate` → inspect `draft` → `draft {…patch}` (e.g. `exchange`, `marketType`, `symbol`, `baseInterval`, `displayInterval`, `startMode: "RANDOM"` or `"MANUAL"` + `requestedStartMs`, `initialEquity` as a decimal string, `integrityMode` `PRACTICE`/`CHALLENGE`/`SANDBOX`) → `refreshCreatePlan` → inspect `evaluation` (errors, `canSubmit`, data to prepare) → `createRun`. Patch only the fields the user asked for. Keep the draft's own `integrityMode`, `timeDisclosurePolicy`, `allowedMutations`, fees, leverage and funding unless the user asks to change them. These are the training rules. The receipt says `submitted`, and the page navigates by itself.
3. Wait, rediscover. Either `replay-initial-market` appears (query its catalog, select `exchange:market_type:symbol`; read any downgrade prompt before confirming) or the `replay` group appears directly. Data preparation can take minutes. Inspect `preparation:<id>` jobs and report progress instead of waiting silently.
4. `replay` inspect: `viewer` (state, cursor, revealed bars, account), `tracks`, `controlPending`, `error`.
5. Controls go through `replay` `control {type, payload}`:
   - First take control: `acquire_controller {takeover: false}`. Use `takeover_controller` only if the user agrees to take it from another window.
   - `pause` `{}`, `play` `{}`, `set_speed`.
   - Step one bar: `step_base {count: 1}` (base interval) or `step_display`. `advance {basis: "VIRTUAL_TIME", duration_ms: N}`.
   - `end {open_order_disposition, position_disposition}`. The app's own defaults are `open_order_disposition: "expire"` (other choices `cancel`, `preserve`) and `position_disposition: "keep"` (or `mark_close`). Use those defaults unless the user names another choice, and confirm before ending.
   Step only as many bars as asked, one request at a time, inspecting between steps. Stop on `busy`, error or ended state.
6. Simulated orders: optionally `previewOrder {order, positionIntent: "NET"}` first, then `replay` `trade {type: "place_order", payload: {client_order_id, side: "BUY"|"SELL", order_type: "MARKET"|"LIMIT"|"STOP_MARKET"|"TAKE_PROFIT_MARKET", quantity: "0.01", reduce_only: false, limit_price: null, stop_price: null}}`. Quantities and prices are decimal strings. Other `trade` types: `cancel_order`, `cancel_orders`, `close_position`, `set_position_protection`, `set_position_leverage`. Inspect the account afterwards (`auditAccount` reads the ledger).
7. Reviews, reports and exports: `replay-results:<id>`, `replay-integrity` groups after the run ends.

These are simulated accounts. The run's integrity mode and time disclosure are part of the exercise. Never look up the real-world future of the replayed period.

## Plugins

`plugins:<cellId>`: `refresh`, `surface` (open the manager, palette or views), `invoke` (an installed plugin's declared command; its own permission checks apply), `readSettings`/`writeSettings`, `detail` and `marketplaceStatus` (read), `refreshMarketplace`, `prepareMarketplace` (downloads and checks a release without activating it). `paperKillSwitch` stops paper trading.

**Installing, updating or activating a plugin is the user's act in the app.** That covers `applyMarketplace`, `activateMarketplace` and local installs. The app's approval dialog shows the package hash, requested permissions and the previous version; the commands don't carry that review. Prepare the release if asked, report what you can read (`detail`, `marketplaceStatus`), then tell the user to finish in the plugin manager (`surface {surface: "manager", open: true}` opens it). Install review, trust and permission grants also need `app.trust`. Live trading commands (`livePreview`, `liveConfirm`, `liveExecute`, `liveKill`…) need `app.live`; follow SKILL.md section 4.

## Export

`export:<cellId>`: `open` the preview → `options` → `save` (once available) → the receipt has a file reference → CLI `download` or `file_read`. Projects: `data-library` `exportProject` or `dataset-management:<id>` `exportProject`.
