# Release notes

## Unreleased

## 1.2.0 (2026-12-20)

This release makes replay and backtests faster, adds Alpaca as a second source of US stock data, moves every plugin onto one plugin system, and fixes bugs found in a second review of the whole app, including several that could lose drawings, drafts or replay runs.

**Before upgrading from 1.1.0**, quit CandleScope and back up the whole profile folder (`%APPDATA%\CandleScope Replay` on Windows or `~/Library/Application Support/CandleScope Replay` on macOS). Install 1.2.0 over 1.1.0 to keep your data and settings. The first launch upgrades the replay database. [Going back to 1.1.0](#going-back-to-110-after-upgrading) requires the old database, and Windows users may also encounter a path length limit in 1.1.0.

### New

**Alpaca for US stocks**

- Alpaca is a built-in data source for US stocks listed on the exchanges (not OTC). Add its API key ID and Secret key in **Settings → Data sources**. It gives history at 1m, 5m, 15m, 30m, 1h, 2h, 4h, 1d, 1w and 1M, and live candles from 1m to 4h. Prices are unadjusted and cover the regular session, 9:30 to 16:00 New York time.
- It works in charts, practice accounts, Pine backtests, price alerts and the watchlist's Full tier. It does not yet work for Data Workbench downloads, live indicators, Pine alerts or alerts with indicator conditions.
- On Alpaca's free plan the newest 15 minutes of consolidated data can't be read. A live candle is drawn from IEX trades first and replaced by the consolidated one about 16 minutes after it ends, so a thinly traded stock can show "Loading" for a while. The free plan also allows one live connection and 30 live symbols.
- Alpaca support was tested against a simulated service, not yet with a live Alpaca account. Please report what you find.
- **Settings → Data sources** shows each key of a source on its own line, with one **Test connection** per source.

**Plugins**

- Installing a plugin now shows what it asks to access and what it adds to CandleScope, and you approve that before it runs. The app asks again after you disable, uninstall or update the plugin.
- A plugin can supply symbols and market data, using only the network access and keys you approve. Its keys are entered under **Settings → Data sources → From plugins** and the plugin never sees them. No such plugin ships with the app yet.
- The plugin list tells earlier versions of a plugin apart.
- Plugins that run in a sandbox need Windows. macOS refuses them with a reason; plugins you approve as fully trusted install on macOS.

**Charts and accounts**

- The built-in MA can be copied as a custom JavaScript indicator that keeps its period, price source and colour.
- In the desktop app, **Exchange · read-only** in the Add account dialog opens the read-only accounts panel.

### Faster

Measured on Windows with data already downloaded (median of four runs):

- Starting a four-market training: about 12.6 s before, 3.5 s now.
- Fast-forwarding 4 hours of trades (377,000 trades): 12.7 s to 5.9 s in one-way mode, 28.2 s to 13.3 s in hedge mode.
- A backtest that decides on every trade, over 10,000 trades: 14.5 s to 2.9 s.
- Opening a large backtest result: about 1.1 s to 0.5 s.
Measured on an Apple M1:

- Training Results with 2,000 trades opens in about 0.05 s instead of more than a second.
- Each step of a long training took up to 0.8 s once the session had grown; it now stays near 15 ms.

Fast-forwarding 20 hours of trades one trade at a time is still slow (about 36 s one-way, 84 s in hedge mode).

### Changed

- CandleScope now has one plugin system. A plugin made for the earlier format stays on disk and in the list, marked as needing an update, and does not run. A marketplace plugin can be moved to its updated version with its settings and files. Plugin paper trading and plugin live brokers are retired; if you had one installed, the plugin page says so.
- The Pine plugin runs on the published pine-compat-runtime 0.4.0. Plot output is unchanged.
- The "alpaca" crypto exchange is replaced by the built-in Alpaca stock source. Bars already stored for it stay but no longer update.
- Data Workbench no longer offers stocks, ETFs, forex, indices or commodities, because it could not download them.
- A custom 5m interval on Gate spot is refused, because the chart was always empty.
- Backtests that decide on every bar close are refused before they start when the chart has more than 50,000 bars, instead of failing after a long wait.
- Pine and external-model runs that were interrupted before the update must be started again.
- For programs that call the local API: `/stream/klines_multi` is removed; use `/stream/klines_batch`.

### Fixed

**Data and work that could be lost**

- A drawing made just before closing the window could be lost. Drawing edits over the size limit are now refused as a whole instead of leaving the drawing half-changed.
- A strategy draft is kept when saving fails, with a notice and a retry, and a slow save can no longer turn a Pine strategy back into Python. A stale save can no longer overwrite a newer script draft.
- Importing an old project backup could overwrite the notes on a local dataset.
- Deleting one replay run could remove another run's newest saved state. Importing several symbols for replay no longer keeps the earlier ones when a later one fails.
- Manual database cleanup deletes only what its preview showed.
- Forking a replay keeps linked chart groups and drawings in sub-panes.

**Money and results**

- Replay: a stop-loss or take-profit left from a position closed by a limit order could close your next position. A withdrawal counted as drawdown, and a withdrawal across several markets could leave the account negative.
- Replay training skipped funding payments and rule changes during playback, and could end while another market still had trades.
- With markets of very different price precision in one training, account equity, peak and drawdown could miss one market's price moves.
- Practice accounts: a market order could fill at a price several minutes old when the feed was behind, and retrying an order after a lost reply placed it twice.
- Backtests: with latency set, an order could fill on the very next trade after the bar close; partial fills could leave a position that could not be closed; a refused long could become a short; the last, still forming bar was used as if it had closed; warm-up was wrong across daylight-saving changes.
- Pine: a drawdown stop could cancel an exit due at the bar's open and force a worse close a bar later. Pine backtests on US stock 1h, 2h and 4h bars now act at the real session close.
- Equity curves on Heikin Ashi and the other special chart types left out the final closing fill.

**Charts, live data and alerts**

- Two Twelve Data symbols with the same name on different exchanges could show each other's prices.
- RSI jumped between 0 and 100 on flat prices. EMA and other indicators could be calculated from too little history after live data arrived. Pine on a perpetual contract could mix in spot data.
- A chart left in the background for a long time (about 83 minutes on a 1s chart) stayed on "Reconnecting…" for good. A chart could also stay on "Loading" after minimising during the first load, jumping to the latest bar during Go to date, or switching symbol.
- Live data now comes back by itself after a proxy problem clears, and exchange rate limits are waited out correctly.
- History paging stopped before a symbol's listing date.
- A watchlist row or an alert on a market's non-default series, such as Gate BTC-settled perpetuals, reopened as the wrong series: the chart was refused, the Full tier never started and the alert never fired.
- A one-time alert could lose deliveries already accepted, a webhook that had succeeded could be sent twice, and a crossing inside a bar could be missed.
- A stale order book was shown as live.
- Quick review showed monthly bars too early. Replay now follows the market's own calendar on 23-hour and 25-hour days.
- Drawings: text boxes and price labels stay in place while zooming; dragging one segment of a path moves the whole path; a second finger no longer ends a brush stroke.
- Chart memory cleanup, and its estimate in Settings, counted only the focused chart.
- The practice account's fill message showed the price with too many decimals.
- After a backtest with many trades, the fill labels covered the chart and hid the candles. With more than a dozen fills in view the chart now shows arrows only, and the labels return when you zoom in on the market page.
- Replay training: after you set a stop and a take-profit on a one-way position, its card still said it had no protection orders.
- After a partial close in a practice account, the order list and chart now show how much each reduce-only stop-loss or take-profit order can fill. For example, a stop for 0.006 BTC shows 0.003 BTC when only 0.003 BTC remains. Quick replay uses the position at the replay cursor. The original orders and fill rules are unchanged.

**Runs that failed or got stuck**

- Running a chart strategy failed with a storage budget message once the stored candles passed 2 GiB. The candle database no longer counts against that budget.
- Running the same chart strategy again without changing it showed "Run failed".
- A large trading journal froze the practice order panel, the account panel and the chart's trade markers on old figures.
- Replay training: playback stopped on the first tick after a restart; a healthy hedge run could be paused by its own account check; the 2-hour stock chart failed at the session close; monthly and weekly stock candles disappeared.
- Blind training could give away the real start date.
- Result replay refused Pine runs that fill at the bar close.
- Strategy research: a rerun that switched between bars and trades was refused, and a study with the default cost check could end with no candidate.
- Experiment progress and forward-run status reconnect after their connection drops, and a reopened chart resumes its Pine follow run.

**Plugins**

- The bundled Pine and Python runtimes stayed on the old version after an app update if they had been disabled or interrupted during it.
- One damaged plugin package stopped every plugin. It is now listed with its error and can be removed or reinstalled without a restart.
- A brief backend problem closed an open plugin command form and lost what you had typed.

**Windows**

- Trade archives failed to save in ordinary Windows folders with long paths.

### Known problems

- A newly added Pine indicator, or any Pine indicator after a restart, can show "Pine state restarted because its inputs or history changed; prior intrabar state was cleared." although nothing changed. The values on the chart are correct.
- A drawing change can still be lost on close if the browser storage refuses the write.

### For plugin developers

- Packages in the earlier format, the `v2` commands of the plugin tool, the Java and TypeScript SDKs and their examples are retired. Build packages with the Python SDK and `unified build` or `v3 build`; sources scaffolded for the earlier format need scaffolding again.
- Manifest version 2 adds what a plugin provides and the access it asks for. `mock-fx-provider` and `keyed-fx-provider` are the data source examples.
- An indicator routes file that uses the `legacy` or `shadow` mode is refused and the app uses its built-in routes; the file is not changed.

### Data folder

1.2.0 changes the format of the replay database (`replay.db`: replay schema 7, training schema 33). Before it changes the file, the app keeps a copy next to it, named after the old schema, for example `replay.db.pre-replay-v5-to-v7.sqlite`. The watchlist, alerts, practice accounts and backtests gain tables or fields but keep their format, and no other database is converted.

### Going back to 1.1.0 after upgrading

1.1.0 cannot read the new replay database and may show "The backend stopped while starting".

1. Quit CandleScope completely. Save a separate copy of your **1.2.0 profile** so you can return to it later. Keep your pre-upgrade backup too.
2. Inside the profile's `data` folder, look for `replay.db.pre-replay-v5-to-v7.sqlite`. If it is missing, stop and check your pre-upgrade backup. A profile first created in 1.2.0 has no 1.1.0 replay database to restore.
3. Move `replay.db` and any `replay.db-wal` and `replay.db-shm` files into another folder and keep them. Rename `replay.db.pre-replay-v5-to-v7.sqlite` to `replay.db`. A `pre-replay-training` copy already uses the new replay format and cannot be used here.
4. Start 1.1.0.

**If 1.1.0 still fails to start on Windows**, check `logs\backend-sidecar.log` in the profile folder. On systems with long paths disabled, 1.1.0 can fail to write a temporary file under `replay-agg-trades\_remote_metadata` even with the old database restored. If the log shows `FileNotFoundError` there, close CandleScope, open a new PowerShell window in the folder containing `CandleScope.exe` for **1.1.0**, and run these two lines.

```powershell
$env:REPLAY_AGG_TRADE_ENABLED = "0"
.\CandleScope.exe
```

This started 1.1.0 in our Windows test with the trade archive disabled. Replay that depends on this archive will be unavailable. Close that PowerShell window after launching the app. The setting does not persist, so starting from the usual shortcut may hit the same limit again. 1.2.0 fixes this path length issue.

The restored database only contains replay training and progress from before the upgrade. To recover your later progress, quit CandleScope, save any work you did in 1.1.0 separately, and restore the whole 1.2.0 profile from step 1 before launching 1.2.0. In 1.1.0, a watchlist row or alert on a non-default series falls back to the exchange's default series. The bugs fixed above still apply in 1.1.0.

## 1.1.0 (2026-12-05)

This release brings stocks and other markets that close into replay, practice accounts and strategy runs, adds A-share research on imported data, lets chart strategies keep following live bars, and adds drawing tools. It also fixes more than 60 serious bugs found in a review of the whole app, some of which could lose data or work. Install it over 1.0.1: your data and settings carry over. If you may want to return to 1.0.1, read [Going back to 1.0.1](#going-back-to-101-after-upgrading) first.

### New

**Stocks and markets that close**

- US stocks and ETFs from Twelve Data now work in replay, practice accounts and backtests, not only on charts. Nights, weekends and holidays are no longer treated as missing data: replay skips them, indicators carry on across them, and a chart strategy keeps following after the market reopens.
- In a practice account, an order placed while the market is closed waits for the open, and orders that the opening price jumps over fill at the opening price.
- **Settings → Data sources** keeps data source API keys, starting with Twelve Data, in your system's password store (Keychain on macOS, Credential Manager on Windows). You can add, test and remove a key there instead of setting an environment variable.
- Practice accounts follow the instrument. Stocks, ETFs and spot coins are bought in full and held long only, in whole shares where the catalog says so. Linear perpetuals on any exchange can be shorted with leverage. Contract markets such as OKX swaps take quantities on their contract grid. The order panel shows the account's fee and warns when the account currency differs from the market's.
- Perpetual contracts on gold, oil, US stocks and similar underlyings (Binance, OKX, Bybit and others) are labelled **Contract price** in search, charts, strategy reports, replay and practice accounts, so they are not mistaken for the underlying itself. All Hyperliquid HIP-3 markets are listed.

**A-share research on imported data**

- When you import daily A-share data, you can choose the Shanghai exchange calendar. Holidays are then not gaps, and a missing trading day counts as a suspension: backtests run across it, nothing fills on suspended days, and the result (including Pine reports) lists the suspensions.
- Python strategy and external model backtests on such data can use A-share rules: board lots (100 shares on the main board and ChiNext, at least 200 on STAR), commission with a minimum of 5 yuan per order (when the commission rate is above zero), stamp duty at the rate of the trade date (charged on both sides before 2008-09-19, on sales only since), and T+1. Results are in CNY. Pine backtests use the calendar and suspensions but not these rules.
- Weekly and monthly bars on the trading calendar.
- **Parquet batch import** (desktop): pick a folder of Parquet files and import many stocks at once, one dataset per stock.
- Event CSV files can hold many stocks: map a symbol column and only the current stock's rows are imported. Plain dates such as `2024-01-02` are accepted.
- Bar backtests are limited to 200,000 bars instead of 365 days, so a whole daily history fits in one run. Trade, order book, fixed-funding and historical contract data backtests keep the 365-day limit.

**Strategies and external models**

- Chart strategies keep following live bars. After each bar close, a Pine strategy runs only the new bars when it can, instead of the whole history. Scripts that read other markets or the last bar (`request.security()`, `barstate.islast`, `last_bar_index`, `timenow`), and runs with Bar Magnifier, still run the whole history.
- Forward runs follow any whole-minute interval of their chart, such as 5m, 1h or 1d (before, only 1m), and can run Pine strategies that send their orders when a bar closes. A Pine strategy in the chart's strategy list has a **Forward tracking** button. Forward runs still need a market that trades around the clock with a live feed (spot, or Binance USD-M futures), so they are not available for stocks; a Pine forward run can't use `request.*` data, `strategy.risk` rules or `process_orders_on_close`.
- **Settings → AI MCP → External model connections** turns on connections from a model program on this computer. The program connects with a private connection file and sends trading decisions to a strategy run; CandleScope keeps control of data, orders and accounts. It is off by default and takes effect after you quit CandleScope and open it again. The `BACKTEST_EXTERNAL_PROVIDER_ENABLED` environment variable still wins if it is set.
- External models can also run as forward runs. When the model can't be called, because connections are off or the model program hasn't connected yet, the run shows as paused with the reason and continues from where it stopped once the model connects.
- External model results show a signal trace (each change of position, with its reason), readable errors, buy and sell dates, and the trade centred on the chart when you click it. The quick check before a run reads the history the model declares instead of only 7 days.

**Charts and drawing**

- New drawing tools: callout and price label; Fibonacci extension, anchored VWAP, volume profile and regression channel.
- Select several drawings with Shift-click, group them, move them together, copy and paste them, and keep favourite tools with keyboard shortcuts.
- **Go to date** takes your local time zone, handles daylight saving, jumps by a relative amount, and has Latest, First bar and Last viewed shortcuts. It also works in quick replay and strategy-result replay.
- Renko, Point & Figure, Kagi, Line Break and Heikin Ashi charts show their first bars sooner.
- On live charts, the built-in MA, EMA and RSI update in the app on every tick instead of asking the backend each time.

**Read-only accounts and proxy**

- Read-only OKX accounts work on Windows, with the key kept in Credential Manager.
- Values from a paused, failed or disconnected sync are marked with their age and the reason.
- Positions show leverage, liquidation price and available margin. Maker and taker fee rates are shown as estimates, apart from the fees actually paid. The funding account (balances, deposits, withdrawals and transfers) is shown apart from trading.
- Proxy subscriptions accept Base64 and share-link lists (`ss://`, `vmess://`, `vless://`, `trojan://`, Hysteria and others) and provider subscriptions that redirect, and saved subscriptions refresh on a schedule. The read-only account's private connection goes through the proxy pool and moves to another route when one fails.

**AI MCP**

- Settings → AI MCP describes what the current grant allows, and the command-line helper finds the installed app's profile.
- New commands read a research result: summary, result tabs and report pages.
- While Settings shows the connection token, chart captures of that window are refused. Closing Settings by command keeps unsaved edits and says why.

### Fixed

**Data and work that could be lost**

- Replay training could not save paths, arrow paths, channels, price and time ranges, line arrows, rectangle zones, or any locked or hidden drawing, and after one such drawing every later save failed, so drawings made after it were lost on reload. All of these save now, and a drawing the server ever refuses again is left out alone instead of blocking the rest.
- Startup cleanup could delete bars from a series whose limit was set to unlimited.
- A restart in the middle of a minute threw away that minute's trades.
- Undoing a layout change could make the next start replace the whole workspace with the default one.
- Two charts showing the same strategy draft overwrote each other's text; clicking beside the indicator drawer threw away unsaved script text; Delete in one chart could remove a note still selected in another.

**Money and results**

- Practice accounts: profit was wrong after a partial close and a new entry, two resting buy orders could spend the same cash, and old exit orders stayed active after a position closed.
- Replay training booked a position at the run's maximum leverage even when the order asked for less. Such an order is now refused with the run's leverage, and new spot and stock runs start at 1×.
- Replay training: take-profits on candle data filled at the candle's open instead of their price; cross-margin liquidation ignored attached markets that were not shown, and could fail for good; Training Results showed one market's fees and drawdown instead of the run's; a fill after a fee change in hedge mode failed.
- Backtests: an account was valued at the fill price instead of the candle close; Python limit and stop prices were dropped; a run could stay running forever after a crash; spot stop and target orders sent with the entry were refused; out-of-sample returns dropped the first day of each fold; a stop on trade data stopped filling after a partial fill.
- Blind reviews of a backtest always failed, and accounts with many positions refused new verified trade reviews.

**Charts, live data and alerts**

- Opening a Twelve Data 1m stock chart could freeze the backend for minutes, and a daily one for seconds.
- Stock charts stopped loading older bars at the start of a session, had empty columns at closures, and could stay on "loading"; stock replays across a weekend never became ready.
- Closing one chart could stop another chart's feed; watchlist prices froze during another symbol's gap; OKX mark and index prices were mixed between symbols; a restarted partial order book published nothing for a long time.
- Live indicators stopped after the window was minimized; CVD and Volume Delta could show the previous symbol; a script indicator stopped after a data gap; a Pine indicator using `request.security` restarted on every bar on long histories, and its alerts were lost.
- Pine: removing an input broke an indicator for good; per-bar fill colours, `location.absolute` shapes and titles with parentheses were drawn wrong.
- Drawings: a callout pointing inside its own box stopped all drawings; rays far off screen disappeared; Fibonacci labels showed wrong prices on log scale and `0.00` on cheap coins.
- Alerts could not be set back to unlimited triggers or no expiry, and the editor offered a Pine alert source that never fired.
- Go to date before a symbol's listing could fail while the backend was still checking history.

**Runs that got stuck**

- A forward run whose market could not start kept the only preparation slot until restart, and at startup one such run could stop the whole backend. Now that run fails with its reason and the others continue.
- A forward run with an external model could not move on after a temporary model error.
- A limit order with a risk plan was always refused in one-way replay; Quick Replay of a stock trade had no candles; "reconnecting" could stay on screen forever.
- Killed backends left plugin copies behind until no plugin could start.
- Manual history downloads: the first download of a custom interval failed, and finished jobs kept their storage protection.
- On Windows, one Python indicator that timed out could block all later ones.

### Data folder

1.1.0 adds a column to the practice account database (`trading-accounts.sqlite3`, schema 5). Before it changes the file, the app keeps a copy next to it, named after the old schema, for example `trading-accounts.sqlite3.pre-trading-accounts-v4-to-v5.sqlite`. The other databases keep their format. Data source keys are stored in your system's password store, and the data folder holds only a list of them (`credentials.json`).

### Going back to 1.0.1 after upgrading

1.0.1 still opens a data folder that 1.1.0 has opened. It doesn't know about what 1.1.0 adds, so things you make with new features, such as stock orders in a practice account, A-share rule backtests or Pine forward runs, may be missing or look wrong in 1.0.1. It also still has the bugs fixed above, including the startup cleanup that can delete stored bars.

Before you start 1.0.1, quit CandleScope and copy the whole profile folder somewhere safe: `~/Library/Application Support/CandleScope Replay` on macOS, or `%APPDATA%\CandleScope Replay` on Windows. It holds the data folder, strategy drafts and chart workspaces. To return to 1.1.0 with your work as it was, put that copy back.

Only the practice account database changes format. To put it back as it was before 1.1.0 first opened it:

1. Quit CandleScope.
2. Open the `data` folder inside the profile folder and look for a `trading-accounts.sqlite3.pre-trading-accounts-v…-to-v5.sqlite` copy. If there is none, your practice accounts were made in 1.1.0 and there is nothing older to restore: leave the files as they are.
3. Move `trading-accounts.sqlite3` and any `trading-accounts.sqlite3-wal` and `trading-accounts.sqlite3-shm` files into another folder, and keep them. Then rename the copy to `trading-accounts.sqlite3`. If there are several, use the oldest. The app never replaces a copy, so a later upgrade does not refresh it.
4. Start 1.0.1.

Practice orders and fills made after 1.1.0 first opened the folder then exist only in the files you moved aside.

## 1.0.1 (2026-11-26)

A patch release for 1.0.0. Install it over 1.0.0: your data and settings carry over, and nothing in the data folder changes format, so 1.0.0 still opens it.

- **Update notice (desktop).** CandleScope now tells you when a newer version is out, with a link to its release page. It asks GitHub once at startup and at most once a day, never downloads anything itself, and stays quiet if GitHub can't be reached. You can turn it off in **Settings → About & support → Check for updates**. This release still has to be downloaded by hand; later releases are announced in the app.
- **Fixed: the chart could open zoomed in.** On a slow first launch the chart could open zoomed in on about 9 bars and stay that way on every reopen. It now fits again when the history arrives, and a zoom that 1.0.0 saved this way is reset on reopen. A zoom you made yourself is kept.
- **History loads sooner when an archive server is slow.** When an exchange's archive download server (for Binance, data.binance.vision) is slow or unreachable, a chart waiting for history switches to the regular exchange API within about 8 seconds, and an archive server that keeps failing is skipped for 5 minutes.
- **Custom intervals do less repeated work.** Charts such as 89m no longer request the same history again every second while a bar is forming, and several charts on one symbol no longer download the same data twice. Bars of other custom intervals are no longer thrown away when a daily bar is imported, and the app stays responsive while it rebuilds a forming bar. The first load of a large custom interval can still take a minute or more; the larger rework is planned for 1.1.
- **Forward runs start with the practice fee.** A new forward run (**Run mode → History + live** or **Live only**) now starts with the practice account's taker fee instead of 0 bps.
- **Windows ZIP.** Windows also ships a ZIP. Extract it to a folder and run `CandleScope.exe`; nothing is installed, and deleting the folder removes it. It uses the same data folder as the installed app (`%APPDATA%\CandleScope Replay`), so run one or the other.

## 1.0.0 (2026-11-25)

This is the first public release of the CandleScope desktop app, for Windows and macOS (Apple Silicon and Intel). The same app also runs in the browser at [app.candlescope.app](https://app.candlescope.app). If you used the 0.3.0 test build from 2026-10-25, this release opens and upgrades your profile; read [Going back to 0.3.0](#going-back-to-030-after-upgrading) first if you may want to return to it.

### New since 0.3.0

**Interface**

- A redesigned interface with light and dark themes, one Settings dialog with the Plugin Center inside it, visible keyboard focus everywhere, and less motion when your system asks for it.
- 30 interface languages, including right-to-left Arabic and Hebrew.
- On first launch the app uses your system language when it is one of the 30, and English otherwise. A language you already chose stays.

**Charts and drawing**

- New drawing tools: arrows, multi-point arrow paths, editable polylines, parallel channels, rectangle zones, and price and time rulers.
- Each chart keeps its own appearance, and you can link styles across charts.
- Go to any date on a live chart.
- New drawings are blue by default. Drawings you already made keep their colour.

**Indicators and alerts**

- Python indicators in the desktop app: write a `compute(bars, params)` function that returns lines or histograms. They use the Python standard library and recalculate when a bar closes.
- Alerts on any output of a built-in indicator, with that indicator's own parameters.
- The chart legend marks built-in indicator values computed from too little history.

**Practice and review**

- Practice accounts with a trade journal (plan, notes while open, review after close), a quick replay of each trade, and stats by tag.
- Live paper trading holds several markets at once, in hedge mode with separate protective orders, and picks up again after a restart.
- Read-only OKX account sync: reconcile positions and fills, then journal and review the real trades.
- Replay training notes keep a version history and a screenshot of the chart, and link to the fills and closed trades they describe. Stop and target lines show when each was in effect.
- Replay training runs on imported bar data, offline.
- Historical study on each chart, with notes, finer intervals revealed as you step, and optional cursor linking across charts.

**Strategies**

- One way to run every strategy: drafts save automatically, versions are kept, any result can be rerun, and each result records the fees, slippage and fill model it ran under.
- Parameter batches and walk-forward robustness checks, and saved results side by side.
- Replay a strategy result on its own chart, with indicators and drawings.
- Python strategies can keep running on live 1-minute bars; see [Chart strategies and live bars](#chart-strategies-and-live-bars).
- Connect your own model through the SDK.

**Plugins**

- One install path for every plugin. Marketplace packages are signature-checked, ask for their permissions before they run, and roll back if they fail their health check. The Pine and Python indicator runtimes use the same path.

**Browser version**

- [app.candlescope.app](https://app.candlescope.app) runs charts, replay training and paper trading in the browser, with nothing to install. It also works on phone-sized screens and by touch.

**Desktop app**

- A Windows installer. Uninstalling keeps your data.
- If the backend stops unexpectedly, the app restarts it and tells you.
- A data folder that was moved, copied or restored from a backup to another location still starts.
- When an exchange is unreachable, its charts say they are offline instead of loading without end.
- Before upgrading a database, the app keeps a copy of it for going back; see [Going back to 0.3.0](#going-back-to-030-after-upgrading).
- Import a Clash proxy subscription and route market data through its nodes.

### Pyne is removed

CandleScope no longer runs Pyne. Pyne indicators and strategies from older builds are listed as retired and do not run. Their files stay where they were, unchanged. Pine and Python scripts and JavaScript indicators are supported.

### Large custom intervals load slowly the first time

A custom interval such as 89m is built from 1-minute bars. The first time a chart opens one, or scrolls back into history that is not stored yet, the app downloads and builds those bars first. That can take one to several minutes; the chart shows "正在加载更早数据…" ("Loading earlier data…") meanwhile, and the bars it shows have no holes. Later opens use the stored bars and are much faster, though still slower while other charts are loading history. Faster loads are planned for a later release.

### Chart strategies and live bars

A chart strategy's result covers the history on the chart; it does not extend itself as new bars close. To run a Python strategy on live bars, choose **Run mode → History + live** or **Live only** (运行模式 → 历史接实时 / 纯实时) in the strategy panel, on a 1-minute chart. Pine strategies on the chart run on history only in this release.

### Going back to 0.3.0 after upgrading

CandleScope 0.3.0 (the 2026-10-25 build) cannot open a profile after this release has opened it. Its backend stops at startup with `replay training schema 29 is obsolete`, and no window appears. Nothing is deleted, and this release still opens the profile.

Before this release moves a database's schema forward, it keeps a copy next to that database, for example `replay.db.pre-replay-training-v26-to-v29.sqlite`. The existing `candlescope.db.pre-basis-v1-<id>.sqlite` copy follows the same pattern. The app never changes or deletes these `*.pre-*` copies, and it keeps one per database and schema step.

To go back to 0.3.0:

1. Quit CandleScope.
2. Open the profile's data folder: `~/Library/Application Support/CandleScope Replay/data` on macOS, or `%APPDATA%\CandleScope Replay\data` on Windows.
3. For each `<database>.pre-*.sqlite` copy, move `<database>` and any `<database>-wal` and `<database>-shm` files into another folder, and keep them. Then rename the copy to `<database>`. If one database has several copies, use the oldest.
4. Start 0.3.0.

After the restore, 0.3.0 shows the data as it was at the upgrade. Anything created after upgrading, such as new replay runs, exists only in the files you moved aside. If you start this release again, it upgrades the restored files and keeps a new copy.
