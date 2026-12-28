# Coin mentions and sentiment under the chart

Two Python indicators built from [AssetFeed](https://assetfeed.com/market-data/api?utm_source=github&utm_medium=pr&utm_campaign=integrations&utm_content=CandleScope)
daily numbers: how often a coin was mentioned, and a sentiment index from 0
(very bearish) to 100 (very bullish). Each one draws in a pane below the candles.

## Use

You need an AssetFeed API key. The script needs only the Python standard library.

```bash
export ASSETFEED_API_KEY=...        # PowerShell: $env:ASSETFEED_API_KEY="..."
python examples/indicators/assetfeed/make_indicator.py bitcoin
```

It writes `assetfeed_bitcoin_mentions.py` and `assetfeed_bitcoin_sentiment.py` in
the current folder. In CandleScope, add a script indicator, choose Python, paste
one of the files and add it to a chart of that coin.

Indicator code does not see your shell's variables, so the numbers are written
into the files and the key is not. Run the script again to refresh them.

## What the pane shows

- A bar shows the UTC day **before** the day it opens on, so it never carries a
  number for a day that was still running.
- Bar replay does not run Python indicators at the moment, so these two panes
  work on the live chart only.
- The indicator computes the last 10,000 candles, the most CandleScope's Python
  runtime takes. Candles before those stay empty.
- The script asks for the last 7 days. `--days` or `ASSETFEED_DAYS` can ask for
  3, 14, 30, 90, 180 or 365 if your key includes it. Older bars, and days the reply does not
  include or marks `null`, stay empty rather than showing zero.
- The file is for one coin. On another symbol it still shows that coin's numbers.
- The numbers describe what people posted. They are not prices or trading signals.
