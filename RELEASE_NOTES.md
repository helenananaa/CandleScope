# Release notes

## Unreleased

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
